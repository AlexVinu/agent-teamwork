"""Human-reviewed changes to a single local contact, with no grants from the roster."""

import hashlib

from . import governance, permissions, project_roster
from .files import check, read_file, safe_name
from .language import tr
from .membership import eligible
from .privacy import secret_check

CHANGED = "Участник, права, файлы или очередь изменились. Проверьте заново."
BLOCKED = "Проверьте общие ограничения в окне «Права»."
MANUAL = "Автоответы и резервное назначение для этого участника будут выключены."
FILES = "Разрешение распространяется на будущие версии файлов по этим путям. Сохранение прав файлы не отправляет."


def available(state, key):
    return ("directions" in state["policy"] and key in state["team"] and key != state["public_id"]
            and not state.get("paused") and key not in state["isolated"]
            and state.get("sync", {}).get(key, {}).get("state") != "conflict")


def access(policy, key, accept_all):
    """Describe only the locally enabled directions, subject to signed routing at use time."""
    codes = [f"{side}.{kind}" for side in permissions.SIDES for kind in permissions.ACTIONS
             if permissions.allowed(policy, key, side, kind)]
    if not accept_all and key not in (policy.get("accept_from") or []) and "in.file" in codes:
        codes.remove("in.file")
    personal = sorted(path for path, group in policy.get("file_peers", {}).items() if key in group)
    return dict(directions=codes, files=personal if "out.file" in codes else [],
                shared=sorted(policy["files"]) if "out.file" in codes else [],
                auto=key in policy["auto"], fallback=key in policy.get("fallback", []))


def consequences(p, key):
    """Follow the queue's dependency trigger, including jobs assigned to other members."""
    rows = p.db.execute("""
        WITH RECURSIVE affected(id,dependent) AS (
            SELECT id,0 FROM q WHERE side='out' AND status IN ('queued','waiting')
            AND kind!='roster' AND peer=?
            UNION
            SELECT d.task,1 FROM dependencies d JOIN affected a ON d.prerequisite=a.id
            JOIN q ON d.task=q.id WHERE q.status='waiting'
        )
        SELECT q.id,max(a.dependent) FROM q JOIN affected a ON q.id=a.id
        GROUP BY q.rowid ORDER BY q.rowid
    """, (key,))
    cancelled, blocked = [], []
    for item, dependent in rows:
        (blocked if dependent else cancelled).append(item)
    return dict(cancelled=cancelled, blocked=blocked,
                approvals=[k for k, in p.db.execute("SELECT id FROM approvals ORDER BY rowid")],
                running=[k for k, in p.db.execute(
                    "SELECT id FROM q WHERE side='in' AND status='running' ORDER BY rowid")])


MODEL_ACCESS = {"assign": ("out.task", "in.answer", "in.file"),
                "build": ("in.task", "out.answer", "out.file")}


