"""Native creation, signatures and sync dialogs. All changes go through Panel."""

import json

from . import governance, project_leadership, project_removal, settings
from .directory import can_sync, sync_label
from .files import check
from .language import tr
from .privacy import safe_error

MANAGED = "Управляемый проект"
EQUAL = "Равноправный проект"
MODELS = {"managed": MANAGED, "equal": EQUAL}
NOTE = {
    "managed": "Проект неравноправный. Главы назначают роли, статусы, навыки и указания и могут остановить обмен. Изменения полномочий требуют новых подписей.",
    "equal": "Глав нет. Участники меняют только свои профили. Для изменения состава нужны подписи всех участников.",
}
PARTICIPATION = {
    "pause": "Отозвать согласие и приостановить участие. Ожидающие отправки будут отменены.",
    "resume": "Возобновить участие с этими правами. Автоответы останутся выключены.",
    "discard": "Убрать локальную копию предложения. Переданные подписи сохраняют силу.",
}


def header(doc):
    if not doc:
        return tr("Ожидается приглашение")
    label = tr(MODELS[governance.mode(doc)])
    if "project" in doc:
        label = doc["project"]["title"]
    leaders = [
        doc["members"][k]["name"]
        for k in governance.heads(doc)
        if k in doc.get("members", {})
    ]
    if leaders:
        label += " · " + tr("Главы") + " · " + ", ".join(leaders)
    return label


def status(state):
    data = state.get("participation", {})
    if data.get("removal"):
        return tr(project_removal.ENDED)
    if data.get("withdrawn"):
        return tr("Участие приостановлено")
    if data.get("forks"):
        return tr("Конфликт версий")
    if project_leadership.needs_review(data):
        return tr(project_leadership.REVIEW)
    if state.get("paused"):
        return tr("Карантин")
    return ""


def model_buttons(page, initial, changed):
    import tkinter as tk
    from tkinter import ttk

    model = tk.StringVar(page, value=initial)
    help_text = tk.StringVar(page)

    def toggle():
        help_text.set(tr(NOTE[model.get()]))
        changed(model.get())

    row = ttk.Frame(page)
    row.pack(fill="x", pady=6)
    for code, label in MODELS.items():
        ttk.Radiobutton(
            row, variable=model, value=code, text=tr(label), command=toggle
        ).pack(side="left", padx=5)
    ttk.Label(page, textvariable=help_text, wraplength=550, justify="left").pack(
        anchor="w", pady=6
    )
    toggle()
    return model


def create(window, path, request):
    import tkinter as tk
    from tkinter import ttk

    dialog = tk.Toplevel(window)
    dialog.title(tr("Новая команда"))
    dialog.transient(window)
    dialog.grab_set()
    page = ttk.Frame(dialog, padding=18)
    page.pack(fill="both", expand=True)
    ttk.Label(page, text=str(path), wraplength=550).pack(anchor="w")
    ttk.Label(page, text=tr("Имя участника")).pack(anchor="w", pady=(12, 4))
    name = ttk.Entry(page, width=50)
    name.pack(fill="x")
    model = model_buttons(page, "managed", lambda _: None)
    ttk.Label(
        page,
        text=tr("Обмен с новыми участниками закрыт до выбора разрешений."),
        wraplength=550,
    ).pack(anchor="w", pady=(0, 12))

    def submit():
        value = name.get().strip()
        choice = model.get()
        if value:
            dialog.destroy()
            request("open", root=path, mode="owner", name=value, management=choice)

    ttk.Button(page, text=tr("Создать команду"), command=submit).pack(anchor="e")
    name.focus_set()


def read_invite(window, state, request, raw):
    from tkinter import messagebox, simpledialog

    try:
        doc = settings.parse_object(raw)
        if not governance.modern(doc):
            return False
        key = state["invite"].get("owner")
        if not key:
            key = simpledialog.askstring(
                tr("Сверка"),
                tr("Введите открытый ключ проекта из другого канала"),
                parent=window,
            )
            if not key:
                return True
            key = key.strip()
        check(key == doc.get("owner"), tr("Сверьте ключ проекта"))
        request(
            "preview_settings",
            data={"decision": "review", "offered": doc, "project_key": key},
            revision=state["revision"],
        )
    except (ValueError, TypeError) as error:
        messagebox.showerror(tr("Настройки команды"), safe_error(error), parent=window)
    return True


