"""Native dashboard read model. Button state grants no permission to act."""

import json
from dataclasses import dataclass

from . import activity, blender_assets, consent, desktop_export, git_tasks, governance, invites, team_controls
from . import git_results, settings as team_settings
from . import synchronization
from .directory import hierarchy
from .language import tr
from .tools import status


def snapshot(p, *, desktop=False):
    """Read every panel field from the same commit, even if a roster arrives mid-refresh."""
    consent.expire(p)
    with p.transaction(write=False):
        view = _snapshot(p)
        if desktop:
            view["conversations"] = list(conversations(p))
        return view


def conversations(p):
    """Local chat previews, bound to project keys. Keep the shared chat group-only."""
    for key, peer, side, kind, status, raw in p.db.execute(
        "SELECT id,peer,side,kind,status,data FROM q WHERE kind IN ('task','answer','message') "
        "AND json_extract(CAST(data AS TEXT),'$.group') IS NULL ORDER BY rowid DESC LIMIT 100"
    ):
        data = json.loads(raw)
        view = p.preview(data, 1200)
        if view.get("redacted") or data.get("to" if side == "out" else "sender") != peer:
            continue
        yield dict(id=key, peer=peer, side=side, kind=kind, status=status, text=view["text"],
                   parent=data.get("parent"), more=len(data["text"]) > len(view["text"]),
                   blender="blender" in data, attachment="file" in data)


def attachments(p):
    """Names only after access checks. Read the actual message separately on demand."""
    for key, peer, side, status, raw in p.db.execute(
        "SELECT id,peer,side,status,data FROM q WHERE kind!='roster' "
        "AND json_type(CAST(data AS TEXT),'$.file')='object' ORDER BY rowid DESC LIMIT 100"
    ):
        data = json.loads(raw)
        preview = p.preview(data, 120)
        if not preview.get("redacted") and peer in p.team:
            yield dict(id=key, peer=p.team[peer]["name"], side=side, status=status,
                       filename=data["file"]["name"], parent=data.get("parent"),
                       result=side == "in" and git_results.kind(data) == "text", **preview)


def results(edits, models, files):
    """Keep the original task ID as a single navigation target, even after branch creation."""
    incoming = {}
    for model in models:
        incoming[model["parent"]] = dict(model, kind="model", filename=".blend + .glb")
    for item in files:
        if item["result"]:
            incoming[item["parent"]] = dict(item, kind="text")
    for edit in edits:
        receipt = incoming.pop(edit["id"], None)
        if receipt and edit.get("task", {}).get("scope") == "result":
            edit["incoming"] = receipt
    pending = []
    for key, item in incoming.items():
        path = item["filename"]
        if item["kind"] == "model" and not item.get("redacted"):
            path += "   ·   " + " ".join(consent.escaped(item["text"]).split())
        pending.append(dict(id=key, incoming=item, path=path, state="received", sha=item.get("commit")))
    return pending + edits


def _snapshot(p):
    edits = [
        dict(
            zip(
                ("id", "path", "base", "state", "detail", "sha"),
                row,
                strict=True,
            )
        )
        for row in p.db.execute(
            "SELECT e.*,r.sha FROM edits e LEFT JOIN results r ON r.id=e.id ORDER BY e.rowid DESC LIMIT 100"
        )
    ]
    legacy = {row["id"]: row for row in edits}
    tasks = []
    for card in git_tasks.cards(p, panel=True):
        key = card["id"]
        row = legacy.pop(key, None) or {
            "id": key, "path": ", ".join(card["files"]), "base": card["base"],
            "state": card["state"], "detail": None, "sha": card["result"],
        }
        tasks.append(dict(row, task=card, sha=card["accepted"] or row["sha"]))
    models, files = blender_assets.inbox(p), list(attachments(p))
    return {
        **status(p),
        "policy_state": p.policy_state(),
        "participation": team_settings.participation(p),
        "previous_sync": synchronization.previous(p),
        "roster_delivery": dict(p.db.execute(
            "SELECT peer,status FROM q WHERE kind='roster' AND side='out' "
            "AND json_extract(CAST(data AS TEXT),'$.profile') IS NULL ORDER BY rowid"
        )),
        "approvals": consent.pending(p, prune=False),
        "history": p.history(),
        "current_tasks": p.current_tasks(),
        "active_tasks": {
            peer: count
            for peer, count in p.db.execute(
                "SELECT peer,count(*) FROM q WHERE kind='task' "
                "AND status IN ('queued','waiting','received','running','delivered') "
                "GROUP BY peer"
            )
        },
        "board": p.timeline("task"),
        "models": models,
        "attachments": files,
        "chat": p.timeline("message"),
        "groups": p.progress(),
        "invite": p.doc,
        "active_link": invites.link(p),
        "edits": results(tasks + list(legacy.values()), models, files),
    }


def route_label(state):
    worker = state.get("worker") or {}
    mode = {
        "mixed": tr("Смешанный"),
        "local": tr("Локальный"),
        "internet": tr("Интернет"),
        "direct": tr("Напрямую"),
    }.get(worker.get("mode"), tr("Запуск"))
    last = {
        "local": tr("локально"),
        "direct": tr("напрямую"),
        "relay": tr("через ретранслятор"),
    }.get(worker.get("last_path"))
    if worker.get("model_error") == "memory":
        return mode + tr(" · проверьте доступную память")
    if worker.get("model_error") == "policy":
        return mode + tr(" · права изменились, автоответы остановлены")
    if worker.get("model_error") == "unavailable":
        return mode + tr(" · проверьте модель и разрешения")
    if worker.get("reconnecting"):
        return mode + tr(" · восстановление сети")
    return mode + ((tr(" · последний обмен ") + str(last)) if last else "")


