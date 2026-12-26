"""Native dialogs for the existing project policies and single-file exchanges."""

import json
from pathlib import Path

from . import permissions as rights
from .files import check, safe_name
from .language import tr
from .privacy import safe_error
from .roles import routing

LIMITS = ("daily", "per_sender", "repeats")
LABELS = {
    "types": "Типы сообщений",
    "directions": "Разрешения по участникам",
    "peers": "Контакты",
    "auto": "Автоответы",
    "fallback": "Резервные исполнители",
    "accept": "Принимать файлы от всех разрешённых контактов",
    "accept_from": "Принимать файлы от",
    "files": "Файлы для всех разрешённых контактов",
    "shares": "Персональные разрешения",
    "daily": "Всего попыток за 24 часа",
    "per_sender": "Попыток на отправителя за 24 часа",
    "repeats": "Попыток на одинаковое задание за 24 часа",
}


def participants(state):
    return {
        m["name"]: key for key, m in state["team"].items() if key != state["public_id"]
    }


def policy_form(state):
    policy = state["policy"]

    def names(group):
        return [
            state["team"][key]["name"] for key in group or () if key in state["team"]
        ]

    return dict(
        types=list(policy["types"]),
        directions=policy.get("directions"),
        peers=None if policy.get("peers") is None else names(policy["peers"]),
        auto=names(policy["auto"]),
        fallback=names(policy.get("fallback")),
        accept=state["accept_files"],
        accept_from=names(policy.get("accept_from")),
        files=list(policy["files"]),
        shares=[
            (path, name)
            for path, group in policy.get("file_peers", {}).items()
            for name in names(group)
        ],
        **{key: policy.get(key) for key in LIMITS},
    )


def validate_form(state, fields):
    people = set(participants(state))
    if fields.get("directions") is not None:
        rights.validate(fields["directions"], participants(state).values())
    else:
        check(
            "directions" not in state["policy"], tr("Укажите разрешения по участникам")
        )
    peers = people if fields["peers"] is None else set(fields["peers"])
    needed = set(fields["auto"] + fields["accept_from"] + fields["fallback"])
    needed.update(name for _, name in fields["shares"])
    check(
        needed <= peers <= people,
        tr("Сначала разрешите контакт со всеми выбранными участниками"),
    )
    if fields["auto"]:
        check(
            {"task", "answer"} <= set(fields["types"]),
            tr("Для автоответов нужны задания и ответы"),
        )
        check(fields["daily"] is not None, tr("Задайте суточный лимит для автоответов"))
    check(
        not fields["accept"] or not fields["accept_from"],
        tr("Выберите один режим приёма файлов"),
    )
    check(
        not set(fields["files"]).intersection(p for p, _ in fields["shares"]),
        tr("Уберите персональный файл из общего списка"),
    )
    for value in (fields[key] for key in LIMITS):
        check(
            value is None or type(value) is int and 0 <= value <= 10000,
            tr("Лимиты от 0 до 10000"),
        )
    return dict(fields, revision=state["revision"], expected=state["policy_state"])


def policy_diff(state, changed):
    old = policy_form(state)
    result = []
    for key, label in LABELS.items():
        label = tr(label)
        before, after = old[key], changed[key]
        if isinstance(before, list) and isinstance(after, list):
            before, after = sorted(before), sorted(after)
        if before == after:
            continue

        def display(value, key=key):
            if key == "directions":
                return rights.summary(value, participants(state))
            if value is None:
                return (
                    tr("все, включая будущих") if key == "peers" else tr("без лимита")
                )
            if isinstance(value, bool):
                return tr("да") if value else tr("нет")
            return json.dumps(value, ensure_ascii=False)

        result.append(f"{label}\n{display(before)}  →  {display(after)}")
    if not result:
        return ""
    result.extend(
        [
            tr("Открытые ключи участников"),
            *[f"{name} · {key}" for name, key in participants(state).items()],
            tr("Ожидающие отправки будут отменены · ")
            + str(len(state["policy_state"]["outbox"])),
            tr("Текущая генерация будет прервана."),
            tr("Ранее переданные копии файлов могут остаться у получателей."),
        ]
    )
    return "\n\n".join([state["project"], state["public_id"], *result])


