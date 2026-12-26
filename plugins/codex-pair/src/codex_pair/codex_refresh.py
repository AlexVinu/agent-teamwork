"""Refresh only the already enabled, local Codex plugin through the client CLI."""

import asyncio
import hashlib
import json
import os
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from . import account, cli_process, maintenance, update
from .discovery import find_client
from .files import check

MARKET = "codex-pair-local"
PLUGIN = "codex-pair"
SELECTOR = PLUGIN + "@" + MARKET
UNSAFE = "Проверьте локальный каталог Agent Teamwork и регистрацию Codex"
CHANGED = "Версия, клиент или регистрация Codex изменились. Повторите проверку."
FAILED = "Копия Codex не подтверждена. Проверьте клиент и повторите pair refresh-codex --apply."
DISABLED = "Локальный плагин Codex не установлен или отключён. Настройки не изменены."


@dataclass(frozen=True)
class Plan:
    command: str
    executable: tuple
    home: Path
    base: Path
    target: str
    files: dict
    settings: tuple

    def summary(self):
        return (
            f"Копия Codex · {SELECTOR}\n"
            f"Версия Agent Teamwork · {self.target}\n"
            f"Локальный каталог · {self.base / 'market'}\n"
            f"Профиль Codex · {self.home}\n"
            f"Программа · {self.command}\n\n"
            "Проверить установленную копию и при необходимости заменить её через codex plugin add? "
            "Изменения в кэше плагина могут быть потеряны. Отключённый плагин останется выключенным."
        )


def plugin_files(folder):
    """Fingerprint exactly what the local marketplace will copy, including the launcher."""
    check(folder.is_dir() and folder.resolve() == folder.absolute(), UNSAFE)
    result = {}
    remaining = update.LIMIT
    for path in folder.rglob("*"):
        check(not path.is_symlink() and not getattr(path, "is_junction", lambda: False)(), UNSAFE)
        if path.is_dir():
            continue
        name = path.relative_to(folder).as_posix()
        check(name == ".mcp.json" or update.APP_PATH.fullmatch(name), UNSAFE)
        size = path.stat().st_size
        check(path.is_file() and path.stat().st_nlink == 1 and size <= remaining and len(result) < 515, UNSAFE)
        remaining -= size
        result[name] = hashlib.sha256(path.read_bytes()).digest()
    check({"main.py", ".mcp.json", ".codex-plugin/plugin.json"} <= result.keys(), UNSAFE)
    return result


def same_local(source, expected):
    """Rust may serialize a canonical Windows drive path with the verbatim prefix."""
    if not isinstance(source, str):
        return False
    if isinstance(expected, PureWindowsPath) and source.startswith("\\\\?\\"):
        # Only the exact local drive spelling is interchangeable. Do not resolve
        # alternate names, UNC hosts, volume IDs, links or device namespaces.
        return len(expected.drive) == 2 and expected.is_absolute() and source[4:] == str(expected)
    return type(expected)(source) == expected


def registered(home, market):
    check(home.is_absolute(), UNSAFE)
    path = home / "config.toml"
    if not path.is_file():
        return None
    check(home.resolve() == home and not path.is_symlink()
          and path.stat().st_nlink == 1 and path.stat().st_size <= 2**21, UNSAFE)
    raw = path.read_bytes()
    try:
        config = tomllib.loads(raw.decode("utf-8"))
        if config.get("plugins", {}).get(SELECTOR, {}).get("enabled") is not True:
            return None
        entry = config["marketplaces"][MARKET]
        check(entry["source_type"] == "local" and same_local(entry["source"], market), UNSAFE)
    except (AttributeError, KeyError, TypeError, UnicodeError, tomllib.TOMLDecodeError):
        raise ValueError(UNSAFE) from None
    return hashlib.sha256(raw).digest()


