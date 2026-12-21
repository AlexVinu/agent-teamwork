"""Run directly with the bundled interpreter and a graphical session."""

import sys
import tempfile
import tkinter as tk
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(root / "scripts"), str(root / "plugins/codex-pair/src")]
import graphical
from codex_pair import desktop

original = tk.Tk.mainloop


def widgets(parent):
    for child in parent.winfo_children():
        yield child
        yield from widgets(child)


def exercise(window):
    errors = []
    completed = []

    def step():
        controls = [w for w in widgets(window) if w.winfo_class() == "TButton"]
        if window.title() == "Agent Teamwork":
            assert any(w.cget("text") == "Создать команду" for w in controls)
            completed.append("panel")
            window.tk.call(window.protocol("WM_DELETE_WINDOW"))
            return
        start = next(w for w in controls if w.cget("text") == "Установить")
        if not completed:
            # Keep CI isolated from the real user menu.
            next(
                w
                for w in widgets(window)
                if w.winfo_class() == "TCheckbutton" and "меню" in w.cget("text")
            ).invoke()
            completed.append("started")
            start.invoke()
        if any(
            w.cget("text") == "Открыть панель" and not w.instate(["disabled"])
            for w in controls
        ):
            completed.append("setup")
            window.destroy()
        else:
            window.after(50, step)

    def fail(_kind, error, _trace):
        errors.append(error)
        window.destroy()

    window.report_callback_exception = fail
    window.after(100, step)
    window.after(10000, lambda: fail(None, TimeoutError(), None))
    original(window)
    if errors:
        raise errors[0]
    assert completed in (["panel"], ["started", "setup"])


def install(names, report, *, create_shortcut, registered):
    assert names == [] and not create_shortcut
    report("OK")


with (
    tempfile.TemporaryDirectory() as home,
    patch.object(tk.Tk, "mainloop", exercise),
    patch("webbrowser.open", side_effect=AssertionError),
    patch("graphical.shortcut", side_effect=AssertionError),
):
    graphical.launch(
        install, lambda: {"codex": False, "claude": True, "gemini": False}, Path(home)
    )
    desktop.launch()
