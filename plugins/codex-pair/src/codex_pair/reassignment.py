"""One owner-confirmed replacement for unfinished text work and reserved Git edits."""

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


def git_files(p, packet, target):
    """Revalidate the exact reservation and all data before a Git handoff or its delivery."""
    from . import changes, git_edits, git_tasks as tasks, git_unity, governance

    denied = "Для вложений без действующей задачи Git исполнитель закреплён"
    key, original = packet["id"], packet["to"]
    attachment = packet["file"]
    changes.require_exchange(p)
    if "related" in attachment:
        task = tasks.record(p, key)
        check(task["state"] == "pending" and task["scope"] == "agent" and task["peer"] == original
              and task["epoch"] == p.grant_epoch() and task["revision"] == p.doc["revision"]
              and task.get("area") == packet.get("area") and not task.get("renewal"), denied)
        git_edits.validate(p, task)
        names = tasks.context_files(task)
        source, base = task["source"], task["base"]
        details = dict(paths=task["files"], scope="agent", reservation=governance.digest(task))
    else:
        row = p.db.execute("SELECT path,base FROM edits WHERE id=? AND state='pending'", (key,)).fetchone()
        check(row and row[0] == attachment["name"] and packet["text"].startswith(changes.PREFIX)
              and p.get("edit_epoch/" + key) == p.grant_epoch() and not p.get(tasks.PREFIX + key), denied)
        task, names, base = None, [row[0]], row[1]
        source = p.get("git", {}).get("branch")
        details = dict(paths=names, scope="edit")
    # A missing ACK from the offline assignee is expected. The new one must be current.
    cfg = tasks.rights(p, target, names, packet.get("area"))
    check(cfg["base"] == base and cfg["branch"] == source, tasks.STALE)
    if task and task.get("new_script"):
        check(changes.current(p) == {"branch": source, "base": base}, tasks.STALE)
        git_unity.check_target(p, task, base)
    files = tasks.originals(p, cfg, names) if names else {}
    check(not tasks.ref_tip(p.root, "teamwork/" + key), tasks.STALE)
    items = [attachment, *attachment.get("related", [])]
    if task:
        check(tasks.fingerprints(files) == task["original"], tasks.STALE)
        if task.get("new_script"):
            items = items[1:]
    check(sorted(f["name"] for f in items) == names and all(
        entry["content"].encode() == files[entry["name"]][1] for entry in items), tasks.STALE)
    return dict(details, base=base, source=source, contents=tasks.fingerprints(files))


def plan(p, task, to):
    with p.transaction():
        return preview(p, task, to)


def preview(p, task, to):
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
    check("blender" not in packet, "Запрос модели закреплён за исполнителем")
    check(packet["id"] == task and packet["to"] == old and packet["kind"] == "task"
          and packet["sender"] == p.code and not {"source", "trail"}.intersection(packet),
          "Для подзадач исполнитель закреплён")
    target = p.resolve(to)
    check(old != target, "Выберите другого исполнителя")
    updated = dict(packet, to=target)
    p.visible(updated)
    extra = {}
    if "file" in packet:
        check(not p.db.execute("SELECT 1 FROM batches WHERE task=?", (task,)).fetchone(),
              "Для вложений плана исполнитель закреплён")
        extra["git"] = git_files(p, packet, target)
    else:
        check(not pinned(p, task), "Для подзадач и ревью исполнитель закреплён")
    return dict(
        p.dispatch_plan([(target, updated)]),
        task=task,
        previous={old: p.team[old]["name"]},
        status=state,
        permissions=p.grant_epoch(),
        **extra,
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
        VALUES(strftime('%s','now'),'reassigned',?,'out','task',?)""",
        (task, int("file" in packet)),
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
        if expected.get("git", {}).get("scope") == "agent":
            from . import git_tasks as tasks, governance

            assigned = dict(tasks.record(p, task), peer=packet["to"], agent=to, reassigned=True,
                            request_digest=governance.digest(packet))
            tasks.basis(p, assigned)
            tasks.save(p, assigned)
        return {"id": task, "to": to, "status": "queued"}


def summary(plan):
    from .consent import display, escaped

    files = []
    if "git" in plan:
        files = [
            tr("Предыдущий исполнитель мог сохранить файлы. Новый получит показанное содержимое задания."),
            tr("Принимается только ответ нового исполнителя. Слияние потребует отдельного подтверждения."),
            display(plan["git"]),
        ]
    return escaped("\n".join(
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
            *files,
            tr("Проверьте текст задания"),
            json.dumps(plan["content"], ensure_ascii=False, indent=2),
        ]
    ))


def cancellation(p, key):
    """Preview only this local task and the waiting descendants that will be blocked."""
    from . import governance

    maintenance.ready()
    p.ensure_active()
    with p.transaction():
        check(own_resources(p.doc, p.code), "Только владелец")
        row = p.db.execute(
            "SELECT peer,status,data FROM q WHERE id=? AND side='out' AND kind='task' "
            "AND status IN ('queued','waiting','delivered')", (key,)
        ).fetchone()
        check(row, "Выберите незавершённое исходящее задание")
        peer, state, raw = row
        packet = json.loads(raw)
        check(packet["sender"] == p.code and packet["to"] == peer and packet["id"] == key,
              "Назначение изменилось")
        blocked = [item for item, in p.db.execute("""
            WITH RECURSIVE affected(id) AS (
                SELECT ? UNION
                SELECT d.task FROM dependencies d JOIN affected a ON d.prerequisite=a.id
                JOIN q ON d.task=q.id WHERE q.status='waiting'
            )
            SELECT q.id FROM q JOIN affected a ON q.id=a.id WHERE q.id!=? ORDER BY q.rowid
        """, (key, key))]
        title = p.preview(packet, 160)
        return dict(project=str(p.root), profile=p.code, revision=p.doc["revision"], epoch=p.grant_epoch(),
                    id=key, peer=peer, name=p.team.get(peer, {}).get("name"), status=state,
                    request=governance.digest(packet), attachment="file" in packet, blocked=blocked, **title)


def cancel(p, key, confirmed):
    with p.transaction():
        expected = cancellation(p, key)
        check(confirmed == expected, "Задание изменилось. Подтвердите отмену заново")
        p.db.execute("UPDATE q SET status='cancelled' WHERE id=?", (key,))
        p.db.execute("UPDATE fallback SET active=0 WHERE task=?", (key,))
        for item in expected["blocked"]:
            check(p.db.execute("SELECT status FROM q WHERE id=?", (item,)).fetchone() == ("blocked",),
                  "Изменились зависимости")
        return dict(id=key, status="cancelled", blocked=expected["blocked"])


def cancel_summary(plan):
    from .consent import display

    return "\n\n".join((
        tr("Отмена остановит отправку и приём ответа. Зависимые шаги в списке будут заблокированы."),
        tr("Исполнитель мог получить задание и сохранить файлы. Удалённая работа может продолжиться."),
        display(plan),
    ))
