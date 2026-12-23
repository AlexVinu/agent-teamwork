"""Private, versioned project drafts. Never injected into model or transport data."""

import json

from .language import tr
from .privacy import safe_error
from .store import Project, check, secret_check


def validate(role, status, skills, instructions):
    def label(value):
        check(
            isinstance(value, str)
            and 0 < len(value.strip()) <= 100
            and value.isprintable(),
            tr("Укажите название от 1 до 100 печатных символов"),
        )
        secret_check(value)
        return value.strip()

    check(
        isinstance(skills, list) and len(skills) <= 32, tr("Допускается до 32 навыков")
    )
    names = [label(s) for s in skills]
    check(len({s.casefold() for s in names}) == len(names), tr("Навык указан дважды"))
    check(
        isinstance(instructions, str)
        and len(instructions) <= 8000
        and "\0" not in instructions,
        tr("Указания должны занимать до 8000 символов"),
    )
    secret_check(instructions)
    return {
        "role": label(role),
        "status": label(status),
        "skills": names,
        "instructions": instructions.strip(),
    }


def parse_preset(raw):
    check(
        isinstance(raw, str) and len(raw.encode("utf-8")) <= 65536,
        tr("Нужен JSON до 64 КиБ"),
    )
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise ValueError(tr("Неверный JSON пресета")) from exc
    check(
        isinstance(data, dict)
        and set(data) == {"role", "status", "skills", "instructions"},
        tr("Пресет должен содержать только роль, статус, навыки и инструкции"),
    )
    return validate(**data)


async def drafts(panel, root, public_id, *, expected=None, fields=None):
    check(root in panel.folders(), tr("Сначала откройте проект"))
    project = Project(root, agent=panel.agent)
    try:
        await project.verify()
        check(project.code == public_id, tr("Профиль изменился"))
        with project.db:
            project.db.execute("BEGIN IMMEDIATE" if fields is not None else "BEGIN")
            history = project.get("local_presets", [])
            if fields is not None:
                current = history[0]["version"] if history else 0
                check(
                    type(expected) is int and expected == current,
                    tr(
                        "Черновик изменён в другом окне. Скопируйте правки и откройте заново."
                    ),
                )
                checked = validate(**fields)
                history = [{"version": current + 1, **checked}, *history[:19]]
                project.save("local_presets", history)
            return history
    finally:
        if project.db:
            project.db.close()


def editor(window, history, save):
    import tkinter as tk
    from tkinter import messagebox, ttk
    from tkinter.scrolledtext import ScrolledText

    dialog = tk.Toplevel(window)
    dialog.title(tr("Мой пресет · локальный черновик"))
    dialog.transient(window)
    dialog.grab_set()
    page = ttk.Frame(dialog, padding=16)
    page.pack(fill="both", expand=True)
    ttk.Label(
        page,
        text=tr("Только для моего профиля в этой папке"),
        font=("Helvetica", 15, "bold"),
    ).pack(anchor="w")
    ttk.Label(
        page,
        text=tr(
            "Черновик не передаётся команде и модели. Действующие права не меняются."
        ),
    ).pack(anchor="w", pady=6)
    versions = ttk.Combobox(
        page,
        state="readonly",
        values=[(tr("Версия ") + str(h["version"])) for h in history],
    )
    if history:
        versions.pack(fill="x", pady=5)
        versions.current(0)
    inputs = {}
    for name, caption in (
        ("role", tr("Роль")),
        ("status", tr("Статус")),
        ("skills", tr("Навыки · по одному в строке")),
        ("instructions", tr("Дополнительные указания")),
    ):
        ttk.Label(page, text=caption).pack(anchor="w", pady=(6, 2))
        if name in ("role", "status"):
            field = ttk.Entry(page)
            field.pack(fill="x")
        else:
            field = ScrolledText(
                page, width=64, height=4 if name == "skills" else 7, wrap="word"
            )
            field.pack(fill="both", expand=True)
        inputs[name] = field

    def populate(data):
        for name, field in inputs.items():
            if name in ("role", "status"):
                field.delete(0, "end")
                field.insert(0, data[name])
            else:
                field.delete("1.0", "end")
                field.insert(
                    "1.0", "\n".join(data[name]) if name == "skills" else data[name]
                )

    def load_version(*_):
        populate(history[versions.current()])

    if history:
        load_version()
        versions.bind("<<ComboboxSelected>>", load_version)

    def commit(copy_only=False):
        try:
            fields = validate(
                inputs["role"].get(),
                inputs["status"].get(),
                [
                    s.strip()
                    for s in inputs["skills"].get("1.0", "end-1c").splitlines()
                    if s.strip()
                ],
                inputs["instructions"].get("1.0", "end-1c"),
            )
        except ValueError as exc:
            messagebox.showerror(tr("Проверьте пресет"), safe_error(exc), parent=dialog)
            return
        if copy_only:
            dialog.clipboard_clear()
            dialog.clipboard_append(json.dumps(fields, ensure_ascii=False, indent=2))
            return
        save(dialog, history[0]["version"] if history else 0, fields)

    def paste():
        try:
            draft = parse_preset(dialog.clipboard_get())
        except (ValueError, tk.TclError) as exc:
            messagebox.showerror(tr("Импорт пресета"), safe_error(exc), parent=dialog)
            return
        if messagebox.askyesno(
            tr("Импорт пресета"),
            tr(
                "Заменить поля редактора? Проверьте указания до сохранения. Права не изменятся."
            ),
            parent=dialog,
            default="no",
        ):
            populate(draft)

    buttons = ttk.Frame(page)
    buttons.pack(fill="x", pady=(12, 0))
    ttk.Button(buttons, text=tr("Копировать"), command=lambda: commit(True)).pack(
        side="left"
    )
    ttk.Button(buttons, text=tr("Вставить JSON"), command=paste).pack(side="left")
    ttk.Button(buttons, text=tr("Сохранить новую версию"), command=commit).pack(
        side="right"
    )
