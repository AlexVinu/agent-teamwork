"""Local account routing. Provider credentials remain with their official clients."""

import asyncio
import hashlib
import hmac
import json
import secrets
import sqlite3
import tempfile
from pathlib import Path

from . import account
from .files import check, project_dir
from .inference import Model

PROVIDERS = ("codex", "claude", "gemini", "local")


async def claude_cli(args, prompt=None):
    with tempfile.TemporaryDirectory() as tmp:
        proc = await asyncio.create_subprocess_exec(
            account.executable("claude"),
            *args,
            cwd=tmp,
            env={k: v for k, v in account.child_env().items() if k != "CODEX_HOME"},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(240 if prompt else 20):
                output, _ = await proc.communicate(prompt.encode() if prompt else b"")
            check(proc.returncode == 0, "Проверьте вход и версию Claude Code")
            return output.decode().strip()
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()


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
        path = Path.home() / ".gemini/google_accounts.json"
        check(
            path.is_file() and not path.is_symlink(),
            "Войдите в Gemini CLI через Google",
        )
        email = json.loads(path.read_text()).get("active")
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
        db = sqlite3.connect(base / "agents.sqlite")
        try:
            with db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS device(id INTEGER PRIMARY KEY,salt BLOB)"
                )
                db.execute(
                    "INSERT OR IGNORE INTO device VALUES(1,?)",
                    (secrets.token_bytes(32),),
                )
                salt = db.execute("SELECT salt FROM device WHERE id=1").fetchone()[0]
        finally:
            db.close()
        self.id = binding(provider, email, salt)
        self.home = base / "agents" / self.id

    @classmethod
    async def connect(cls, provider, base=None, *, settings=None):
        if provider == "local":
            check(isinstance(settings,dict) and "model" in settings, "Выберите локальную модель")
            model = Model(**settings)
            await model.probe()
            agent = cls(provider, model.identity, base or Path.home() / ".local/share/codex-teamwork")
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
        profile = json.loads(config.read_bytes())
        return profile.get(
            "provider", "codex"
        ) == self.provider and hmac.compare_digest(
            profile["account"],
            binding(self.provider, self._email, bytes.fromhex(profile["secret"])),
        )

    async def solve(self, task):
        if self.model:
            return await self.model.solve(task, self.base)
        if self.provider == "codex":
            return await account.solve(task)
        check(self.provider == "claude", "Для Gemini используйте ответы через MCP")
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
        return result
