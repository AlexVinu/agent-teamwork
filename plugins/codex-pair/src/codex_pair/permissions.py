"""Local directional restrictions keyed by the other agent's public key.

Older projects keep their existing upper bounds. Once configured, every
unlisted peer and action is denied, including peers added after review.
No roster, preset, task or tool can grant a local right.
"""

from .files import check
from .language import tr

SIDES = {"in": "Входящие", "out": "Исходящие"}
ACTIONS = {
    "message": "Сообщения",
    "task": "Задания",
    "answer": "Ответы",
    "file": "Файлы",
}
CODES = tuple(f"{side}.{kind}" for side in SIDES for kind in ACTIONS)


def validate(matrix, others):
    check(
        isinstance(matrix, dict) and matrix.keys() <= set(others),
        "Неизвестный участник в правах обмена",
    )
    for grants in matrix.values():
        check(
            isinstance(grants, list)
            and all(type(value) is str and value in CODES for value in grants)
            and len(set(grants)) == len(grants),
            "Неверные направления обмена",
        )
    return {key: [c for c in CODES if c in values] for key, values in matrix.items()}


def allowed(policy, key, side, kind):
    """Apply the contact and type limits before the local direction mask."""
    peers = policy.get("peers")
    if peers is not None and key not in peers:
        return False
    if kind != "file" and kind not in policy["types"]:
        return False
    if kind not in ACTIONS or side not in SIDES:
        return False
    if "directions" not in policy:
        return True
    matrix = policy["directions"]
    if not isinstance(matrix, dict):
        return False
    row = matrix.get(key)
    return (
        isinstance(row, list)
        and all(isinstance(value, str) and value in CODES for value in row)
        and len(row) == len(set(row))
        and f"{side}.{kind}" in row
    )


def any_exchange(policy, key):
    return any(
        allowed(policy, key, side, kind)
        for side in SIDES
        for kind in ("message", "task", "answer")
    )


def auto(policy, key):
    return (
        key in policy["auto"]
        and allowed(policy, key, "in", "task")
        and allowed(policy, key, "out", "answer")
    )


def available(state, key, side, kind):
    """Advisory view, also rechecked by the project under its database lock."""
    return (
        not state.get("paused")
        and key in state["team"]
        and key != state["public_id"]
        and key not in state["isolated"]
        and state.get("sync", {}).get(key, {}).get("state") != "conflict"
        and allowed(state["policy"], key, side, kind)
    )


def summary(matrix, people):
    if matrix is None:
        return tr("Только общие ограничения")
    lines = [tr("Для новых участников обмен закрыт")]
    for name, key in people.items():
        values = matrix.get(key, [])
        lines.append(name + " · " + key[:10])
        for side, label in SIDES.items():
            items = [
                tr(title)
                for kind, title in ACTIONS.items()
                if f"{side}.{kind}" in values
            ]
            lines.append(tr(label) + " · " + (", ".join(items) or tr("нет")))
    return "\n".join(lines)
