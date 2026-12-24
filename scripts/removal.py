"""Remove a verified per-user installation. Never follow project paths in the index."""

import asyncio
import hashlib
import json
import os
import re
import runpy
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "plugins/codex-pair/src"
NATIVE = runpy.run_path(str(PACKAGE / "codex_pair/native.py"))
CLIENTS = {
    "codex": (
        "market/plugins/codex-pair/.mcp.json",
        "codex_pair",
        ("plugin", "remove", "codex-pair@codex-pair-local"),
        ("plugin", "marketplace", "remove", "codex-pair-local"),
    ),
    "claude": (
        "market/plugins/claude/.mcp.json",
        "agent_teamwork",
        ("plugin", "uninstall", "agent-teamwork@agent-teamwork", "--scope", "user"),
        ("plugin", "marketplace", "remove", "agent-teamwork"),
    ),
    "gemini": (
        "gemini/gemini-extension.json",
        "agent_teamwork",
        ("extensions", "uninstall", "agent-teamwork"),
    ),
}
APP = (
    "market/plugins/codex-pair",
    "market/plugins/claude",
    "market/.agents/plugins/marketplace.json",
    "market/.claude-plugin/marketplace.json",
    "gemini/gemini-extension.json",
    "runtime",
    "venv",
    "pair",
    "pair.cmd",
    "Teamwork.command",
    "Teamwork.cmd",
    "recover.py",
)
CHAT_CHANNELS = ("chat-claude-desktop", "chat-gemini-desktop")
DATA = (
    "appearance.json",
    "catalog-cache",
    "catalog-cache.lock",
    "connection-locks",
    *CHAT_CHANNELS,
    *(name + ".lock" for name in CHAT_CHANNELS),
    "codex-auto",
    "codex-auto.lock",
    "agents.sqlite",
    "agents.sqlite-wal",
    "agents.sqlite-shm",
    "folders.json",
    "projects",
    "agents",
)


def owned(base, name):
    current = base
    for part in Path(name).parts:
        if part in ("", ".", "..") or Path(part).anchor:
            raise ValueError("Недопустимый путь")
        current /= part
        NATIVE["_regular_entry"](current)
    return current


def plan(base, purge=False):
    if (
        base != Path.home() / ".local/share/codex-teamwork"
        or base.resolve() != Path.home().resolve() / ".local/share/codex-teamwork"
    ):
        raise ValueError("Проверьте каталог установки")
    if any(
        (base / name).exists()
        for name in ("pending-install", "pending-plugin", "maintenance/stop")
    ):
        raise ValueError("Сначала завершите восстановление")
    manifest = owned(base, "market/plugins/codex-pair/.codex-plugin/plugin.json")
    if (
        not manifest.is_file()
        or json.loads(manifest.read_bytes()).get("name") != "codex-pair"
    ):
        raise ValueError("Не найдена установка Agent Teamwork")
    clients = []
    for name, (path, key, *_) in CLIENTS.items():
        descriptor = owned(base, path)
        if not descriptor.is_file():
            continue
        server = json.loads(descriptor.read_bytes())["mcpServers"][key]
        if server["args"][-4:] != [
            str(base / "market/plugins/codex-pair/main.py"),
            "--provider",
            name,
            "mcp",
        ]:
            raise ValueError("Обнаружена другая регистрация " + name)
        clients.append(name)
    paths = list(APP)
    for folder in base.iterdir():
        if re.fullmatch(r"previous-[a-zA-Z0-9_-]+", folder.name):
            old = owned(base, folder.name + "/codex-pair/.codex-plugin/plugin.json")
            if (
                old.is_file()
                and json.loads(old.read_bytes()).get("name") == "codex-pair"
            ):
                paths.append(folder.name + "/codex-pair")
        elif re.fullmatch(
            r"cpython-3\.13\.18-(aarch64|x86_64)-(apple-darwin|unknown-linux-gnu|pc-windows-msvc)",
            folder.name,
        ):
            paths.append(folder.name)
    if purge:
        paths.extend(DATA)
    present = []
    digest = hashlib.sha256()
    for name in sorted(paths):
        path = owned(base, name)
        if not path.exists():
            continue
        present.append(name)
        for file in [path, *sorted(path.rglob("*"))] if path.is_dir() else [path]:
            info = file.lstat()
            digest.update(os.fsencode(file.relative_to(base)))
            digest.update(str((info.st_ino, info.st_size, info.st_mtime_ns)).encode())
            # A venv can point to its interpreter. Other packaged links must be internal.
            link = file.is_symlink() or getattr(file, "is_junction", lambda: False)()
            if (
                link
                and name != "venv"
                and not file.resolve().is_relative_to(path.resolve())
            ):
                raise ValueError("Посторонняя ссылка в установке")
    return {
        "paths": present,
        "codex_logout": purge and owned(base, "codex-auto/login").is_file(),
        "clients": clients,
        "purge": purge,
        "fingerprint": digest.hexdigest(),
    }


