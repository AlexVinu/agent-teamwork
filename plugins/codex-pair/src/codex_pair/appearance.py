"""Desktop preferences and opt-in per-session tray controls. No startup integration."""

import json
import os
import tempfile
from pathlib import Path

from . import language
from .language import tr

PANEL_MIN = (800, 500)
PANEL_DEFAULT = (1120, 665)


def panel_size(window):
    """Fit the initial client area to both the screen and the window manager."""
    width, height = window.maxsize()
    return (
        max(PANEL_MIN[0], min(PANEL_DEFAULT[0], width, window.winfo_screenwidth())),
        max(PANEL_MIN[1], min(PANEL_DEFAULT[1], height, window.winfo_screenheight())),
    )


PALETTES = {
    "light": (
        "#f5f7fb",
        "#ffffff",
        "#17243b",
        "#53647d",
        "#d7dfea",
        "#3156cb",
        "#e6edff",
    ),
    "dark": (
        "#151d2b",
        "#1d283b",
        "#edf3ff",
        "#afbeda",
        "#384761",
        "#365cce",
        "#283c60",
    ),
}


def preferences(path):
    try:
        if path.is_file() and not path.is_symlink() and path.stat().st_size <= 256:
            data = json.loads(path.read_bytes())
            if (
                isinstance(data, dict)
                and data.get("language") in ("ru", "en")
                and data.get("theme") in ("light", "dark")
            ):
                return data["language"], data["theme"]
    except (OSError, ValueError):
        pass
    return "ru", "light"


def store_preferences(path, locale, theme):
    if locale not in ("ru", "en") or theme not in PALETTES or path.is_symlink():
        raise ValueError("Invalid preferences")
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp) / "preferences"
        staged.write_text(
            json.dumps({"language": locale, "theme": theme}), encoding="utf-8"
        )
        os.replace(staged, path)


def apply_theme(window, theme):
    from tkinter import ttk

    bg, surface, fg, muted, border, accent, hover = PALETTES[theme]
    style = ttk.Style(window)
    style.theme_use("clam")
    style.configure(
        ".",
        background=bg,
        foreground=fg,
        bordercolor=border,
        darkcolor=border,
        lightcolor=surface,
        troughcolor=bg,
        selectbackground=accent,
        selectforeground="#ffffff",
        fieldbackground=surface,
        focuscolor=accent,
        arrowcolor=fg,
    )
    window.configure(background=bg)
    for widget in ("Text", "Listbox", "Entry", "Toplevel", "Frame", "Menu"):
        for key, val in (
            ("background", surface),
            ("foreground", fg),
            ("insertBackground", fg),
            ("selectBackground", accent),
            ("selectForeground", "#ffffff"),
        ):
            window.option_add(f"*{widget}.{key}", val)
    for family in (
        "TButton",
        "TMenubutton",
        "TCombobox",
        "TEntry",
        "TRadiobutton",
        "TCheckbutton",
    ):
        style.map(
            family,
            foreground=[("disabled", muted), ("readonly", fg), ("active", fg)],
            background=[("pressed", hover), ("active", hover), ("disabled", bg)],
            fieldbackground=[("disabled", bg), ("readonly", surface)],
            arrowcolor=[("active", fg), ("disabled", muted)],
        )
    for name in ("TButton", "TMenubutton"):
        style.configure(name, padding=(9, 5), background=surface)
    style.configure(
        "Treeview", rowheight=27, background=surface, fieldbackground=surface
    )
    style.configure("Roster.Treeview", rowheight=30)
    style.configure("Treeview.Heading", padding=6, background=hover)
    style.map("Treeview.Heading", background=[("active", border)])
    style.map(
        "Treeview",
        background=[("selected", accent)],
        foreground=[("selected", "#ffffff")],
    )
    style.configure("TNotebook.Tab", padding=(15, 7))
    style.map(
        "TNotebook.Tab",
        background=[("selected", accent), ("active", hover)],
        foreground=[("selected", "#ffffff"), ("active", fg)],
    )
    style.map("TScrollbar", background=[("active", border), ("pressed", accent)])


