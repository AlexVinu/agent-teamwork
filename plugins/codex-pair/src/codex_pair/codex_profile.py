"""An app-only Codex login. Only the official CLI interacts with credentials."""

import asyncio
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

from . import account, cli_process, model_cli
from .files import check
from .native import private, worker_lock

SIGN_IN = "Для автоответов войдите в тот же аккаунт через «Автоответы Codex» или pair codex-login"
UNSAFE = "Посторонние настройки в изолированном профиле Codex. Запуск заблокирован."
LOGIN = "Открыть вход OpenAI для автоответов Codex? Войдите в тот же аккаунт ChatGPT. Отдельная сессия сохранится в системном хранилище. Задания при входе не отправляются."
LOGOUT = "Завершить отдельную сессию автоответов Codex на этом устройстве? Обычный вход в Codex сохранится."


def validate(home):
    # project_doc_max_bytes=0 doesn't exclude global instructions in CODEX_HOME.
    check(home.is_dir() and private(home), UNSAFE)
    forbidden = (
        "AGENTS.md",
        "AGENTS.override.md",
        "config.toml",
        "auth.json",
        ".env",
        "hooks.json",
    )
    for name in forbidden:
        try:
            (home / name).lstat()
        except FileNotFoundError:
            continue
        raise ValueError(UNSAFE)


def enabled(base):
    return (base / "codex-auto" / "login").is_file()


@contextmanager
def session(base, *, create=False):
    """Serialize login, generation and sign-out, including across CLI processes."""
    guard = base / "codex-auto"
    home = guard / "profile"
    if create:
        guard.mkdir(mode=0o700, exist_ok=True)
    check(guard.is_dir() and private(guard), SIGN_IN)
    check(guard.resolve() == base.resolve() / guard.name, UNSAFE)
    with (
        worker_lock(guard),
        tempfile.TemporaryDirectory(prefix="teamwork-text-") as tmp,
    ):
        if create:
            home.mkdir(mode=0o700, exist_ok=True)
        else:
            check(enabled(base), SIGN_IN)
        validate(home)
        env = account.child_env()
        env.update(
            HOME=tmp,
            USERPROFILE=tmp,
            CODEX_HOME=str(home.resolve()),
            TMPDIR=tmp,
            TEMP=tmp,
            TMP=tmp,
        )
        # Keep browser helpers and XDG paths out of model context.
        if os.name == "nt":
            env.update(LOCALAPPDATA=tmp, APPDATA=tmp)
        else:
            for name in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):
                if name in os.environ:
                    env[name] = os.environ[name]
            if create:
                for name in ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY"):
                    if name in os.environ:
                        env[name] = os.environ[name]
        yield account.executable("codex"), tmp, env


async def identity(command, tmp, env, expected):
    home = Path(env["CODEX_HOME"])
    validate(home)
    async with cli_process.child(
        command,
        *model_cli.login_args(tmp),
        *model_cli.isolated_options(),
        cwd=tmp,
        env=env,
    ) as proc:
        try:
            async with asyncio.timeout(18):
                active = await account.read_account(proc)
        except (RuntimeError, ValueError, TimeoutError, OSError):
            raise ValueError(SIGN_IN) from None
    validate(home)
    check(active == expected, SIGN_IN)


async def manage(base, *, login, agent=None):
    if login:
        check(agent and agent.provider == "codex" and agent.base == base, SIGN_IN)
        await agent.identity(b"isolated-login")
    with session(base, create=login) as (command, tmp, env):
        marker = base / "codex-auto" / "login"
        if login:
            check(
                not marker.exists() and not marker.is_symlink(),
                "Сначала завершите предыдущую сессию автоответов Codex",
            )
            # A timeout may leave an active session. Keep logout available.
            marker.touch(mode=0o600, exist_ok=False)
        async with cli_process.child(
            command,
            "login" if login else "logout",
            *model_cli.isolated_options(),
            "--disable",
            "plugins",
            "--disable",
            "hooks",
            cwd=tmp,
            env=env,
            capture=False,
        ) as proc:
            async with asyncio.timeout(180 if login else 30):
                await cli_process.exchange(proc)
        if login:
            await identity(command, tmp, env, agent._email)
        else:
            marker.unlink()


async def preflight(agent):
    check(agent and agent.provider == "codex", SIGN_IN)
    with session(agent.base) as (command, tmp, env):
        await model_cli.check_codex(command, tmp, env)
        await identity(command, tmp, env, agent._email)


async def generate(agent, prompt):
    check(agent and agent.provider == "codex", SIGN_IN)
    with session(agent.base) as (command, tmp, env):
        await model_cli.check_codex(command, tmp, env)
        await identity(command, tmp, env, agent._email)
        async with cli_process.child(
            command, *model_cli.codex_args(), cwd=tmp, env=env
        ) as proc:
            async with asyncio.timeout(240):
                output = await cli_process.exchange(proc, prompt.encode())
        validate(Path(env["CODEX_HOME"]))
        return model_cli.codex_result(output)
