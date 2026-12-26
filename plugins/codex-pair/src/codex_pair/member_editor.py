"""Human-reviewed, signed project profiles. Drafts are never shared automatically."""

import json

from . import governance, roles
from .files import CODE, MAX_WIRE, check
from .language import tr
from .membership import encode, validate
from .privacy import safe_error


def prepare(p, key, member, revision):
    doc = p.doc
    check(doc.get("owner") == p.code, "Только владелец")
    check(doc["revision"] == revision, "Состав команды изменился")
    check(isinstance(key, str) and CODE.fullmatch(key), "Проверьте открытый ключ")
    old = doc["members"].get(key)
    check(
        isinstance(member, dict)
        and set(member) == (roles.BASIC | roles.DETAILS) - {"version"},
        "Проверьте поля профиля",
    )
    current = roles.migrate(old) if old else None
    candidate = dict(member, version=1 if current is None else current["version"] + 1)
    roles.verify(candidate, key == p.code, key=p.key)
    check(
        not old
        or dict(current, version=candidate["version"]) != candidate
        or "routing" not in old,
        "Профиль не изменился",
    )
    team = dict(doc["members"])
    team[key] = candidate
    proposed = p.signed_roster(team, revision)
    validate(proposed, p.code)
    check(len(encode(proposed)) + 256 <= MAX_WIRE, "Состав превышает размер пакета")
    return {
        "root": str(p.root),
        "author": p.code,
        "key": key,
        "before": current,
        "after": candidate,
        "revision": revision,
        "recipients": {k: m["name"] for k, m in team.items() if k != p.code},
        "epoch": p.grant_epoch(),
    }


def apply(p, key, member, revision, approved):
    with p.transaction():
        plan = prepare(p, key, member, revision)
        check(plan == approved, "Состав или профиль изменился. Проверьте заново")
        p.edit(key, plan["after"])


def summary(plan):
    return "\n\n".join(
        (
            plan["root"],
            plan["author"],
            tr("Участник · ") + plan["key"],
            tr("Состав · версия ")
            + str(plan["revision"])
            + " → "
            + str(plan["revision"] + 1),
            tr("Сейчас")
            + "\n"
            + json.dumps(plan["before"], ensure_ascii=False, indent=2),
            tr("После изменения")
            + "\n"
            + json.dumps(plan["after"], ensure_ascii=False, indent=2),
            tr("Получатели подписанных настроек")
            + "\n"
            + ("\n".join(f"{n} · {k}" for k, n in plan["recipients"].items()) or "—"),
            tr(
                "Профиль будет виден участникам проекта, включая будущих. Действующие автоответы остановятся. Личные разрешения и ключи останутся на этом устройстве."
            ),
        )
    )