def auto_label(state):
    """Show profile budget separately from any provider-side rate limit."""
    worker = (state or {}).get("worker") or {}
    if not worker and state and state.get("running"):
        return tr("Проверка автоответов…")
    if not worker.get("auto"):
        return tr("Автоответы выключены")
    left = worker["remaining"]
    daily = state["policy"].get("daily")
    if daily is not None:
        left = min(left, max(0, daily - state["auto_usage"]["used"]))
    title = tr("Модель отвечает") if worker.get("generating") else tr("Автоответы")
    if not left and not worker.get("generating"):
        title = tr("Лимит попыток исчерпан")
    detail = tr("Осталось попыток · {n}").format(n=left)
    if worker.get("blender_from") in state.get("team", {}):
        detail += " · Blender · " + state["team"][worker["blender_from"]]["name"]
    if worker.get("reports"):
        detail += " · " + tr("Уведомления о лимите включены")
    return title + " · " + detail


def messages(state, key):
    for item in state[key]:
        direction = "←" if item["side"] == "in" else "→"
        reason = {
            "limit": tr("Исчерпан лимит"),
            "unavailable": tr("Нет результата"),
        }.get(item.get("reason"))
        yield (
            item["id"],
            (
                direction + " " + item["peer"],
                activity.kind(item.get("kind", "message")),
                reason or activity.title(item["status"]),
                " ".join(item["text"].splitlines()),
            ),
        )


def text_policy(state, peers, types):
    """Restrict communication without dropping local spending limits."""
    limits = {
        name: state["policy"].get(name) for name in ("daily", "per_sender", "repeats")
    }
    return dict(
        revision=state["revision"],
        peers=peers,
        types=types,
        files=[],
        auto=[],
        accept=False,
        **limits,
    )


def agents(state, search=""):
    if not state:
        return
    roles = {
        "owner": tr("Владелец"),
        "lead": tr("Координатор"),
        "worker": tr("Исполнитель"),
        "observer": tr("Наблюдатель"),
    }
    for parent, key, values in hierarchy(state, search):
        name, head, role, _, areas, contact, count = values
        member = state["team"][key]
        yield parent, key, name, (
            head,
            member.get("status", "—"),
            role if "routing" in member else roles.get(role, role),
            areas or "—",
            contact,
            count,
            state.get("current_tasks", {}).get(key, "—"),
        )
    for member in state.get("directory", []):
        record = member["name"] + " " + member["role"]
        if all(term in record.casefold() for term in search.casefold().split()):
            yield "", "listed/" + member["name"], member["name"], (
                "—", "—", member["role"], "—", tr("Связь только с главами"), "—", "—")


def rows(state, key):
    if key == "files":
        for item in state.get("attachments", []):
            direction = "←" if item["side"] == "in" else "→"
            yield item["id"], (direction + " " + item["peer"], item["filename"],
                               activity.title(item["status"]), item["text"])
        return
    if key == "edits":
        for item in state[key]:
            task = item.get("task", {})
            receipt = item.get("incoming", {})
            phase = activity.title(item["state"])
            if receipt and not task:
                phase = tr("Проверьте права") if receipt.get("redacted") else tr("К проверке")
            if task.get("publication") == "published" and task["state"] == "review":
                phase = tr("PR на GitHub") if task.get("pull") else tr("Ветка на GitHub")
            if task.get("received") and task["state"] == "working":
                phase = activity.title("received")
            if task.get("undone"):
                phase = tr("Изменения отменены")
            yield item["id"], (item["path"], phase, task.get("agent", receipt.get("peer", "—")),
                               task.get("tests") or "—", (item["sha"] or "—")[:12])
    else:
        yield from messages(state, key)


@dataclass(frozen=True)
class Overview:
    connection: str
    automatic: str = ""
    stats: str = ""
    owner: bool = False
    head: bool = False
    has_roster: bool = False
    can_stop_auto: bool = False
    can_stop: bool = False
    can_start: bool = False
    manual: bool = False


def overview(state):
    if not state:
        return Overview(tr("Отключено"))
    worker = state.get("worker") or {}
    running = bool(state["running"])
    chat = bool(state.get("chat_until"))
    if state.get("paused"):
        connection = team_controls.status(state)
    elif running:
        connection = route_label(state)
    else:
        connection = tr("Внешний процесс") if worker else tr("Отключено")
    if chat:
        connection += " · " + tr("Обмен с чатом открыт")
    if not state.get("paused") and state.get("participation", {}).get("profile_change"):
        connection += " · " + tr("Согласование профиля…")
    stats = (
        team_controls.header(state["invite"])
        + "     " + tr("В команде · ") + str(len(state["team"]))
        + tr("     Активных задач · ") + str(sum(state.get("active_tasks", {}).values()))
        + tr("     Автопопыток за сутки · ") + str(state.get("auto_usage", {}).get("used", 0))
        + tr("     Запросы MCP · ") + str(len(state.get("approvals", [])))
    )
    return Overview(
        connection=connection,
        automatic=auto_label(state),
        stats=stats,
        owner=bool(governance.own_resources(state["invite"], state["public_id"])),
        head=state["public_id"] in governance.heads(state["invite"]),
        has_roster=bool(state["revision"]),
        can_stop_auto=bool(worker.get("auto") or (running and not worker and state["policy"]["auto"])),
        can_stop=running or chat,
        can_start=bool(state["revision"] and not (running or worker)
                       and not state.get("participation", {}).get("removal")),
        manual=state.get("provider") in desktop_export.CLIENTS,
    )