def plan(base):
    market = base / "market"
    folder = market / "plugins" / PLUGIN
    if base != Path.home() / ".local/share/codex-teamwork" or not (folder / ".mcp.json").is_file():
        return None
    home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    settings = registered(home, market)
    if settings is None:
        return None
    check("codex" in update.check_clients(base), UNSAFE)
    description = update.client_file(base, market / ".agents/plugins/marketplace.json", "codex")
    manifest = update.client_file(base, folder / ".codex-plugin/plugin.json", "codex")
    try:
        doc = json.loads(description, object_pairs_hook=update.unique_fields)
        item, = doc["plugins"]
        check(doc["name"] == MARKET and item["name"] == PLUGIN
              and item["source"] == {"source": "local", "path": "./plugins/codex-pair"}, UNSAFE)
        package = json.loads(manifest, object_pairs_hook=update.unique_fields)
        check(package["name"] == PLUGIN and package["mcpServers"] == "./.mcp.json"
              and package.get("skills") == "./skills/" and "hooks" not in package, UNSAFE)
        target = package["version"]
        update.version(target)
    except (KeyError, TypeError, ValueError):
        raise ValueError(UNSAFE) from None
    command = find_client("codex")
    check(command is not None, "Не найден Codex CLI")
    stat = Path(command).stat()
    marker = (Path(command).resolve(), stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size)
    return Plan(command, marker, home, base, target, plugin_files(folder),
                (settings, hashlib.sha256(description).digest()))


async def cli(info, *args):
    env = account.child_env()
    env["CODEX_HOME"] = str(info.home)
    with tempfile.TemporaryDirectory() as work:
        async with asyncio.timeout(45):
            async with cli_process.child(info.command, "plugin", *args, "--json", cwd=work, env=env) as proc:
                raw = await cli_process.exchange(proc)
    return json.loads(raw, object_pairs_hook=update.unique_fields)


async def inventory(info):
    result = await cli(info, "list", "--marketplace", MARKET)
    item, = [entry for entry in result["installed"] if entry["pluginId"] == SELECTOR]
    market = info.base / "market"
    source, repo = item["source"], item["marketplaceSource"]
    check(item["installed"] is True and item["enabled"] is True
          and source["source"] == "local" and same_local(source["path"], market / "plugins" / PLUGIN)
          and repo["sourceType"] == "local" and same_local(repo["source"], market), UNSAFE)
    current = item["version"]
    check(update.version(current) <= update.version(info.target), UNSAFE)
    return current


async def apply(info):
    """The host owns its cache. Never edit it, enable a disabled plugin or change sources."""
    try:
        with maintenance.gate(info.base, starting=True):
            check(plan(info.base) == info, CHANGED)
            path = info.home / "plugins/cache" / MARKET / PLUGIN / info.target
            current = await inventory(info)
            check(plan(info.base) == info, CHANGED)
            old = path.parent / current
            check(path.resolve() == path and old.resolve() == old and old.is_dir(), UNSAFE)
            cached = plugin_files(old)
            if current == info.target and cached == info.files:
                return False
            if current != info.target and path.exists():
                check(plugin_files(path) == info.files, UNSAFE)
            check(plan(info.base) == info, CHANGED)
            result = await cli(info, "add", SELECTOR)
            check(result["pluginId"] == SELECTOR and result["version"] == info.target
                  and same_local(result["installedPath"], path), FAILED)
            check(await inventory(info) == info.target and plugin_files(path) == info.files
                  and plan(info.base) == info, FAILED)
            return True
    except Exception as exc:
        # Never pass plugin inventory, TOML contents or child-process output to users.
        if isinstance(exc, ValueError) and str(exc) in (UNSAFE, CHANGED):
            raise
        raise ValueError(FAILED) from None


async def refresh(base, confirm):
    info = plan(base)
    if info is None:
        return DISABLED
    if confirm(info.summary()) is not True:
        return "Копия Codex не изменена. Повторить можно через pair refresh-codex --apply."
    if await apply(info):
        return "Копия Codex обновлена и проверена."
    return "Копия Codex уже совпадает с установленной версией."


async def run(apply):
    import sys

    check(Path(__file__).resolve().parents[2] == maintenance.PLUGIN.resolve(),
          "Используйте установленную копию")

    def confirm(text):
        print(text)
        return bool(apply and sys.stdin.isatty() and input("[yes/N] ").strip() == "yes")

    print(await refresh(maintenance.BASE, confirm))
