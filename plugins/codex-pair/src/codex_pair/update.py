"""Offline, publisher-signed application-only updates. No runtime or schema migration."""

import json
import os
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
from .native import install_transaction
from .privacy import safe_error

LIMIT = 8 * 1024 * 1024
APP_PATH = re.compile(
    r"main\.py|\.codex-plugin/plugin\.json|src/codex_pair/[a-z_]+\.py|"
    r"ui/teamwork\.svg|skills/[a-z-]+/SKILL\.md|LICENSE|THIRD_PARTY_NOTICES\.md"
)


def version(value):
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:-beta\.(\d+))?", value)
    check(match, "Неверная версия")
    major, minor, patch, beta = match.groups()
    return int(major), int(minor), int(patch), beta is None, int(beta or 0)


def check_runtime(pins):
    """App-only upgrades cannot silently change interpreter dependencies."""
    check(isinstance(pins, list) and 1 <= len(pins) <= 500, "Нет описания среды")
    required = {"fastmcp", "fastmcp-slim", "keyring", "pydantic", "mcp", "iroh", "caio",
                "cryptography", "tuf", "securesystemslib", "urllib3"}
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


def unique_fields(pairs):
    data = dict(pairs)
    check(len(data) == len(pairs), "Повторяющееся поле в описании обновления")
    return data