def _change(p, key, directions, files, profile, revision, epoch, *, blender=None, daily=None):
    p.ensure_active()
    doc, policy = p.doc, p.policy
    check(doc and p.code == profile and doc["revision"] == revision and epoch == p.grant_epoch()
          and key in doc["members"] and key != profile and "directions" in policy
          and not p.paused() and not p.isolated(key) and not p.conflict(key), CHANGED)
    accept_all = p.get("accept_files", False)
    before = access(policy, key, accept_all)
    contacts = doc["members"].keys() - {p.code}
    mask = permissions.validate({key: directions}, contacts)[key]
    if blender is not None:
        check(blender in MODEL_ACCESS and project_roster.active(doc)
              and (profile if blender == "assign" else key) in governance.heads(doc)
              and set(mask) == set(before["directions"]).union(MODEL_ACCESS[blender])
              and files == before["files"], CHANGED)
        if blender == "build":
            check(p.provider == "codex" and type(daily) is int and 1 <= daily <= 10000
                  and policy.get("daily") in (None, daily), "Проверьте суточный лимит автоответов")
            check(not policy["files"] or "out.file" in before["directions"],
                  "Сначала проверьте общие файлы в окне «Права»")
        else:
            check(daily is None, CHANGED)
    else:
        check(daily is None, CHANGED)
    check(all(item.endswith(".file") or item.split(".")[1] in policy["types"] for item in mask), BLOCKED)
    team = doc["members"]
    for side in permissions.SIDES:
        if f"{side}.task" in mask and f"{side}.task" not in before["directions"]:
            sender, target = (profile, key) if side == "out" else (key, profile)
            check(any(eligible(team, sender, target, area)
                      for area in (None, *team[sender]["areas"], *team[target]["areas"])),
                  "Назначение запрещено ролью или областью работы.")
        if f"{side}.file" in mask:
            check(any(f"{side}.{kind}" in mask for kind in ("message", "task", "answer")),
                  "Для файлов нужно разрешить обмен в том же направлении.")
    check(isinstance(files, list) and all(isinstance(name, str) for name in files)
          and len(set(files)) == len(files) and not set(files).intersection(policy["files"])
          and (not files or "out.file" in mask), "Проверьте персональный список файлов")
    matrix = permissions.validate(policy["directions"], contacts)
    matrix.pop(key, None)
    if mask:
        matrix[key] = mask
    updated = dict(policy, directions=matrix)
    if mask and policy.get("peers") is not None and key not in policy["peers"]:
        updated["peers"] = [*policy["peers"], key]
    for field in ("auto", "fallback", "accept_from"):
        if blender is not None and field != "accept_from":
            continue
        if key in (policy.get(field) or []):
            updated[field] = [other for other in policy[field] if other != key]
    if blender == "build":
        updated["daily"] = daily
        updated["auto"] = list(dict.fromkeys([*policy["auto"], key]))
    if "in.file" in mask and not accept_all:
        updated["accept_from"] = [*(updated.get("accept_from") or []), key]
    removed = sorted(name for name, group in policy.get("file_peers", {}).items()
                     if key in group and name not in files)
    shares = {name: [other for other in group if other != key]
              for name, group in policy.get("file_peers", {}).items()}
    for path in sorted(files):
        shares.setdefault(path, []).append(key)
    if shares:
        updated["file_peers"] = {name: group for name, group in shares.items() if group}
    after = access(updated, key, accept_all)
    check(after != before or removed or policy.get("daily") != updated.get("daily"), "Права не изменились")
    # Only new access requires reading a file. Revocation must work after deletion.
    new = set(after["files"] + after["shared"]) - set(before["files"] + before["shared"])
    fingerprints = {}
    for path in sorted(new):
        secret_check(path, key=p.key)
        body = read_file(p.root, path)
        secret_check(body, key=p.key)
        fingerprints[path] = hashlib.sha256(body.encode()).hexdigest()
    plan = dict(project=str(p.root), project_id=governance.project_id(doc), profile=profile, key=key,
                name=doc["members"][key]["name"], revision=revision, digest=governance.fingerprint(doc),
                epoch=epoch, before=before, after=after, files=fingerprints, removed=removed, add_contact=(
                    policy.get("peers") != updated.get("peers")), **consequences(p, key))
    if blender is not None:
        plan.update(blender=blender, daily=daily)
    return plan, updated


def preview(p, **fields):
    with p.transaction():
        return _change(p, **fields)[0]


def apply(p, confirmed, **fields):
    from . import git_renew

    with p.transaction():
        view, policy = _change(p, **fields)
        check(view == confirmed, CHANGED)
        previous = p.policy
        p._apply_policy(policy, peer=view["key"], cancel=view["cancelled"])
        git_renew.contact_changed(p, previous, view)
        for item in view["blocked"]:
            check(p.db.execute("SELECT status FROM q WHERE id=?", (item,)).fetchone() == ("blocked",), CHANGED)


