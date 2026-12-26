"""Read-only agent directory built from the current local panel snapshot."""

from . import governance, permissions, project_leadership, roles
from .language import tr
from .membership import eligible


def sync_label(state, key):
    """Distinguish a current handshake from a queued or historical delivery."""
    receipt = state.get("sync", {}).get(key)
    delivery = state.get("roster_delivery", {}).get(key)
    if key in state.get("isolated", []):
        return tr("Карантин")
    if receipt and receipt["state"] == "conflict":
        return tr("Конфликт версий") + " · " + str(receipt["revision"])
    if state.get("paused"):
        return tr("Участие приостановлено")
    if receipt and receipt["state"] == "current":
        return tr("Согласовано") + " · " + str(receipt["revision"])
    label = tr("Нет подтверждения")
    if delivery == "queued":
        label = tr("Ожидает сверки") if state.get("running") else tr("В очереди до подключения")
    elif delivery in ("rejected", "cancelled"):
        label = tr("Сверка не завершена")
    old = state.get("previous_sync", {}).get(key)
    if old is not None:
        label += " · " + tr("Последняя подтверждённая версия") + " " + str(old)
    return label


def can_sync(state, key):
    doc = state.get("invite", {})
    return bool(doc and key in state["team"] and key != state["public_id"]
                and (governance.modern(doc) or state["public_id"] == doc["owner"])
                and not state.get("paused") and key not in state["isolated"]
                and state.get("sync", {}).get(key, {}).get("state") != "conflict")


def contact(state, key):
    peers = state["policy"].get("peers")
    if state.get("paused"):
        if project_leadership.needs_review(state.get("participation", {})):
            return tr("Смена глав")
        return tr("Карантин")
    if key == state["public_id"]:
        return tr("Мой профиль")
    if key in state["isolated"]:
        return tr("Карантин")
    if state.get("sync", {}).get(key, {}).get("state") == "conflict":
        return tr("Конфликт состава")
    if peers is not None and key not in peers:
        return tr("Запрещён")
    if not permissions.any_exchange(state["policy"], key):
        return tr("Нет обмена")
    if governance.modern(state.get("invite", {})) and not state.get("sync", {}).get(key):
        return tr("Нет подтверждения")
    worker = state.get("worker") or {}
    info = worker.get("contacts", {}).get(key, {})
    path = info.get("path")
    return {
        "direct": tr("Напрямую"),
        "local": tr("Локально"),
        "relay": tr("Ретранслятор"),
    }.get(path, tr("Разрешён")) + (tr(" · свободен") if info.get("slot") else "")


def directory(state, query=""):
    team = state["team"]
    terms = query.casefold().split()
    for key, member in team.items():
        manager = team.get(member["manager"], {})
        labels = (
            member["name"],
            tr("Глава") if key in governance.heads(state["invite"]) else "—",
            member["role"],
            manager.get("name", "—"),
            ", ".join(member["areas"]),
            contact(state, key),
        )
        index = " ".join(
            (*labels, key, member.get("status", ""), *member.get("skills", []))
        ).casefold()
        if all(term in index for term in terms):
            yield key, (*labels, state["active_tasks"].get(key, 0))


def action_view(state, key, side):
    policy = state["policy"]
    team = state["team"]
    user = state["public_id"]
    sender, target = (user, key) if side == "out" else (key, user)
    accepted, reasons = [], []
    for kind, title in permissions.ACTIONS.items():
        if kind == "file":
            continue
        reason = None
        if kind not in policy["types"]:
            reason = tr("отключено для проекта")
        elif not permissions.allowed(policy, key, side, kind):
            reason = tr("запрещено для этого направления")
        elif kind == "task" and not any(
            eligible(team, sender, target, area)
            for area in [None, *team[target]["areas"], *team[sender]["areas"]]
        ):
            reason = tr("ограничение роли или области")
        elif kind == "answer" and not permissions.allowed(
            policy, key, "in" if side == "out" else "out", "task"
        ):
            reason = tr("исходное задание запрещено")
        if reason:
            reasons.append(f"{tr(title)} · {reason}")
        else:
            accepted.append(kind)
    return accepted, reasons


