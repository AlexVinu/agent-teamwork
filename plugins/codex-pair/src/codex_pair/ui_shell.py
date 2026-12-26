"""Project switcher, welcome screen and section layout for the desktop panel."""

import tkinter as tk
from pathlib import Path
from tkinter import font, ttk

from . import appearance
from .language import tr

SECTIONS = (
    ("team", "Команда"), ("board", "Задания"), ("chat", "Чат"), ("files", "Файлы"),
    ("edits", "Git"), ("models", "Blender"), ("history", "История"), ("settings", "Настройки"),
)

# Simple line drawings at native size. Labels remain available with older Tk versions.
ICONS = {
    "new": "M3 10h14 M10 3v14",
    "join": "M8 6l2-2a4 4 0 0 1 6 6l-2 2 M12 14l-2 2a4 4 0 0 1-6-6l2-2 M7 13l6-6",
    "team": "M3 16v-2q0-3 4-3h2q4 0 4 3v2 M14 4q4 3 0 5 M15 11q3 0 3 4 M5 6a3 3 0 1 1 6 0a3 3 0 1 1 -6 0",
    "board": "M3 3h14v14h-14z M6 9l3 3l5 -5",
    "chat": "M2 3h16v11h-9l-5 3v-3h-2z M6 7h8 M6 10h5",
    "files": "M2 16V4h6l2 2h8v10z M2 9h16",
    "edits": "M5 7v6 M5 13q10 0 10 -6 M3 5a2 2 0 1 1 4 0a2 2 0 1 1 -4 0 M3 15a2 2 0 1 1 4 0a2 2 0 1 1 -4 0 M13 5a2 2 0 1 1 4 0a2 2 0 1 1 -4 0",
    "models": "M2.5 6L10 2l7.5 4v8L10 18l-7.5 -4z M3 6l7 4l7 -4 M10 10v8",
    "history": "M2 8a8 8 0 1 1 1 6 M2 3v5h5 M10 5v5l3 2",
    "settings": "M3 6h3 M10 6h7 M3 14h7 M14 14h3 M6 4h4v4h-4z M10 12h4v4h-4z",
}


def icon(parent, glyph, color):
    if tk.TkVersion < 9:
        return ""
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20" viewBox="0 0 20 20">'
           f'<path d="{ICONS[glyph]}" stroke="{color}" stroke-width="1.6" stroke-linecap="round" '
           'stroke-linejoin="round" fill="none"/></svg>')
    try:
        return tk.PhotoImage(master=parent, data=svg, format="svg")
    except tk.TclError:
        return ""