def summary(plan):
    lines = [plan["project"], tr("ID проекта") + " · " + plan["project_id"],
             tr("Мой ключ") + " · " + plan["profile"], plan["name"] + " · " + plan["key"]]
    if plan["add_contact"]:
        lines.append(tr("Добавить участника в разрешённые контакты этого профиля."))
    for name, title in (("before", "Сейчас"), ("after", "После изменения")):
        policy = plan[name]
        lines.extend(("", tr(title)))
        for side, label in permissions.SIDES.items():
            items = [tr(caption) for kind, caption in permissions.ACTIONS.items()
                     if f"{side}.{kind}" in policy["directions"]]
            lines.append(tr(label) + " · " + (", ".join(items) or tr("нет")))
        for kind, label in (("shared", "Файлы для всех разрешённых контактов"),
                            ("files", "Персональные разрешения")):
            if policy[kind]:
                lines += [tr(label), *policy[kind]]
    lines.append("")
    if plan["removed"]:
        lines += [tr("Отозвать персональные разрешения на файлы"), *plan["removed"]]
    if "out.file" in plan["after"]["directions"]:
        lines.append(tr(FILES))
        if "out.task" in plan["after"]["directions"]:
            lines.append(tr("Для правок кода дополнительно действуют ограничения Git."))
    if plan.get("blender") == "build":
        lines += [tr("Разрешить автоответы этому главе. Общий лимит за 24 часа") + " · " + str(plan["daily"]),
                  tr("Для моделей запускайте «Только Blender». При обычном запуске с автоответами этот глава сможет поручать и текстовые задания.")]
    elif plan.get("blender") == "assign":
        lines.append(tr("Разрешить модели и обычные текстовые вложения от этого участника."))
    elif plan["before"]["auto"] or plan["before"]["fallback"]:
        lines.append(tr(MANUAL))
    lines += [tr("Изменения действуют только на этом устройстве. У второй стороны свои разрешения."),
              tr("Ранее переданные копии файлов могут остаться у получателей."),
              tr("Текущие автоответы профиля остановятся. Неподтверждённые запросы нужно будет создать заново.")]
    for field, label in (("cancelled", "Отменятся отправки этому участнику"),
                         ("blocked", "Остановятся зависимые задания"),
                         ("running", "Прервётся выполнение"),
                         ("approvals", "Истекут запросы подтверждения")):
        if plan[field]:
            lines.extend(("", tr(label), *plan[field]))
    return "\n".join(lines)


TEXT_TEMPLATES = {
    "Поручать": ("out.task", "in.answer"),
    "Выполнять": ("in.task", "out.answer"),
    "Переписка": ("in.message", "out.message"),
    "В обе стороны": ("in.message", "out.message", "out.task", "in.task", "out.answer", "in.answer"),
}
TEMPLATE_DETAILS = {
    "Поручать": "Вы отправляете задания и принимаете ответы. Участнику нужно выбрать «Выполнять».",
    "Выполнять": "Вы принимаете задания и отвечаете вручную. Главе нужно выбрать «Поручать».",
    "Переписка": "Обе стороны могут отправлять и получать сообщения, если выберут «Переписка».",
    "В обе стороны": "Разрешите друг другу переписку, задания и ответы в обоих направлениях.",
}


def local_mode(state, key):
    if key not in state["team"] or key == state["public_id"]:
        return "—"
    if state.get("paused") or key in state["isolated"] or state.get("sync", {}).get(key, {}).get("state") == "conflict":
        return "Заблокировано"
    policy = state["policy"]
    if not permissions.any_exchange(policy, key):
        return "Нет обмена"
    directions = set(access(policy, key, state["accept_files"])["directions"])
    return next((title for title, codes in TEXT_TEMPLATES.items() if directions == set(codes)), "Свои права")


def guidance(state, key):
    """Distinguish local authorization from membership, a running worker and a known live peer."""
    if state.get("paused"):
        return tr("Обмен приостановлен. Откройте настройки управления проектом.")
    if not state["revision"]:
        return tr("Профиль готов. Для вступления откройте приглашение главы.")
    if not key:
        if len(state["team"]) == 1:
            return tr("Пригласите участника. После вступления каждый выберет свои права.")
        return tr("Выберите участника, чтобы проверить права и доступность.")
    if key not in state["team"]:
        return tr("По правилам этого проекта вы можете связываться только с главами.")
    if key in state["isolated"] or state.get("sync", {}).get(key, {}).get("state") == "conflict":
        return tr("Обмен заблокирован. Проверьте карантин и состав команды в настройках.")
    policy = state["policy"]
    name = state["team"][key]["name"]
    if not permissions.any_exchange(policy, key):
        return name + " · " + tr("В проекте. Выберите «Права участника». Свои права второй участник настраивает сам.")
    mode = local_mode(state, key)
    worker = state.get("worker") or {}
    if not state.get("running") and not worker:
        status = tr("На обоих устройствах выберите режим через «Связь выключена» вверху.")
    elif key in worker.get("contacts", {}):
        status = tr("Был контакт. Готовность к обмену зависит и от прав второй стороны.")
    else:
        status = tr("Связь запущена. Доступность второй стороны пока неизвестна.")
    return name + " · " + tr(mode) + " · " + status