def available_files(state, recipients):
    """Offer the intersection of existing grants. The project rechecks at send time."""
    policy = state["policy"]
    keys = set(recipients)
    if (
        not keys
        or not keys <= set(participants(state).values())
        or keys.intersection(state["isolated"])
    ):
        return []
    if any(not rights.available(state, key, "out", "file") for key in keys):
        return []
    paths = set(policy["files"])
    paths.update(
        path
        for path, group in policy.get("file_peers", {}).items()
        if keys <= set(group)
    )
    return sorted(paths)


def confirm(window, title, text, accept):
    from . import ui_pages as pages
    import tkinter as tk
    from tkinter import ttk
    from tkinter.scrolledtext import ScrolledText

    dialog = pages.Page(window)
    dialog.title(title)
    # Fill the page while keeping both decisions on-screen even with a large fixed font.
    viewer = ScrolledText(dialog, width=48, height=12, wrap="word")
    viewer.insert("1.0", text)
    viewer.configure(state="disabled")
    viewer.pack(expand=True, fill="both", padx=12, pady=10)
    bar = ttk.Frame(dialog)
    bar.pack(fill="x", padx=12, pady=(0, 12))

    def cancel():
        dialog.destroy()

    def submit():
        dialog.destroy()
        accept()

    dialog.on_back = cancel
    if accept is not None:
        ttk.Button(bar, text=tr("Подтвердить"), command=submit).pack(side="right")
    dismiss = ttk.Button(bar, text=tr("Отмена") if accept is not None else tr("Закрыть"), command=cancel)
    dismiss.pack(side="right", padx=6)
    dismiss.focus_set()


def review_requests(window, state, request):
    from . import ui_pages as pages
    import tkinter as tk
    from tkinter import ttk

    dialog = pages.Page(window)
    dialog.title(tr("Запросы MCP"))
    frame = ttk.Frame(dialog, padding=16)
    frame.pack(fill="both", expand=True)
    rows = state.get("approvals", [])
    ttk.Label(
        frame,
        text=tr("Запросы действуют 30 минут. Проверьте отправку перед подтверждением.")
        if rows
        else tr("Нет запросов на подтверждение"),
    ).pack(anchor="w", pady=6)
    if not rows:
        return
    choices = tk.Listbox(
        frame, width=64, height=min(len(rows), 12), exportselection=False
    )
    for row in rows:
        choices.insert("end", f"pair_{row['operation']}   ·   {row['id']}")
    choices.pack(fill="both", expand=True, pady=8)
    choices.selection_set(0)

    def select(op):
        chosen = choices.curselection()
        if chosen:
            key = rows[chosen[0]]["id"]
            dialog.destroy()
            request(op, id=key, revision=state["revision"])

    ttk.Button(
        frame, text=tr("Отклонить запрос"), command=lambda: select("dismiss_request")
    ).pack(side="left")
    ttk.Button(
        frame,
        text=tr("Проверить отправку…"),
        command=lambda: select("preview_approval"),
    ).pack(side="right")


