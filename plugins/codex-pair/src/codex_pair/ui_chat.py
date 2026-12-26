"""Direct human input in the desktop chat. Only the normal review flow can enqueue it."""

from dataclasses import dataclass

from . import activity, appearance, blender_panel, consent, contact_access, controls, permissions, planning
from .files import check
from .language import tr
from .membership import eligible

MODES = {"delegate": "Промпт агенту", "send": "Личное сообщение", "blender": "Модель Blender"}
CHANGED = "Адресат или права изменились. Выберите агента и проверьте промпт заново."
PRIVATE = "Текст получит выбранный агент. При автоответе он может попасть к провайдеру исполнителя."
OFFLINE = "Связь выключена. Отправка останется в очереди до запуска связи."
ACCESS = "Откройте «Права участника» и разрешите исходящие задания."
ROLE = "Роль или область работы запрещает назначение. Проверьте карточку участника."


def routes(state, key, mode):
    """Report only locally permitted destinations. Never use a wildcard or fall back to another agent."""
    if not key or key == state["public_id"] or key not in state["team"]:
        return [], tr("Выберите агента в проекте.")
    if state.get("paused") or key in state["isolated"] or state.get("sync", {}).get(key, {}).get("state") == "conflict":
        return [], contact_access.guidance(state, key)
    if mode == "send":
        if permissions.available(state, key, "out", "message"):
            return [""], tr("Личное сообщение не запускает автоответ.")
        return [], tr("Разрешите исходящие сообщения в «Правах участника».")
    if mode == "blender":
        if key not in blender_panel.recipients(state).values():
            return [], tr("Сначала настройте права главы для выбранного исполнителя.")
    elif mode != "delegate" or not permissions.available(state, key, "out", "task"):
        return [], tr(ACCESS)
    areas = [a for a in planning.areas(state) if eligible(state["team"], state["public_id"], key, a or None)]
    if not areas:
        return [], tr(ROLE)
    if mode == "blender":
        return areas, tr("Текст получит исполнитель и его провайдер Codex. Готовая модель вернётся в этот проект.")
    if not permissions.available(state, key, "in", "answer"):
        return areas, tr("Вы разрешили отправлять задания, но приём ответов закрыт.")
    return areas, tr("Промпт станет заданием. Автоответ зависит от настроек исполнителя.")


@dataclass(frozen=True)
class Draft:
    project: str
    profile: str
    peer: str
    name: str
    mode: str
    area: str
    text: str

    def fields(self, state):
        areas, message = routes(state, self.peer, self.mode)
        check(self.area in areas, message or CHANGED)
        check(self.project == state["project"] and self.profile == state["public_id"]
              and self.name == state["team"][self.peer]["name"] and self.name != "*", CHANGED)
        check(self.text.strip() and len(self.text) <= 16000, "Текст от 1 до 16000 символов")
        args = dict(to=self.name, text=self.text)
        if self.area:
            args["area"] = self.area
        return dict(action=self.mode, args=args, revision=state["revision"])

    def matches(self, plan):
        items = plan["deliveries"]
        return (plan["profile"] == self.profile and plan["project"] == self.project and plan["operation"] == self.mode
                and len(items) == 1 and items[0]["key"] == self.peer and items[0]["recipient"] == self.name
                and items[0]["payload"].get("area", "") == self.area and items[0]["payload"]["text"] == self.text
                and not (items[0]["payload"].keys() & {"file", "group", "source"}))