def direction_summary(access):
    if not access["directions"]:
        return tr("Обмен закрыт")
    lines = []
    for side, label in permissions.SIDES.items():
        items = [tr(caption) for kind, caption in permissions.ACTIONS.items()
                 if f"{side}.{kind}" in access["directions"]]
        lines.append(tr(label) + " · " + (", ".join(items) or tr("нет")))
    return "      ".join(lines)


def text_preview(plan, *, active=False):
    """Keep revocations and queue side effects visible before the confirm button."""
    lines = [tr("После изменения") + "    " + direction_summary(plan["after"])]
    if plan["add_contact"]:
        lines.append(tr("Добавить участника в разрешённые контакты этого профиля."))
    if plan["before"]["auto"] or plan["before"]["fallback"]:
        lines.append(tr(MANUAL))
    for field, label in (("removed", "Отозвать персональные разрешения на файлы"),
                         ("cancelled", "Отменятся отправки этому участнику"),
                         ("blocked", "Остановятся зависимые задания"),
                         ("running", "Прервётся выполнение"),
                         ("approvals", "Истекут запросы подтверждения")):
        if plan[field]:
            lines.append(tr(label) + " · " + ", ".join(plan[field]))
    if active or plan["before"]["directions"] or plan["approvals"] or plan["running"]:
        lines.append(tr("Текущие автоответы профиля остановятся. Неподтверждённые запросы нужно будет создать заново."))
    return "\n".join(lines)


