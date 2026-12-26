"""Install selected local clients without administrative privileges."""

import json
import os
import platform
import runpy
import shutil
import subprocess
import sys
import tempfile
import venv
from pathlib import Path

root = Path(__file__).resolve().parents[1]
base = Path.home() / ".local/share/codex-teamwork"
market = base / "market"
plugin = market / "plugins/codex-pair"
system = platform.system()
arch = platform.machine().lower()
windows = system == "Windows"
intel = system == "Darwin" and arch == "x86_64"
python = base / ("venv/Scripts/python.exe" if windows else "venv/bin/python")
bundled = (root / "runtime").resolve() == Path(sys.prefix).resolve()
if bundled:
    python = base / "runtime" / ("python.exe" if windows else "bin/python")
clients = ("codex", "claude", "gemini")


def preflight():
    platforms = {
        "Darwin": ("arm64", "x86_64"),
        "Linux": ("x86_64", "aarch64"),
        "Windows": ("amd64", "x86_64"),
    }
    if arch not in platforms.get(system, ()) or sys.maxsize <= 2**32:
        raise ValueError(f"Нет сборки для {system} {arch}")
    minimum = 13 if windows else 12 if intel else 11
    if (
        sys.implementation.name != "cpython"
        or not (3, minimum) <= sys.version_info[:2] <= (3, 14)
        or getattr(sys, "_is_gil_enabled", lambda: True)() is False
    ):
        raise ValueError(
            f"Установите стандартный CPython 3.{minimum}–3.14 x64 или ARM64"
        )
    if system == "Linux":
        libc, version = platform.libc_ver()
        parts = version.split(".")[:2]
        if (libc != "glibc" or len(parts) != 2 or not all(p.isdecimal() for p in parts)
                or tuple(map(int, parts)) < (2, 34)):
            raise ValueError("Для готовых библиотек Linux нужна glibc 2.34 или новее")


find_client = runpy.run_path(
    str(root / "plugins/codex-pair/src/codex_pair/discovery.py")
)["find_client"]


def scan():
    return {name: bool(find_client(name)) for name in clients}


def register(target, cli, graphical=False):
    def invoke(args):
        options = {}
        if graphical:
            options = {
                "stdin": subprocess.DEVNULL,
                "timeout": 180,
                "creationflags": subprocess.CREATE_NO_WINDOW if windows else 0,
            }
        subprocess.run(args, check=True, **options)

    if target == "codex":
        manifest = plugin / ".mcp.json"
        info = {}
        key = "codex_pair"
    elif target == "claude":
        for path in [".claude-plugin", "plugins/claude"]:
            shutil.copytree(
                root / path,
                market / path,
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns(".mcp.json"),
            )
        manifest = market / "plugins/claude/.mcp.json"
        info = {}
        key = "agent_teamwork"
    else:
        extension = base / "gemini"
        extension.mkdir(exist_ok=True)
        manifest = extension / "gemini-extension.json"
        info = json.loads((root / manifest.name).read_bytes())
        key = "agent_teamwork"
    mcp = {
        "command": str(python),
        "args": [
            "-IB",
            "-X",
            "utf8",
            str(plugin / "main.py"),
            "--provider",
            target,
            "mcp",
        ],
    }
    if target == "codex":
        mcp["tool_timeout_sec"] = 130
        if not windows:
            mcp["env"] = {
                "PATH": str(Path(cli).parent)
                + ":/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
            }
    info["mcpServers"] = {key: mcp}
    manifest.write_text(json.dumps(info), encoding="utf-8")
    if target == "gemini":
        invoke([cli, "extensions", "install", str(extension)] + (["--consent"] if graphical else []))
    else:
        invoke([cli, "plugin", "marketplace", "add", str(market)])
        args = (
            ["add", "codex-pair@codex-pair-local"]
            if target == "codex"
            else ["install", "agent-teamwork@agent-teamwork"]
        )
        invoke([cli, "plugin", *args])


