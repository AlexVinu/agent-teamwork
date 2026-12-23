"""Offline, publisher-signed application-only updates. No runtime or schema migration."""

import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from . import __version__, maintenance
from .files import check
from .privacy import safe_error

LIMIT = 8 * 1024 * 1024


def version(value):
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:-beta\.(\d+))?", value)
    check(match, "Неверная версия")
    major, minor, patch, beta = match.groups()
    return int(major), int(minor), int(patch), beta is None, int(beta or 0)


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
        data["format"] == "teamwork-app-1" and data["from"] == current,
        "Пакет несовместим с этой установкой",
    )
    files = data["files"]
    target = json.loads(files[".codex-plugin/plugin.json"])["version"]
    check(version(target) > version(current), "Повтор или понижение версии")
    check(
        {
            "main.py",
            "src/codex_pair/update.py",
            "src/codex_pair/maintenance.py",
            "ui/index.html",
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
                r"ui/[a-z]+\.(?:html|css|js|svg)|skills/[a-z-]+/SKILL\.md",
                name,
            ),
            "Недопустимый путь в пакете",
        )
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8", newline="") as stream:
            stream.write(content)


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


def check_clients(base):
    """Check local launch descriptors without changing client settings or logging in."""
    plugin = base / "market/plugins/codex-pair"
    launchers = {
        "codex": (plugin / ".mcp.json", "codex_pair"),
        "claude": (base / "market/plugins/claude/.mcp.json", "agent_teamwork"),
        "gemini": (base / "gemini/gemini-extension.json", "agent_teamwork"),
    }
    for provider, (path, name) in launchers.items():
        if not path.exists():
            continue
        server = json.loads(path.read_bytes())["mcpServers"][name]
        args = server["args"]
        check(
            Path(server["command"]).is_file()
            and len(args) >= 4
            and Path(args[-4]) == plugin / "main.py"
            and args[-3:] == ["--provider", provider, "mcp"],
            "Проверьте регистрацию " + provider,
        )


def install(base, package, current, confirm, *, preview=None):
    plugin = base / "market/plugins/codex-pair"
    key = base / "publisher.pub"
    check(key.is_file(), "Нет доверенного ключа publisher.pub")
    target, files = verify(package, key.read_bytes(), current)
    with tempfile.TemporaryDirectory(dir=base) as tmp:
        check(
            json.loads((plugin / ".codex-plugin/plugin.json").read_bytes())["version"]
            == current,
            "Версия установки изменилась",
        )
        candidate = Path(tmp) / "candidate"
        stage(candidate, files)
        probe(candidate, target)
        check_clients(base)
        with maintenance.gate(base):
            clients = maintenance.sessions(base)
            links = maintenance.connections(base)
        print(
            f"Agent Teamwork {current} → {target}. Будут остановлены процессы {clients}"
        )
        print("Подключения (проект, режим, прерываемые задачи)", links, flush=True)
        if preview is not None:
            preview(current, target, clients, links)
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
            with maintenance.shutdown(base):
                config = plugin / ".mcp.json"
                if config.exists():
                    shutil.copy2(config, candidate / config.name)
                backup = (
                    Path(tempfile.mkdtemp(prefix="previous-", dir=base)) / "codex-pair"
                )
                pending = base / "pending-plugin"
                check(not pending.exists(), "Нужно восстановить прерванное обновление")
                plugin.rename(pending)
                try:
                    candidate.rename(plugin)
                    probe(plugin, target)
                    check_clients(base)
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