def quick(window, state, key, request, *, connection=None):
    """Preview a single peer's effective rights before a distinct, explicit local decision."""
    from tkinter import ttk
    from . import controls, ui_pages as pages, ui_shell

    check(available(state, key), CHANGED)
    policy = state["policy"]
    contact = state["team"][key]
    old = access(policy, key, state["accept_files"])
    box = pages.Page(window, tr("Права участника"))
    box.connection_choice = connection
    body = ttk.Frame(box, padding=(22, 16))
    body.pack(fill="both", expand=True)
    project = (state["invite"].get("project") or {}).get("title", "")
    heading = "  ·  ".join(filter(None, (project, contact["name"], contact["role"])))
    ttk.Label(body, text=heading, style="Section.TLabel", wraplength=680).pack(anchor="w")
    ttk.Label(body, text=tr("Открытый ключ участника") + " · " + key, style="Muted.TLabel",
              wraplength=700).pack(anchor="w", pady=(2, 10))
    ttk.Label(body, text=tr("Сейчас") + "    " + direction_summary(old),
              wraplength=680).pack(anchor="w", pady=(0, 10))
    ttk.Label(body, text=tr("Доступ на этом устройстве"), style="Strong.TLabel").pack(anchor="w", pady=(0, 6))
    row = ui_shell.flow(body)
    buttons = {}
    detail = ttk.Label(body, wraplength=680)
    detail.pack(fill="x", pady=(0, 8))
    review = ttk.Label(body, wraplength=670, justify="left", style="Highlight.TLabel")
    review.pack(fill="x", pady=(0, 9))
    actions = ui_shell.flow(body)
    approved = None

    def commit():
        if approved is not None:
            view, fields = approved
            request("apply_contact", parent=box, confirmed=view, **fields)

    def show_review():
        if approved is not None:
            controls.confirm(box, tr("Все изменения"), summary(approved[0]), None)

    apply = ui_shell.button(actions, tr("Подтвердить права"), commit, primary=True)
    ui_shell.button(actions, tr("Пока не разрешать"), box.destroy)
    details = ui_shell.button(actions, tr("Все изменения"), show_review)
    details.configure(state="disabled")
    ttk.Label(body, text=tr("Изменения действуют только на этом устройстве. У второй стороны свои разрешения."),
              wraplength=680, style="Muted.TLabel").pack(anchor="w")

    def manual():
        box.destroy()
        editor(window, state, key, request)

    def complete(view, fields):
        nonlocal approved
        if not box.winfo_exists():
            return
        review.configure(text=text_preview(view, active=bool((state.get("worker") or {}).get("auto"))))
        approved = view, fields
        apply.configure(state="normal")
        details.configure(state="normal")
        for control in buttons.values():
            control.configure(state="normal")
        box.resize()

    def choose(name):
        nonlocal approved
        approved = None
        apply.configure(state="disabled")
        details.configure(state="disabled")
        for title, control in buttons.items():
            control.configure(style="Current.TButton" if name == title else "TButton")
        row.schedule()
        codes = TEXT_TEMPLATES[name]
        detail.configure(text=tr(TEMPLATE_DETAILS[name]) + "\n" +
                         tr("Только текст. Файлы, автоответы и сеть не включаются."))
        if set(codes) == set(old["directions"]) and not (old["auto"] or old["fallback"]):
            review.configure(text=tr("Эти права уже действуют."))
            return
        if not all(code.split(".")[1] in policy["types"] for code in codes):
            review.configure(text=tr(BLOCKED))
            return
        review.configure(text=tr("Подождите…"))
        for control in buttons.values():
            control.configure(state="disabled")
        request("preview_contact", parent=box, key=key, profile=state["public_id"],
                revision=state["revision"], epoch=state["policy_state"]["epoch"],
                directions=list(codes), files=[])

    def failed(message):
        review.configure(text=message)
        for control in buttons.values():
            control.configure(state="normal")

    box.preview_rights = complete
    box.failed_rights = failed
    for name in TEXT_TEMPLATES:
        buttons[name] = ui_shell.button(row, tr(name), lambda title=name: choose(title))
    buttons["custom"] = ui_shell.button(row, tr("Настроить вручную"), manual)
    if connection is None and state.get("connection"):
        from . import blender_panel

        def capability(mode):
            box.destroy()
            blender_panel.dialog(window, state, request, mode, key=key)

        tools = []
        if key in blender_panel.choices(state, "assign").values():
            tools.append(("assign", tr("Принимать модели…")))
        if state.get("provider") == "codex" and key in blender_panel.choices(state, "build").values():
            tools.append(("build", tr("Создавать модели…")))
        if tools:
            ttk.Label(body, text=tr("Инструменты исполнителя"), style="Strong.TLabel").pack(anchor="w", pady=(14, 6))
            bar = ui_shell.flow(body)
            for mode, title in tools:
                ui_shell.button(bar, title, lambda name=mode: capability(name))
    active = next((title for title, codes in TEXT_TEMPLATES.items() if set(old["directions"]) == set(codes)), None)
    if active or not old["directions"]:
        choose(active or ("Поручать" if state["public_id"] in state["heads"] else "Выполнять"))
    else:
        apply.configure(state="disabled")
        detail.configure(text=tr("Действуют индивидуальные настройки. Выберите шаблон или настройте вручную."))
        review.configure(text=tr("Изменения вступят в силу только после подтверждения."))


