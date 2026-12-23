"""Local account routing. Provider credentials remain with their official clients."""

import asyncio
import hashlib
import hmac
import json
import tempfile
from pathlib import Path

from . import account, cli_process, gemini, vault
from .files import check, project_dir
from .inference import Model
from .native import private

PROVIDERS = ("codex", "claude", "gemini", "local")


async def claude_cli(args, prompt=None):
    with tempfile.TemporaryDirectory() as tmp:
        async with cli_process.child(
            account.executable("claude"),
            *args,
            cwd=tmp,
            env={k: v for k, v in account.child_env().items() if k != "CODEX_HOME"},
        ) as proc:
            async with asyncio.timeout(240 if prompt else 20):
                return await cli_process.exchange(
                    proc, prompt.encode() if prompt else b""
                )


async def login(provider):
    check(provider in PROVIDERS and provider != "local", "Неизвестная платформа")
    if provider == "codex":
        return await account.codex_login()
    if provider == "claude":
        info = json.loads(await claude_cli(["auth", "status"]))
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
        if self.model:
            return await self.model.solve(task, self.base)
        if self.provider == "codex":
            return await account.solve(task)
        if self.provider == "gemini":
            return await gemini.solve(task, self._email)
        check(self.provider == "claude", "Неизвестный провайдер")
        result = await claude_cli(
            [
                "--safe-mode",
                "-p",
                "--tools",
                "",
                "--strict-mcp-config",
                "--disallowedTools",
                "mcp__*",
                "--disable-slash-commands",
                "--no-session-persistence",
                "--permission-mode",
                "dontAsk",
                "--output-format",
                "text",
            ],
            account.prompt_for(task),
        )
        check(0 < len(result) <= 16000, "Неверная длина ответа Claude")
        account.secret_check(result)
        return result
