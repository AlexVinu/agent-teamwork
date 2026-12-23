"""Reconcile the owner's signed roster before opening a payload stream."""

import hashlib
import json

from . import governance, quarantine
from .files import CODE, MAX_WIRE, check
from .membership import encode, validate

NEED = b"roster?"
ROSTER = b"roster:"
READY = b"ready:"
HELD = b"held:"


def digest(doc):
    return hashlib.sha256(encode(doc)).hexdigest()


def eligible(p, peer, purpose, *, sender):
    current = p.doc
    check(
        not p.paused()
        or (
            not sender
            and purpose == "roster"
            and not p.get("withdrawn")
            and (
                peer in governance.heads(current)
                or governance.modern(current)
                and not p.get(quarantine.HOLD)
            )
        ),
        quarantine.PAUSED,
    )
    check(
        peer in current["members"] and peer != p.code and not p.isolated(peer),
        "Участник недоступен",
    )
    if purpose == "roster":
        check(
            governance.modern(current)
            or (p.code if sender else peer) == current["owner"],
            "Только владелец",
        )
    else:
        contacts = p.policy.get("peers")
        check(
            purpose in ("probe", "data") and (contacts is None or peer in contacts),
            "Обмен с участником запрещён",
        )
    return current


def record(p, peer, doc, state):
    fingerprint = digest(doc)
    with p.db:
        p.db.execute("BEGIN IMMEDIATE")
        current = p.doc
        if state == "current":
            check(
                current == doc and not p.isolated(peer) and not p.conflict(peer),
                "Сначала согласуйте состав команды",
            )
        else:
            check(
                state == "conflict" and current["revision"] <= doc["revision"],
                "Устаревший состав",
            )
        if (
            state == "conflict"
            and governance.modern(current)
            and governance.modern(doc)
        ):
            forks = p.get("settings_forks", {})
            key = governance.fingerprint(doc)
            if key not in forks:
                check(len(forks) < 16, governance.CONFLICT)
                from . import roles

                for member in doc["members"].values():
                    roles.verify(member, False, key=p.key)
                forks[key] = doc["revision"]
                variants = p.get("settings_variants", {})
                variants[key] = {
                    "members": doc["members"],
                    "mode": governance.mode(doc),
                    "heads": governance.heads(doc),
                    "author": governance.author(doc),
                    "revision": doc["revision"],
                    "suspended": doc["suspended"],
                }
                p.save("settings_variants", variants)
                p.stop_auto()
                p.save("settings_forks", forks)
                p.db.execute("DELETE FROM approvals")
        row = (doc["revision"], fingerprint, state)
        if (
            p.db.execute(
                "SELECT revision,digest,state FROM roster_sync WHERE peer=?", (peer,)
            ).fetchone()
            == row
        ):
            return
        p.db.execute("INSERT OR REPLACE INTO roster_sync VALUES(?,?,?,?)", (peer, *row))
        p.db.execute(
            "INSERT INTO audit(ts,event,item) VALUES(strftime('%s','now'),?,?)",
            ("roster_" + state, fingerprint[:16]),
        )


def reconcile(p, peer, offered):
    """Check the pinned project and all required signatures, even via a relay peer."""
    current = p.doc
    owner = current["owner"]
    try:
        team = validate(offered, owner)
    except (TypeError, KeyError, AttributeError, IndexError, RecursionError) as exc:
        raise ValueError("Неверный состав") from exc
    check(
        peer in current["members"]
        and peer in team
        and p.code in team
        and not p.isolated(peer),
        "Состав не разрешает обмен",
    )
    if offered == current:
        return current
    check(offered["revision"] >= current["revision"], "Устаревший состав")
    if offered["revision"] == current["revision"] or (
        p.code == owner and not governance.modern(offered)
    ):
        record(p, peer, offered, "conflict")
        raise ValueError(
            governance.CONFLICT
            if governance.modern(current)
            else "Конфликт подписанных версий. Нужна новая версия от владельца"
        )
    try:
        governance.linked(current, offered)
    except ValueError:
        record(p, peer, offered, "conflict")
        raise
    p.adopt(offered, owner)
    return p.doc


async def write(stream, data):
    writer = stream.send()
    await writer.write_all(data)
    await writer.finish()


async def exchange(conn, request):
    stream = await conn.open_bi()
    await write(stream, request)
    return await stream.recv().read_to_end(MAX_WIRE)


def decode(raw):
    try:
        data = json.loads(raw)
        check(isinstance(data, dict), "Нужен объект")
        return data
    except (RecursionError, TypeError) as exc:
        raise ValueError("Ошибка формата версии") from exc


async def outgoing(link, conn, peer, purpose):
    p = link.p
    check(link.network_peer(peer), "Маршрут изменился")
    current = eligible(p, peer, purpose, sender=True)
    hello = {
        "revision": current["revision"],
        "digest": digest(current),
        "purpose": purpose,
    }
    response = await exchange(conn, encode(hello))
    if response == NEED:
        check(
            eligible(p, peer, purpose, sender=True) == current
            and link.network_peer(peer),
            "Состав или маршрут изменился",
        )
        response = await exchange(conn, encode(current))
    elif response.startswith(ROSTER):
        check(link.network_peer(peer), "Маршрут изменился")
        current = reconcile(p, peer, decode(response[len(ROSTER) :]))
        response = await exchange(conn, digest(current).encode())
    check(response == READY + digest(current).encode(), "Состав не подтверждён")
    check(eligible(p, peer, purpose, sender=True) == current, "Состав изменился")
    record(p, peer, current, "current")
    return current


async def incoming(link, conn, peer):
    p = link.p
    stream = await conn.accept_bi()
    hello = decode(await stream.recv().read_to_end(512))
    if hello.get("purpose") == "hold":
        check(link.network_peer(peer), "Маршрут изменился")
        quarantine.accept(p, peer, hello)
        sender = stream.send()
        await sender.write_all(HELD + digest(hello).encode())
        await sender.finish()
        await sender.stopped()
        return "hold", None
    check(
        set(hello) == {"revision", "purpose", "digest"}
        and type(hello["revision"]) is int
        and hello["revision"] > 0
        and isinstance(hello["digest"], str)
        and CODE.fullmatch(hello["digest"]),
        "Неверная версия",
    )
    purpose = hello["purpose"]
    check(
        link.network_peer(peer) and (purpose != "probe" or link.can_probe(peer)),
        "Нет доступа",
    )
    current = eligible(p, peer, purpose, sender=False)
    if p.paused():
        check(
            hello["revision"] > (p.get(quarantine.HOLD) or current["revision"]),
            quarantine.PAUSED,
        )
    if hello["revision"] > current["revision"]:
        await write(stream, NEED)
        stream = await conn.accept_bi()
        offered = decode(await stream.recv().read_to_end(MAX_WIRE))
        check(
            link.network_peer(peer)
            and digest(offered) == hello["digest"]
            and offered.get("revision") == hello["revision"],
            "Подмена версии",
        )
        current = reconcile(p, peer, offered)
    elif digest(current) != hello["digest"]:
        await write(stream, ROSTER + encode(current))
        stream = await conn.accept_bi()
        check(
            await stream.recv().read_to_end(64) == digest(current).encode(),
            "Состав не согласован",
        )
    else:
        check(current["revision"] == hello["revision"], "Неверный номер версии")
    check(
        link.network_peer(peer) and eligible(p, peer, purpose, sender=False) == current,
        "Изменился состав или маршрут",
    )
    record(p, peer, current, "current")
    await write(stream, READY + digest(current).encode())
    return purpose, current