def direction_editor(page, people, policy):
    import tkinter as tk
    from tkinter import ttk

    previous = policy.get("directions")
    enabled = tk.BooleanVar(page, value=previous is not None)
    boxes = []
    grants = {}
    selected = tk.StringVar(page)

    def toggle():
        for box in boxes:
            box.configure(state="normal" if enabled.get() else "disabled")

    ttk.Checkbutton(
        page,
        text=tr("Ограничивать обмен по участникам и направлениям"),
        variable=enabled,
        command=toggle,
        state="disabled" if previous is not None else "normal",
    ).pack(anchor="w", pady=4)
    ttk.Label(
        page,
        text=tr("Для новых участников обмен закрыт")
        + ". "
        + tr(
            "Продолжают действовать общие ограничения, список файлов и права получателя."
        ),
        wraplength=560,
    ).pack(anchor="w", pady=(0, 10))
    selector = ttk.Combobox(
        page, values=list(people), state="readonly", textvariable=selected
    )
    selector.pack(fill="x")
    identity = ttk.Label(page)
    identity.pack(anchor="w", pady=5)
    grid = ttk.Frame(page)
    grid.pack(fill="both", expand=True)
    for col, label in enumerate(rights.SIDES.values(), start=1):
        ttk.Label(grid, text=tr(label)).grid(column=col, row=0, padx=12, pady=4)
    for i, label in enumerate(rights.ACTIONS.values(), start=1):
        ttk.Label(grid, text=tr(label)).grid(column=0, row=i, sticky="w")
        for col, _ in enumerate(rights.SIDES, start=1):
            box = ttk.Checkbutton(grid)
            box.grid(row=i, column=col, padx=14, pady=3)
            boxes.append(box)
    for key in people.values():
        # Copy into Tk variables. Never mutate the snapshot used for consent.
        values = rights.CODES if previous is None else previous.get(key, [])
        grants[key] = {
            code: tk.BooleanVar(page, value=code in values) for code in rights.CODES
        }

    def show(*_):
        key = people.get(selected.get())
        if key is None:
            grid.pack_forget()
            return
        identity.configure(text=key)
        for code, box in zip(
            (f"{side}.{kind}" for kind in rights.ACTIONS for side in rights.SIDES),
            boxes,
            strict=True,
        ):
            box.configure(variable=grants[key][code])
        toggle()

    if people:
        selector.current(0)
    selector.bind("<<ComboboxSelected>>", show)
    show()

    def result():
        if not enabled.get():
            return None
        return {
            key: [code for code, flag in fields.items() if flag.get()]
            for key, fields in grants.items()
            if any(flag.get() for flag in fields.values())
        }

    return result


