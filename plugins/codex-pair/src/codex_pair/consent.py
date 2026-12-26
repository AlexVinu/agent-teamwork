"""Prevent model clients from silently redistributing untrusted project data."""

import hashlib
import json
import secrets
import sqlite3
import time
import unicodedata
from contextlib import contextmanager

from . import jobs, maintenance
from .files import check
from .language import tr
from .membership import encode
from .native import check_database
from .privacy import secret_check
from .tools import action, arguments

WRITES = frozenset({"send", "delegate", "edit", "answer", "distribute", "blender"})
EXPOSURE = "mcp-exposure-v1"
TTL = 30 * 60


def other_project(p, *, remember=False):
    """Keep one opaque origin per local account, without sharing project data."""
    if p.agent is None:
        return False
    path = p.agent.base / "agents.sqlite"
    check_database(path)
    origin = hashlib.sha256(p.code.encode()).hexdigest()
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=5)
    try:
        with db:
            if remember:
                # Once more than one project was observed, require consent in both.
                db.execute(
                    "INSERT INTO mcp_context VALUES(?,?) ON CONFLICT(agent) DO UPDATE "
                    "SET origin='' WHERE mcp_context.origin != excluded.origin",
                    (p.agent.id, origin),
                )
            entry = db.execute(
                "SELECT origin FROM mcp_context WHERE agent=?", (p.agent.id,)
            ).fetchone()
            return entry is not None and entry[0] != origin
    finally:
        db.close()


def remember(p, op, result):
    """Record identifiers only, before a successful read leaves the MCP process."""
    ids = []
    if op in ("read", "wait") and "text" in result:
        ids = [result["id"]]
    elif op == "inbox":
        ids = [row["id"] for row in reversed(result) if not row.get("redacted")]
    elif op == "collect":
        ids = [
            row["answer"]
            for row in result["parts"]
            if row["answer"] and not row.get("redacted")
        ]
    elif op == "review" and "answer" in result:
        ids = [result["answer"]]
    elif op == "review":
        ids = [
            row[0]
            for row in p.db.execute(
                "SELECT q.id FROM q JOIN results r ON r.id=q.parent WHERE r.sha=? AND q.side='in'",
                (result["commit"],),
            )
        ]
    if not ids:
        return
    with p.transaction():
        exposure = p.get(EXPOSURE, {"items": [], "overflow": False})
        recent = {entry["id"]: entry for entry in exposure["items"]}
        for key in ids:
            packet = p.visible(p.read(key))
            recent.pop(key, None)
            recent[key] = {
                "id": key,
                "sender": packet["sender"],
                "kind": packet["kind"],
                "file": "file" in packet,
                "trail": packet.get("trail", []),
            }
        if recent:
            other_project(p, remember=True)
            p.save(
                EXPOSURE,
                {
                    "items": list(recent.values())[-64:],
                    "overflow": exposure["overflow"] or len(recent) > 64,
                },
            )


def requires_review(p, op, args, *, cross_project=False):
    if op not in WRITES:
        return False
    jobs = args["jobs"] if op == "distribute" else [args]
    if (
        cross_project
        or op == "edit"
        or any(job.get("file") or job.get("source") for job in jobs)
    ):
        return True
    exposure = p.get(EXPOSURE)
    if not exposure:
        return False
    if op != "answer" or exposure["overflow"] or len(exposure["items"]) != 1:
        return True
    # Allow a plain direct reply only to the single observed incoming task.
    original = p.visible(p.read(args["id"]))
    return exposure["items"][0]["id"] != original["id"] or bool(original.get("trail"))


def audit(p, event, request):
    p.db.execute(
        "INSERT INTO audit(ts,event,item) VALUES(strftime('%s','now'),?,?)",
        (event, request),
    )


def expire(p):
    """Prune separately so the status reader never has to promote a read transaction."""
    now = int(time.time())
    if p.db.execute(
        "SELECT 1 FROM approvals WHERE created<=? OR created>? LIMIT 1",
        (now - TTL, now),
    ).fetchone():
        with p.transaction():
            p.db.execute(
                "DELETE FROM approvals WHERE created<=? OR created>?", (now - TTL, now)
            )


def pending(p, *, prune=True):
    if prune:
        expire(p)
    now = int(time.time())
    return [
        {"id": key, "created": created, "operation": op}
        for key, created, op in p.db.execute(
            "SELECT id,created,op FROM approvals WHERE created>? AND created<=? ORDER BY rowid",
            (now - TTL, now),
        )
    ]


def receipts(p, *, prune=True):
    """Only request identifiers and outcomes. Never include a proposal's contents."""
    if prune:
        expire(p)
    with p.transaction(write=False):
        return _receipts(p)


