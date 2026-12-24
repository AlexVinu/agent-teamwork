"""Offline, publisher-signed application-only updates. No runtime or schema migration."""

import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from importlib import metadata
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from packaging.requirements import Requirement

from . import __version__, maintenance
from .files import check
from .privacy import safe_error

LIMIT = 8 * 1024 * 1024


def version(value):
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:-beta\.(\d+))?", value)
    check(match, "Неверная версия")
    major, minor, patch, beta = match.groups()
    return int(major), int(minor), int(patch), beta is None, int(beta or 0)


def check_runtime(pins):
    """App-only upgrades cannot silently change interpreter dependencies."""
    check(isinstance(pins, list) and 1 <= len(pins) <= 500, "Нет описания среды")
    required = {"fastmcp", "fastmcp-slim", "keyring", "pydantic", "mcp", "iroh", "caio", "cryptography"}
    for pin in pins:
        requirement = Requirement(pin)
        check(
            not requirement.url
            and len(requirement.specifier) == 1
            and next(iter(requirement.specifier)).operator == "==",
            "Неверная фиксация зависимости",
        )
        if requirement.marker and not requirement.marker.evaluate():
            continue
        required.discard(requirement.name)
        try:
            actual = metadata.version(requirement.name)
        except metadata.PackageNotFoundError:
            actual = None
        check(
            actual and actual in requirement.specifier,
            "Для обновления среды нужен полный установщик. Проверьте "
            + requirement.name,
        )
    check(not required, "Пакет не описывает обязательные компоненты среды")


def publisher_key(path):
    check(
        not path.is_symlink()
        and path.is_file()
        and path.stat().st_size == 32
        and path.stat().st_nlink == 1,
        "Нет доверенного ключа publisher.pub",
    )
    return path.read_bytes()


def verify(package, key, current):
    with package.open("rb") as stream:
        raw = stream.read(LIMIT + 1)
    check(64 < len(raw) <= LIMIT, "Неверный размер пакета")
    try:
        Ed25519PublicKey.from_public_bytes(key).verify(raw[:64], raw[64:])
    except InvalidSignature as exc:
        raise ValueError("Неверная подпись издателя") from exc
    data = json.loads(raw[64:].decode("utf-8"))
    check(
        data["format"] == "teamwork-app-2" and data["from"] == current,
        "Пакет несовместим с этой установкой",
    )
    check_runtime(data["runtime"])
    files = data["files"]
    check(isinstance(files, dict) and len(files) <= 512, "Неверное содержимое пакета")
    notices = data.get("notices")
    check(
        isinstance(notices, dict)
        and notices.keys() == {"LICENSE", "THIRD_PARTY_NOTICES.md"}
        and notices.keys().isdisjoint(files)
        and all(isinstance(value, str) and value.strip() for value in notices.values()),
        "Неполные лицензионные уведомления",
    )
    files.update(notices)
    target = json.loads(files[".codex-plugin/plugin.json"])["version"]
    check(version(target) > version(current), "Повтор или понижение версии")
    check(
        {
            "main.py",
            "src/codex_pair/update.py",
            "src/codex_pair/tools.py",
            "src/codex_pair/mcp_server.py",
            "src/codex_pair/vault.py",
            "src/codex_pair/privacy.py",
            "src/codex_pair/roles.py",
            "src/codex_pair/device_check.py",
            "src/codex_pair/code_trial.py",
            "src/codex_pair/governance.py",
            "src/codex_pair/settings.py",
            "src/codex_pair/team_controls.py",
            "src/codex_pair/member_editor.py",
            "src/codex_pair/presets.py",
            "src/codex_pair/maintenance.py",
            "ui/teamwork.svg",
            "src/codex_pair/desktop.py",
            "src/codex_pair/desktop_chat.py",
            "src/codex_pair/desktop_export.py",
            "src/codex_pair/controls.py",
            "src/codex_pair/dashboard.py",
            "src/codex_pair/permissions.py",
            "src/codex_pair/planning.py",
            "src/codex_pair/activity.py",
            "src/codex_pair/submission.py",
            "src/codex_pair/__init__.py",
        }
        <= files.keys(),
        "Неполный пакет",
    )
    return target, files


def stage(folder, files):
    for name, content in files.items():
        check(
            re.fullmatch(
                r"main\.py|\.codex-plugin/plugin\.json|src/codex_pair/[a-z_]+\.py|"
                r"ui/teamwork\.svg|skills/[a-z-]+/SKILL\.md|LICENSE|THIRD_PARTY_NOTICES\.md",
                name,
            ),
            "Недопустимый путь в пакете",
        )
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8", newline="") as stream:
            stream.write(content)