def static_labels(parent):
    """Keep original captions only. Fields, member names and message text stay untouched."""
    from tkinter import ttk

    for w in parent.winfo_children():
        if (
            isinstance(w, (ttk.Button, ttk.Checkbutton, ttk.Label, ttk.Menubutton))
            and not str(w.cget("textvariable"))
            and str(w.cget("text")) in language.ENGLISH
        ):
            yield lambda s, w=w: w.configure(text=s), str(w.cget("text"))
        if isinstance(w, ttk.Notebook):
            for tab in w.tabs():
                yield lambda s, t=tab, w=w: w.tab(t, text=s), w.tab(tab, "text")
        if isinstance(w, ttk.Treeview):
            for col in ("#0", *w["columns"]):
                yield lambda s, c=col, w=w: w.heading(c, text=s), w.heading(col, "text")
        yield from static_labels(w)


def tray_image(window):
    import tkinter as tk

    # A small rendering of ui/teamwork.svg for Tk's native tray.
    icon = tk.PhotoImage(master=window, width=22, height=22)
    icon.put("#122c2e", to=(0, 0, 22, 22))
    for y in range(5, 17):
        offset = round(6 * (y - 5) / 11)
        for x in (10 - offset, 10 + offset):
            icon.put("#88efc1", to=(x, y, x + 2, y + 2))
    icon.put("#88efc1", to=(4, 16, 18, 18))
    for x, y in ((11, 5), (5, 17), (17, 17)):
        icon.put("#88efc1", to=(x - 3, y - 3, x + 3, y + 3))
        icon.put("#122c2e", to=(x - 1, y - 1, x + 1, y + 1))
    return icon


def active_count(workspace):
    exchanges = sum(
        1 for panel in list(workspace.panels.values())
        if panel.exchange and panel.exchange.alive()
    )
    return exchanges + sum(not job.done() for job in list(workspace.hub.tasks.values())) + sum(
        job.poll() is None
        for panel in list(workspace.panels.values())
        for job in list(panel.jobs.values())
    )


def inbox_ids(state):
    return {
        m["id"]
        for m in (state or {}).get("history", [])
        if m.get("side") == "in" and not m.get("redacted")
    }