def _receipts(p):
    events = p.db.execute(
        "SELECT event,item FROM audit WHERE event IN ('approved','dismissed') ORDER BY seq DESC LIMIT 20"
    ).fetchall()
    recent = []
    for event, key in events:
        rows = p.db.execute(
            "SELECT p.item,b.batch FROM provenance p LEFT JOIN batches b ON b.task=p.item "
            "WHERE p.request=? ORDER BY p.rowid", (key,)
        ).fetchall()
        receipt = {"id": key, "status": event, "items": [item for item, _ in rows]}
        if rows and rows[0][1]:
            receipt["batch"] = rows[0][1]
        recent.append(receipt)
    return {"pending": pending(p, prune=False), "recent": recent}


def fingerprint(plan):
    return hashlib.sha256(encode(plan)).hexdigest()


async def _dispatch(p, op, args, origins, *, preview, draft=None):
    """Use normal authorization and routing. No preview queue entry can be delivered."""
    check(p.db.in_transaction and op in WRITES, "Неизвестный запрос")
    maintenance.ready()
    p.ensure_active()
    if preview:
        p.db.execute("SAVEPOINT proposal")
    try:
        if draft is None:
            result = await action(p, op, args)
        else:
            check(op == "distribute" and len(args["jobs"]) == len(draft["order"]) <= draft["max_tasks"],
                  "Проверьте план и число заданий")
            result = p.distribute(args["jobs"], max_per_agent=draft["max_per_agent"])
        rows = [result] if isinstance(result, dict) else result
        entries = []
        for row in rows:
            packet = p.visible(p.read(row["id"]))
            target = packet["to"]
            entry = {
                "recipient": p.team[target]["name"],
                "key": target,
                "payload": {
                    key: value
                    for key, value in packet.items()
                    if key not in ("id", "sender", "to", "project")
                },
            }
            if op == "edit" and packet["file"].get("create_script"):
                name = packet["file"]["name"]
                entry["create_after_review"] = [name, name + ".meta"]
                entry["read_only_context"] = [f["name"] for f in packet["file"]["related"]]
            for field in ("after", "review_of"):
                if field in row:
                    entry[field] = row[field]
            entries.append(entry)
        plan = {
            "project": str(p.root),
            "profile": p.code,
            "revision": p.doc["revision"],
            "operation": op,
            "origins": origins,
            "deliveries": entries,
            "reference": p.get("git") if op == "edit" else None,
            "grants": p.db.execute(
                "SELECT max(seq) FROM audit WHERE event IN ('policy','quarantine','resume','roster')"
            ).fetchone()[0],
        }
        if draft is not None:
            plan["draft"] = draft
        check(
            len(encode(plan)) <= 512 * 1024,
            "Разделите запрос на несколько небольших поручений",
        )
        return plan, result
    finally:
        if preview:
            p.db.execute("ROLLBACK TO proposal")
            p.db.execute("RELEASE proposal")


@contextmanager
def _decision(p):
    """Keep a failed confirmation atomic even if a caller catches it inside a transaction."""
    with p.transaction():
        p.db.execute("SAVEPOINT decision")
        try:
            yield
        except BaseException:
            p.db.execute("ROLLBACK TO decision")
            raise
        finally:
            p.db.execute("RELEASE decision")


async def dispatch(p, op, args, confirmed=None):
    """Preview or commit human-authored deliveries under identical routing rules."""
    check(isinstance(op, str) and op in WRITES, "Неизвестный запрос")
    args = arguments(op, args)
    with _decision(p):
        prior = p.get("dispatch_sequence", 0)
        plan, result = await _dispatch(
            p,
            op,
            args,
            {"items": [], "overflow": False},
            preview=confirmed is None,
        )
        plan["previous"] = prior
        plan["epoch"] = p.grant_epoch()
        if confirmed is None:
            return plan
        check(
            plan == confirmed,
            "Права, адресат или содержимое изменились. Проверьте отправку заново",
        )
        p.save("dispatch_sequence", prior + 1)
        rows = [result] if isinstance(result, dict) else result
        p.db.executemany(
            "UPDATE fallback SET active=0 WHERE task=?",
            [(item["id"],) for item in rows],
        )
        return result


async def group(p, jobs, confirmed=None):
    return await dispatch(p, "distribute", {"jobs": jobs}, confirmed)


async def model_plan(p, draft, max_tasks, max_per_agent=None, request_review=False):
    """Preview real routing. A review request can only enter the local human approval queue."""
    order, group = jobs.proposed(draft, max_tasks, max_per_agent)
    for name in order:
        secret_check(name, key=p.key)
    check(type(request_review) is bool, "Проверьте режим предпросмотра")
    meta = dict(order=list(order), max_tasks=max_tasks, max_per_agent=max_per_agent)
    args = {"jobs": group}
    if request_review:
        return await submit(p, "distribute", args, force_review=True, draft=meta)
    with _decision(p):
        plan, _ = await _dispatch(p, "distribute", args, {}, preview=True, draft=meta)
        # A model can see the routes, never the projected files or private project path.
        parts = []
        for name, row in zip(order, plan["deliveries"], strict=True):
            part = {"id": name, "to": row["recipient"], "attachment": "file" in row["payload"],
                    "after": [order[i - 1] for i in row.get("after", [])]}
            if "review_of" in row:
                part["review_of"] = order[row["review_of"] - 1]
            parts.append(part)
        return dict(status="preview", parts=parts, max_tasks=max_tasks, max_per_agent=max_per_agent,
                    provider_quota="unknown")