def verify(package, key, current):
    check(package.is_file() and not package.is_symlink(), "Нужен обычный файл обновления")
    with package.open("rb") as stream:
        raw = stream.read(LIMIT + 1)
    check(64 < len(raw) <= LIMIT, "Неверный размер пакета")
    try:
        Ed25519PublicKey.from_public_bytes(key).verify(raw[:64], raw[64:])
    except InvalidSignature as exc:
        raise ValueError("Неверная подпись издателя") from exc
    data = json.loads(raw[64:].decode("utf-8"), object_pairs_hook=unique_fields)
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
    check(all(isinstance(value, str) for value in files.values()), "Неверное содержимое пакета")
    target = json.loads(files[".codex-plugin/plugin.json"], object_pairs_hook=unique_fields)["version"]
    check(version(target) > version(current), "Повтор или понижение версии")
    check(
        {
            "main.py",
            "src/codex_pair/update.py",
            "src/codex_pair/codex_refresh.py",
            "src/codex_pair/project_join.py",
            "src/codex_pair/project_connection.py",
            "src/codex_pair/project_terminal.py",
            "src/codex_pair/project_dialogs.py",
            "src/codex_pair/project_roster.py",
            "src/codex_pair/project_resolution.py",
            "src/codex_pair/catalog.py",
            "src/codex_pair/tools.py",
            "src/codex_pair/mcp_server.py",
            "src/codex_pair/vault.py",
            "src/codex_pair/privacy.py",
            "src/codex_pair/roles.py",
            "src/codex_pair/device_check.py",
            "src/codex_pair/diagnostics.py",
            "src/codex_pair/jobs.py",
            "src/codex_pair/git_data.py",
            "src/codex_pair/git_edits.py",
            "src/codex_pair/git_unity.py",
            "src/codex_pair/git_tasks.py",
            "src/codex_pair/git_merge.py",
            "src/codex_pair/git_archive.py",
            "src/codex_pair/git_stream.py",
            "src/codex_pair/git_exchange.py",
            "src/codex_pair/git_bundle.py",
            "src/codex_pair/git_full.py",
            "src/codex_pair/git_sync.py",
            "src/codex_pair/git_hub.py",
            "src/codex_pair/git_process.py",
            "src/codex_pair/git_pull.py",
            "src/codex_pair/git_review.py",
            "src/codex_pair/git_renew.py",
            "src/codex_pair/git_results.py",
            "src/codex_pair/git_checks.py",
            "src/codex_pair/git_panel.py",
            "src/codex_pair/git_dialogs.py",
            "src/codex_pair/git_sandbox.py",
            "src/codex_pair/code_trial.py",
            "src/codex_pair/governance.py",
            "src/codex_pair/settings.py",
            "src/codex_pair/team_controls.py",
            "src/codex_pair/member_editor.py",
            "src/codex_pair/presets.py",
            "src/codex_pair/maintenance.py",
            "ui/teamwork.svg",
            "src/codex_pair/desktop.py",
            "src/codex_pair/screens.py",
            "src/codex_pair/desktop_chat.py",
            "src/codex_pair/desktop_export.py",
            "src/codex_pair/controls.py",
            "src/codex_pair/dashboard.py",
            "src/codex_pair/permissions.py",
            "src/codex_pair/contact_access.py",
            "src/codex_pair/project_leadership.py",
            "src/codex_pair/project_profiles.py",
            "src/codex_pair/project_revisions.py",
            "src/codex_pair/project_removal.py",
            "src/codex_pair/profile_dialogs.py",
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
        check(APP_PATH.fullmatch(name), "Недопустимый путь в пакете")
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


def probe(folder, target, providers=()):
    # Negotiate stdio with the candidate using the same launch arguments as
    # the installer. No client login, project, user-supplied PATH or tool call.
    script = """
import asyncio, sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]) / 'src'))
from codex_pair.tools import OPERATIONS
from fastmcp import Client
from fastmcp.client.transports import StdioTransport
async def check(provider):
    args = ['-IB', '-X', 'utf8', str(Path(sys.argv[1]) / 'main.py'), '--provider', provider, 'mcp']
    transport = StdioTransport(command=sys.executable, args=args, keep_alive=False)
    async with asyncio.timeout(35), Client(transport) as client:
        tools = await client.list_tools()
        info = client.server_info
        if not info or info.name != 'codex-pair' or info.version != sys.argv[2]:
            raise ValueError('FastMCP version')
        if not tools or {t.name for t in tools} != {'pair_' + op for op in OPERATIONS}:
            raise ValueError('FastMCP')
async def main():
    await asyncio.gather(*(check(provider) for provider in sys.argv[3:]))
asyncio.run(main())
"""
    python = console_python(sys.executable, windows=sys.platform == "win32")
    with tempfile.TemporaryDirectory() as home:
        env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "LANG", "LC_ALL") if k in os.environ}
        env.update({k: home for k in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TMP", "TEMP", "TMPDIR")})
        env.update(PATH=os.defpath, FASTMCP_ENV_FILE=os.devnull, FASTMCP_TELEMETRY_MODE="off")
        options = dict(cwd=home, env=env, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        entry = [python, "-IB", "-X", "utf8", folder / "main.py"]
        output = subprocess.check_output([*entry, "--version"], timeout=20, **options)
        check(output.strip() == f"Agent Teamwork {target}".encode(), "Версия не совпадает")
        subprocess.run([*entry, "--help"], check=True, stdout=subprocess.DEVNULL, timeout=20, **options)
        subprocess.run(
            [python, "-IB", "-X", "utf8", "-c", script, folder, target, *(providers or ["codex"])],
            check=True, stdout=subprocess.DEVNULL, timeout=60, **options,
        )


def console_python(executable, *, windows):
    # The graphical Windows launcher runs pythonw, MCP requires standard streams.
    path = Path(executable)
    if windows and path.name.lower() == "pythonw.exe":
        return path.with_name("python.exe")
    return path


def client_file(base, path, provider):
    for parent in path.relative_to(base).parents:
        folder = base / parent
        check(not folder.is_symlink() and not getattr(folder, "is_junction", lambda: False)(),
              "Небезопасный каталог " + provider)
    check(not path.is_symlink(), "Небезопасный дескриптор " + provider)
    if not path.exists():
        return None
    check(path.is_file() and path.stat().st_nlink == 1 and path.stat().st_size < 128 * 1024,
          "Неверный дескриптор " + provider)
    return path.read_bytes()


def host_manifest(base, provider):
    if provider == "claude":
        return base / "market/plugins/claude/.claude-plugin/plugin.json"
    return base / "gemini/gemini-extension.json"


def check_clients(base):
    """Check local launch descriptors without changing client settings or logging in."""
    plugin = base / "market/plugins/codex-pair"
    launchers = {
        "codex": (plugin / ".mcp.json", "codex_pair"),
        "claude": (base / "market/plugins/claude/.mcp.json", "agent_teamwork"),
        "gemini": (host_manifest(base, "gemini"), "agent_teamwork"),
    }
    descriptors = {}
    for provider, (path, name) in launchers.items():
        raw = client_file(base, path, provider)
        if raw is None:
            continue
        manifest = None
        if provider == "claude":
            manifest = client_file(base, host_manifest(base, provider), provider)
            check(manifest, "Проверьте описание плагина Claude Code")
        descriptors[provider] = (raw, manifest)
        try:
            servers = json.loads(raw, object_pairs_hook=unique_fields)["mcpServers"]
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
            and all(isinstance(arg, str) for arg in args)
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


def plan_manifests(base, descriptors, current, target):
    """Only change the version in the installer's own Claude and Gemini metadata."""
    expected = dict(descriptors)
    replacements = {}
    for provider in ("claude", "gemini"):
        if provider not in descriptors:
            continue
        raw, companion = descriptors[provider]
        data = json.loads(companion or raw, object_pairs_hook=unique_fields)
        check(
            isinstance(data, dict) and data.get("name") == "agent-teamwork"
            and isinstance(data.get("version"), str) and version(data["version"]) <= version(current),
            "Проверьте версию плагина " + provider,
        )
        data["version"] = target
        revised = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode()
        replacements[host_manifest(base, provider)] = revised
        expected[provider] = (raw, revised) if companion else (revised, None)
    return expected, replacements


def install(base, package, current, confirm, *, preview=None, revalidate=None):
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
        descriptors = check_clients(base)
        expected, replacements = plan_manifests(base, descriptors, current, target)
        probe(candidate, target, descriptors)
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
        if revalidate is not None:
            revalidate()
        with maintenance.gate(base):
            check(
                json.loads((plugin / ".codex-plugin/plugin.json").read_bytes())[
                    "version"
                ]
                == current,
                "Версия установки изменилась",
            )
            check(publisher_key(key) == trusted, "Ключ издателя изменился")
            check(verify(package, trusted, current) == (target, files), "Пакет обновления изменился")
            check(check_clients(base) == descriptors, "Регистрация клиентов изменилась")
            check_tree(candidate, files)
            check(
                maintenance.sessions(base) == clients and maintenance.connections(base) == links,
                "Состав процессов или задач изменился. Повторите проверку.",
            )
            with maintenance.shutdown(base):
                config = plugin / ".mcp.json"
                check(publisher_key(key) == trusted, "Ключ издателя изменился")
                check(
                    check_clients(base) == descriptors,
                    "Регистрация клиентов изменилась",
                )
                if config.exists():
                    shutil.copy2(config, candidate / config.name)
                check_tree(candidate, files, configured="codex" in descriptors)
                # The same launcher journal covers all three hosts across a crash.
                with install_transaction(base, False, application_only=True) as backup:
                    check(check_clients(base) == descriptors, "Регистрация клиентов изменилась")
                    plugin.rename(base / "pending-install/replaced-plugin")
                    candidate.rename(plugin)
                    for path, content in replacements.items():
                        path.write_bytes(content)
                    probe(plugin, target, descriptors)
                    check_tree(plugin, files, configured="codex" in descriptors)
                    check(publisher_key(key) == trusted, "Ключ издателя изменился")
                    check(
                        check_clients(base) == expected,
                        "Регистрация клиентов изменилась",
                    )
                print("Обновлено. Резервная копия", backup)
                print("Связь выключена. Перезапустите клиенты.")
                return True


def installer(catalog):
    if catalog:
        from .catalog import install as from_catalog

        return from_catalog
    return install


def run(package, apply, *, catalog=False):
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

    return installer(catalog)(maintenance.BASE, package, __version__, confirm)


async def window():
    """Run separately from the panel so shutdown can close it after approval."""
    import tkinter as tk
    from tkinter import filedialog, messagebox
    from . import codex_refresh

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
        catalog = False
        if (maintenance.BASE / "catalog-root.json").is_file():
            catalog = messagebox.askyesnocancel(
                "Источник обновления", "Выбрать папку локального каталога TUF?\n"
                "«Нет» открывает отдельный подписанный пакет.", default="cancel", parent=root,
            )
            if catalog is None:
                return
        if catalog:
            chosen = filedialog.askdirectory(parent=root, title="Локальный каталог TUF", mustexist=True)
        else:
            chosen = filedialog.askopenfilename(parent=root, title="Подписанный пакет Agent Teamwork")
        if chosen and installer(catalog)(
            maintenance.BASE, Path(chosen), __version__, confirm, preview=preview
        ):
            # The signed replacement has committed. Refreshing a client's own
            # cache is separately approved and can be retried after a restart.
            note = ""
            if (maintenance.PLUGIN / ".mcp.json").is_file():
                try:
                    note = await codex_refresh.refresh(maintenance.BASE, lambda text: messagebox.askyesno(
                        "Копия Codex", text, default="no", parent=root))
                except Exception:
                    note = codex_refresh.FAILED
            messagebox.showinfo(
                "Готово",
                "Плагин обновлён. Перезапустите клиенты и панель.\n" + note,
                parent=root,
            )
    except Exception as exc:  # noqa: BLE001 - separate graphical command
        messagebox.showerror("Обновление не завершено", safe_error(exc), parent=root)
    finally:
        root.destroy()