def card(state, key):
    member = state["team"][key]
    policy = state["policy"]
    leaders = governance.heads(state["invite"])
    lines = [
        (tr("Проект · ") + str(state["project"])),
        (
            tr("Состав · версия ")
            + str(state["revision"])
            + " · "
            + (
                tr("Главы")
                + " · "
                + ", ".join(state["team"][k]["name"] for k in leaders)
                if leaders
                else tr("Равноправный проект")
            )
        ),
        (tr("Участник · ") + str(member["name"]) + " · " + str(member["role"])),
        tr("Открытый ключ"),
        key,
        tr("Области · ")
        + (", ".join(member["areas"]) or tr("без ограничения по области")),
        tr("Контакт · ") + contact(state, key),
    ]
    if "routing" in member:
        lines.extend(
            (
                tr("Версия профиля") + " · " + str(member["version"]),
                roles.describe(member),
            )
        )
    sync = state.get("sync", {}).get(key)
    if key != state["public_id"]:
        lines.append(tr("Сверка состава") + " · " + sync_label(state, key))
    delivery = state.get("roster_delivery", {}).get(key)
    if key in state["isolated"] and delivery:
        lines.append(
            tr("Остановка подтверждена")
            if delivery == "delivered"
            else tr("Остановка пока не подтверждена")
        )
    if project_leadership.needs_review(state.get("participation", {})):
        lines.append(tr(project_leadership.REVIEW))
    elif state.get("paused"):
        lines.append(tr("Владелец приостановил обмен и выполнение задач"))
    elif key == state["public_id"]:
        lines.append(tr("Для просмотра разрешений выберите другого участника."))
    elif (
        key in state["isolated"]
        or sync
        and sync["state"] == "conflict"
        or policy.get("peers") is not None
        and key not in policy["peers"]
    ):
        lines.append(tr("Обмен с этим участником остановлен."))
    else:
        allowed = {}
        lines += ["", tr("Локальные разрешения выбранного профиля")]
        for side, title in permissions.SIDES.items():
            items, reasons = action_view(state, key, side)
            allowed[side] = set(items)
            names = [tr(permissions.ACTIONS[kind]) for kind in items]
            lines += [tr(title) + " · " + (", ".join(names) or tr("нет")), *reasons]
            if not permissions.allowed(policy, key, side, "file"):
                lines.append(
                    tr("Файлы") + " · " + tr("запрещено для этого направления")
                )
        files = set(policy["files"])
        files.update(
            path for path, peers in policy.get("file_peers", {}).items() if key in peers
        )
        accept = (
            allowed["in"]
            and permissions.allowed(policy, key, "in", "file")
            and (state["accept_files"] or key in (policy.get("accept_from") or []))
        )
        if not permissions.allowed(policy, key, "out", "file") or not allowed["out"]:
            files.clear()
        auto = permissions.auto(policy, key) and "task" in allowed["in"]
        lines.extend(
            [
                "",
                tr("Приём файлов · ") + (tr("да") if accept else tr("нет")),
                tr("Автоответы в политике · ") + (tr("да") if auto else tr("нет")),
                tr("Файлы для отправки"),
                *(sorted(files) if files else ["—"]),
                "",
                tr(
                    "Назначение задач зависит также от иерархии и области. Для автоответов нужен запущенный обработчик с доступным лимитом. Получатель проверяет свои права отдельно."
                ),
            ]
        )
    return "\n".join(lines)


def hierarchy(state, query=""):
    """Emit the matching forest parent first, including unassigned contributors."""
    rows = dict(directory(state, query))
    children = {}
    for key in rows:
        parent = state["team"][key]["manager"]
        children.setdefault(parent if parent in rows else "", []).append(key)
    leaders = governance.heads(state["invite"])
    for group in children.values():
        group.sort(key=lambda k: (k not in leaders, rows[k][0]), reverse=True)
    pending = [("", k) for k in children.get("", [])]
    while pending:
        parent, key = pending.pop()
        yield parent, key, rows[key]
        pending.extend((key, child) for child in children.get(key, []))