async def submit(p, op, args, *, force_review=False, draft=None):
    """The MCP caller may request a decision. It cannot grant consent."""
    check(isinstance(op, str) and op in WRITES, "Неизвестный запрос")
    args = arguments(op, args)
    with p.transaction():
        cross_project = other_project(p)
        if draft is None and not force_review and not requires_review(
            p, op, args, cross_project=cross_project
        ):
            return await action(p, op, args)
        origins = p.get(EXPOSURE, {"items": [], "overflow": False})
        if cross_project:
            origins["other_project"] = True
        plan, _ = await _dispatch(p, op, args, origins, preview=True, draft=draft)
        if draft is not None:
            # A change in live load while the human reads must not retarget any part.
            args = {"jobs": [dict(job, to=row["recipient"])
                             for job, row in zip(args["jobs"], plan["deliveries"], strict=True)]}
        requests = pending(p)
        now = int(time.time())
        record = {"args": args, "origins": origins, "digest": fingerprint(plan)}
        if draft is not None:
            record["draft"] = draft
        data = encode(record)
        old = p.db.execute(
            "SELECT id FROM approvals WHERE op=? AND data=?", (op, data)
        ).fetchone()
        if old:
            key = old[0]
        else:
            check(len(requests) < 12, "Проверьте ожидающие запросы в панели")
            key = secrets.token_hex(16)
            p.db.execute("INSERT INTO approvals VALUES(?,?,?,?)", (key, now, op, data))
            audit(p, "proposed", key)
        return {
            "status": "needs_confirmation",
            "request": key,
            "operation": op,
            "message": "Откройте запрос в панели Agent Teamwork. До подтверждения отправки не будет.",
        }


async def decide(p, key, confirmed=None):
    """Only the human-controlled panel and interactive CLI call this function."""
    with _decision(p):
        now = int(time.time())
        row = p.db.execute(
            "SELECT op,data FROM approvals WHERE id=? AND created>? AND created<=?",
            (key, now - TTL, now),
        ).fetchone()
        check(row, "Запрос недоступен или срок истёк")
        op, data = row[0], json.loads(row[1])
        plan, result = await _dispatch(
            p, op, data["args"], data["origins"], preview=confirmed is None, draft=data.get("draft")
        )
        check(
            fingerprint(plan) == data["digest"],
            "Изменились права, адресат или содержимое. Отклоните запрос",
        )
        plan["request"] = key
        if confirmed is None:
            return plan
        check(plan == confirmed, "Подтвердите точное содержимое запроса")
        rows = [result] if isinstance(result, dict) else result
        for item in rows:
            # Approval is always for the reviewed recipient, including auto-routed jobs.
            p.db.execute("UPDATE fallback SET active=0 WHERE task=?", (item["id"],))
            p.db.execute(
                "INSERT INTO provenance VALUES(?,?,?)",
                (item["id"], key, encode(data["origins"])),
            )
        p.db.execute("DELETE FROM approvals WHERE id=?", (key,))
        audit(p, "approved", key)
        return result


def dismiss(p, key):
    with p.transaction():
        check(
            p.db.execute("DELETE FROM approvals WHERE id=?", (key,)).rowcount,
            "Запрос недоступен или срок истёк",
        )
        audit(p, "dismissed", key)


def summary(plan):
    title = tr(
        "Запрос от модели. Проверьте получателей и каждое вложение. Содержимое недоверенное."
    )
    if plan.get("origins", {}).get("other_project"):
        title += "\n" + tr("Этот аккаунт также читал данные из другого проекта.")
    if draft := plan.get("draft"):
        title += "\n" + tr("Заданий в плане") + f" · {len(draft['order'])}/{draft['max_tasks']}"
        if draft["max_per_agent"] is not None:
            title += "\n" + tr("Лимит на исполнителя") + " · " + str(draft["max_per_agent"])
        title += "\n" + tr("Квоты и стоимость вызовов модели неизвестны. Лимиты плана учитывают только задания.")
    return title + "\n\n" + display(plan)


def display(plan):
    return escaped(json.dumps(plan, ensure_ascii=False, indent=2))


def escaped(body):
    # Escape invisible formatting and direction overrides in user-supplied data.
    return "".join(
        ascii(c)[1:-1]
        if c != "\n" and unicodedata.category(c) in ("Cf", "Cc", "Zl", "Zp")
        else c
        for c in body
    )
