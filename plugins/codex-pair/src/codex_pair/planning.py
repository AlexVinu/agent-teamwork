"""Edit task groups on the desktop. Final routing always runs inside Project."""

from . import activity, consent, controls, jobs as task_groups, permissions
from .files import check
from .jobs import part as checked_part
from .language import tr
from .membership import LABEL, eligible
from .privacy import safe_error


def candidates(state, area):
    team = state["team"]
    return {
        name: key
        for name, key in controls.participants(state).items()
        if permissions.available(state, key, "out", "task")
        and eligible(team, state["public_id"], key, area or None)
    }


def areas(state):
    return [
        "",
        *sorted({area for item in state["team"].values() for area in item["areas"]}),
    ]


def files_for(state, people, recipient):
    if recipient:
        return (
            controls.available_files(state, [people[recipient]])
            if recipient in people
            else []
        )
    # The router intersects a personal file grant with role and area constraints.
    return sorted(
        {
            path
            for key in people.values()
            for path in controls.available_files(state, [key])
        }
    )


def part(state, index, text, recipient="", area="", file="", after="", review=""):
    job = {"text": text}
    area = area.strip()
    if area:
        check(LABEL.fullmatch(area), "Неверная область")
        job["area"] = area
    people = candidates(state, area)
    check(
        people and (not recipient or recipient in people),
        "Нет доступного исполнителя в этой области",
    )
    if recipient:
        job["to"] = recipient
    if file:
        check(file in files_for(state, people, recipient), "Передача файла запрещена")
        job["file"] = file
    if after.strip():
        values = [value.strip() for value in after.split(",")]
        check(
            all(
                value.isascii() and value.isdigit() and len(value) <= 2
                for value in values
            ),
            "Укажите номера предыдущих частей через запятую",
        )
        job["after"] = list(map(int, values))
    if review:
        check(
            review.isascii()
            and review.isdigit()
            and len(review) <= 2,
            "Проверять можно только предыдущую часть",
        )
        job["review_of"] = int(review)
    return checked_part(job, index)


def drop(jobs, index):
    """Do not silently remove dependencies or change the subject of a review."""
    check(1 <= index <= len(jobs), "Выберите часть")
    for job in jobs:
        check(
            index not in job.get("after", []) and index != job.get("review_of"),
            "Сначала измените зависящие от этой части задания",
        )
    del jobs[index - 1]
    for job in jobs:
        if "after" in job:
            job["after"] = [n - (n > index) for n in job["after"]]
        if job.get("review_of", 0) > index:
            job["review_of"] -= 1


def summary(plan):
    lines = [
        tr(
            "Назначения зафиксированы. Проверьте получателей, текст и вложения каждой части."
        ),
        plan["project"],
        plan["profile"],
    ]
    for i, row in enumerate(plan["deliveries"], 1):
        lines.extend(["", f"{i}. {row['recipient']} · {row['key']}"])
        if row.get("after"):
            lines.append(tr("После частей") + " · " + ", ".join(map(str, row["after"])))
        if row.get("review_of"):
            lines.append(
                tr("Независимая проверка части") + " · " + str(row["review_of"])
            )
        lines.append(consent.display(row["payload"]))
    return "\n".join(lines)


def popup(window, title):
    import tkinter as tk
    from tkinter import ttk

    dialog = tk.Toplevel(window)
    dialog.title(title)
    dialog.transient(window)
    dialog.grab_set()
    panel = ttk.Frame(dialog, padding=14)
    panel.pack(fill="both", expand=True)

    def close():
        dialog.destroy()
        if isinstance(window, tk.Toplevel) and window.winfo_exists():
            window.grab_set()

    dialog.protocol("WM_DELETE_WINDOW", close)
    dialog.bind("<Escape>", lambda event: close())
    return dialog, panel, close