def describe(preview, *, english=False):
    if english:
        clients = ", ".join(preview["clients"]) or "none"
        data = (
            "This deletes local profiles, system credentials, settings, history and queues. "
            "Recovery requires an encrypted backup."
            if preview["purge"]
            else "Profiles, system credentials, history and queues will be kept."
        )
        return (
            f"Remove Agent Teamwork and its private Python installation? Clients to disconnect · {clients}\n\n"
            + data + ("\nThis also signs out of the separate Codex automatic reply session." if preview["codex_logout"] else "")
            + "\nProject source directories will be preserved."
        )
    clients = ", ".join(preview["clients"]) or "нет"
    data = (
        "Будут удалены локальные профили, их системные ключи, настройки, история и очередь. "
        "Без зашифрованной резервной копии восстановить их нельзя."
        if preview["purge"]
        else "Профили, системные ключи, история и очередь сохранятся."
    )
    return (
        f"Удалить приложение Agent Teamwork и его среду Python? Клиенты для отключения — {clients}.\n\n"
        + data
        + ("\nСессия автоответов Codex завершится. Обычный вход сохранится." if preview["codex_logout"] else "")
        + "\nПапки с исходным кодом проектов останутся на месте."
    )


def credentials(base):
    refs = set()
    for pattern in ("projects/*/profile.json", "agents/*/projects/*/profile.json"):
        for path in base.glob(pattern):
            profile = json.loads(owned(base, path.relative_to(base)).read_bytes())
            if "key_ref" in profile:
                refs.add(("project", profile["key_ref"]))
    path = owned(base, "agents.sqlite")
    if path.exists():
        NATIVE["check_database"](path)
        db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        try:
            if "key_ref" in {r[1] for r in db.execute("PRAGMA table_info(device)")}:
                refs.update(
                    ("device", r[0])
                    for r in db.execute(
                        "SELECT key_ref FROM device WHERE key_ref IS NOT NULL"
                    )
                )
        finally:
            db.close()
    if not refs:
        return None, {}
    sys.path.insert(0, str(PACKAGE))
    try:
        from codex_pair import vault
    except ImportError:
        raise ValueError("Для удаления ключей запустите полный установщик") from None
    finally:
        sys.path.pop(0)
    return vault, {ref: vault.read(*ref) for ref in refs}


def detach(clients, find_client, progress):
    commands = {name: find_client(name) for name in clients}
    for name, command in commands.items():
        if not command:
            raise ValueError("Не найден клиент для отключения — " + name)
    for name, command in commands.items():
        progress("Отключение " + name)
        for args in CLIENTS[name][2:]:
            try:
                subprocess.run(
                    [command, *args],
                    cwd=Path.home(),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=60,
                    check=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except (OSError, subprocess.SubprocessError):
                raise ValueError(
                    "Проверьте регистрацию " + name + ". Файлы сохранены. "
                    "Часть клиентов могла отключиться."
                ) from None


def remove(base, approved, find_client, progress=print):
    if plan(base, approved["purge"]) != approved:
        raise ValueError("Установка изменилась. Проверьте удаление заново.")
    maintenance = owned(base, "maintenance")
    maintenance.mkdir(mode=0o700, exist_ok=True)
    lock = NATIVE["worker_lock"]
    with lock(maintenance):
        for pattern in ("maintenance/*-*", "catalog-cache", "projects/*", "agents/*/projects/*", *CHAT_CHANNELS):
            for folder in base.glob(pattern):
                if folder.is_dir():
                    owned(base, folder.relative_to(base))
                    active = (
                        folder.with_name(folder.name + ".lock")
                        if os.name == "nt"
                        else folder / "active.lock"
                    )
                    if not active.exists():
                        continue
                    NATIVE["_regular_entry"](active)
                    try:
                        lock(folder).close()
                    except OSError as exc:
                        raise ValueError(
                            "Закройте панель и активные подключения"
                        ) from exc
        if plan(base, approved["purge"]) != approved:
            raise ValueError("Установка изменилась. Проверьте удаление заново.")
        vault, keys = credentials(base) if approved["purge"] else (None, {})
        detach(approved["clients"], find_client, progress)
        progress("Удаление компонентов")
        staging = Path(tempfile.mkdtemp(prefix=".removing-", dir=base))
        moved = []
        removed = []
        try:
            if plan(base, approved["purge"]) != approved:
                raise ValueError("Установка изменилась во время отключения клиентов")
            if approved["codex_logout"]:
                sys.path.insert(0, str(PACKAGE))
                try:
                    from codex_pair import codex_profile
                    asyncio.run(codex_profile.manage(base, login=False))
                finally:
                    sys.path.pop(0)
            for index, name in enumerate(approved["paths"]):
                original = owned(base, name)
                target = staging / str(index)
                original.rename(target)
                moved.append((original, target))
            for ref in keys:
                vault.access("delete_password", *ref)
                removed.append(ref)
        except BaseException:
            for original, target in reversed(moved):
                target.rename(original)
            for ref in removed:
                vault.access("set_password", *ref, keys[ref].hex())
            raise
        finally:
            keys.clear()
        shutil.rmtree(staging)
        shortcuts = runpy.run_path(str(ROOT / "scripts/graphical.py"))
        try:
            shortcuts["remove_shortcuts"](base)
        except (OSError, ValueError, subprocess.SubprocessError):
            progress("Проверьте оставшиеся ярлыки вручную")
        progress("Приложение удалено")
