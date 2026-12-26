"""Confirm the same signed project settings before releasing work or results."""

import hashlib
import json
import secrets

from . import governance, project_removal, project_roster, quarantine
from .files import CODE, MAX_WIRE, check
from .membership import encode, validate

NEED = b"roster?"
ROSTER = b"roster:"
READY = b"ready:"
HELD = b"held:"
UNCONFIRMED = "Сначала подтвердите совпадение настроек с участником"


def digest(doc):
    if project_roster.active(doc):
        # All recipients verify the same signed revision with separate contact lists.
        check(isinstance(doc["proof"], list) and doc["proof"], project_roster.INVALID)
        return governance.fingerprint(doc)
    return hashlib.sha256(encode(doc)).hexdigest()


def confirmed(p, peer, doc):
    """Data from an earlier connection or another branch is insufficient."""
    if not governance.modern(doc):
        return True
    return p.db.execute(
        "SELECT revision,digest,state FROM roster_sync WHERE peer=?", (peer,)
    ).fetchone() == (doc["revision"], digest(doc), "current")


def request(p, peer):
    if not p.db.execute(
        "SELECT 1 FROM q WHERE side='out' AND peer=? AND kind='roster' AND status='queued' "
        "AND json_extract(CAST(data AS TEXT),'$.profile') IS NULL",
        (peer,),
    ).fetchone():
        p.insert(peer, "out", {"kind": "roster", "id": secrets.token_hex(16)})


def invalidate(p, peer=None):
    """Keep the last revision for comparison only. Never reuse an earlier ACK."""
    with p.transaction():
        if governance.modern(p.doc):
            p.db.execute(
                "UPDATE roster_sync SET state='previous' WHERE state='current' AND (? IS NULL OR peer=?)",
                (peer, peer),
            )


def adopted(p, doc, retained):
    """A new revision invalidates every ACK. Retain history only for continuous contacts."""
    if not governance.modern(doc):
        p.db.execute("DELETE FROM roster_sync WHERE revision<?", (doc["revision"],))
        return
    p.db.execute("DELETE FROM roster_sync WHERE state='conflict' AND revision<?", (doc["revision"],))
    for (peer,) in p.db.execute("SELECT peer FROM roster_sync").fetchall():
        if peer not in retained:
            p.db.execute("DELETE FROM roster_sync WHERE peer=?", (peer,))
    p.db.execute("UPDATE roster_sync SET state='previous' WHERE state='current'")


def previous(p):
    """Human diagnostics only. A different branch has no comparable receipt."""
    doc = p.doc
    result = {}
    # A legacy team can switch to shared signatures after revision 1.
    proof = {event["revision"]: event for event in doc.get("proof", [])}
    for key, revision, fingerprint in p.db.execute(
        "SELECT peer,revision,digest FROM roster_sync WHERE state='previous'"
    ):
        if (key in doc.get("members", {}) and revision in proof
                and governance.digest(proof[revision]) == fingerprint):
            result[key] = revision
    return result


def pending_work(p):
    """Return only inbound work that can still need a contact check."""
    return p.db.execute(
        "SELECT id,peer FROM q WHERE side='in' AND ("
        "(kind='task' AND status='received') OR (kind='answer' AND "
        "parent IN (SELECT id FROM edits WHERE state='pending'))) ORDER BY rowid"
    ).fetchall()


def reconnect(p):
    """Refresh pending work without enabling presence or contacting idle peers."""
    with p.transaction():
        invalidate(p)
        p.db.execute("UPDATE q SET status='interrupted' WHERE status='running'")
        if not governance.modern(p.doc) or p.paused():
            return
        for peer in dict.fromkeys(peer for _, peer in pending_work(p)):
            if peer in p.team and p.allowed(peer):
                request(p, peer)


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
    with p.transaction():
        current = p.doc
        if state == "current":
            check(
                current == doc
                and peer in current["members"]
                and peer != p.code
                and not p.paused()
                and not p.isolated(peer)
                and not p.conflict(peer),
                "Сначала согласуйте состав команды",
            )
        else:
            check(
                state == "conflict" and (current["revision"] <= doc["revision"]
                    or project_roster.other_branch(current, p.code, peer, doc["revision"], fingerprint)),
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
                if project_roster.active(current) and current["owner"] == p.code:
                    check(doc.get("project") == current["project"] and doc["proof"][0] == current["proof"][0],
                          governance.CONFLICT)
                    project_roster.require_view(doc, p.code)
                    full = p.get("project_variants", {})
                    full[key] = doc
                    p.save("project_variants", full)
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
    check(isinstance(offered, dict) and current.get("project") == offered.get("project"),
          "Состав другого проекта")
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
    if project_roster.active(current) and offered == project_roster.for_peer(current, peer):
        return current
    project_roster.require_view(offered, p.code)
    if project_roster.other_branch(current, p.code, peer, offered["revision"], digest(offered)):
        record(p, peer, offered, "conflict")
        raise ValueError(governance.CONFLICT)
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


async def write(stream, data, *, final=False):
    writer = stream.send()
    await writer.write_all(data)
    await writer.finish()
    if final:
        # Closing the connection immediately after finish can discard this response.
        await writer.stopped()


async def exchange(conn, request):
    stream = await conn.open_bi()
    await write(stream, request)
    return await stream.recv().read_to_end(MAX_WIRE)


def decode(raw):
    def fields(pairs):
        value = dict(pairs)
        check(len(value) == len(pairs), "Повтор поля в пакете")
        return value

    def invalid(_value):
        raise ValueError("Недопустимое число")

    try:
        check(isinstance(raw, (bytes, bytearray)) and len(raw) <= MAX_WIRE, "Размер пакета")
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=fields, parse_constant=invalid)
        check(isinstance(data, dict), "Нужен объект")
        return data
    except (RecursionError, TypeError) as exc:
        raise ValueError("Ошибка формата версии") from exc


