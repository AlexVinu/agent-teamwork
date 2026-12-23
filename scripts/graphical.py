"""Offline desktop setup and per-user shortcuts for bundled distributions."""

import os
import platform
import plistlib
import subprocess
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


def mac_app(parent, setup=False):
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
    write_once(
        contents / "MacOS/Teamwork",
        f'#!/bin/sh\nset -eu\ncd "{base}"\nexec ./runtime/bin/python -IB -X utf8 {args}\n'.encode(),
        True,
    )
    return contents / "Resources/teamwork"


def shortcut(base, system, *, remove=False):
    home = Path.home()
    if system == "Darwin":
        mac_app(home / "Applications")
    elif system == "Windows":
        script = """
        $ErrorActionPreference = 'Stop'
        $dir = [Environment]::GetFolderPath('Programs')
        $path = Join-Path $dir 'Agent Teamwork.lnk'
        $link = (New-Object -ComObject WScript.Shell).CreateShortcut($path)
        if ((Test-Path -LiteralPath $path) -and ($link.TargetPath -ne $env:PAIR_GUI -or $link.Arguments -ne $env:PAIR_ARGS)) {throw 'Shortcut exists'}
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
                os.environ,
                PAIR_ROOT=str(base),
                PAIR_REMOVE="1" if remove else "0",
                PAIR_GUI=str(base / "runtime/pythonw.exe"),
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
        if (path.is_file() and not path.is_symlink() and path.stat().st_nlink == 1
                and path.resolve().is_relative_to(home.resolve()) and path.read_bytes() == wanted):
            path.unlink()

    if system == "Darwin":
        app = home / "Applications/Agent Teamwork.app"
        if app.is_dir() and not app.is_symlink():
            with tempfile.TemporaryDirectory() as tmp:
                mac_app(Path(tmp))
                expected = Path(tmp) / app.name
                names = ["Contents/Info.plist", "Contents/MacOS/Teamwork"]
                if all((app / name).is_file() and not (app / name).is_symlink()
                       and (app / name).resolve().is_relative_to(app)
                       and (app / name).read_bytes() == (expected / name).read_bytes() for name in names):
                    for name in names:
                        exact(app / name, (expected / name).read_bytes())
                    for folder in (app / "Contents/MacOS", app / "Contents", app):
                        if not any(folder.iterdir()):
                            folder.rmdir()
        for mode in ("ui", "desktop"):
            exact(home / "Applications/Agent Teamwork.command",
                  f'#!/bin/sh\nexec "$HOME/.local/share/codex-teamwork/pair" {mode}\n'.encode())
    elif system == "Windows":
        shortcut(base, system, remove=True)
        exact(home / "AppData/Roaming/Microsoft/Windows/Start Menu/Programs/Agent Teamwork.cmd",
              b'@echo off\r\ncall "%USERPROFILE%\\.local\\share\\codex-teamwork\\Teamwork.cmd"\r\n')
    else:
        entries = home / ".local/share/applications"
        for name, mode, terminal, icon in (
            ("agent-teamwork-panel", "desktop", "false", ""),
            ("agent-teamwork", "desktop", "false", "Icon=utilities-terminal\n"),
            ("agent-teamwork", "ui", "true", "Icon=utilities-terminal\n"),
        ):
            exact(entries / (name + ".desktop"), (
                f"[Desktop Entry]\nType=Application\nName=Agent Teamwork\nTerminal={terminal}\n"
                f'Exec="{base}/pair" {mode}\n{icon}Categories=Development;\n'
            ).encode())


def launch(install, scan, base, removal=None):
    import tkinter as tk
    from tkinter import messagebox, ttk

    window = tk.Tk()
    window.title("Agent Teamwork · Установка")
    window.minsize(540, 398)
    panel = ttk.Frame(window, padding=26)
    panel.pack(fill="both", expand=True)
    ttk.Label(panel, text="Agent Teamwork", font=("Helvetica", 22, "bold")).pack(
        anchor="w"
    )
    ttk.Label(
        panel,
        text="Панель и Python входят в комплект. Выберите клиенты для регистрации.",
        wraplength=460,
    ).pack(anchor="w", pady=12)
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
    link = ttk.Checkbutton(
        panel, text="Добавить панель в меню приложений", variable=create
    )
    link.pack(anchor="w", pady=10)
    meter = ttk.Progressbar(panel, mode="indeterminate")
    meter.pack(fill="x", pady=8)
    status = tk.StringVar()
    ttk.Label(panel, textvariable=status, wraplength=450).pack(anchor="w", pady=6)
    controls = ttk.Frame(panel)
    controls.pack(fill="x")
    events = Queue()
    busy = False

    def detect():
        available = scan()
        for key, found in available.items():
            if not found:
                choices[key].set(False)
            boxes[key].configure(state="normal" if found else "disabled")
        status.set(
            f"Найдено клиентов · {sum(available.values())} из {len(available)}. Недоступные отмечены серым. Перед обновлением закройте панель."
        )

    def work(names, make_link):
        try:
            install(
                names,
                lambda line: events.put(("progress", line)),
                create_shortcut=False,
                registered=lambda key: events.put(("registered", key)),
            )
            if make_link:
                shortcut(base, platform.system())
        except Exception as exc:  # noqa: BLE001 - setup thread boundary
            events.put(("error", str(exc)))
        else:
            events.put(("done", "Готово. Перезапустите выбранные клиенты."))

    def poll():
        nonlocal busy
        try:
            while True:
                event, value = events.get_nowait()
                if event == "registered":
                    choices[value].set(False)
                    continue
                status.set(value)
                if event in ("error", "done", "removed"):
                    busy = False
                    meter.stop()
                    detect()
                    status.set(value)
                    link.configure(state="normal")
                    rescan.configure(state="normal")
                    start.configure(
                        state="normal",
                        text="Повторить" if event == "error" else "Восстановить",
                    )
                    installed = (base / "market/plugins/codex-pair/main.py").is_file()
                    remove.configure(state="normal" if removal and installed else "disabled")
                    if event == "done":
                        open_panel.configure(state="normal")
                    elif event == "removed":
                        start.configure(text="Установить")
                        open_panel.configure(state="disabled")
                    return
        except Empty:
            window.after(80, poll)

    def begin():
        nonlocal busy
        names = [key for key, flag in choices.items() if flag.get()]
        if "gemini" in names and not messagebox.askyesno(
            "Gemini CLI",
            "Установить локальное расширение Agent Teamwork и разрешить регистрацию его MCP-сервера в Gemini CLI?",
        ):
            return
        busy = True
        for widget in (*boxes.values(), start, link, rescan, open_panel, remove):
            widget.configure(state="disabled")
        meter.start()
        threading.Thread(target=work, args=(names, create.get())).start()
        poll()

    def uninstall():
        nonlocal busy
        keep = messagebox.askyesnocancel(
            "Локальные данные", "Сохранить профили, ключи, настройки и очередь для повторной установки?",
            default="yes", parent=window,
        )
        if keep is None:
            return
        try:
            preview, summary, execute = removal(not keep)
        except Exception as exc:  # noqa: BLE001 - prevent execution on incomplete plan
            messagebox.showerror("Удаление", str(exc), parent=window)
            return
        if not messagebox.askyesno("Подтвердите удаление", summary, default="no", parent=window):
            return
        busy = True
        for widget in (*boxes.values(), start, link, rescan, open_panel, remove):
            widget.configure(state="disabled")
        meter.start()

        def run_removal():
            try:
                execute(preview, progress=lambda line: events.put(("progress", line)))
            except Exception as exc:  # noqa: BLE001 - setup thread boundary
                events.put(("error", str(exc)))
            else:
                events.put(("removed", "Приложение удалено."))

        threading.Thread(target=run_removal).start()
        poll()

    def open_app():
        exe = base / (
            "runtime/pythonw.exe" if os.name == "nt" else "runtime/bin/python"
        )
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

    rescan = ttk.Button(controls, text="Искать снова", command=detect)
    rescan.pack(side="left")
    start = ttk.Button(
        controls,
        text="Обновить / восстановить" if (base / "market").exists() else "Установить",
        command=begin,
    )
    start.pack(side="left", padx=6)
    open_panel = ttk.Button(
        controls, text="Открыть панель", command=open_app, state="disabled"
    )
    open_panel.pack(side="right")
    remove = ttk.Button(panel, text="Удалить приложение…", command=uninstall)
    if removal:
        remove.pack(side="bottom", anchor="w", pady=(14, 0))
        if not (base / "market/plugins/codex-pair/main.py").is_file():
            remove.configure(state="disabled")
    detect()
    window.protocol(
        "WM_DELETE_WINDOW", lambda: window.bell() if busy else window.destroy()
    )
    window.mainloop()