def permissions(window, state, request, *, show_files=False):
    from . import ui_pages as pages
    import tkinter as tk
    from tkinter import filedialog, ttk

    dialog = pages.Page(window)
    dialog.title(tr("Права проекта"))
    policy = policy_form(state)
    people = participants(state)
    tabs = ttk.Notebook(dialog)
    tabs.pack(fill="both", expand=True, padx=14, pady=12)
    contacts, files, budget, directions = (
        ttk.Frame(tabs, padding=12) for _ in range(4)
    )
    for page, title in (
        (contacts, tr("Обмен")),
        (directions, tr("По участникам")),
        (files, tr("Файлы")),
        (budget, tr("Автоответы")),
    ):
        tabs.add(page, text=title)
    read_directions = direction_editor(directions, people, policy)
    if policy.get("directions") is not None:
        enabled = sum(rights.any_exchange(state["policy"], key) for key in people.values())
        ttk.Label(contacts, text=tr("Общие ограничения не открывают обмен. Действующие права смотрите в «По участникам».")
                  + "\n" + tr("Разрешён обмен с участниками") + " · " + str(enabled) + " / " + str(len(people)),
                  wraplength=640, style="Highlight.TLabel").pack(fill="x", pady=(0, 6))
        tabs.select(directions)
    if show_files:
        tabs.select(files)
    flags = {}
    bar = ttk.Frame(contacts)
    bar.pack(fill="x")
    for key, label in (
        ("message", tr("Сообщения")),
        ("task", tr("Задания")),
        ("answer", tr("Ответы")),
    ):
        flags[key] = tk.BooleanVar(dialog, value=key in policy["types"])
        ttk.Checkbutton(bar, text=label, variable=flags[key]).pack(side="left", padx=4)

    selectors = {}

    def choices(parent, key):
        frame = ttk.Frame(parent)
        frame.pack(side="left", fill="both", expand=True, padx=5)
        ttk.Label(frame, text=tr(LABELS[key])).pack(anchor="w", pady=6)
        lb = tk.Listbox(
            frame, selectmode="multiple", exportselection=False, height=7, width=25
        )
        lb.pack(fill="both", expand=True)
        for i, (name, code) in enumerate(people.items()):
            lb.insert("end", f"{name} · {code[:10]}")
            if policy[key] is None or name in policy[key]:
                lb.selection_set(i)
        selectors[key] = lb
        return lb

    everyone = tk.BooleanVar(dialog, value=policy["peers"] is None)
    all_files = tk.BooleanVar(dialog, value=policy["accept"])

    def toggle():
        selectors["peers"].configure(state="disabled" if everyone.get() else "normal")
        selectors["accept_from"].configure(
            state="disabled" if all_files.get() else "normal"
        )

    ttk.Checkbutton(
        contacts,
        text=tr("Контакты со всеми, включая будущих участников"),
        variable=everyone,
        command=toggle,
    ).pack(anchor="w", pady=6)
    ttk.Checkbutton(
        contacts, text=tr(LABELS["accept"]), variable=all_files, command=toggle
    ).pack(anchor="w", pady=4)
    for key in ("peers", "accept_from", "fallback"):
        choices(contacts, key)
    toggle()
    choices(budget, "auto")
    limits = {}
    limits_box = ttk.Frame(budget)
    limits_box.pack(side="left", padx=10, fill="both", expand=True)
    for key in LIMITS:
        ttk.Label(limits_box, text=tr(LABELS[key])).pack(anchor="w", pady=(6, 2))
        value = policy[key]
        limits[key] = tk.StringVar(dialog, value="" if value is None else str(value))
        ttk.Entry(limits_box, textvariable=limits[key], width=12).pack(anchor="w")
    ttk.Label(
        limits_box,
        text=tr(
            "0–10000. Пустое поле снимает лимит.\nДля автоответов укажите общий лимит."
        ),
        wraplength=340,
    ).pack(anchor="w", pady=10)
    if state.get("provider") == "gemini":
        ttk.Label(
            limits_box,
            text=tr(
                "Gemini CLI 0.74.1 · только текст. Нужен вход Google с системным хранилищем."
            ),
            wraplength=340,
        ).pack(anchor="w")

    grants = [(path, None) for path in policy["files"]] + policy["shares"]
    paths = ttk.Treeview(files, columns=("file", "target"), show="headings", height=7)
    paths.heading("file", text=tr("Файл проекта"))
    paths.heading("target", text=tr("Разрешённый получатель"))
    paths.pack(fill="both", expand=True)

    def redraw():
        paths.delete(*paths.get_children())
        for i, (path, target) in enumerate(grants):
            paths.insert(
                "",
                "end",
                iid=str(i),
                values=(path, target or tr("Все разрешённые контакты")),
            )

    def add():
        if target.current() < 0:
            return
        selected = filedialog.askopenfilename(
            parent=dialog, initialdir=state["project"]
        )
        if not selected:
            return
        try:
            path = safe_name(
                Path(selected).relative_to(Path(state["project"])).as_posix()
            )
        except ValueError:
            pages.showerror(
                tr("Файлы"),
                tr("Выберите безопасный файл в папке проекта"),
                parent=dialog,
            )
            return
        rule = (path, target.get() if target.current() else None)
        if rule not in grants:
            grants.append(rule)
            redraw()

    def remove():
        for i in sorted(map(int, paths.selection()), reverse=True):
            del grants[i]
        redraw()

    redraw()
    tools = ttk.Frame(files)
    tools.pack(fill="x", pady=10)
    target = ttk.Combobox(
        tools,
        values=[tr("Все разрешённые контакты"), *people],
        state="readonly",
        width=28,
    )
    if people:
        target.current(1)
    target.pack(side="left", padx=4)
    ttk.Button(tools, text=tr("Добавить файл…"), command=add).pack(side="left", padx=5)
    ttk.Button(tools, text=tr("Отозвать"), command=remove).pack(side="left")
    ttk.Label(
        files, text=tr("У получателей могут сохраниться ранее отправленные файлы.")
    ).pack(anchor="w")

    def save():
        fields = {}
        for key, box in selectors.items():
            fields[key] = [list(people)[i] for i in box.curselection()]
        if everyone.get():
            fields["peers"] = None
        if all_files.get():
            fields["accept_from"] = []
        fields.update(
            types=[key for key, flag in flags.items() if flag.get()],
            directions=read_directions(),
            files=[path for path, name in grants if name is None],
            shares=[(path, name) for path, name in grants if name is not None],
            accept=all_files.get(),
        )
        try:
            for key, limit in limits.items():
                value = limit.get().strip()
                check(
                    not value or value.isdecimal() and len(value) <= 5,
                    tr("Лимиты от 0 до 10000"),
                )
                fields[key] = int(value) if value else None
            args = validate_form(state, fields)
            diff = policy_diff(state, fields)
            check(diff, tr("Права не изменились"))
        except ValueError as exc:
            pages.showerror(tr("Права"), safe_error(exc), parent=dialog)
            return

        def apply():
            dialog.destroy()
            request("policy", **args)

        confirm(dialog, tr("Проверить изменения прав"), diff, apply)

    ttk.Button(dialog, text=tr("Проверить изменения…"), command=save).pack(
        anchor="e", padx=14, pady=(0, 12)
    )