class Appearance:
    def __init__(self, window, header, notice, workspace, stop, redraw, move, manage_codex):
        import tkinter as tk
        from tkinter import ttk

        self.window = window
        self.workspace = workspace
        self.stop = stop
        self.move = move
        self.manage_codex = manage_codex
        self.notice = notice
        self.redraw = redraw
        self.path = Path.home() / ".local/share/codex-teamwork/appearance.json"
        lang, theme = preferences(self.path)
        self.locale = tk.StringVar(window, value=lang)
        self.theme = tk.StringVar(window, value=theme)
        self.tray = tk.BooleanVar(window, value=False)
        self.alerts = tk.BooleanVar(window, value=False)
        self.icon = None
        self.commands = (window.register(self.show), window.register(self.popup))
        self.buttons = ttk.Menubutton(header, text="Настройки")
        self.buttons.pack(side="right", padx=8)
        self.menu = tk.Menu(self.buttons, tearoff=False)
        self.buttons.configure(menu=self.menu)
        self.tray_menu = tk.Menu(window, tearoff=False)
        self.captions = list(static_labels(window))
        self.apply(save=False)

    def apply(self, save=True):
        import tkinter as tk

        language.select(self.locale.get())
        apply_theme(self.window, self.theme.get())
        for setter, title in self.captions:
            setter(tr(title))
        self.menu.delete(0, tk.END)
        for key, title in (("ru", "Русский"), ("en", "English")):
            self.menu.add_radiobutton(
                label=title, variable=self.locale, value=key, command=self.apply
            )
        self.menu.add_separator()
        for key, title in (("light", tr("Светлая тема")), ("dark", tr("Тёмная тема"))):
            self.menu.add_radiobutton(
                label=title, variable=self.theme, value=key, command=self.apply
            )
        self.menu.add_separator()
        self.menu.add_checkbutton(
            label=tr("Значок в трее до выхода"), variable=self.tray, command=self.toggle
        )
        self.menu.add_checkbutton(
            label=tr("Уведомления для открытого проекта"),
            variable=self.alerts,
            command=self.allow_alerts,
        )
        self.menu.add_command(label=tr("Свернуть панель"), command=self.minimize)
        self.menu.add_command(label=tr("Автоответы Codex…"), command=self.manage_codex)
        self.menu.add_separator()
        for key, label in (
            ("export", "Перенести профиль…"),
            ("import", "Импортировать профиль…"),
            ("resume", "Отменить перенос…"),
        ):
            self.menu.add_command(
                label=tr(label), command=lambda mode=key: self.move(mode)
            )
        self.redraw()
        self.update()
        if save:
            try:
                store_preferences(self.path, self.locale.get(), self.theme.get())
            except (OSError, ValueError):
                self.notice.set(tr("Настройки действуют до выхода"))

    def allow_alerts(self):

        from . import ui_pages as pages
        if not self.alerts.get():
            return
        if not pages.askyesno(
            tr("Системные уведомления"),
            tr(
                "Включить значок и показывать число новых входящих в открытом проекте до выхода? Система может запросить разрешение."
            ),
            parent=self.window,
            default="no",
        ):
            self.alerts.set(False)
            return
        if not self.tray.get():
            self.tray.set(True)
            self.toggle()

    def toggle(self):
        import tkinter as tk

        if not self.tray.get():
            self.destroy()
            return
        try:
            self.icon = tray_image(self.window)
            self.window.tk.call(
                "tk",
                "systray",
                "create",
                "-image",
                str(self.icon),
                "-text",
                "Agent Teamwork",
                "-button1",
                self.commands[0],
                "-button3",
                self.commands[1],
            )
            self.update()
        except tk.TclError:
            self.icon = None
            self.tray.set(False)
            self.alerts.set(False)
            self.notice.set(tr("Трей недоступен. Панель останется в списке окон."))

    def status(self):
        return tr("Активных подключений") + " · " + str(active_count(self.workspace))

    def update(self, previous=None, state=None):
        import tkinter as tk

        if self.icon is None:
            return
        try:
            self.window.tk.call(
                "tk",
                "systray",
                "configure",
                "-text",
                "Agent Teamwork · " + self.status(),
            )
        except tk.TclError:
            self.destroy()
            self.show()
            return
        if not self.alerts.get() or not (previous and state):
            return
        if any(previous.get(k) != state.get(k) for k in ("project", "public_id")):
            return
        count = len(inbox_ids(state) - inbox_ids(previous))
        if count:
            try:
                self.window.tk.call(
                    "tk",
                    "sysnotify",
                    "Agent Teamwork",
                    tr("Новых входящих") + " · " + str(count),
                )
            except tk.TclError:
                self.alerts.set(False)
                self.notice.set(tr("Системные уведомления недоступны"))

    def show(self, *_):
        self.window.deiconify()
        self.window.lift()
        self.window.focus_set()

    def popup(self, *_):
        self.tray_menu.delete(0, "end")
        self.tray_menu.add_command(label=self.status(), state="disabled")
        self.tray_menu.add_command(label=tr("Открыть панель"), command=self.show)
        self.tray_menu.add_command(label=tr("Остановить все связи"), command=self.stop)
        self.tray_menu.tk_popup(*self.window.winfo_pointerxy())

    def minimize(self):
        # Keep a way back even when an X11 window manager hides tray icons.
        self.window.iconify()

    def destroy(self):
        import tkinter as tk

        if self.icon is not None:
            try:
                self.window.tk.call("tk", "systray", "destroy")
            except tk.TclError:
                pass
        self.tray.set(False)
        self.alerts.set(False)
        self.icon = None