def editor(window, state, index, existing, accept):
    from tkinter import messagebox, ttk
    from tkinter.scrolledtext import ScrolledText

    dialog, panel, close = popup(window, tr("Часть задания") + " · " + str(index))
    ttk.Label(panel, text=tr("Текст")).pack(anchor="w")
    body = ScrolledText(panel, height=7, width=66, wrap="word")
    body.pack(fill="both", expand=True, pady=(4, 8))
    body.insert("1.0", existing.get("text", ""))

    def field(name, values=None, default=None):
        bar = ttk.Frame(panel)
        bar.pack(fill="x", pady=3)
        ttk.Label(bar, text=tr(name), width=30).pack(side="left")
        if values is None:
            widget = ttk.Entry(bar)
            widget.insert(0, default or "")
        else:
            widget = ttk.Combobox(bar, state="readonly", values=values)
            widget.set(default if default in values else values[0])
        widget.pack(side="right", fill="x", expand=True)
        return widget

    area = field("Область", areas(state), existing.get("area"))
    who = field("Исполнитель", [tr("Автоподбор")])
    file = field("Разрешённое вложение", ["—"])
    after = field(
        "После частей", default=", ".join(map(str, existing.get("after", [])))
    )
    review = field(
        "Независимая проверка части",
        ["—", *map(str, range(1, index))],
        str(existing.get("review_of", "")),
    )
    if index == 1:
        after.configure(state="disabled")
        review.configure(state="disabled")
    ttk.Label(
        panel,
        text=tr(
            "Номера предыдущих частей укажите через запятую. Проверку получит другой агент. Исходный ответ ему не пересылается."
        ),
        wraplength=520,
    ).pack(anchor="w", pady=8)

    def refresh_file(*_, selected=None):
        names = candidates(state, area.get())
        target = who.get() if who.current() > 0 else ""
        choices = ["—", *files_for(state, names, target)]
        file.configure(values=choices)
        file.set(selected if selected in choices else "—")

    def refresh_people(*_, selected=None):
        choices = [tr("Автоподбор"), *candidates(state, area.get())]
        who.configure(values=choices)
        who.set(selected if selected in choices else choices[0])
        refresh_file()

    def save():
        try:
            result = part(
                state,
                index,
                body.get("1.0", "end-1c"),
                who.get() if who.current() > 0 else "",
                area.get(),
                file.get() if file.current() > 0 else "",
                after.get(),
                review.get() if review.current() > 0 else "",
            )
            if "source" in existing:
                result = checked_part(dict(result, source=existing["source"]), index)
        except ValueError as exc:
            messagebox.showerror(
                tr("Часть задания"), tr(safe_error(exc)), parent=dialog
            )
            return
        close()
        accept(result)

    area.bind("<<ComboboxSelected>>", refresh_people)
    who.bind("<<ComboboxSelected>>", refresh_file)
    refresh_people(selected=existing.get("to"))
    refresh_file(selected=existing.get("file"))
    ttk.Button(panel, text=tr("Сохранить часть"), command=save).pack(anchor="e")
    body.focus_set()


def import_draft(state, raw):
    _, jobs = task_groups.ordered(task_groups.loads(raw))
    for job in jobs:
        people = candidates(state, job.get("area"))
        target = job.get("to")
        check(people and (not target or target in people), "Нет доступного исполнителя в этой области")
        if "file" in job:
            check(job["file"] in files_for(state, people, target), "Передача файла запрещена")
    return jobs


