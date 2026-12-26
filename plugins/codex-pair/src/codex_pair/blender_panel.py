"""Local model permissions, execution and optional exports. No pickers are exposed to MCP."""

from pathlib import Path

from . import blender_process, codex_profile, contact_access, controls, permissions
from .files import check
from .language import tr
from .membership import eligible
from .privacy import safe_error


def choices(state, mode, *, ready=False):
    own, members = state["public_id"], state["team"]
    if not state.get("connection") or state["paused"]:
        return {}
    candidates = {}
    for name, key in controls.participants(state).items():
        if not contact_access.available(state, key):
            continue
        lead, artist = (own, key) if mode == "assign" else (key, own)
        if lead not in state["heads"] or not any(
            eligible(members, lead, artist, area)
            for area in (None, *members[lead]["areas"], *members[artist]["areas"])
        ):
            continue
        if ready:
            access = contact_access.access(state["policy"], key, state["accept_files"])
            if not set(contact_access.MODEL_ACCESS[mode]) <= set(access["directions"]):
                continue
            if mode == "build" and not (access["auto"] and (state["policy"].get("daily") or 0) > 0):
                continue
        candidates[name] = key
    return candidates


def recipients(state):
    return choices(state, "assign", ready=True)


def grant(state, key, mode, daily=None):
    check(mode in contact_access.MODEL_ACCESS and key in choices(state, mode).values(), contact_access.CHANGED)
    current = contact_access.access(state["policy"], key, state["accept_files"])
    mask = list(dict.fromkeys(current["directions"] + list(contact_access.MODEL_ACCESS[mode])))
    return dict(key=key, profile=state["public_id"], epoch=state["policy_state"]["epoch"],
                revision=state["revision"], directions=mask, files=current["files"],
                blender=mode, daily=daily)


def dialog(window, state, request, mode, *, start=False, key=None):
    from . import ui_pages as pages
    import tkinter as tk
    from tkinter import filedialog, ttk

    people = choices(state, mode, ready=start)
    if key is not None:
        people = {name: member for name, member in people.items() if member == key}
    if not people:
        pages.showinfo("Blender", tr("Сначала дайте главе права на задания для Blender.") if start
                            else tr("Проверьте состав проекта, роли и области работы."), parent=window)
        return
    box = pages.Page(window)
    box.title(tr("Только Blender") if start else tr("Права для Blender"))
    page = ttk.Frame(box, padding=(16, 10))
    page.pack(fill="both", expand=True)

    def label(text):
        ttk.Label(page, text=text, wraplength=670, justify="left").pack(anchor="w", pady=3)

    label(state["project"])
    label(tr("Исполнитель") if mode == "assign" else tr("Доверенный глава"))
    peer = ttk.Combobox(page, values=list(people), state="readonly", width=45)
    peer.current(0)
    peer.pack(fill="x")
    identity = tk.StringVar(page, value=people[peer.get()])
    peer.bind("<<ComboboxSelected>>", lambda _: identity.set(people[peer.get()]))
    ttk.Label(page, textvariable=identity, wraplength=700).pack(anchor="w", pady=(4, 8))
    daily = state["policy"].get("daily")
    if mode == "build":
        row = ttk.Frame(page)
        row.pack(fill="x")
        caption = "Лимит на запуск" if start else "Всего попыток за 24 часа"
        ttk.Label(row, text=tr(caption)).pack(side="left", padx=(0, 10))
        count = tk.StringVar(page, value="1" if start else str(daily or 1))
        limit = ttk.Spinbox(row, from_=1, to=100 if start else 10000, textvariable=count, width=8)
        limit.pack(side="left")
        if not start and daily is not None:
            limit.configure(state="disabled")
            label(tr("Изменить действующий суточный лимит можно в окне «Права»."))
    if start:
        label(tr("Программа Blender"))
        program = tk.StringVar(page, value=blender_process.find())
        bar = ttk.Frame(page)
        bar.pack(fill="x")
        ttk.Entry(bar, textvariable=program, width=46).pack(side="left", fill="x", expand=True)

        def browse():
            path = filedialog.askopenfilename(parent=box, title=tr("Программа Blender"))
            if path:
                program.set(path)

        ttk.Button(bar, text=tr("Выбрать…"), command=browse).pack(side="right")
        label(tr("Связь"))
        network = ttk.Combobox(page, state="readonly",
                               values=[tr("Локально"), tr("Интернет"), tr("Локально + интернет")])
        network.current(0)
        network.pack(fill="x")
        reports = tk.BooleanVar(page, value=False)
        ttk.Checkbutton(page, text=tr("Сообщать об остановке"), variable=reports).pack(anchor="w", pady=4)
        label(tr("До остановки связи Codex получит описания моделей от выбранного главы, включая ожидающие. "
                 "Blender создаст .blend и .glb на этом устройстве. Git упакует их в коммит, который получит только этот глава."))
        label(tr("Обычные задания останутся в очереди. Учитываются лимиты профиля и расходы аккаунта Codex."))
        label(tr(codex_profile.BILLING))
        label(tr("При подключении через интернет iroh получит сетевые адреса и идентификаторы соединения."))
    elif mode == "assign":
        label(tr("Разрешить модели и обычные текстовые вложения от этого участника."))
    else:
        label(tr("Для моделей запускайте «Только Blender». При обычном запуске с автоответами этот глава сможет поручать и текстовые задания."))

    def submit():
        try:
            name = peer.get()
            value = None
            if mode == "build":
                value = int(count.get())
                check(1 <= value <= (100 if start else 10000), tr("Проверьте суточный лимит автоответов"))
            if not start:
                request("preview_contact", parent=box, **grant(state, people[name], mode, value))
                return
            check(program.get().strip(), tr(blender_process.MISSING))
            app = blender_process.Program.select(program.get(), state["project"])
            choice = ("local", "internet", "mixed")[network.current()]
            fields = dict(network=choice, count=value, presence="no", share_slot=False, report_stops=reports.get(),
                          blender_from=name, blender_program=str(app.path), expected=state["policy_state"],
                          revision=state["revision"])
        except (ValueError, KeyError, OSError) as exc:
            pages.showerror("Blender", tr(safe_error(exc)), parent=box)
            return
        box.destroy()
        request("start", **fields)

    ttk.Button(page, text=tr("Запустить без подтверждения каждой модели") if start else tr("Проверить изменения…"),
               command=submit).pack(anchor="e", pady=(10, 0))


def save(window, state, selected, request, *, discard=False, repository=False):
    from . import ui_pages as pages
    from tkinter import filedialog

    row = next((item for item in state["models"] if item["id"] in selected), None)
    if not row:
        pages.showinfo("Blender", tr("Выберите полученную модель."), parent=window)
        return
    if discard:
        if pages.askyesno("Blender", tr("Удалить оба файла из очереди на этом устройстве? Сохранённые копии останутся.")
                               + "\n" + row["id"], parent=window, default="no"):
            request("blender_discard", id=row["id"])
    else:
        title = tr("Папка для новой копии Git с моделью") if repository else tr("Родительская папка для новой папки модели")
        folder = filedialog.askdirectory(title=title, mustexist=True, parent=window)
        if folder:
            request("blender_save", id=row["id"], repository=repository,
                    destination=str(Path(folder) / ("Blender-" + row["id"][:12])))