def shortcut():
    home = Path.home()
    if windows:
        dest = (
            home
            / "AppData/Roaming/Microsoft/Windows/Start Menu/Programs/Agent Teamwork.cmd"
        )
        content = '@echo off\ncall "%USERPROFILE%\\.local\\share\\codex-teamwork\\Teamwork.cmd"\n'
    elif system == "Darwin":
        dest = home / "Applications/Agent Teamwork.command"
        content = '#!/bin/sh\nexec "$HOME/.local/share/codex-teamwork/pair" desktop\n'
    else:
        dest = home / ".local/share/applications/agent-teamwork.desktop"
        command = (base / "pair").as_posix()
        if not command.isprintable() or any(ch in command for ch in '\\"$`%'):
            raise ValueError("Недопустимый путь для ярлыка")
        content = (
            "[Desktop Entry]\nType=Application\nName=Agent Teamwork\nTerminal=false\n"
            f'Exec="{command}" desktop\nIcon=utilities-terminal\nCategories=Development;\n'
        )
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Migrate only the exact old generated shortcut. Keep custom entries untouched.
    legacy = content.replace('" desktop', '" ui').replace("Terminal=false", "Terminal=true")
    if (dest.is_file() and not dest.is_symlink() and dest.stat().st_nlink == 1
            and legacy != content and dest.read_text(encoding="utf-8") == legacy):
        with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
            candidate = Path(tmp) / "new"
            candidate.write_text(content, encoding="utf-8")
            candidate.chmod(0o700)
            candidate.replace(dest)
        return dest
    try:
        with dest.open("x", encoding="utf-8") as output:
            output.write(content)
        if not windows:
            dest.chmod(0o700)
    except FileExistsError:
        if (
            dest.is_symlink()
            or not dest.is_file()
            or dest.read_text(encoding="utf-8") != content
        ):
            raise ValueError("Ярлык с таким именем уже существует")
    return dest


PROBE = """
import sqlite3, ssl, venv
import iroh, segno, cffi, _cffi_backend, pycparser, caio
import os, keyring
from tuf.ngclient import Updater
os.environ.update(FASTMCP_ENV_FILE=os.devnull, FASTMCP_TELEMETRY_MODE="off")
from fastmcp import FastMCP
FastMCP("probe", strict_input_validation=True, mask_error_details=True)
from cffi import FFI
FFI()
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
iroh.SecretKey.generate()
AESGCM.generate_key(bit_length=128)
sqlite3.connect(':memory:').execute("select json_type('{}')").fetchone()
"""