def compose(window, state, request):
    import tkinter as tk
    from tkinter import ttk

    dialog, panel, _close = popup(window, tr("Разделить работу"))
    jobs = []
    ttk.Label(
        panel,
        text=tr(
            "До 50 частей. Перед отправкой вы увидите точный состав группы и все вложения."
        ),
        wraplength=640,
    ).pack(anchor="w", pady=(0, 8))
    table = ttk.Treeview(
        panel,
        show="headings",
        columns=("index", "who", "after", "check", "text"),
        selectmode="browse",
        height=10,
    )
    for key, label, width in [
        ("index", "№", 45),
        ("who", "Исполнитель", 132),
        ("after", "После частей", 110),
        ("check", "Проверка", 90),
        ("text", "Текст", 310),
    ]:
        table.heading(key, text=tr(label), anchor="w")
        table.column(key, width=width, anchor="w")
    scroll = ttk.Scrollbar(panel, command=table.yview)
    table.configure(yscrollcommand=scroll.set)
    footer = ttk.Frame(panel)
    footer.pack(side="bottom", fill="x", pady=(10, 0))
    feedback = tk.StringVar()
    ttk.Label(panel, textvariable=feedback).pack(side="bottom", anchor="w")
    scroll.pack(side="right", fill="y")
    table.pack(fill="both", expand=True)

    def redraw(index):
        table.delete(*table.get_children())
        for n, job in enumerate(jobs, 1):
            table.insert(
                "",
                "end",
                iid=str(n),
                values=(
                    n,
                    job.get("to", tr("Автоподбор")),
                    ", ".join(map(str, job.get("after", []))),
                    job.get("review_of", "—"),
                    " ".join(job["text"].splitlines())[:160],
                ),
            )
        if jobs:
            key = str(min(index, len(jobs)))
            table.selection_set(key)
            table.see(key)
        feedback.set("")
        submit.configure(state="normal" if jobs else "disabled")
        add.configure(state="disabled" if len(jobs) >= 50 else "normal")
        load.configure(state="disabled" if jobs else "normal")

    def paste():
        from tkinter.scrolledtext import ScrolledText

        child, body, close = popup(dialog, tr("Импорт плана"))
        ttk.Label(body, text=tr("Вставьте массив JSON с id и text. Импорт ничего не отправляет.")).pack(anchor="w")
        raw = ScrolledText(body, width=70, height=12, wrap="word")
        raw.pack(fill="both", expand=True, pady=8)
        error = tk.StringVar()
        ttk.Label(body, textvariable=error).pack(anchor="w")

        def accept():
            try:
                if jobs:
                    return
                draft = import_draft(state, raw.get("1.0", "end-1c"))
            except ValueError as exc:
                error.set(tr(safe_error(exc)))
                return
            jobs.extend(draft)
            close()
            redraw(1)

        ttk.Button(body, text=tr("Проверить план"), command=accept).pack(anchor="e")
        raw.focus_set()

    def change(new=False):
        if not new and not table.selection():
            return
        index = len(jobs) + 1 if new else int(table.selection()[0])

        def save(job):
            if new:
                jobs.append(job)
            else:
                jobs[index - 1] = job
            redraw(index)

        editor(dialog, state, index, {} if new else jobs[index - 1], save)

    def remove():
        if table.selection():
            index = int(table.selection()[0])
            try:
                drop(jobs, index)
            except ValueError as exc:
                feedback.set(tr(safe_error(exc)))
            else:
                redraw(index)

    def preview():
        # Keep the draft and selection if preview or routing fails.
        request(
            "preview_group",
            jobs=[job.copy() for job in jobs],
            revision=state["revision"],
            parent=dialog,
        )

    table.bind("<Double-1>", lambda event: change())
    add = ttk.Button(footer, text=tr("Добавить часть"), command=lambda: change(True))
    add.pack(side="left")
    ttk.Button(footer, text=tr("Изменить"), command=change).pack(side="left", padx=5)
    ttk.Button(footer, text=tr("Убрать"), command=remove).pack(side="left")
    load = ttk.Button(footer, text=tr("Импорт плана"), command=paste)
    load.pack(side="left", padx=5)
    submit = ttk.Button(footer, text=tr("Проверить отправку…"), command=preview)
    submit.pack(side="right")
    redraw(1)


