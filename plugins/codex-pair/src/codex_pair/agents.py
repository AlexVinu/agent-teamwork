"""Local account routing. Provider credentials remain with their official clients."""

import asyncio
import hashlib
import hmac
import json
import re
import tempfile
from pathlib import Path

from . import account, cli_process, gemini, model_cli, vault
from .files import check, project_dir
from .inference import Model
from .native import private

PROVIDERS = ("codex", "claude", "gemini", "local")
DESKTOP_CLIENTS = ("claude-desktop", "gemini-desktop")


async def claude_preflight(executable=None):
    """Refuse an unsupported launcher before reserving an automatic reply."""
    executable = executable or account.executable("claude")
    with tempfile.TemporaryDirectory() as tmp:
        env = {k: v for k, v in account.child_env().items() if k != "CODEX_HOME"}
        env.update(
            HOME=tmp,
            USERPROFILE=tmp,
            TMPDIR=tmp,
            TMP=tmp,
            TEMP=tmp,
            CLAUDE_CONFIG_DIR=tmp,
            DISABLE_AUTOUPDATER="1",
            CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
        )
        async with cli_process.child(
            executable, "--version", cwd=tmp, env=env
        ) as probe:
            async with asyncio.timeout(12):
                version = await cli_process.exchange(probe, limit=4096)
        match = re.fullmatch(
            r"([0-9]{1,5})\.([0-9]{1,5})\.([0-9]{1,5})(?: \(Claude Code\))?",
            version,
        )
        check(
            match and tuple(map(int, match.groups())) >= (2, 1, 248),
            "Для автоответов нужен Claude Code 2.1.248 или новее",
        )


async def claude_cli(args, prompt=None, *, expected=None):
    with tempfile.TemporaryDirectory() as tmp:
        env = {k: v for k, v in account.child_env().items() if k != "CODEX_HOME"}
        env.update(
            CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
            DISABLE_AUTOUPDATER="1",
            DISABLE_TELEMETRY="1",
            CLAUDE_CODE_DISABLE_BUNDLED_SKILLS="1",
            CLAUDE_CODE_DISABLE_AUTO_MEMORY="1",
            TMPDIR=tmp,
            TEMP=tmp,
            TMP=tmp,
        )
        executable = account.executable("claude")
        if prompt is not None:
            await claude_preflight(executable)
        async with cli_process.child(executable, *args, cwd=tmp, env=env) as proc:
            if prompt is None:
                async with asyncio.timeout(20):
                    return await cli_process.exchange(proc)
            async with asyncio.timeout(30):
                payload = await model_cli.claude_input(proc, expected, prompt)
            async with asyncio.timeout(240):
                return await cli_process.exchange(proc, payload)


async def login(provider):
    check(provider in PROVIDERS and provider != "local", "Неизвестная платформа")
    if provider == "codex":
        return await account.codex_login()
    if provider == "claude":
        info = json.loads(
            await claude_cli(["--safe-mode", "--setting-sources", "", "auth", "status"])
        )
        check(
            info.get("loggedIn") is True and info.get("authMethod") == "claude.ai",
            "Войдите в Claude Code через аккаунт Claude",
        )
        email = info.get("email")
    else:
        return gemini.metadata(Path.home())
    check(isinstance(email, str) and "@" in email, "Нет активного аккаунта")
    return email.strip().lower()


def binding(provider, email, secret):
    value = email if provider == "codex" else provider + "\0" + email
    return hmac.new(secret, value.encode(), hashlib.sha256).hexdigest()


class Agent:
    def __init__(self, provider, email, base):
        self.model = None
        self.provider = provider
        self._email = email
        self.base = base
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        check(not base.is_symlink(), "Небезопасный каталог")
        salt = vault.device_key(base)
        self.id = binding(provider, email, salt)
        self.home = base / "agents" / self.id

    @classmethod
    async def connect(cls, provider, base=None, *, settings=None):
        if provider in DESKTOP_CLIENTS:
            # The local extension cannot attest to the active chat or its account.
            base = base or Path.home() / ".local/share/codex-teamwork"
            base.mkdir(mode=0o700, parents=True, exist_ok=True)
            check(not base.is_symlink(), "Небезопасный каталог")
            return cls(
                provider, binding(provider, "desktop", vault.device_key(base)), base
            )
        if provider == "local":
            check(
                isinstance(settings, dict) and "model" in settings,
                "Выберите локальную модель",
            )
            model = Model(**settings)
            await model.probe()
            agent = cls(
                provider,
                model.identity,
                base or Path.home() / ".local/share/codex-teamwork",
            )
            agent.model = model
            return agent
        return cls(
            provider,
            await login(provider),
            base or Path.home() / ".local/share/codex-teamwork",
        )

    async def identity(self, secret):
        if self.provider in DESKTOP_CLIENTS:
            current = binding(self.provider, "desktop", vault.device_key(self.base))
            check(
                hmac.compare_digest(current, self._email), "Изменился ключ устройства"
            )
            return binding(self.provider, current, secret)
        if self.model:
            return binding(self.provider, self.model.identity, secret)
        current = await login(self.provider)
        check(current == self._email, "Сменился аккаунт агента")
        return binding(self.provider, current, secret)

    def state(self, root):
        key = project_dir(root).name
        old = self.base / "projects" / key
        if self.provider == "codex" and self.owns(old):
            return old
        return self.home / "projects" / key

    def owns(self, state):
        config = state / "profile.json"
        if not config.is_file() or config.is_symlink():
            return False
        check(
            private(state) and private(config) and config.stat().st_nlink == 1,
            "Небезопасный профиль",
        )
        profile = json.loads(config.read_bytes())
        return profile.get(
            "provider", "codex"
        ) == self.provider and hmac.compare_digest(
            profile["account"],
            binding(self.provider, self._email, vault.profile_key(profile)),
        )

    async def solve(self, task):
        check(self.provider not in DESKTOP_CLIENTS, "Доступен только ручной ответ")
        if self.model:
            return await self.model.solve(task, self.base)
        if self.provider == "codex":
            return await account.solve(task, agent=self)
        if self.provider == "gemini":
            return await gemini.solve(task, self._email)
        check(self.provider == "claude", "Неизвестный провайдер")
        result = await claude_cli(
            model_cli.claude_args(), account.prompt_for(task), expected=self._email
        )
        return model_cli.claude_result(result)