def compose(window, state, request, op, incoming=None, *, recipient=None):
    from . import ui_pages as pages
    import tkinter as tk
    from tkinter import ttk
    from tkinter.scrolledtext import ScrolledText

    people = participants(state)
    kind = {"delegate": "task", "edit": "task", "blender": "task", "answer": "answer"}.get(op, "message")
    people = {
        n: k for n, k in people.items() if rights.available(state, k, "out", kind)
    }
    if op == "blender":
        from .blender_panel import recipients

        people = recipients(state)
        if not people:
            pages.showinfo("Blender", tr("Сначала настройте права главы для выбранного исполнителя."), parent=window)
            return
    if not people or incoming and incoming["peer"] not in people or recipient and recipient not in people.values():
        pages.showinfo(tr("Обмен"), tr("Проверьте «Команда» → «Права участника», направления обмена и роль получателя."), parent=window)
        return
    dialog = pages.Page(window)
    titles = {
        "delegate": tr("Поручить задание"),
        "blender": tr("Поручить модель"),
        "edit": tr("Поручить правку"),
        "answer": tr("Ответить"),
        "send": tr("Общий чат"),
        "direct": tr("Личное сообщение"),
    }
    dialog.title(titles[op])
    panel = ttk.Frame(dialog, padding=14)
    panel.pack(fill="both", expand=True)
    ttk.Label(panel, text=tr("Получатель")).pack(anchor="w")
    target = ttk.Combobox(panel, state="readonly", values=list(people))
    if op == "send":
        target.set(tr("Все разрешённые контакты"))
        target.configure(state="disabled")
    elif incoming:
        target.set(incoming["peer"])
        target.configure(state="disabled")
    elif recipient:
        target.current(list(people.values()).index(recipient))
    else:
        target.current(0)
    target.pack(fill="x", pady=(4, 10))
    area = None
    if op in ("delegate", "edit", "blender"):
        from .planning import areas

        ttk.Label(panel, text=tr("Область")).pack(anchor="w")
        area = ttk.Combobox(panel, values=areas(state), state="readonly")
        area.pack(fill="x", pady=(4, 10))
    ttk.Label(panel, text=tr("Опишите модель, размеры, стиль и материалы") if op == "blender" else tr("Текст")).pack(anchor="w")
    body = ScrolledText(panel, height=6, width=60, wrap="word")
    body.pack(fill="both", expand=True, pady=(4, 10))
    if op == "edit":
        script = tk.StringVar()
        ttk.Label(panel, text=tr("Новый скрипт Unity · Assets/Имя.cs (необязательно)")).pack(anchor="w")
        ttk.Entry(panel, textvariable=script).pack(fill="x", pady=(4, 10))
        hint = ttk.Label(panel, text=tr("Файлы правки Git · выберите от 1 до 20"))
        hint.pack(anchor="w")
        script.trace_add("write", lambda *_: hint.configure(text=tr(
            "Примеры только для чтения · до 18" if script.get() else "Файлы правки Git · выберите от 1 до 20"
        )))
        path = tk.Listbox(panel, height=6, selectmode="multiple", exportselection=False)
    elif op == "blender":
        path = ttk.Label(panel, text=tr("Вернутся .blend и .glb. Вложений и программ в запросе нет."))
    else:
        ttk.Label(panel, text=tr("Разрешённое вложение")).pack(anchor="w")
        path = ttk.Combobox(panel, state="readonly")
    path.pack(fill="x", pady=(4, 10))

    def refresh(*_):
        recipients = list(people.values()) if op == "send" else [people[target.get()]]
        files = available_files(state, recipients)
        if area is not None:
            from .planning import areas, candidates

            allowed_areas = [
                value
                for value in areas(state)
                if target.get() in candidates(state, value)
            ]
            area.configure(values=allowed_areas)
            area.set(allowed_areas[0] if allowed_areas else "")
        if op == "blender":
            return
        if op == "edit":
            files = [
                name for name in files if name in state.get("git", {}).get("files", [])
            ]
            path.delete(0, "end")
            for name in files:
                path.insert("end", name)
            return
        path.configure(values=["—", *files])
        path.current(0)

    def send():
        args = {"text": body.get("1.0", "end-1c")}
        if not args["text"].strip():
            return
        if incoming:
            args["id"] = incoming["id"]
        else:
            args["to"] = "*" if op == "send" else target.get()
        if area is not None:
            if area.current() < 0:
                pages.showerror(
                    tr("Обмен"),
                    tr("Нет доступного исполнителя в этой области"),
                    parent=dialog,
                )
                return
            if area.get():
                args["area"] = area.get()
        if op == "edit":
            selected = [path.get(i) for i in path.curselection()]
            if script.get() and len(selected) <= 18:
                args.update(file=script.get(), create_script=True, also=selected)
            elif not script.get() and 1 <= len(selected) <= 20:
                args["file"] = selected[0]
                if len(selected) > 1:
                    args["also"] = selected[1:]
            else:
                pages.showerror("Git", hint.cget("text"), parent=dialog)
                return
        elif op != "blender" and path.current() > 0:
            args["file"] = path.get()
        dialog.destroy()
        request(
            "preview_dispatch",
            action="send" if op == "direct" else op,
            args=args,
            revision=state["revision"],
        )

    target.bind("<<ComboboxSelected>>", refresh)
    refresh()
    ttk.Button(panel, text=tr("Проверить отправку…"), command=send).pack(
        anchor="e", pady=4
    )
    body.focus_set()