def verify_runtime(executable):
    probe = PROBE + ("\nimport tkinter; tkinter.Tcl()" if bundled else "")
    subprocess.run([executable, "-IB", "-c", probe], check=True,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def restore_bundle(progress):
    """Replace the private runtime only. Restore its previous copy on failure."""
    target = base / "runtime"
    if target.is_symlink() or getattr(target, "is_junction", lambda: False)():
        raise ValueError("Каталог runtime не может быть ссылкой")
    if target.resolve() == (root / "runtime").resolve():
        raise ValueError("Запустите установщик из распакованного комплекта")
    progress("Проверка и копирование встроенного Python")
    with tempfile.TemporaryDirectory(dir=base) as tmp:
        staged = Path(tmp) / "new"
        previous = Path(tmp) / "old"
        shutil.copytree(root / "runtime", staged, symlinks=not windows)
        verify_runtime(staged / python.relative_to(target))
        if target.exists():
            target.rename(previous)
        try:
            staged.rename(target)
            verify_runtime(python)
        except BaseException:
            if target.exists():
                target.rename(staged)
            if previous.exists():
                previous.rename(target)
            raise


def install_packages(progress, tools=False, *, graphical=False):
    env_dir = base / "venv"
    if env_dir.is_symlink() or getattr(env_dir, "is_junction", lambda: False)():
        raise ValueError("Каталог venv не может быть ссылкой")
    if env_dir.exists():
        try:
            probe = ["-c", "import pip, tkinter; tkinter.Tcl()"] if graphical else ["-m","pip","--version"]
            subprocess.run(
                [python, "-IB", *probe],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True,
            )
        except (OSError, subprocess.CalledProcessError):
            progress("Восстановление pip и виртуальной среды")
            with tempfile.TemporaryDirectory(dir=base) as tmp:
                previous = Path(tmp) / "old"
                env_dir.rename(previous)
                try:
                    venv.create(env_dir, with_pip=True)
                    populate(progress, tools)
                except BaseException:
                    if env_dir.exists():
                        env_dir.rename(Path(tmp) / "failed")
                    previous.rename(env_dir)
                    raise
            return
    else:
        venv.create(env_dir, with_pip=True)
    populate(progress, tools)


def populate(progress, tools=False):
    progress("Загрузка и проверка зависимостей")
    command = [
        python, "-I", "-m", "pip", "--disable-pip-version-check", "install",
        "--only-binary=:all:", "--require-hashes", "-r", root / "requirements.txt",
    ]
    if intel:
        # Native modules are compiled separately on Intel. The lock lists the
        # complete dependency graph, including keyring and FastMCP extras.
        command.append("--no-deps")
    subprocess.run(command, check=True)
    if intel:
        progress("Сборка caio, cryptography и iroh для Intel. Это может занять несколько минут")
        flags = ["--install-tools"] if tools else []
        subprocess.run([python, "-I", root / "scripts/intel.py", *flags], check=True)
    try:
        verify_runtime(python)
    except subprocess.CalledProcessError:
        # Metadata can survive the deletion of a native library or module.
        progress("Повреждены библиотеки. Повторная установка с проверкой хешей")
        subprocess.run([*command, "--force-reinstall"], check=True)
        verify_runtime(python)


def install(selected, progress=print, *, create_shortcut=False, registered=None, tools=False, graphical=False):
    preflight()
    if (
        not isinstance(selected, list)
        or any(t not in clients for t in selected)
        or len(set(selected)) != len(selected)
    ):
        raise ValueError("Неизвестный или повторный клиент")
    audit = runpy.run_path(str(root / "scripts/license_audit.py"))
    lock = audit["check_review"](root)
    if bundled:
        target = audit["TARGETS"][(system, arch)]
        audit["check_exclusions"](root / "runtime", target)
        audit["check_runtime_notices"](root / "runtime", target, lock)
        audit["verify_inventory"](root, audit["site_dir"](root / "runtime", target), target, lock)
    paths = {name: find_client(name) for name in selected}
    for name, cli in paths.items():
        if not cli:
            raise ValueError(f"Добавьте {name} в PATH и войдите в клиент.")
    progress("Подготовка среды Python")
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    if base.is_symlink() or getattr(base, "is_junction", lambda: False)():
        raise ValueError("Каталог установки не может быть ссылкой")
    folder = base / "maintenance"
    folder.mkdir(mode=0o700, exist_ok=True)
    if folder.is_symlink() or getattr(folder, "is_junction", lambda: False)():
        raise ValueError("Недопустимый каталог обслуживания")
    native = runpy.run_path(str(root / "plugins/codex-pair/src/codex_pair/native.py"))
    lock = native["worker_lock"]
    with lock(folder):
        for session in (*folder.glob("*-*"), base / "catalog-cache"):
            native["_regular_entry"](session)
            if session.is_dir():
                active = session.with_name(session.name + ".lock") if os.name == "nt" else session / "active.lock"
                native["_regular_entry"](active)
                if not active.exists():
                    continue
                try:
                    lock(session).close()
                except OSError as exc:
                    if session == base / "catalog-cache":
                        raise ValueError("Дождитесь окончания проверки каталога обновлений") from exc
                    raise ValueError("Закройте панель и активные подключения") from exc
        native["recover"](base)
        if not bundled and (base / "runtime").exists():
            raise ValueError("Для обновления встроенной среды используйте полный установщик")
        if bundled and (base / "runtime").resolve() == (root / "runtime").resolve():
            raise ValueError("Запустите установщик из распакованного комплекта")
        progress("Проверка локальных подключений")
        for pattern in ("projects/*", "agents/*/projects/*"):
            for state in base.glob(pattern):
                if (state / "team.sqlite").is_file():
                    if not state.resolve().is_relative_to(base.resolve()) or state.is_symlink():
                        raise ValueError("Недопустимый каталог профиля")
                    try:
                        lock(state).close()
                    except OSError as exc:
                        raise ValueError("Остановите активные подключения перед установкой") from exc
        with native["install_transaction"](base, bundled):
            install_locked(paths, progress, create_shortcut, registered, tools, graphical)


def rebind_clients(selected):
    """Keep earlier registrations valid when switching to the bundled Python."""
    for name, manifest, server_name in (
        ("codex", plugin / ".mcp.json", "codex_pair"),
        ("claude", market / "plugins/claude/.mcp.json", "agent_teamwork"),
        ("gemini", base / "gemini/gemini-extension.json", "agent_teamwork"),
    ):
        if name in selected or not manifest.is_file():
            continue
        data = json.loads(manifest.read_bytes())
        server = data["mcpServers"][server_name]
        previous = base / ("venv/Scripts/python.exe" if windows else "venv/bin/python")
        if Path(server["command"]) not in (previous, python) or server["args"][-4:] != [
            str(plugin / "main.py"), "--provider", name, "mcp",
        ]:
            raise ValueError("Проверьте параметры регистрации " + name)
        if server["command"] != str(python):
            server["command"] = str(python)
            manifest.write_text(json.dumps(data), encoding="utf-8")


def replace_launcher(source, dest):
    """Keep the previous launcher usable until the entire new file is ready."""
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        candidate = Path(tmp) / dest.name
        shutil.copy2(source, candidate)
        if not windows:
            candidate.chmod(0o700)
        candidate.replace(dest)


def install_locked(paths, progress, create_shortcut, registered, tools, graphical):
    # Arm recovery before replacing either interpreter. First-time installs
    # have no working copy to recover and can be retried from the installer.
    replace_launcher(root / "plugins/codex-pair/src/codex_pair/native.py", base / "recover.py")
    for name in (("pair.cmd", "Teamwork.cmd") if windows else ("pair", "Teamwork.command")):
        replace_launcher(root / name, base / name)
    if bundled:
        restore_bundle(progress)
    else:
        install_packages(progress, tools, graphical=graphical)
        if graphical:
            subprocess.run([python, "-IB","-c","import tkinter; tkinter.Tcl()"],
                           creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0),check=True,timeout=20)
    progress("Установка панели")
    # Replace managed modules as a unit so obsolete Python files cannot shadow
    # their replacements. Keep the existing per-client launcher configuration.
    if plugin.is_dir():
        previous = base / "pending-install/market/old/plugins/codex-pair"
        if not previous.is_dir():
            raise ValueError("Нет резервной копии панели")
        plugin.rename(base / "pending-install/replaced-plugin")
        if (previous / ".mcp.json").is_file():
            plugin.mkdir(parents=True)
            shutil.copy2(previous / ".mcp.json", plugin / ".mcp.json")
    for path in [".agents/plugins", "plugins/codex-pair"]:
        shutil.copytree(
            root / path,
            market / path,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("__pycache__", ".mcp.json"),
        )
    # Keep notices inside the managed tree so rollback restores the matching set.
    for name in ("LICENSE", "THIRD_PARTY_NOTICES.md"):
        shutil.copy2(root / name, plugin / name)
    rebind_clients(paths)
    if python.is_file():
        subprocess.run(
            [python, "-IB", "-X", "utf8", plugin / "main.py", "--help"],
            stdout=subprocess.DEVNULL, check=True, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    for target, cli in paths.items():
        progress("Регистрация " + target + ("" if graphical else ". Проверьте запросы в терминале"))
        register(target, cli, graphical)
        if registered is not None:
            registered(target)
    if create_shortcut:
        try:
            shortcut()
        except (ValueError, OSError) as exc:
            print(exc)
            progress("Установка завершена без ярлыка. Проверьте терминал.")
            return
    progress("Готово. Перезапустите выбранные клиенты.")


def removal_plan(purge, *, english=False):
    from functools import partial

    api = runpy.run_path(str(root / "scripts/removal.py"))
    preview = api["plan"](base, purge)
    return preview, api["describe"](preview,english=english), partial(api["remove"], base, find_client=find_client)


def main():
    if os.name == "nt":
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8")
    os.umask(0o077)
    args = sys.argv[1:] or ["codex"]
    if args in (["graphical"], ["wizard"]):
        from functools import partial
        preflight()
        gui = runpy.run_path(str(root / "scripts/graphical.py"))
        gui["launch"](partial(install, graphical=True), scan, base, removal_plan,
                      bundled=bundled, intel=intel and not bundled)
    elif args in (["remove"], ["remove", "--purge"]):
        preview, summary, execute = removal_plan("--purge" in args)
        print(summary)
        if not sys.stdin.isatty() or input("Для подтверждения введите REMOVE: ") != "REMOVE":
            raise ValueError("Удаление отменено")
        execute(preview)
    else:
        tools = "--install-tools" in args
        args = [arg for arg in args if arg != "--install-tools"]
        install([] if args == ["runtime"] else args, tools=tools)


if __name__ in ("__main__", "<run_path>"):
    try:
        main()
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
