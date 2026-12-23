"""One owner-confirmed replacement for unfinished, independent text tasks."""

import json

from . import maintenance
from .files import check
from .governance import own_resources
from .language import tr
from .membership import encode


def pinned(p, task):
    if p.db.execute("SELECT 1 FROM edits WHERE id=?", (task,)).fetchone():
        return True
    row = p.db.execute("SELECT batch FROM batches WHERE task=?", (task,)).fetchone()
    if not row:
        return False
    parts = p.progress(row[0])
    authors = {part["review_of"] for part in parts if "review_of" in part}
    return any(
        part["id"] == task and (index in authors or "review_of" in part)
        for index, part in enumerate(parts, 1)
    )


def plan(p, task, to):
    maintenance.ready()
    p.ensure_active()
    check(own_resources(p.doc,p.code), "Только владелец")
    row = p.db.execute(
        """SELECT q.peer,q.status,q.data,f.original FROM q
        LEFT JOIN fallback f ON f.task=q.id
        WHERE q.id=? AND q.side='out' AND q.kind='task'
        AND q.status IN ('queued','delivered')""",
        (task,),
    ).fetchone()
    check(row, "Выберите незавершённое исходящее задание")
    old, state, data, original = row
    check(original is None or original == old, "Исполнитель уже менялся")
    packet = p.visible(json.loads(data))
    check(
        not {"file", "source", "trail"}.intersection(packet) and not pinned(p, task),
        "Для вложений, подзадач и ревью исполнитель закреплён",
    )
    target = p.resolve(to)
    check(old != target, "Выберите другого исполнителя")
    updated = dict(packet, to=target)
    p.authorize(p.code, target, updated)
    return dict(
        p.dispatch_plan([(target, updated)]),
        task=task,
        previous={old: p.team[old]["name"]},
        status=state,
        permissions=p.db.execute(
            "SELECT max(seq) FROM audit WHERE event IN ('policy','quarantine','resume')"
        ).fetchone()[0],
    )


def change_recipient(p, packet, old):
    """Caller holds BEGIN IMMEDIATE. Keep the ID used by dependencies and waiters."""
    task = packet["id"]
    changed = p.db.execute(
        """UPDATE q SET peer=?,data=?,status='queued'
        WHERE id=? AND peer=? AND side='out' AND kind='task'
        AND status IN ('queued','delivered')""",
        (packet["to"], encode(packet), task, old),
    ).rowcount
    check(changed == 1, "Назначение изменилось")
    p.db.execute(
        """INSERT INTO fallback VALUES(?,?,0)
        ON CONFLICT(task) DO UPDATE SET active=0""",
        (task, old),
    )
    p.db.execute(
        """INSERT INTO audit(ts,event,item,side,kind,attachment)
        VALUES(strftime('%s','now'),'reassigned',?,'out','task',0)""",
        (task,),
    )


def apply(p, task, to, confirmed):
    with p.db:
        p.db.execute("BEGIN IMMEDIATE")
        expected = plan(p, task, to)
        check(
            confirmed == expected,
            "Задание изменилось. Подтвердите переназначение заново",
        )
        old = next(iter(expected["previous"]))
        packet = dict(p.read(task), to=next(iter(expected["targets"])))
        change_recipient(p, packet, old)
        return {"id": task, "to": to, "status": "queued"}


def summary(plan):
    return "\n".join(
        [
            tr(
                "Предыдущий исполнитель мог получить текст и продолжить работу. Его ответ больше не будет принят. Возможны расходы на обе попытки."
            ),
            plan["project"],
            plan["profile"],
            plan["task"] + " · " + plan["status"],
            tr("Предыдущий исполнитель"),
            *[f"{name} · {key}" for key, name in plan["previous"].items()],
            tr("Новый исполнитель"),
            *[f"{name} · {key}" for key, name in plan["targets"].items()],
            tr("Проверьте текст задания"),
            json.dumps(plan["content"], ensure_ascii=False, indent=2),
        ]
    )