def dispatch_summary(plan):
    deliveries = plan["deliveries"]
    data = deliveries[0]["payload"]
    lines = [
        plan["project"],
        plan["profile"],
        tr("Получатели"),
        *[f"{item['recipient']} · {item['key']}" for item in deliveries],
        data["kind"] + " · " + data.get("parent", ""),
        data["text"],
    ]
    if data.get("area"):
        lines.append(tr("Область") + " · " + data["area"])
    if "source" in data:
        lines.append(data["source"])
    if plan["operation"] == "blender":
        lines.append(tr("Текст получит исполнитель и его провайдер Codex. Готовая модель вернётся в этот проект."))
    if plan["operation"] == "edit":
        cfg = plan.get("reference") or {}
        lines.extend(
            [
                tr("Локальная правка в отдельной ветке Git"),
                cfg.get("branch", ""),
                cfg.get("base", ""),
            ]
        )
    if "file" in data:
        existing = list(data["file"].get("related", []))
        if data["file"].get("create_script"):
            lines.extend([tr("Новый скрипт Unity и его .meta в одной ветке"), data["file"]["name"],
                          data["file"]["name"] + ".meta"])
            if existing:
                lines.append(tr("Примеры только для чтения · до 18"))
        else:
            existing.insert(0, data["file"])
        if existing:
            lines.append(tr("После отправки у получателей останется копия файла."))
        for file in existing:
            lines.extend([file["name"] + " · " + str(len(file["content"].encode())) + tr(" байт"),
                          file["content"]])
    from .consent import escaped

    return escaped("\n\n".join(lines))


def assembly_summary(plan):
    from .consent import escaped

    lines = [
        tr(
            "Будет создана локальная ветка. Рабочие файлы и исходная ветка останутся без изменений."
        ),
        plan["project"],
        plan["profile"],
        plan["source"] + " · " + plan["base"],
        tr("Новая ветка") + " · " + plan["branch"],
    ]
    for part in plan["edits"]:
        lines.extend(
            ["", part["path"], part["id"] + " · " + part["commit"], part["diff"]]
        )
    return escaped("\n".join(lines))