def styles(window, theme):
    bg, surface, fg, muted, border, accent, hover = appearance.PALETTES[theme]
    style = ttk.Style(window)
    family = font.nametofont("TkDefaultFont", root=window).actual("family")
    size = abs(font.nametofont("TkDefaultFont", root=window).actual("size"))
    size = min(14, max(10, size))
    style.configure("TButton", width=-1, padding=(12, 7), anchor="center")
    style.configure("TMenubutton", width=-1, padding=(10, 7))
    style.configure("TEntry", padding=(7, 6))
    style.configure("TCombobox", padding=(6, 5))
    style.configure("Surface.TFrame", background=surface)
    style.configure("Surface.TLabel", background=surface)
    style.configure("Heading.TLabel", background=surface, font=(family, size + 2, "bold"))
    style.configure("Title.TLabel", font=(family, size + 10, "bold"))
    style.configure("Section.TLabel", font=(family, size + 6, "bold"))
    style.configure("Strong.TLabel", font=(family, size, "bold"))
    style.configure("CardTitle.TLabel", font=(family, size + 2, "bold"), background=surface)
    style.configure("Muted.TLabel", foreground=muted)
    style.configure("Soft.TLabel", foreground=muted, background=surface)
    style.configure("Warning.TLabel", foreground="#b92a27" if theme == "light" else "#ffb2af")
    style.configure("Highlight.TLabel", background=hover, foreground=fg, padding=(12, 7))
    style.configure("Treeview", rowheight=34)
    style.configure("Roster.Treeview", rowheight=36)
    style.configure("Treeview.Heading", padding=(9, 8), background=surface, foreground=muted)
    style.configure("Recent.Treeview", rowheight=42, borderwidth=0)
    for name in ("Primary", "Quiet", "Nav", "Current", "Online"):
        primary, active = name == "Primary", name == "Current"
        nav = name in ("Nav", "Current")
        ink = "#ffffff" if primary else fg if not active else ("#254ccb" if theme == "light" else "#c6d7ff")
        fill = accent if primary else hover if active else surface if nav else bg
        if name == "Online":
            ink, fill = ("#08614e", "#d9f4ed") if theme == "light" else ("#91f3d9", "#163d39")
        hot = "#2348b4" if primary else hover
        kind = name + ".TButton"
        style.configure(kind, background=fill, foreground=ink, borderwidth=0, relief="flat",
                        bordercolor=fill, lightcolor=fill, darkcolor=fill,
                        anchor="w" if nav else "center", padding=(13, 9) if nav or primary else (9, 6),
                        font=(family, size, "bold" if active or primary else "normal"))
        style.map(kind, foreground=[("disabled", muted), ("active", ink)],
                  background=[("disabled", bg), ("pressed", hot), ("active", hot)],
                  bordercolor=[("active", hot)], lightcolor=[("active", hot)], darkcolor=[("active", hot)])
    style.configure("Card.TFrame", background=surface, borderwidth=1, relief="solid", bordercolor=border)
    style.configure("Join.TButton", font=(family, size, "bold"), padding=(13, 8),
                    background=hover, foreground=fg, bordercolor=hover, lightcolor=hover, darkcolor=hover)
    style.map("Join.TButton", background=[("active", border)])


class Flow(ttk.Frame):
    """Wrap actions onto another line before Tk can truncate a button."""

    def __init__(self, parent, **options):
        super().__init__(parent, **options)
        self.items = []
        self.pending = False
        self.bind("<Configure>", self.schedule)
        self.bind("<Map>", self.schedule)

    def add(self, widget):
        self.items.append(widget)
        widget.visible = True
        self.schedule()
        return widget

    def show(self, widget, active):
        if active != widget.visible:
            widget.visible = active
            self.schedule()

    def schedule(self, _event=None):
        if not self.pending:
            self.pending = True
            self.after_idle(self.arrange)

    def arrange(self):
        self.pending = False
        width = self.winfo_width()
        if width <= 1:
            return
        x = y = tallest = 0
        for item in self.items:
            if not item.visible:
                item.place_forget()
                continue
            w, h = item.winfo_reqwidth(), item.winfo_reqheight()
            if x and x + w > width:
                y += tallest + 6
                x = tallest = 0
            item.place(x=x, y=y, width=min(width, w), height=h)
            x += w + 6
            tallest = max(tallest, h)
        height = max(1, y + tallest)
        if int(self["height"]) != height:
            self.configure(height=height)


def button(bar, text, command, *, primary=False):
    style = "Primary.TButton" if primary else "TButton"
    widget = ttk.Button(bar, text=text, command=command, style=style)
    if isinstance(bar, Flow):
        return bar.add(widget)
    widget.pack(side="left", padx=(0, 7))
    return widget


def flow(parent):
    bar = Flow(parent)
    bar.pack(fill="x", pady=(0, 8))
    return bar