def editor(window, state, request, key, initial=None, *, invitation=None, head=False):
    import tkinter as tk
    from tkinter import messagebox, ttk
    from tkinter.scrolledtext import ScrolledText

    from . import profile_dialogs
    from .presets import parse_preset

    inviting = invitation is not None
    old = None if inviting else state["team"].get(key)
    item = (
        roles.migrate(old)
        if old
        else {
            "role": tr("Исполнитель"),
            "status": "—",
            "skills": [],
            "instructions": "",
            "routing": ["work"],
            "name": "",
            "areas": [],
            "manager": None,
        }
    )
    if not old and initial:
        item.update(initial)
    modern = inviting or governance.modern(state["invite"])
    project = "project" in state["invite"]
    dialog = tk.Toplevel(window)
    dialog.title(tr("Профиль участника"))
    dialog.transient(window)
    dialog.grab_set()
    page = ttk.Frame(dialog, padding=14)
    page.pack(fill="both", expand=True)
    if inviting:
        def cancel():
            dialog.destroy()
            window.grab_set()

        dialog.protocol("WM_DELETE_WINDOW", cancel)
        dialog.bind("<Escape>", lambda _: cancel())
        ttk.Label(page, text=tr("Профиль для приглашения"), font="TkHeadingFont").pack(anchor="w")
    else:
        ttk.Label(page, text=key).pack(anchor="w")
    ttk.Label(
        page,
        text=tr(profile_dialogs.INSTRUCTIONS) if project else tr(
            "Все поля будут видны команде. Указания не запускают инструменты и не добавляются в запросы к модели."
        ),
        wraplength=550,
    ).pack(anchor="w", pady=6)
    tabs = ttk.Notebook(page)
    tabs.pack(fill="both", expand=True)
    base, profile = (ttk.Frame(tabs, padding=12) for _ in range(2))
    tabs.add(base, text=tr("Назначения"))
    tabs.add(profile, text=tr("Роль и навыки"))

    def entry(parent, label, value):
        ttk.Label(parent, text=tr(label)).pack(anchor="w", pady=(6, 2))
        field = ttk.Entry(parent, width=48)
        field.pack(fill="x")
        field.insert(0, value)
        return field

    name = entry(base, "Имя", item["name"])
    if project and not inviting:
        name.configure(state="readonly")
    areas = entry(base, "Области через запятую", ", ".join(item["areas"]))
    managers = {"—": None}
    managers.update(
        {
            m["name"]: k
            for k, m in state["team"].items()
            if k != key and "assign" in roles.routing(m)
        }
    )
    ttk.Label(base, text=tr("Руководитель")).pack(anchor="w", pady=(6, 2))
    manager = ttk.Combobox(base, values=list(managers), state="readonly")
    manager.pack(fill="x")
    manager.current(list(managers.values()).index(item["manager"]))
    if project or (not modern and key == state["public_id"]):
        manager.configure(state="disabled")
    flags = {}
    for flag, title in (("assign", "Выдавать задания"), ("work", "Выполнять задания")):
        flags[flag] = tk.BooleanVar(dialog, value=flag in item["routing"])
        ttk.Checkbutton(base, text=tr(title), variable=flags[flag]).pack(
            anchor="w", pady=(10, 0)
        )

    role = entry(profile, "Роль", item["role"])
    if head or (project and not inviting and key in governance.heads(state["invite"])):
        role.configure(state="readonly")
    status = entry(profile, "Статус", item["status"])
    ttk.Label(profile, text=tr("Навыки · по одному в строке")).pack(
        anchor="w", pady=(6, 2)
    )
    skills = ScrolledText(profile, height=4, width=60, wrap="word")
    skills.pack(fill="both", expand=True)
    skills.insert("1.0", "\n".join(item["skills"]))
    ttk.Label(profile, text=tr("Дополнительные указания")).pack(anchor="w", pady=(6, 2))
    notes = ScrolledText(profile, height=7, width=60, wrap="word")
    notes.pack(fill="both", expand=True)
    notes.insert("1.0", item["instructions"])

    def values():
        return roles.validate(
            role.get(),
            status.get(),
            [s.strip() for s in skills.get("1.0", "end-1c").splitlines() if s.strip()],
            notes.get("1.0", "end-1c"),
        )

    def paste():
        try:
            draft = parse_preset(dialog.clipboard_get())
        except (ValueError, tk.TclError) as error:
            messagebox.showerror(tr("Импорт пресета"), safe_error(error), parent=dialog)
            return
        if not messagebox.askyesno(
            tr("Импорт пресета"),
            tr(
                "Заменить поля редактора? Проверьте указания до сохранения. Права не изменятся."
            ),
            parent=dialog,
            default="no",
        ):
            return
        for field, start, value in (
            (role, 0, draft["role"]),
            (status, 0, draft["status"]),
            (skills, "1.0", "\n".join(draft["skills"])),
            (notes, "1.0", draft["instructions"]),
        ):
            if field == role and role.instate(["readonly"]):
                continue
            field.delete(start, "end")
            field.insert(start, value)
        tabs.select(profile)

    def save():
        try:
            fields = values()
        except ValueError as error:
            messagebox.showerror(
                tr("Проверьте пресет"), safe_error(error), parent=dialog
            )
            return
        route = [k for k, v in flags.items() if v.get()]
        if not modern and key == state["invite"]["owner"] and "assign" in route:
            route.append("across")
        fields.update(
            name=name.get().strip(),
            manager=managers[manager.get()],
            areas=[s.strip() for s in areas.get().split(",") if s.strip()],
            routing=route,
        )
        if inviting:
            try:
                invitation(fields)
            except ValueError as error:
                messagebox.showerror(dialog.title(), tr(safe_error(error)), parent=dialog)
                return
            cancel()
            return
        if project:
            profile_dialogs.request_change(request, state, dialog, "propose", target=key, member=fields)
            return
        if modern:
            request(
                "preview_settings",
                parent=dialog,
                data={"decision": "member", "key": key, "member": fields},
                revision=state["revision"],
            )
            return
        request(
            "preview_member",
            parent=dialog,
            key=key,
            member=fields,
            revision=state["revision"],
        )

    actions = ttk.Frame(page)
    actions.pack(fill="x", pady=(10, 0))
    ttk.Button(actions, text=tr("Вставить JSON"), command=paste).pack(side="left")
    if inviting:
        ttk.Button(actions, text=tr("Отмена"), command=cancel).pack(side="left", padx=6)
    ttk.Button(actions, text=tr("В приглашение" if inviting else "Проверить изменения…"), command=save).pack(
        side="right"
    )
