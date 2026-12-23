"""Opt-in, text-only Gemini CLI adapter. The CLI alone handles Google OAuth."""

import asyncio
import json
import os
import secrets
import sys
import tempfile
from pathlib import Path

from . import account, cli_process
from .files import check
from .model_cli import TEXT_SYSTEM
from .privacy import secret_check

# The exact CLI release is also exercised by the disposable installation job.
VERSION = "0.74.1"
DENY = '[[rule]]\ntoolName = "*"\ndecision = "deny"\npriority = 999\n'
NO_LOGIN = "Gemini не подтвердил аккаунт через системное хранилище"
MANAGED = "Для управляемых настроек Gemini доступны только ответы через MCP"


def system_directory():
    if os.name == "nt":
        return Path("C:/ProgramData/gemini-cli")
    if sys.platform == "darwin":
        return Path("/Library/Application Support/GeminiCli")
    return Path("/etc/gemini-cli")


def metadata(home):
    folder = home / ".gemini"
    path = folder / "google_accounts.json"
    check(
        path.is_file()
        and not folder.is_symlink()
        and not path.is_symlink()
        and path.stat().st_nlink == 1
        and path.stat().st_size <= 65536,
        "Войдите в Gemini CLI через Google",
    )
    try:
        info = json.loads(path.read_bytes())
        email = info.get("active") if isinstance(info, dict) else None
    except (ValueError, RecursionError):
        email = None
    check(
        isinstance(email, str)
        and email.count("@") == 1
        and len(email) <= 320
        and email.isprintable()
        and not any(ch.isspace() for ch in email),
        "Нет активного аккаунта",
    )
    return email.lower()


def validate_host():
    # Gemini ignores supplemental admin policies when centrally managed.
    # Do not change or bypass a machine's existing administrator settings.
    check(
        not any(
            os.environ.get(var)
            for var in (
                "GEMINI_CLI_SYSTEM_SETTINGS_PATH",
                "GEMINI_CLI_SYSTEM_DEFAULTS_PATH",
                "GEMINI_CLI_HOME",
                "GEMINI_FORCE_FILE_STORAGE",
            )
        ),
        MANAGED,
    )
    root = system_directory()
    for name in ("settings.json", "system-defaults.json", "policies"):
        path = root / name
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        raise ValueError(MANAGED)


def settings():
    return {
        "general": {
            "enableAutoUpdate": False,
            "enableAutoUpdateNotification": False,
            "checkpointing": {"enabled": False},
            "sessionRetention": {"enabled": False},
            "plan": {"enabled": False},
        },
        "security": {
            "auth": {
                "selectedType": "oauth-personal",
                "enforcedType": "oauth-personal",
                "useExternal": False,
            },
            "disableYoloMode": True,
            "disableAlwaysAllow": True,
        },
        "admin": {item: {"enabled": False} for item in ("extensions", "mcp", "skills")},
        "tools": {"core": []},
        "mcpServers": {},
        "hooksConfig": {"enabled": False},
        "experimental": {"enableAgents": False, "directWebFetch": False},
        "advanced": {"autoConfigureMemory": False},
        "telemetry": {"enabled": False, "logPrompts": False},
        "context": {
            "fileName": secrets.token_hex(16) + ".md",
            "includeDirectoryTree": False,
            "includeDirectories": [],
            "discoveryMaxDirs": 0,
        },
        "model": {"maxSessionTurns": 1, "requestTimeoutMs": 90000},
    }


def isolated(home):
    config = home / ".gemini"
    config.mkdir(mode=0o700)
    cwd = home / "empty"
    cwd.mkdir(mode=0o700)
    # An empty file stops the CLI's upward search for user API keys and settings.
    (cwd / ".env").touch(mode=0o600)
    (cwd / "no-tools.toml").write_text(DENY, encoding="utf-8")
    (config / "system.md").write_text(TEXT_SYSTEM, encoding="utf-8")
    (config / "settings.json").write_text(json.dumps(settings()), encoding="utf-8")
    env = {
        k: v
        for k, v in account.child_env().items()
        if k
        not in (
            "CODEX_HOME",
            "APPDATA",
            "LOCALAPPDATA",
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
        )
    }
    for name in (
        "HOME",
        "USERPROFILE",
        "GEMINI_CLI_HOME",
        "TEMP",
        "TMP",
        "TMPDIR",
        "APPDATA",
        "LOCALAPPDATA",
    ):
        env[name] = str(home)
    # 0.74.1's OAuthCredentialStorage selects the OS vault first. An empty
    # temporary HOME has no oauth_creds.json or file-based fallback to read.
    env.update(
        GEMINI_FORCE_ENCRYPTED_FILE_STORAGE="true",
        NO_BROWSER="true",
        NO_COLOR="1",
        # Scoped to this process and its new, empty private directory, never
        # to a project, a user-supplied path or a saved trusted-folders file.
        GEMINI_CLI_TRUST_WORKSPACE="true",
        GEMINI_SYSTEM_MD=str(config / "system.md"),
    )
    return cwd, env