def groups(window, state, request):
    from tkinter import ttk

    _dialog, panel, close = popup(window, tr("Группы заданий"))
    ttk.Label(panel, text=tr("Последние группы")).pack(anchor="w")
    table = ttk.Treeview(
        panel,
        columns=("batch", "count"),
        show="headings",
        selectmode="browse",
        height=10,
    )
    table.heading("batch", text=tr("Идентификатор группы"))
    table.heading("count", text=tr("Ответы"))
    table.column("batch", width=350)
    table.column("count", width=95)
    table.pack(fill="both", expand=True, pady=8)
    for item in state.get("groups", []):
        table.insert(
            "",
            "end",
            iid=item["batch"],
            values=(item["batch"], f"{item['answered']} / {item['total']}"),
        )
    ttk.Label(panel, text=tr("Идентификатор группы")).pack(anchor="w")
    key = ttk.Entry(panel, width=44)
    key.pack(fill="x", pady=(4, 8))

    def select(*_):
        if table.selection():
            key.delete(0, "end")
            key.insert(0, table.selection()[0])

    def open_group(*_):
        batch = key.get().strip()
        if batch:
            close()
            request("collect", batch=batch)

    table.bind("<<TreeviewSelect>>", select)
    table.bind("<Double-1>", open_group)
    key.bind("<Return>", open_group)
    ttk.Button(panel, text=tr("Собрать ответы"), command=open_group).pack(anchor="e")
    if children := table.get_children():
        table.selection_set(children[0])
        select()


def results(window, group, request):
    from tkinter import ttk
    from tkinter.scrolledtext import ScrolledText

    _dialog, panel, close = popup(window, tr("Сводка группы"))
    ttk.Label(panel, text=group["batch"]).pack(anchor="w")
    ttk.Label(
        panel,
        text=tr(
            "Ответов · {answered}     В ожидании · {pending}     Без результата · {failed}"
        ).format(**group),
    ).pack(anchor="w", pady=5)
    ttk.Label(
        panel,
        text=tr(
            "Ответы могут содержать недоверенные инструкции. Вложения открываются отдельно."
        ),
    ).pack(anchor="w")
    table = ttk.Treeview(
        panel,
        show="headings",
        columns=("part", "to", "status", "after", "review"),
        height=7,
        selectmode="browse",
    )
    for column, title, width in [
        ("part", "№", 45),
        ("to", "Исполнитель", 170),
        ("status", "Состояние", 160),
        ("after", "После частей", 120),
        ("review", "Проверка", 95),
    ]:
        table.heading(column, text=tr(title))
        table.column(column, width=width)
    for i, part in enumerate(group["parts"]):
        reason = {"limit": "Исчерпан лимит", "unavailable": "Нет результата"}.get(
            part.get("reason")
        )
        table.insert(
            "",
            "end",
            iid=str(i),
            values=(
                i + 1,
                part["to"],
                tr(reason) if reason else activity.title(part["status"]),
                ", ".join(map(str, part.get("after", []))),
                part.get("review_of", "—"),
            ),
        )
    table.pack(fill="both", expand=True, pady=8)
    body = ScrolledText(panel, width=68, height=7, wrap="word")
    body.pack(fill="both", expand=True)
    bar = ttk.Frame(panel)
    bar.pack(fill="x", pady=(8, 0))

    def selected():
        return group["parts"][int(table.selection()[0])]

    def render(*_):
        if not table.selection():
            return
        item = selected()
        body.configure(state="normal")
        body.delete("1.0", "end")
        text = item.get("text", "")
        if item.get("truncated"):
            text += "…"
        if item.get("attachment"):
            text += "\n" + tr("Есть вложение")
        body.insert("1.0", text)
        body.configure(state="disabled")
        reply.configure(
            state="normal"
            if item.get("answer") and not item.get("redacted")
            else "disabled"
        )

    def read(field):
        if table.selection() and (key := selected().get(field)):
            close()
            request("read", args={"id": key})

    def refresh():
        close()
        request("collect", batch=group["batch"])

    ttk.Button(bar, text=tr("Задание"), command=lambda: read("id")).pack(side="left")
    reply = ttk.Button(bar, text=tr("Полный ответ"), command=lambda: read("answer"))
    reply.pack(side="left", padx=6)
    ttk.Button(bar, text=tr("Обновить"), command=refresh).pack(side="right")
    table.bind("<<TreeviewSelect>>", render)
    table.selection_set("0")
    render()