async def removal_reply(link, conn, peer):
    """A former contact cannot open the normal roster or application data stream."""
    stream = await conn.accept_bi()
    hello = decode(await stream.recv().read_to_end(512))
    check(link.network_peer(peer) and set(hello) == {"revision", "purpose", "digest"}
          and hello["purpose"] in ("probe", "roster", "data"), project_removal.INVALID)
    packet = project_removal.reply(link.p, peer, hello["revision"], hello["digest"])
    await write(stream, project_removal.REMOVED + encode(packet), final=True)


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
    if response.startswith(project_removal.REMOVED):
        check(link.network_peer(peer) and p.doc == current, project_removal.INVALID)
        project_removal.accept(p, peer, decode(response[len(project_removal.REMOVED):]))
        link.contacts.clear()
        raise ValueError(project_removal.ENDED)
    if response == NEED:
        invalidate(p, peer)
        check(
            eligible(p, peer, purpose, sender=True) == current
            and link.network_peer(peer),
            "Состав или маршрут изменился",
        )
        response = await exchange(conn, encode(project_roster.for_peer(current, peer)))
        if response.startswith(ROSTER) and project_roster.active(current):
            # The other head could have a shorter, independently updated branch.
            check(link.network_peer(peer) and p.doc == current and peer in governance.heads(current)
                  and p.code in governance.heads(current), "Состав изменился")
            offered = decode(response[len(ROSTER):])
            check(project_roster.active(offered) and type(offered.get("revision")) is int
                  and isinstance(offered["proof"], list)
                  and (offered["revision"] > current["revision"]
                       and offered["proof"][:current["revision"]] != current["proof"]
                       or project_roster.other_branch(current, p.code, peer, offered["revision"], digest(offered))),
                  governance.CONFLICT)
            reconcile(p, peer, offered)
            raise ValueError(governance.CONFLICT)
    elif response.startswith(ROSTER):
        check(link.network_peer(peer), "Маршрут изменился")
        invalidate(p, peer)
        offered = decode(response[len(ROSTER) :])
        try:
            current = reconcile(p, peer, offered)
        except ValueError:
            # Return our signed branch so that both ends of a split stop,
            # even if only one member has a packet queued for delivery.
            if (
                governance.modern(current)
                and governance.modern(offered)
                and current["revision"] == offered.get("revision")
                and p.doc == current
                and p.conflict(peer)
                and governance.fingerprint(offered) in p.get("settings_forks", {})
                and not p.get("withdrawn")
                and not p.isolated(peer)
                and link.network_peer(peer)
            ):
                await exchange(conn, encode(project_roster.for_peer(current, peer)))
            raise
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
        await write(stream, HELD + digest(hello).encode(), final=True)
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
    if digest(current) != hello["digest"]:
        invalidate(p, peer)
    if p.paused():
        check(
            hello["revision"] > (p.get(quarantine.HOLD) or current["revision"]),
            quarantine.PAUSED,
        )
    if hello["revision"] > current["revision"] or project_roster.other_branch(
        current, p.code, peer, hello["revision"], hello["digest"]
    ):
        await write(stream, NEED)
        stream = await conn.accept_bi()
        offered = decode(await stream.recv().read_to_end(MAX_WIRE))
        check(
            link.network_peer(peer)
            and digest(offered) == hello["digest"]
            and offered.get("revision") == hello["revision"],
            "Подмена версии",
        )
        try:
            current = reconcile(p, peer, offered)
        except ValueError:
            if (project_roster.active(current) and p.code in governance.heads(current)
                    and peer in governance.heads(current) and p.doc == current and link.network_peer(peer)
                    and not p.get("withdrawn") and not p.isolated(peer) and p.conflict(peer)
                    and hello["digest"] in p.get("settings_forks", {})):
                await write(stream, ROSTER + encode(project_roster.for_peer(current, peer)), final=True)
            raise
    elif digest(current) != hello["digest"]:
        await write(stream, ROSTER + encode(project_roster.for_peer(current, peer)))
        stream = await conn.accept_bi()
        split = governance.modern(current) and hello["revision"] == current["revision"]
        response = await stream.recv().read_to_end(MAX_WIRE if split else 64)
        if split and response != digest(current).encode():
            offered = decode(response)
            check(
                link.network_peer(peer)
                and p.doc == current
                and governance.modern(offered)
                and offered.get("revision") == hello["revision"]
                and digest(offered) == hello["digest"],
                "Подмена версии",
            )
            try:
                reconcile(p, peer, offered)
            finally:
                await write(stream, b"conflict", final=True)
            raise ValueError(governance.CONFLICT)
        check(
            response == digest(current).encode(),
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