def command():
    return (account.executable("gemini"),)


async def verify_cli(home, executable):
    cwd, env = isolated(home)
    async with cli_process.child(*executable, "--version", cwd=cwd, env=env) as proc:
        async with asyncio.timeout(12):
            version = await cli_process.exchange(proc, limit=4096)
    check(version == VERSION, "Для автоответов нужен Gemini CLI " + VERSION)


async def preflight():
    validate_host()
    with tempfile.TemporaryDirectory(prefix="teamwork-check-") as tmp:
        await verify_cli(Path(tmp), command())


async def confirm_account(proc, home, expected):
    # The CLI refreshes OAuth and writes a *fresh* account cache before it
    # reads stdin. Keep the pipe open without disclosing any task data.
    proc.stdin.write(b" ")
    await proc.stdin.drain()
    cache = home / ".gemini/google_accounts.json"
    async with asyncio.timeout(35):
        while True:
            check(proc.returncode is None, NO_LOGIN)
            if cache.exists():
                # The CLI may still be writing a fresh cache when the path appears.
                try:
                    current = metadata(home)
                except ValueError:
                    pass
                else:
                    check(current == expected, NO_LOGIN)
                    break
            await asyncio.sleep(0.05)
    check(metadata(Path.home()) == expected, NO_LOGIN)


def parse_response(output):
    try:
        envelope = json.loads(output)
        calls = envelope["stats"]["tools"]["totalCalls"]
        text = envelope["response"]
        check(
            not envelope.get("error")
            and not envelope.get("warnings")
            and type(calls) is int
            and calls == 0
            and isinstance(text, str)
            and 0 < len(text.strip()) <= 16000,
            "Нужен успешный текстовый ответ Gemini без вызовов инструментов",
        )
    except (ValueError, KeyError, TypeError, RecursionError):
        raise ValueError(
            "Нужен успешный текстовый ответ Gemini без вызовов инструментов"
        ) from None
    secret_check(text)
    return text.strip()


async def solve(task, expected):
    check(
        not {"file", "trail", "source"}.intersection(task),
        "Gemini принимает только прямые текстовые задания",
    )
    # Gemini expands @ references before the policy engine sees a tool call.
    prompt = account.prompt_for(task).replace("@", r"\u0040")
    check(metadata(Path.home()) == expected, NO_LOGIN)
    validate_host()
    executable = command()
    with tempfile.TemporaryDirectory(prefix="teamwork-check-") as tmp:
        await verify_cli(Path(tmp), executable)
    # 0.74.1 unconditionally includes its temporary directory in session_context.
    # Keep it out of the user's home, project and user-specific cache directories.
    parent = (
        Path(os.environ["SYSTEMROOT"]) / "Temp" if os.name == "nt" else Path("/tmp")
    )
    with tempfile.TemporaryDirectory(prefix="teamwork-gemini-", dir=parent) as tmp:
        home = Path(tmp)
        cwd, env = isolated(home)
        policy = cwd / "no-tools.toml"
        initial = (home / ".gemini/settings.json").read_bytes()
        async with cli_process.child(
            *executable,
            "--admin-policy",
            "no-tools.toml",
            "--output-format",
            "json",
            "--prompt",
            "Respond only with text.",
            cwd=cwd,
            env=env,
        ) as proc:
            async with asyncio.timeout(240):
                await confirm_account(proc, home, expected)
                validate_host()
                check(
                    policy.read_text(encoding="utf-8") == DENY
                    and (home / ".gemini/system.md").read_text(encoding="utf-8")
                    == TEXT_SYSTEM
                    and (cwd / ".env").read_bytes() == b""
                    and (home / ".gemini/settings.json").read_bytes() == initial,
                    MANAGED,
                )
                output = await cli_process.exchange(proc, prompt.encode())
                check(
                    metadata(home) == expected and metadata(Path.home()) == expected,
                    NO_LOGIN,
                )
        return parse_response(output)