def check_tree(folder, files, *, configured=False):
    expected = set(files)
    if configured:
        expected.add(".mcp.json")
    actual = set()
    for path in folder.rglob("*"):
        check(
            not path.is_symlink() and not getattr(path, "is_junction", lambda: False)(),
            "Ссылка в пакете обновления",
        )
        if path.is_dir():
            continue
        name = path.relative_to(folder).as_posix()
        check(
            name in expected and path.is_file() and path.stat().st_nlink == 1,
            "Посторонний файл обновления",
        )
        if name in files:
            check(
                path.read_bytes() == files[name].encode("utf-8"),
                "Содержимое пакета изменилось",
            )
        actual.add(name)
    check(actual == expected, "Отсутствуют файлы обновления")


def probe(folder, target):
    output = subprocess.check_output(
        [sys.executable, "-IB", folder / "main.py", "--version"], timeout=20
    )
    check(output.strip() == f"Agent Teamwork {target}".encode(), "Версия не совпадает")
    subprocess.run(
        [sys.executable, "-IB", folder / "main.py", "--help"],
        check=True,
        stdout=subprocess.DEVNULL,
        timeout=20,
    )

    # Exercise registration and schema production without logging into a provider.
    script = """
import asyncio, sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]) / 'src'))
from codex_pair.mcp_server import create_server
from codex_pair.tools import OPERATIONS
async def check():
    server = create_server(Path(sys.argv[1]))
    from fastmcp import Client
    async with Client(server) as client:
        tools = await client.list_tools()
        if not tools or {t.name for t in tools} != {'pair_' + op for op in OPERATIONS}:
            raise ValueError('FastMCP')
asyncio.run(check())
"""
    subprocess.run(
        [sys.executable, "-IB", "-c", script, folder],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=30,
    )


def console_python(executable, *, windows):
    # The graphical Windows launcher runs pythonw, MCP requires standard streams.
    path = Path(executable)
    if windows and path.name.lower() == "pythonw.exe":
        return path.with_name("python.exe")
    return path


def check_clients(base):
    """Check local launch descriptors without changing client settings or logging in."""
    plugin = base / "market/plugins/codex-pair"
    launchers = {
        "codex": (plugin / ".mcp.json", "codex_pair"),
        "claude": (base / "market/plugins/claude/.mcp.json", "agent_teamwork"),
        "gemini": (base / "gemini/gemini-extension.json", "agent_teamwork"),
    }
    descriptors = {}
    for provider, (path, name) in launchers.items():
        check(not path.is_symlink(), "Небезопасный дескриптор " + provider)
        if not path.exists():
            continue
        check(
            path.is_file() and path.stat().st_size < 128 * 1024,
            "Неверный дескриптор " + provider,
        )
        raw = path.read_bytes()
        descriptors[provider] = hashlib.sha256(raw).digest()
        try:
            servers = json.loads(raw)["mcpServers"]
            server = servers[name]
            args = server["args"]
            executable = Path(server["command"])
        except (ValueError, KeyError, TypeError):
            raise ValueError("Проверьте регистрацию " + provider) from None
        check(
            set(servers) == {name}
            and executable.is_absolute()
            and executable.is_file()
            and executable == console_python(sys.executable, windows=sys.platform == "win32")
            and isinstance(args, list)
            and len(args) >= 4
            and args[:-4] in ([], ["-IB", "-X", "utf8"])
            and set(server) <= {"command", "args", "tool_timeout_sec", "env"}
            and isinstance(server.get("env", {}), dict)
            and set(server.get("env", {})) <= {"PATH"}
            and Path(args[-4]) == plugin / "main.py"
            and args[-3:] == ["--provider", provider, "mcp"],
            "Проверьте регистрацию " + provider,
        )

    return descriptors