def editor(window, state, key, request):
    from . import ui_pages as pages, ui_shell
    import tkinter as tk
    from pathlib import Path
    from tkinter import filedialog, ttk

    from .privacy import safe_error

    check(available(state, key), CHANGED)
    policy = state["policy"]
    old = access(policy, key, state["accept_files"])
    box = pages.Page(window)
    box.title(tr("Права участника"))
    page = ttk.Frame(box, padding=14)
    page.pack(fill="both", expand=True)
    member = state["team"][key]
    ttk.Label(page, text=member["name"] + " · " + member["role"] + "\n" + key,
              wraplength=560).pack(anchor="w")
    ttk.Label(page, text=tr("Изменения действуют только на этом устройстве. У второй стороны свои разрешения."),
              wraplength=560).pack(anchor="w", pady=6)
    choices = ttk.Frame(page)
    choices.pack(fill="x", pady=4)
    flags = {code: tk.BooleanVar(page, value=code in old["directions"]) for code in permissions.CODES}
    for col, label in enumerate(permissions.SIDES.values(), 1):
        ttk.Label(choices, text=tr(label)).grid(row=0, column=col, padx=8)
    for row, (kind, title) in enumerate(permissions.ACTIONS.items(), 1):
        ttk.Label(choices, text=tr(title)).grid(row=row, column=0, sticky="w")
        for col, side in enumerate(permissions.SIDES, 1):
            enabled = kind in policy["types"] or kind == "file"
            ttk.Checkbutton(choices, variable=flags[f"{side}.{kind}"],
                            state="normal" if enabled else "disabled").grid(row=row, column=col, pady=1)

    def preset(codes):
        for code, flag in flags.items():
            flag.set(code in codes)

    presets = ui_shell.flow(page)
    for title, codes in (*TEXT_TEMPLATES.items(), ("Закрыть обмен", ())):
        allowed = all(code.split(".")[1] in policy["types"] for code in codes)
        ui_shell.button(presets, tr(title), lambda c=codes: preset(c)).configure(
            state="normal" if allowed else "disabled")
    if set(policy["types"]) != {"task", "message", "answer"}:
        ttk.Label(page, text=tr(BLOCKED), wraplength=560).pack(anchor="w")
    ttk.Label(page, text=tr("Файлы для отправки") + " · " + tr("Выберите файлы только для этого участника."),
              wraplength=560).pack(anchor="w", pady=4)
    paths = tk.Listbox(page, height=5, width=58, exportselection=False, selectmode="extended")
    paths.pack(fill="both", expand=True)
    common = set(policy["files"])
    selected = set(old["files"])

    def draw(*_):
        paths.delete(0, "end")
        sending = flags["out.file"].get()
        if sending:
            for name in sorted(common):
                paths.insert("end", tr("Общий") + " · " + name)
            for name in sorted(selected):
                paths.insert("end", name)
        remove_button.configure(state="normal" if selected and sending else "disabled")

    def add():
        names = filedialog.askopenfilenames(parent=box, initialdir=state["project"])
        if not names:
            return
        try:
            relative = {safe_name(Path(name).relative_to(state["project"]).as_posix()) for name in names}
        except ValueError:
            pages.showerror(box.title(), tr("Выберите безопасные файлы внутри проекта."), parent=box)
            return
        selected.update(relative - common)
        flags["out.file"].set(True)

    def remove():
        rows = sorted(selected)
        for index in paths.curselection():
            if index >= len(common):
                selected.discard(rows[index - len(common)])
        draw()

    bar = ttk.Frame(page)
    bar.pack(fill="x", pady=6)
    ttk.Button(bar, text=tr("Добавить файлы…"), command=add).pack(side="left")
    remove_button = ttk.Button(bar, text=tr("Убрать выбранные"), command=remove)
    remove_button.pack(side="left", padx=4)
    flags["out.file"].trace_add("write", draw)
    draw()
    if common:
        ttk.Label(page, text=tr("Общие файлы меняются в окне «Права»."), wraplength=560).pack(anchor="w")
    if old["auto"] or old["fallback"]:
        ttk.Label(page, text=tr(MANUAL), wraplength=560).pack(anchor="w")

    def submit():
        request("preview_contact", parent=box, key=key, profile=state["public_id"],
                revision=state["revision"], epoch=state["policy_state"]["epoch"],
                directions=[c for c, f in flags.items() if f.get()],
                files=sorted(selected) if flags["out.file"].get() else [])

    bottom = ttk.Frame(page)
    bottom.pack(fill="x", pady=(8, 0))
    ttk.Button(bottom, text=tr("Отмена"), command=box.destroy).pack(side="left")
    ttk.Button(bottom, text=tr("Проверить изменения…"), command=submit).pack(side="right")
    return box