def details(state):
    doc = state["invite"]
    data = state.get("participation", {})
    lines = [
        state["project"],
        tr("Мой ключ") + " · " + state["public_id"],
        status(state),
    ]
    if doc:
        lines.extend(
            [
                header(doc),
                (tr("ID проекта") + " · " + doc["project"]["id"] if "project" in doc
                 else tr("Ключ проекта") + " · " + doc["owner"]),
                tr("Состав · версия ") + str(doc["revision"]),
                governance.fingerprint(doc),
            ]
        )
        if governance.modern(doc):
            lines.append(settings.describe(doc))
        else:
            lines.append(
                tr(
                    "Прежний формат с одним главой. Переход на общие подписи требует согласия всех участников."
                )
            )
    if receipt := data.get("removal"):
        lines += [tr("Подписанное исключение · версия ") + str(receipt["revision"]), receipt["digest"],
                  tr("Сохранена предыдущая версия состава. Для повторного вступления нужен новый профиль.")]
        return "\n\n".join(lines)
    draft = data.get("pending")
    if draft:
        missing = governance.inspect(draft, draft["owner"], partial=True)
        lines.extend(
            (
                tr("Предложение") + " · " + governance.fingerprint(draft),
                settings.describe(draft),
                tr("Ожидаются подписи"),
                *sorted(missing),
            )
        )
    if data.get("forks"):
        lines.append(tr("Конфликт версий"))
        lines.append(json.dumps(data["variants"], ensure_ascii=False, indent=2))
    if doc:
        lines.append(tr("Сверка состава"))
        for key, member in doc["members"].items():
            if key == state["public_id"]:
                continue
            lines.append(member["name"] + " · " + sync_label(state, key) + "\n" + key)
        if governance.modern(doc):
            lines += [
                tr("Журнал подписанных настроек"),
                json.dumps(settings.history(doc), ensure_ascii=False, indent=2),
            ]
    return "\n\n".join(line for line in lines if line)


def show(window, state, request, copy):
    import tkinter as tk
    from tkinter import ttk
    from tkinter.scrolledtext import ScrolledText

    doc = state["invite"]
    data = state.get("participation", {})
    mine = state["public_id"]
    leaders = governance.heads(doc)
    dialog = tk.Toplevel(window)
    dialog.title(tr("Настройки команды"))
    dialog.transient(window)
    dialog.grab_set()
    tabs = ttk.Notebook(dialog)
    tabs.pack(fill="both", expand=True, padx=12, pady=12)
    info = ttk.Frame(tabs, padding=10)
    tabs.add(info, text=tr("Синхронизация"))
    content = ScrolledText(info, width=75, height=19, wrap="word")
    content.insert("1.0", details(state))
    content.configure(state="disabled")
    content.pack(fill="both", expand=True)

    def propose(decision, **fields):
        request(
            "preview_settings",
            parent=dialog,
            revision=state["revision"],
            data={"decision": decision, **fields},
        )

    def action(decision):
        request(
            "preview_participation",
            parent=dialog,
            revision=state["revision"],
            decision=decision,
        )

    def row():
        bar = ttk.Frame(info)
        bar.pack(fill="x", pady=(7, 0))
        return bar

    def button(bar, title, callback):
        ttk.Button(bar, text=tr(title), command=callback).pack(side="left", padx=3)

    bar = row()
    if doc:
        if "project" in doc:
            button(bar, "ID проекта", lambda: copy(doc["project"]["id"]))
        else:
            button(bar, "Ключ проекта", lambda: copy(doc["owner"]))
            button(bar, "Копировать состав", lambda: copy(json.dumps(doc, ensure_ascii=False)))
        if any(can_sync(state, key) for key in doc["members"]):
            button(bar, "Синхронизировать", lambda: action("sync"))
        if data.get("forks") and "project" not in doc:
            button(bar, "Согласовать эту версию…", lambda: propose("resolve"))
        if data.get("forks") and "project" in doc and mine == doc["owner"]:
            button(bar, "Согласовать состав…",
                   lambda: request("preview_project_resolution", parent=dialog, profile=mine,
                                   revision=state["revision"]))
    draft = data.get("pending")
    if draft:
        bar = row()
        button(
            bar,
            "Копировать предложение",
            lambda: copy(json.dumps(draft, ensure_ascii=False)),
        )
        button(bar, "Убрать предложение…", lambda: action("discard"))
    if doc and not data.get("departed"):
        bar = row()
        if project_leadership.needs_review(data):
            button(bar, "Подтвердить глав…", lambda: action("approve-heads"))
        if data.get("withdrawn"):
            button(bar, "Возобновить участие…", lambda: action("resume"))
        else:
            button(bar, "Отозвать согласие…", lambda: action("pause"))

    if not doc or "project" in doc or state.get("paused") or not governance.own_resources(doc, mine):
        return
    page = ttk.Frame(tabs, padding=12)
    tabs.add(page, text=tr("Управление"))
    people = list(state["team"])
    selected = tk.Listbox(page, height=8, selectmode="multiple", exportselection=False)
    for i, key in enumerate(people):
        selected.insert("end", state["team"][key]["name"] + " · " + key)
        if key in leaders:
            selected.selection_set(i)
    model = model_buttons(
        page,
        governance.mode(doc),
        lambda option: selected.configure(
            state="normal" if option == "managed" else "disabled"
        ),
    )
    ttk.Label(page, text=tr("Главы")).pack(anchor="w", pady=5)
    selected.pack(fill="both", expand=True)
    ttk.Label(
        page,
        text=tr(
            "Новая модель и состав глав вступят в силу после подписей всех участников."
        ),
        wraplength=560,
    ).pack(anchor="w", pady=6)

    def submit():
        heads = (
            [people[i] for i in selected.curselection()]
            if model.get() == "managed"
            else []
        )
        propose("rules", management=model.get(), head=heads)

    ttk.Button(page, text=tr("Проверить изменения…"), command=submit).pack(anchor="e")