class Shell:
    def __init__(self, nav, identity, connection, notice, choose, recent, connect, network):
        self.window = nav.window
        nav.shell = self
        self.choose, self.recent, self.connect = choose, recent, connect
        self.selected = "team"
        self.in_project = False
        self.state = None
        self.folders = ()
        self.header = ttk.Frame(nav.main, style="Surface.TFrame", padding=(18, 10))
        self.header.pack(fill="x")
        self.mark = tk.Canvas(self.header, width=30, height=30, borderwidth=0, highlightthickness=0)
        self.mark.pack(side="left", padx=(0, 9))
        self.brand = ttk.Label(self.header, text="Agent Teamwork", style="Heading.TLabel")
        self.brand.pack(side="left", padx=(0, 14))
        self.projects = ttk.Menubutton(self.header, width=19)
        self.project_menu = tk.Menu(self.projects, tearoff=False)
        self.projects.configure(menu=self.project_menu)
        self.profile = ttk.Menubutton(self.header, textvariable=identity)
        self.providers = tk.Menu(self.profile, tearoff=False)
        self.profile.configure(menu=self.providers)
        self.connection = ttk.Button(self.header, textvariable=connection, command=network, style="Quiet.TButton")
        for item in (self.header, self.profile, self.connection, self.projects):
            item.bind("<Configure>", self.schedule_header, add="+")
        self.pending_header = None
        ttk.Separator(nav.main).pack(fill="x")
        self.status = ttk.Label(nav.main, textvariable=notice, style="Muted.TLabel", padding=(18, 7))
        self.status.pack(side="bottom", fill="x")
        self.status.bind("<Configure>", lambda e: self.status.configure(wraplength=max(400, e.width - 40)))
        self.landing = ttk.Frame(nav.main)
        self.landing.pack(fill="both", expand=True)
        self.landing.columnconfigure(0, weight=1)
        self.landing.rowconfigure(0, weight=1)
        self.content = ttk.Frame(self.landing)
        self.content.grid(row=0, column=0, sticky="nsew", padx=48, pady=(28, 4))
        self.content.columnconfigure(0, weight=1)
        self.content.rowconfigure(4, weight=1)
        ttk.Label(self.content, text=tr("Рабочие проекты"), style="Title.TLabel").grid(row=0, sticky="w")
        self.hint = ttk.Label(self.content, style="Muted.TLabel", wraplength=670)
        self.hint.grid(row=1, sticky="w", pady=(5, 18))
        self.cta = ttk.Frame(self.content)
        self.cta.grid(row=2, sticky="ew")
        self.cta.columnconfigure((0, 1), weight=1, uniform="options")
        self.shortcuts = {}
        self.cards = []
        for col, (name, action, intro, caption, mode) in enumerate((
            ("new", "Создать проект", "Я собираю команду", "Выберите папку и пригласите участников.", "project"),
            ("join", "Присоединиться по ссылке", "У меня есть приглашение", "Выберите папку и проверьте условия.", "member"),
        )):
            card = ttk.Frame(self.cta, style="Card.TFrame", padding=(20, 17))
            self.cards.append(card)
            card.grid(row=0, column=col, sticky="nsew", padx=(0, 8) if not col else (8, 0))
            ttk.Label(card, text=tr(intro), style="CardTitle.TLabel").pack(anchor="w")
            ttk.Label(card, text=tr(caption), style="Soft.TLabel", wraplength=304).pack(anchor="w", pady=(3, 14))
            control = ttk.Button(card, text=tr(action), style="Join.TButton" if col else "Primary.TButton",
                                 compound="left", command=lambda m=mode: choose(m))
            control.pack(side="bottom", fill="x")
            self.shortcuts[name] = control
        recent_bar = ttk.Frame(self.content)
        recent_bar.grid(row=3, sticky="ew", pady=(18, 9))
        ttk.Label(recent_bar, text=tr("Недавние проекты"), style="Strong.TLabel").pack(side="left")
        ttk.Button(recent_bar, text=tr("Открыть проект…"), command=lambda: choose("existing")).pack(side="right")
        self.listframe = ttk.Frame(self.content, style="Card.TFrame", padding=1)
        self.listframe.grid(row=4, sticky="nsew")
        self.recent_list = ttk.Treeview(self.listframe, columns=("name", "path"), show="", height=3,
                                        selectmode="browse", style="Recent.Treeview")
        self.recent_list.column("name", width=204, minwidth=140, stretch=False)
        self.recent_list.column("path", width=260, minwidth=120)
        self.recent_list.bind("<ButtonRelease-1>", self.open_recent)
        self.recent_list.bind("<Return>", self.open_recent)
        self.scroll = ttk.Scrollbar(self.listframe, command=self.recent_list.yview)
        self.recent_list.configure(yscrollcommand=self.scroll.set)
        self.empty = ttk.Label(self.listframe, style="Soft.TLabel", justify="center", anchor="center",
                               compound="top", padding=8)
        self.landing.bind("<Configure>", self.resize)

        self.workspace = ttk.Frame(nav.main)
        self.sidebar = ttk.Frame(self.workspace, style="Surface.TFrame", padding=(10, 12))
        self.sidebar.pack(side="left", fill="y")
        self.navbuttons = {}
        self.icons = {}
        for key, name in SECTIONS:
            widget = ttk.Button(self.sidebar, text=tr(name), width=14, style="Nav.TButton",
                                command=lambda key=key: self.select(key), compound="left")
            widget.pack(fill="x", pady=1)
            self.navbuttons[key] = widget
        self.body = ttk.Frame(self.workspace, padding=(18, 12, 18, 4))
        self.body.pack(fill="both", expand=True)
        self.section = ttk.Label(self.body, style="Section.TLabel")
        self.section.pack(fill="x", pady=(0, 10))
        self.panes = {k: ttk.Frame(self.body) for k, _ in SECTIONS}
        self.panes["team"].pack(fill="both", expand=True)
        self.workspace.bind("<Configure>", self.resize)

    def schedule_header(self, _event=None):
        if self.pending_header is None:
            self.pending_header = self.window.after_idle(self.fit_header)

    def fit_header(self):
        self.pending_header = None
        if not self.in_project:
            return
        # Measure the actual platform font and menu arrows. The logo remains
        # beside the project selector when the full wordmark does not fit.
        required = 2 * 18
        for widget in self.header.pack_slaves():
            if widget is self.brand:
                continue
            gap = widget.pack_info()["padx"]
            pad = gap if isinstance(gap, tuple) else str(gap).split()
            required += widget.winfo_reqwidth() + int(pad[0]) + int(pad[-1])
        remaining = self.header.winfo_width() - required
        # A project name can be shortened. Never shorten the connection state.
        current = int(self.projects.cget("width"))
        cell = max(1, font.nametofont("TkDefaultFont", root=self.window).measure("0"))
        target = 14 if self.header.winfo_width() < 920 else 19
        width = min(target, max(6, current + remaining // cell))
        if width != current:
            self.projects.configure(width=width)
            self.project_title()
            remaining -= (width - current) * cell
        if remaining < self.brand.winfo_reqwidth() + 14:
            self.brand.pack_forget()
        elif not self.brand.winfo_manager():
            self.brand.pack(side="left", padx=(0, 14), before=self.projects)

    def resize(self, event):
        if event.widget is self.landing:
            x = max(16, (event.width - 900) // 2)
            small = event.height < 500
            self.content.grid_configure(padx=x, pady=(14 if small else 44, 8 if small else 28))
            for card in self.cards:
                card.configure(padding=(8, 11) if small else (22, 21))
        elif event.widget is self.workspace:
            small = event.height < 500 or event.width < 920
            self.brand.configure(text="Teamwork" if small else "Agent Teamwork")
            self.schedule_header()
            self.sidebar.configure(padding=(6, 8) if small else (10, 12))
            for btn in self.navbuttons.values():
                btn.configure(width=12 if small else 14, padding=(8, 6) if small else (12, 9))
            self.body.configure(padding=(12, 9, 12, 4) if small else (20, 16, 20, 4))
            # The selected section is also named and highlighted in the sidebar.
            if event.height < 20 * font.nametofont("TkDefaultFont", root=self.window).metrics("linespace"):
                self.section.pack_forget()
            elif not self.section.winfo_manager():
                self.section.pack(fill="x", pady=(0, 10), before=self.panes[self.selected])

    def apply(self, theme, model, chats):
        styles(self.window, theme)
        _, surface, fg, muted, _, accent, _ = appearance.PALETTES[theme]
        self.mark.configure(background=surface)
        self.mark.delete("all")
        self.mark.create_polygon(2, 8, 15, 1, 28, 8, 15, 15, fill=accent)
        self.mark.create_polygon(2, 12, 15, 19, 28, 12, 28, 20, 15, 28, 2, 20, fill=accent)
        self.icons = {key: icon(self.window, key, fg) for key, _ in SECTIONS}
        self.icons.update(new=icon(self.window, "new", "#ffffff"), join=icon(self.window, "join", fg),
                          empty=icon(self.window, "files", muted))
        self.empty.configure(image=self.icons["empty"])
        for key, btn in self.shortcuts.items():
            btn.configure(image=self.icons[key])
        for key, btn in self.navbuttons.items():
            btn.configure(image=self.icons[key])
        self.providers.delete(0, "end")
        for provider in ("codex", "claude", "gemini"):
            self.providers.add_command(label=provider.title(), command=lambda p=provider: self.connect(p))
        self.providers.add_separator()
        self.providers.add_command(label=tr("Локальная"), command=model)
        self.providers.add_command(label=tr("Чаты…"), command=chats)
        for pane in self.panes.values():
            for child in pane.winfo_children():
                if isinstance(child, Flow):
                    child.schedule()
        self.highlight()
        self.schedule_header()

    def highlight(self):
        for key, label in SECTIONS:
            active = self.selected == key
            btn = self.navbuttons[key]
            btn.configure(style="Current.TButton" if active else "Nav.TButton")
            if active:
                self.section.configure(text=tr(label))

    def select(self, key):
        self.panes[self.selected].pack_forget()
        self.selected = key
        self.panes[key].pack(fill="both", expand=True)
        self.highlight()

    def open_recent(self, event):
        if event.type == tk.EventType.ButtonRelease:
            item = self.recent_list.identify_row(event.y)
        else:
            item = self.recent_list.focus()
        if item and item.isdigit() and int(item) < len(self.folders):
            self.recent(self.folders[int(item)])

    def home(self):
        self.in_project = False
        self.brand.configure(text="Agent Teamwork")
        if not self.brand.winfo_manager():
            self.brand.pack(side="left", padx=(0, 14))
        self.workspace.pack_forget()
        self.projects.pack_forget()
        self.connection.pack_forget()
        self.landing.pack(fill="both", expand=True)

    def show(self, key="team"):
        self.landing.pack_forget()
        self.projects.pack(side="left")
        self.connection.pack(side="left", padx=8, fill="x", expand=True)
        self.workspace.pack(fill="both", expand=True)
        self.in_project = True
        self.brand.configure(text="Teamwork" if self.header.winfo_width() < 920 else "Agent Teamwork")
        self.schedule_header()
        self.select(key)

    def project_title(self):
        if self.state:
            project = self.state.get("invite", {}).get("project") or {}
            name = project.get("title") or Path(self.state["project"]).name
            limit = int(self.projects.cget("width"))
            self.projects.configure(text=name if len(name) <= limit else name[:limit - 1] + "…")

    def refresh(self, state, folders, connected):
        self.state = state
        self.hint.configure(text=tr("Выберите папку или откройте недавний проект. Связь запускается отдельно.")
                            if connected else tr("Для начала проверим вход в Codex. Другой профиль можно выбрать вверху."))
        self.empty.configure(text=tr("Открытые проекты появятся здесь.") if connected
                             else tr("Выберите профиль вверху, чтобы увидеть его проекты."))
        if self.folders != tuple(folders) or not folders:
            self.folders = tuple(folders)
            self.recent_list.delete(*self.recent_list.get_children())
            for index, path in enumerate(folders):
                self.recent_list.insert("", "end", iid=str(index), values=(Path(path).name, str(path)))
            if folders:
                self.empty.pack_forget()
                self.scroll.pack(side="right", fill="y")
                self.recent_list.pack(fill="both", expand=True)
            else:
                self.scroll.pack_forget()
                self.recent_list.pack_forget()
                self.empty.pack(fill="both", expand=True)
        self.project_menu.delete(0, "end")
        self.project_menu.add_command(label=tr("Все проекты"), command=self.home)
        self.project_menu.add_command(label=tr("Открыть проект…"), command=lambda: self.choose("existing"))
        if self.folders:
            self.project_menu.add_separator()
            for path in self.folders:
                self.project_menu.add_command(label=path, command=lambda p=path: self.recent(p))
        if state:
            self.project_title()
            self.schedule_header()
        else:
            self.home()