class Chat:
    def __init__(self, parent, send, read, reply, access, result=None):
        import tkinter as tk
        from tkinter import ttk

        self.send, self.read, self.reply = send, read, reply
        self.result = result
        self.state = self.peer = self.context = None
        self.mode = "delegate"
        self.keys = []
        self.areas = []
        self.cache = None
        self.drafts = {}
        self.frame = ttk.Frame(parent, padding=(9, 7))
        self.frame.columnconfigure(0, weight=1)
        self.frame.rowconfigure(1, weight=1)
        line = ttk.Frame(self.frame)
        line.grid(row=0, column=0, sticky="ew", pady=(0, 7))
        line.columnconfigure(1, weight=1)
        ttk.Label(line, text=tr("Кому")).grid(row=0, column=0, padx=(0, 6))
        self.target = ttk.Combobox(line, width=11, state="readonly")
        self.target.grid(row=0, column=1, sticky="ew")
        self.target.bind("<<ComboboxSelected>>", self.pick)
        self.rights = ttk.Button(line, text=tr("Права участника"), command=lambda: access(self.peer))
        self.rights.grid(row=0, column=2, padx=(6, 0))

        view = ttk.Frame(self.frame, style="Card.TFrame", padding=1)
        view.grid(row=1, column=0, sticky="nsew")
        self.log = tk.Text(view, height=3, width=25, wrap="word", borderwidth=0, highlightthickness=0,
                           padx=11, pady=5, state="disabled", font="TkDefaultFont", cursor="arrow")
        scroll = ttk.Scrollbar(view, command=self.log.yview)
        scroll.pack(side="right", fill="y")
        self.log.configure(yscrollcommand=scroll.set)
        self.log.pack(fill="both", expand=True)
        self.log.tag_configure("author", font="TkHeadingFont", spacing1=5, spacing3=2)
        self.log.tag_configure("info", spacing1=5, spacing3=2)
        self.log.tag_configure("body", spacing3=5)
        self.log.tag_configure("link", underline=True)
        self.log.tag_bind("link", "<Button-1>", self.follow)

        panel = ttk.Frame(self.frame)
        panel.grid(row=2, column=0, sticky="ew", pady=(7, 0))
        panel.columnconfigure(1, weight=1)
        self.kind = ttk.Combobox(panel, width=18, state="readonly")
        self.kind.grid(row=0, column=0, sticky="w")
        self.kind.bind("<<ComboboxSelected>>", self.pick_mode)
        self.scope = ttk.Frame(panel)
        self.scope.grid(row=0, column=1, sticky="ew", padx=(8, 0))
        ttk.Label(self.scope, text=tr("Область")).pack(side="left", padx=(0, 5))
        self.area = ttk.Combobox(self.scope, width=8, state="readonly")
        self.area.pack(side="left", fill="x", expand=True)
        self.submit = ttk.Button(panel, text=tr("Проверить отправку…"), command=self.review, style="Primary.TButton")
        self.submit.grid(row=0, column=2, padx=(7, 0))
        self.body = tk.Text(panel, height=3, width=28, wrap="word", font="TkDefaultFont",
                            undo=False, padx=8, pady=6, highlightthickness=1, borderwidth=0)
        self.body.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(6, 0))
        self.body.bind("<<Modified>>", self.edit)
        self.body.bind("<Control-Return>", self.review)
        if self.body.tk.call("tk", "windowingsystem") == "aqua":
            self.body.bind("<Command-Return>", self.review)
        self.hint = ttk.Label(self.frame, style="Muted.TLabel", wraplength=530)
        self.hint.grid(row=3, column=0, sticky="ew", pady=(4, 0))
        self.hint.bind("<Configure>", lambda e: self.hint.configure(wraplength=max(200, e.width - 6)))

    def apply(self, theme):
        _, surface, fg, muted, border, accent, _ = appearance.PALETTES[theme]
        for field in (self.log, self.body):
            field.configure(background=surface, foreground=fg, insertbackground=fg, highlightbackground=border,
                            highlightcolor=accent, selectbackground=accent, selectforeground="#ffffff")
        self.log.tag_configure("info", foreground=muted)
        self.log.tag_configure("link", foreground="#a5c4ff" if theme == "dark" else accent)
        self.cache = None

    def text(self):
        return self.body.get("1.0", "end-1c")

    def edit(self, _event=None):
        self.body.edit_modified(False)
        enabled = self.areas and self.text().strip() and len(self.text()) <= 16000
        self.submit.configure(state="normal" if enabled else "disabled")
        if len(self.text()) > 16000:
            self.hint.configure(text=tr("Текст от 1 до 16000 символов"))
        elif self.state:
            self.hint.configure(text=self.help)

    def save(self):
        if self.peer and self.text() and len(self.text()) <= 16000:
            self.drafts[self.peer, self.mode] = self.text()
        else:
            self.drafts.pop((self.peer, self.mode), None)

    def restore(self):
        self.body.configure(state="normal")
        self.body.delete("1.0", "end")
        self.body.insert("1.0", self.drafts.get((self.peer, self.mode), ""))

    def pick(self, _event):
        index = self.target.current()
        if 0 <= index < len(self.keys):
            self.save()
            self.peer = self.keys[index]
            self.restore()
            self.update(self.state)

    def pick_mode(self, _event):
        index = self.kind.current()
        if 0 <= index < len(MODES):
            self.save()
            self.mode = tuple(MODES)[index]
            self.restore()
            self.update(self.state)

    def update(self, state):
        context = (state["project"], state["public_id"]) if state else None
        changed = context != self.context
        self.state = state
        if changed:
            self.context = context
            self.drafts.clear()
            self.peer = None
            self.mode = "delegate"
            self.restore()
        people = controls.participants(state) if state else {}
        first = not self.keys
        self.keys = list(people.values())
        self.target.configure(values=list(people))
        self.kind.configure(values=[tr(v) for v in MODES.values()])
        if self.peer not in self.keys:
            self.peer = self.keys[0] if (changed or first) and len(self.keys) == 1 else None
            self.drafts = {k: v for k, v in self.drafts.items() if k[0] in self.keys}
            self.restore()
        if self.peer:
            self.target.current(self.keys.index(self.peer))
        else:
            self.target.set(tr("Выберите участника") if people else tr("Нет участников для обмена"))
        if self.peer and (changed or first) and not routes(state, self.peer, "delegate")[0]:
            if permissions.available(state, self.peer, "out", "message"):
                self.mode = "send"
        self.kind.current(tuple(MODES).index(self.mode))
        self.rights.configure(state="normal" if self.peer else "disabled")
        area = self.area.get()
        self.areas, self.help = routes(state, self.peer, self.mode) if state else ([], "")
        self.area.configure(values=[a or tr("Без области") for a in self.areas])
        if self.areas and self.areas != [""]:
            self.scope.grid()
            self.area.current(self.areas.index(area) if area in self.areas else 0)
        else:
            self.scope.grid_remove()
        self.body.configure(state="normal" if self.areas else "disabled")
        self.edit()
        self.transcript()

    def transcript(self):
        rows = [r for r in (self.state or {}).get("conversations", ()) if r["peer"] == self.peer]
        results = {r["id"] for r in (self.state or {}).get("edits", ())}
        identity = (self.context, self.peer, self.target.get(), rows, results, tr("Ответить"),
                    bool(self.peer and permissions.available(self.state, self.peer, "out", "answer")))
        if self.cache == identity:
            return
        same = self.cache and self.cache[:2] == identity[:2]
        position, end = self.log.yview()
        self.cache = identity
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        for tag in self.log.tag_names():
            if tag.startswith(("read:", "reply:", "result:")):
                self.log.tag_delete(tag)
        if not rows:
            self.log.insert("end", tr("Здесь появятся задания, личные сообщения и ответы.") if self.peer
                            else tr("Выберите агента в проекте."), "info")
        prompts = {r["id"]: r["text"] for r in rows if r["kind"] == "task"}
        for item in reversed(rows):
            author = tr("Вы") if item["side"] == "out" else self.target.get()
            title = activity.kind(item["kind"])
            label = "Blender" if item["blender"] else title
            self.log.insert("end", author + "  ", "author")
            self.log.insert("end", label + " · " + activity.title(item["status"]) + "   ", "info")
            if item["parent"] in prompts:
                prompt = " ".join(consent.escaped(prompts[item["parent"]]).split())
                excerpt = prompt if len(prompt) <= 36 else prompt[:35] + "…"
                self.log.insert("end", "↳ " + excerpt + "   ", "info")
            if item["more"] or item["attachment"]:
                self.log.insert("end", tr("Прочитать") + "   ", ("link", "read:" + item["id"]))
            if self.result and item["side"] == "in" and item["parent"] in results:
                self.log.insert("end", tr("Открыть в Git") + "   ", ("link", "result:" + item["parent"]))
            if self.can_reply(item):
                self.log.insert("end", tr("Ответить"), ("link", "reply:" + item["id"]))
            self.log.insert("end", "\n" + consent.escaped(item["text"]) + ("…" if item["more"] else "") + "\n", "body")
        self.log.configure(state="disabled")
        self.log.yview_moveto(position if same and end < .99 else 1)

    def can_reply(self, item):
        return (item["side"] == "in" and item["kind"] == "task" and item["status"] == "received"
                and permissions.available(self.state, self.peer, "out", "answer"))

    def follow(self, event):
        for tag in self.log.tag_names(f"@{event.x},{event.y}"):
            action, _, key = tag.partition(":")
            if action == "read":
                self.read(key)
            elif action == "result" and self.result:
                self.result(key)
            elif action == "reply":
                row = next((r for r in self.state["conversations"] if r["id"] == key and r["peer"] == self.peer), None)
                if row and self.can_reply(row):
                    self.reply(dict(row, peer=self.target.get()))

    def review(self, _event=None):
        if self.areas and self.submit.instate(["!disabled"]) and self.peer:
            area = self.areas[self.area.current()] if self.areas != [""] else ""
            self.send(Draft(*self.context, self.peer, self.target.get(), self.mode, area, self.text()))
        return "break"

    def sent(self, draft):
        self.drafts.pop((draft.peer, draft.mode), None)
        if (self.context == (draft.project, draft.profile) and self.peer == draft.peer
                and self.mode == draft.mode and self.text() == draft.text):
            self.body.delete("1.0", "end")
