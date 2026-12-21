"""Read-only agent directory built from the current local panel snapshot."""


def contact(state, key):
    peers = state["policy"].get("peers")
    if key == state["public_id"]:
        return "Мой профиль"
    if key in state["isolated"]:
        return "Карантин"
    if peers is not None and key not in peers:
        return "Запрещён"
    if not state["policy"]["types"]:
        return "Нет обмена"
    worker = state.get("worker") or {}
    info = worker.get("contacts", {}).get(key, {})
    path = info.get("path")
    return {"direct": "Напрямую", "local": "Локально", "relay": "Ретранслятор"}.get(
        path, "Разрешён"
    ) + (" · свободен" if info.get("slot") else "")


def directory(state, query=""):
    team = state["team"]
    terms = query.casefold().split()
    for key, member in team.items():
        manager = team.get(member["manager"], {})
        labels = (
            member["name"],
            "Глава" if key == state["invite"].get("owner") else "—",
            member["role"],
            manager.get("name", "—"),
            ", ".join(member["areas"]),
            contact(state, key),
        )
        index = " ".join((*labels, key)).casefold()
        if all(term in index for term in terms):
            yield key, (*labels, state["active_tasks"].get(key, 0))


def card(state, key):
    member = state["team"][key]
    policy = state["policy"]
    owner = state["invite"]["owner"]
    lines = [
        f"Проект · {state['project']}",
        f"Состав · версия {state['revision']} · глава {state['team'][owner]['name']}",
        f"Участник · {member['name']} · {member['role']}",
        "Открытый ключ",
        key,
        "Области · " + (", ".join(member["areas"]) or "без ограничения по области"),
        "Контакт · " + contact(state, key),
    ]
    if key == state["public_id"]:
        lines.append("Для просмотра разрешений выберите другого участника.")
    elif (
        key in state["isolated"]
        or policy.get("peers") is not None
        and key not in policy["peers"]
    ):
        lines.append("Обмен с этим участником остановлен.")
    else:
        kinds = set(policy["types"])
        files = set(policy["files"])
        files.update(
            path for path, peers in policy.get("file_peers", {}).items() if key in peers
        )
        accept = state["accept_files"] or key in (policy.get("accept_from") or [])
        auto = key in policy["auto"] and {"task", "answer"} <= kinds
        lines.extend(
            [
                "",
                "Локальные разрешения выбранного профиля",
                "Типы обмена · " + (", ".join(sorted(kinds)) or "нет"),
                "Приём файлов · " + ("да" if kinds and accept else "нет"),
                "Автоответы в политике · " + ("да" if auto else "нет"),
                "Файлы для отправки",
                *(sorted(files) if kinds and files else ["—"]),
                "",
                "Назначение задач зависит также от иерархии и области. Для автоответов нужен запущенный обработчик с доступным лимитом. Получатель проверяет свои права отдельно.",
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
    owner = state["invite"].get("owner")
    for group in children.values():
        group.sort(key=lambda k: (k != owner, rows[k][0]), reverse=True)
    pending = [("", k) for k in children.get("", [])]
    while pending:
        parent, key = pending.pop()
        yield parent, key, rows[key]
        pending.extend((key, child) for child in children.get(key, []))