def install(base, package, current, confirm, *, preview=None):
    plugin = base / "market/plugins/codex-pair"
    key = base / "publisher.pub"
    trusted = publisher_key(key)
    target, files = verify(package, trusted, current)
    with tempfile.TemporaryDirectory(dir=base) as tmp:
        check(
            json.loads((plugin / ".codex-plugin/plugin.json").read_bytes())["version"]
            == current,
            "Версия установки изменилась",
        )
        candidate = Path(tmp) / "candidate"
        stage(candidate, files)
        check_tree(candidate, files)
        probe(candidate, target)
        descriptors = check_clients(base)
        with maintenance.gate(base):
            clients = maintenance.sessions(base)
            links = maintenance.connections(base)
        print(
            f"Agent Teamwork {current} → {target}. Будут остановлены процессы {clients}"
        )
        display = [
            (Path(name).name[:10], mode, [task[:10] for task in jobs])
            for name, mode, jobs in links
        ]
        print("Подключения (проект, режим, прерываемые задачи)", display, flush=True)
        if preview is not None:
            preview(current, target, clients, display)
        if not confirm():
            return False
        with maintenance.gate(base):
            check(
                json.loads((plugin / ".codex-plugin/plugin.json").read_bytes())[
                    "version"
                ]
                == current,
                "Версия установки изменилась",
            )
            check(
                set(maintenance.sessions(base)) <= set(clients)
                and maintenance.connections(base) == links,
                "Состав процессов или задач изменился. Повторите проверку.",
            )
            check(publisher_key(key) == trusted, "Ключ издателя изменился")
            check(check_clients(base) == descriptors, "Регистрация клиентов изменилась")
            check_tree(candidate, files)
            with maintenance.shutdown(base):
                config = plugin / ".mcp.json"
                check(
                    check_clients(base) == descriptors,
                    "Регистрация клиентов изменилась",
                )
                if config.exists():
                    shutil.copy2(config, candidate / config.name)
                check_tree(candidate, files, configured="codex" in descriptors)
                backup = (
                    Path(tempfile.mkdtemp(prefix="previous-", dir=base)) / "codex-pair"
                )
                pending = base / "pending-plugin"
                check(not pending.exists(), "Нужно восстановить прерванное обновление")
                plugin.rename(pending)
                try:
                    candidate.rename(plugin)
                    probe(plugin, target)
                    check_tree(plugin, files, configured="codex" in descriptors)
                    check(
                        check_clients(base) == descriptors,
                        "Регистрация клиентов изменилась",
                    )
                    pending.rename(backup)
                except BaseException:
                    if plugin.exists():
                        plugin.rename(candidate)
                    pending.rename(plugin)
                    raise
                print("Обновлено. Резервная копия", backup)
                print("Связь выключена. Перезапустите клиенты.")
                return True


def run(package, apply):
    check(
        Path(__file__).resolve().parents[2] == maintenance.PLUGIN.resolve(),
        "Запустите обновление из установленной копии",
    )

    def confirm():
        if not apply:
            print("Проверено. Для установки повторите с --apply")
            return False
        return (
            sys.stdin.isatty()
            and input("Остановить связь и обновить? [yes/N] ").strip() == "yes"
        )

    install(maintenance.BASE, package, __version__, confirm)


def window():
    """Run separately from the panel so shutdown can close it after approval."""
    import tkinter as tk
    from tkinter import filedialog, messagebox

    root = tk.Tk()
    root.withdraw()
    summary = []

    def preview(current, target, clients, links):
        summary.append(f"Agent Teamwork {current} → {target}")
        summary.append("Остановятся процессы · " + (", ".join(clients) or "нет"))
        for project, mode, jobs in links:
            summary.append(f"{project} · {mode} · задания {', '.join(jobs) or 'нет'}")
        summary.append(
            "Закрыть панели и обновить плагин? Несохранённые данные в окнах будут потеряны. Связь останется выключенной."
        )

    def confirm():
        return messagebox.askyesno(
            "Подпись проверена", "\n\n".join(summary), default="no", parent=root
        )

    try:
        check(
            Path(__file__).resolve().parents[2] == maintenance.PLUGIN.resolve(),
            "Используйте установленную копию",
        )
        check(
            (maintenance.BASE / "publisher.pub").is_file(),
            "Сначала установите доверенный открытый ключ издателя publisher.pub.",
        )
        chosen = filedialog.askopenfilename(
            parent=root, title="Подписанный пакет Agent Teamwork"
        )
        if chosen and install(
            maintenance.BASE, Path(chosen), __version__, confirm, preview=preview
        ):
            messagebox.showinfo(
                "Готово",
                "Плагин обновлён. Перезапустите клиенты и панель.",
                parent=root,
            )
    except Exception as exc:  # noqa: BLE001 - separate graphical command
        messagebox.showerror("Обновление не завершено", safe_error(exc), parent=root)
    finally:
        root.destroy()
