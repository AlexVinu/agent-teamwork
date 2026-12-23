"""Native setup and per-user shortcuts for offline and source installations."""

import os
import platform
import plistlib
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from queue import Empty, Queue


def write_once(path, data, executable=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("xb") as stream:
            stream.write(data)
    except FileExistsError:
        if path.is_symlink() or not path.is_file() or path.read_bytes() != data:
            raise ValueError(f"Файл уже занят: {path.name}") from None
    if executable:
        path.chmod(0o755)


def mac_app(parent, setup=False, *, source=False):
    name = "Agent Teamwork Setup" if setup else "Agent Teamwork"
    app = parent / (name + ".app")
    contents = app / "Contents"
    for folder in (app, contents, contents / "MacOS"):
        if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
            raise ValueError("Недопустимый каталог приложения")
    info = {
        "CFBundleName": name,
        "CFBundleExecutable": "Teamwork",
        "CFBundlePackageType": "APPL",
        "CFBundleIdentifier": "app.agentteamwork." + ("setup" if setup else "panel"),
    }
    write_once(contents / "Info.plist", plistlib.dumps(info))
    base = (
        '$(dirname "$0")/../Resources/teamwork'
        if setup
        else "$HOME/.local/share/codex-teamwork"
    )
    args = (
        "scripts/install.py graphical"
        if setup
        else "market/plugins/codex-pair/main.py desktop"
    )
    existing = contents / "MacOS/Teamwork"
    prefix = f'#!/bin/sh\nset -eu\ncd "{base}"\n'
    dynamic = (prefix + "exec ./pair desktop\n").encode()
    if (
        not setup
        and existing.is_file()
        and not existing.is_symlink()
        and existing.read_bytes() == dynamic
    ):
        source = True
    write_once(
        existing,
        dynamic
        if source and not setup
        else (prefix + f"exec ./runtime/bin/python -IB -X utf8 {args}\n").encode(),
        True,
    )
    return contents / "Resources/teamwork"


def interpreter(base, system):
    base = Path(base)
    if not (base / "runtime").exists() and (base / "venv").is_dir():
        return base / (
            "venv/Scripts/pythonw.exe" if system == "Windows" else "venv/bin/python"
        )
    return base / (
        "runtime/pythonw.exe" if system == "Windows" else "runtime/bin/python"
    )


def shortcut(base, system, *, remove=False):
    home = Path.home()
    if system == "Darwin":
        mac_app(
            home / "Applications",
            source="venv" in interpreter(base, system).relative_to(base).parts,
        )
    elif system == "Windows":
        script = r"""
        $ErrorActionPreference = 'Stop'
        $dir = [Environment]::GetFolderPath('Programs')
        $path = Join-Path $dir 'Agent Teamwork.lnk'
        $link = (New-Object -ComObject WScript.Shell).CreateShortcut($path)
        $owned = @((Join-Path $env:PAIR_ROOT 'runtime\pythonw.exe'), (Join-Path $env:PAIR_ROOT 'venv\Scripts\pythonw.exe'))
        if ((Test-Path -LiteralPath $path) -and ($link.TargetPath -notin $owned -or $link.Arguments -ne $env:PAIR_ARGS -or $link.WorkingDirectory -ne $env:PAIR_ROOT)) {throw 'Shortcut exists'}
        if ($env:PAIR_REMOVE -eq '1') {
            if (Test-Path -LiteralPath $path) {Remove-Item -LiteralPath $path}
            exit 0
        }
        $link.TargetPath = $env:PAIR_GUI
        $link.Arguments = $env:PAIR_ARGS
        $link.WorkingDirectory = $env:PAIR_ROOT
        $link.Save()
        """
        subprocess.run(
            [
                str(
                    Path(os.environ["SystemRoot"])
                    / "System32/WindowsPowerShell/v1.0/powershell.exe"
                ),
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                script,
            ],
            env=dict(
                {
                    key: os.environ[key]
                    for key in (
                        "PATH",
                        "SYSTEMROOT",
                        "TEMP",
                        "TMP",
                        "USERPROFILE",
                        "APPDATA",
                        "LOCALAPPDATA",
                        "WINDIR",
                    )
                    if key in os.environ
                },
                PAIR_ROOT=str(base),
                PAIR_REMOVE="1" if remove else "0",
                PAIR_GUI=str(interpreter(base, system)),
                PAIR_ARGS=subprocess.list2cmdline(
                    [
                        "-IB",
                        "-X",
                        "utf8",
                        str(base / "market/plugins/codex-pair/main.py"),
                        "desktop",
                    ]
                ),
            ),
            creationflags=subprocess.CREATE_NO_WINDOW,
            check=True,
        )
    else:
        if not str(base).isprintable() or any(ch in str(base) for ch in '\\"$`%'):
            raise ValueError("Недопустимый путь ярлыка")
        write_once(
            home / ".local/share/applications/agent-teamwork-panel.desktop",
            (
                "[Desktop Entry]\nType=Application\nName=Agent Teamwork\nTerminal=false\n"
                f'Exec="{base}/pair" desktop\nCategories=Development;\n'
            ).encode(),
            True,
        )


def remove_shortcuts(base):
    """Remove only unchanged launchers created by this installation."""
    home = Path.home()
    system = platform.system()

    def exact(path, wanted):
        if (
            path.is_file()
            and not path.is_symlink()
            and path.stat().st_nlink == 1
            and path.resolve().is_relative_to(home.resolve())
            and path.read_bytes() == wanted
        ):
            path.unlink()

    if system == "Darwin":
        app = home / "Applications/Agent Teamwork.app"
        if (
            app.is_dir()
            and app.resolve().is_relative_to(home.resolve())
            and not any(
                path.is_symlink()
                for path in (app, app / "Contents", app / "Contents/MacOS")
            )
        ):
            with tempfile.TemporaryDirectory() as tmp:
                mac_app(
                    Path(tmp),
                    source=(app / "Contents/MacOS/Teamwork").is_file()
                    and not (app / "Contents/MacOS/Teamwork").is_symlink()
                    and (app / "Contents/MacOS/Teamwork")
                    .read_bytes()
                    .endswith(b"exec ./pair desktop\n"),
                )
                expected = Path(tmp) / app.name
                names = ["Contents/Info.plist", "Contents/MacOS/Teamwork"]
                if all(
                    (app / name).is_file()
                    and not (app / name).is_symlink()
                    and (app / name).resolve().is_relative_to(app.resolve())
                    and (app / name).read_bytes() == (expected / name).read_bytes()
                    for name in names
                ):
                    for name in names:
                        exact(app / name, (expected / name).read_bytes())
                    for folder in (app / "Contents/MacOS", app / "Contents", app):
                        if not any(folder.iterdir()):
                            folder.rmdir()
        for mode in ("ui", "desktop"):
            exact(
                home / "Applications/Agent Teamwork.command",
                f'#!/bin/sh\nexec "$HOME/.local/share/codex-teamwork/pair" {mode}\n'.encode(),
            )
    elif system == "Windows":
        shortcut(base, system, remove=True)
        exact(
            home
            / "AppData/Roaming/Microsoft/Windows/Start Menu/Programs/Agent Teamwork.cmd",
            b'@echo off\r\ncall "%USERPROFILE%\\.local\\share\\codex-teamwork\\Teamwork.cmd"\r\n',
        )
    else:
        entries = home / ".local/share/applications"
        for name, mode, terminal, icon in (
            ("agent-teamwork-panel", "desktop", "false", ""),
            ("agent-teamwork", "desktop", "false", "Icon=utilities-terminal\n"),
            ("agent-teamwork", "ui", "true", "Icon=utilities-terminal\n"),
        ):
            exact(
                entries / (name + ".desktop"),
                (
                    f"[Desktop Entry]\nType=Application\nName=Agent Teamwork\nTerminal={terminal}\n"
                    f'Exec="{base}/pair" {mode}\n{icon}Categories=Development;\n'
                ).encode(),
            )


def launch(install, scan, base, removal=None, *, bundled=True, intel=False):
    import tkinter as tk
    from tkinter import messagebox, ttk

    # This file is also run from a source checkout, before dependencies exist.
    sys.path.insert(
        0, str(Path(__file__).resolve().parents[1] / "plugins/codex-pair/src")
    )
    try:
        from codex_pair.language import ENGLISH
        from codex_pair.privacy import safe_error
    finally:
        sys.path.pop(0)
    window = tk.Tk()
    window.minsize(580, 420)
    panel = ttk.Frame(window, padding=26)
    panel.pack(fill="both", expand=True)
    header = ttk.Frame(panel)
    header.pack(fill="x")
    ttk.Label(header, text="Agent Teamwork", font=("Helvetica", 22, "bold")).pack(
        side="left"
    )
    language = ttk.Combobox(
        header, width=10, values=["Русский", "English"], state="readonly"
    )
    language.current(0)
    language.pack(side="right")
    description = ttk.Label(panel, wraplength=510)
    description.pack(anchor="w", pady=12)

    def tr(value):
        if language.current() != 1:
            return value
        for prefix in ("Регистрация ", "Отключение "):
            if value.startswith(prefix):
                return ENGLISH[prefix] + value[len(prefix) :]
        return ENGLISH.get(value, value)

    def problem(error):
        if isinstance(error, subprocess.SubprocessError):
            return "Не удалось выполнить этап установки. Проверьте соединение и версии клиентов."
        if isinstance(error, OSError):
            return "Проверьте доступ к файлам и свободное место."
        return (
            safe_error(error)
            if isinstance(error, ValueError)
            else "Не удалось завершить операцию"
        )

    choices = {}
    boxes = {}
    for key, label in (
        ("codex", "Codex"),
        ("claude", "Claude Code"),
        ("gemini", "Gemini CLI"),
    ):
        choices[key] = tk.BooleanVar()
        boxes[key] = ttk.Checkbutton(panel, text=label, variable=choices[key])
        boxes[key].pack(anchor="w", pady=3)
    create = tk.BooleanVar(value=True)
    tools = tk.BooleanVar(value=False)
    tool_box = ttk.Checkbutton(panel, variable=tools)
    if intel:
        tool_box.pack(anchor="w", pady=4)
    link = ttk.Checkbutton(panel, variable=create)
    link.pack(anchor="w", pady=10)
    meter = ttk.Progressbar(panel, mode="indeterminate")
    meter.pack(fill="x", pady=8)
    status = tk.StringVar()
    ttk.Label(panel, textvariable=status, wraplength=450).pack(anchor="w", pady=6)
    controls = ttk.Frame(panel)
    controls.pack(fill="x")
    events = Queue()
    busy = False
    start_text = (
        "Обновить / восстановить" if (base / "market").exists() else "Установить"
    )

    def localize(*_):
        window.title("Agent Teamwork · " + tr("Установка"))
        description.configure(
            text=tr(
                "Панель и Python входят в комплект. Выберите клиенты для регистрации."
                if bundled
                else "Установка из исходников загрузит проверяемые зависимости с PyPI. Выберите клиенты для регистрации."
            )
        )
        link.configure(text=tr("Добавить панель в меню приложений"))
        tool_box.configure(
            text=tr("Разрешить установку недостающих инструментов сборки на Intel Mac")
        )
        start.configure(text=tr(start_text))
        rescan.configure(text=tr("Искать снова"))
        open_panel.configure(text=tr("Открыть панель"))
        remove.configure(text=tr("Удалить приложение…"))
        detect()

    def detect():
        available = scan()
        for key, found in available.items():
            if not found:
                choices[key].set(False)
            boxes[key].configure(state="normal" if found else "disabled")
        status.set(
            tr(
                "Найдено клиентов · {count} из {total}. Перед обновлением закройте панель."
            ).format(count=sum(available.values()), total=len(available))
        )

    def work(names, make_link, build_tools):
        try:
            install(
                names,
                lambda line: events.put(("progress", line)),
                create_shortcut=False,
                registered=lambda key: events.put(("registered", key)),
                **({"tools": True} if build_tools else {}),
            )
            if make_link:
                shortcut(base, platform.system())
        except Exception as exc:  # noqa: BLE001 - setup thread boundary
            events.put(("error", problem(exc)))
        else:
            events.put(("done", "Готово. Перезапустите выбранные клиенты."))

    def poll():
        nonlocal busy, start_text
        try:
            while True:
                event, value = events.get_nowait()
                if event == "registered":
                    choices[value].set(False)
                    continue
                status.set(tr(value))
                if event in ("error", "done", "removed"):
                    busy = False
                    meter.stop()
                    detect()
                    status.set(tr(value))
                    link.configure(state="normal")
                    language.configure(state="readonly")
                    tool_box.configure(state="normal")
                    rescan.configure(state="normal")
                    start_text = "Повторить" if event == "error" else "Восстановить"
                    start.configure(state="normal", text=tr(start_text))
                    installed = (base / "market/plugins/codex-pair/main.py").is_file()
                    remove.configure(
                        state="normal" if removal and installed else "disabled"
                    )
                    if event == "done":
                        open_panel.configure(state="normal")
                    elif event == "removed":
                        start_text = "Установить"
                        start.configure(text=tr(start_text))
                        open_panel.configure(state="disabled")
                    return
        except Empty:
            window.after(80, poll)

    def begin():
        nonlocal busy
        names = [key for key, flag in choices.items() if flag.get()]
        build_tools = bool(intel and tools.get())
        if build_tools and not messagebox.askyesno(
            "Intel Mac",
            tr(
                "Разрешить вызов Xcode Command Line Tools и Homebrew для установки Rust и OpenSSL 3?"
            ),
            default="no",
            parent=window,
        ):
            return
        if "gemini" in names and not messagebox.askyesno(
            "Gemini CLI",
            tr(
                "Установить локальное расширение Agent Teamwork и разрешить регистрацию его MCP-сервера в Gemini CLI?"
            ),
            default="no",
            parent=window,
        ):
            return
        busy = True
        for widget in (
            *boxes.values(),
            start,
            link,
            rescan,
            open_panel,
            remove,
            language,
            tool_box,
        ):
            widget.configure(state="disabled")
        meter.start()
        threading.Thread(target=work, args=(names, create.get(), build_tools)).start()
        poll()

    def uninstall():
        nonlocal busy
        keep = messagebox.askyesnocancel(
            tr("Локальные данные"),
            tr(
                "Сохранить профили, ключи, настройки и очередь для повторной установки?"
            ),
            default="yes",
            parent=window,
        )
        if keep is None:
            return
        try:
            preview, summary, execute = removal(
                not keep, english=language.current() == 1
            )
        except Exception as exc:  # noqa: BLE001 - prevent execution on incomplete plan
            messagebox.showerror(tr("Удаление"), tr(problem(exc)), parent=window)
            return
        if not messagebox.askyesno(
            tr("Подтвердите удаление"), summary, default="no", parent=window
        ):
            return
        busy = True
        for widget in (
            *boxes.values(),
            start,
            link,
            rescan,
            open_panel,
            remove,
            language,
            tool_box,
        ):
            widget.configure(state="disabled")
        meter.start()

        def run_removal():
            try:
                execute(preview, progress=lambda line: events.put(("progress", line)))
            except Exception as exc:  # noqa: BLE001 - setup thread boundary
                events.put(("error", problem(exc)))
            else:
                events.put(("removed", "Приложение удалено."))

        threading.Thread(target=run_removal).start()
        poll()

    def open_app():
        exe = interpreter(base, platform.system())
        if not exe.is_file():
            status.set(tr("Среда Python не найдена. Запустите восстановление."))
            return
        subprocess.Popen(
            [
                exe,
                "-IB",
                "-X",
                "utf8",
                base / "market/plugins/codex-pair/main.py",
                "desktop",
            ],
            cwd=base,
        )
        window.destroy()

    rescan = ttk.Button(controls, command=detect)
    rescan.pack(side="left")
    start = ttk.Button(
        controls,
        command=begin,
    )
    start.pack(side="left", padx=6)
    open_panel = ttk.Button(controls, command=open_app, state="disabled")
    open_panel.pack(side="right")
    remove = ttk.Button(panel, command=uninstall)
    if removal:
        remove.pack(side="bottom", anchor="w", pady=(14, 0))
        if not (base / "market/plugins/codex-pair/main.py").is_file():
            remove.configure(state="disabled")
    language.bind("<<ComboboxSelected>>", localize)
    localize()
    window.protocol(
        "WM_DELETE_WINDOW", lambda: window.bell() if busy else window.destroy()
    )
    window.mainloop()