def reference(window, state, request):
    from . import ui_pages as pages
    import tkinter as tk
    from tkinter import ttk
    from . import git_dialogs

    dialog = pages.Page(window)
    dialog.title(tr("Эталон Git"))
    panel = ttk.Frame(dialog, padding=16)
    panel.pack(fill="both", expand=True)
    current = state.get("git", {"mode": "off"})
    mode = tk.StringVar(dialog, value=current["mode"])
    ttk.Label(panel, text=git_dialogs.availability(state), wraplength=500).pack(anchor="w", pady=4)
    for value, label in (
        ("off", tr("Выключить Git")),
        ("commit", tr("Локальный коммит в отдельной ветке")),
        ("branch", tr("Ветка GitHub через Git · PR вручную в браузере")),
        ("pr", tr("Коммит с возможностью публикации черновика PR")),
    ):
        ttk.Radiobutton(panel, text=label, variable=mode, value=value).pack(
            anchor="w", pady=2
        )
    ttk.Label(
        panel, text=tr("Сеть и публикация требуют отдельного подтверждения.")
    ).pack(anchor="w", pady=8)
    ttk.Label(panel, text=tr("Репозиторий GitHub · владелец/репозиторий")).pack(
        anchor="w"
    )
    repo = ttk.Entry(panel, width=48)
    repo.insert(0, current.get("repo", ""))
    repo.pack(fill="x", pady=6)
    delivery = git_dialogs.delivery_choice(panel, current.get("delivery", "manual"))
    ttk.Label(panel, text=tr("Файлы из «Прав» для правок")).pack(anchor="w")
    files = tk.Listbox(panel, selectmode="multiple", exportselection=False, height=7)
    files.pack(fill="both", expand=True, pady=4)
    for name in sorted(
        set(state["policy"]["files"]) | set(state["policy"].get("file_peers", {}))
    ):
        files.insert("end", name)
        if name in current.get("files", []):
            files.selection_set(files.size() - 1)

    def preview():
        args = {
            "revision": state["revision"],
            "mode": mode.get(),
            "repo": repo.get().strip(),
            "delivery": delivery() if mode.get() != "off" else "manual",
            "files": [files.get(i) for i in files.curselection()],
        }
        dialog.destroy()
        request("preview_reference", **args)

    ttk.Button(panel, text=tr("Проверить эталон…"), command=preview).pack(
        anchor="e", pady=5
    )


def replacements(state, item):
    """Offer candidates with grants for the whole Git context, never a partial selection."""
    from . import governance, membership

    edit = next((row for row in state.get("edits", []) if row["id"] == item["id"]), None)
    task = (edit or {}).get("task", {})
    if task and (not task["live"] or task.get("reassigned")):
        return []

    def permitted(peer):
        if not edit:
            return True
        if governance.modern(state.get("invite", {})) and state.get("sync", {}).get(peer, {}).get("state") != "current":
            return False
        paths = task["context"] if "context" in task else [edit["path"]]
        return (rights.available(state, peer, "in", "answer") and rights.available(state, peer, "out", "file")
                and set(paths) <= set(available_files(state, [peer]))
                and (not task or membership.eligible(state["team"], state["public_id"], peer, task.get("area"))))

    return sorted(
        name
        for name, peer in participants(state).items()
        if rights.available(state, peer, "out", "task")
        and name != item["peer"]
        and "work" in routing(state["team"][peer])
        and permitted(peer)
    )


def reassign(window, state, request, item):
    from . import ui_pages as pages
    import tkinter as tk
    from tkinter import ttk

    names = replacements(state, item)
    title = tr("Переназначить задание")
    if not names:
        pages.showwarning(
            title, tr("Нет других разрешённых исполнителей"), parent=window
        )
        return
    dialog = pages.Page(window)
    dialog.title(title)
    panel = ttk.Frame(dialog, padding=16)
    panel.pack(fill="both", expand=True)
    ttk.Label(panel, text=tr("Предыдущий исполнитель") + " · " + item["peer"]).pack(
        anchor="w"
    )
    ttk.Label(panel, text=tr("Новый исполнитель")).pack(anchor="w", pady=(12, 4))
    target = ttk.Combobox(panel, values=names, width=48, state="readonly")
    target.pack(fill="x")
    target.current(0)

    def preview():
        to = target.get()
        dialog.destroy()
        request("preview_reassign", id=item["id"], to=to, revision=state["revision"])

    ttk.Button(panel, text=tr("Проверить отправку…"), command=preview).pack(
        anchor="e", pady=(12, 0)
    )
