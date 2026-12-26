"""A returning member may learn that its own admission ended, never the later roster."""

from . import governance as gov, project_profiles, project_revisions, project_roster as roster
from .files import MAX_WIRE, check
from .membership import encode

REMOVED = b"removed:"
INVALID = "Не удалось подтвердить исключение из проекта"
ENDED = "Вы исключены из проекта. Обмен остановлен."
RECEIPT = "project_removal_receipt"
PURPOSE = b"removal-receipt:"


def index(doc, peer):
    """Only a head that knew this contact can answer. No address book for former contacts."""
    return "former:" + gov.digest([doc["project"]["id"], peer])


def origin(backward, token):
    """Keep the original admission identity through profile changes."""
    while token in backward:
        token = backward[token]
    return token


def last(proof, token, *, links=None):
    """Find the first revocation of this grant, also following agreed profile revisions."""
    forward, backward = links or project_revisions.combine([proof])
    token = origin(backward, token)
    family = {token}
    while token in forward:
        token = forward[token]["next"]
        family.add(token)
    return next((row["revision"] for row in proof if family.intersection(row["revoked"])), None)


def event(p, kind, digest):
    p.db.execute("INSERT INTO audit(ts,event,item,kind) VALUES(strftime('%s','now'),?,?,'roster')",
                 (kind, digest[:16]))


def observe(p, before, doc):
    """Remember a signed admission digest, not a routable key. Never enqueue a connection."""
    if not roster.active(before) or p.code not in gov.heads(doc):
        return
    dropped = before["members"].keys() - doc["members"].keys()
    if not dropped:
        return
    links = project_revisions.combine([doc["proof"]])
    for peer in dropped:
        token = gov.digest(before["admissions"][peer])
        end = last(doc["proof"], token, links=links)
        check(end is not None, INVALID)
        p.save(index(doc, peer), token)
        event(p, "member_removed", gov.digest(doc["proof"][end - 1]))


def recognized(p, peer):
    doc = p.doc
    return (roster.active(doc) and peer not in doc["members"] and p.code in gov.heads(doc)
            and not p.paused() and not p.isolated(peer) and bool(p.get(index(doc, peer))))


def known(proof, events):
    # A previously unseen lead is a new contact, even if it joined before the removal.
    seen = {key for row in proof for key in row["heads"]}
    return all(set(row["heads"]) <= seen and row["author"] in seen for row in events)


def reply(p, peer, revision, fingerprint):
    """Respond only to an authenticated peer with the same signed prefix."""
    with p.transaction(write=False):
        check(recognized(p, peer), INVALID)
        doc = p.doc
        proof = doc["proof"]
        token = p.get(index(doc, peer))
        links = project_revisions.combine([proof])
        end = last(proof, token, links=links)
        check(type(revision) is int and end and 0 < revision < end
              and gov.digest(proof[revision - 1]) == fingerprint
              and p.code in proof[revision - 1]["heads"] and p.code in proof[end - 1]["heads"], INVALID)
        events = proof[revision:end]
        result = dict(project=doc["project"]["id"], recipient=peer, base=fingerprint)
        if known(proof[:revision], events):
            result["events"] = events
        else:
            # Only the permanent project creator can attest without revealing an unseen lead.
            check(p.code == doc["owner"], INVALID)
            result.update(admission=origin(links[1], token), revision=end, digest=gov.digest(events[-1]))
            result["signature"] = roster.sign(p.key, PURPOSE, result)
        check(len(REMOVED) + len(encode(result)) <= MAX_WIRE, INVALID)
        return result


def verify(p, current, peer, packet):
    token = gov.digest(current["admissions"][p.code])
    common = {"project", "recipient", "base"}
    if "signature" in packet:
        _, backward = project_revisions.combine([current["proof"]])
        check(peer == current["owner"] and set(packet) == common | {"admission", "revision", "digest", "signature"}
              and packet["admission"] == origin(backward, token)
              and type(packet["revision"]) is int and packet["revision"] > current["revision"]
              and gov.identifier(packet["digest"]), INVALID)
        roster.verify(peer, PURPOSE, {k: v for k, v in packet.items() if k != "signature"}, packet["signature"])
        return {k: packet[k] for k in ("revision", "digest")}
    check(set(packet) == common | {"events"} and isinstance(packet["events"], list) and packet["events"], INVALID)
    tail = packet["events"]
    proof = current["proof"] + tail
    links = roster.verify_history(current["project"], proof)
    check(known(current["proof"], tail) and peer in tail[-1]["heads"]
          and last(proof, token, links=links) == len(proof), INVALID)
    if p.code in gov.heads(current):
        check(tail[-1]["author"] == current["owner"] and p.code not in tail[-1]["heads"], INVALID)
    return {"revision": len(proof), "digest": gov.digest(tail[-1])}


def accept(p, peer, packet):
    """Require signed evidence of the end of our exact admission."""
    from . import settings

    with p.transaction():
        current = p.doc
        check(roster.active(current) and peer in gov.heads(current) and p.code not in (peer, current["owner"])
              and not p.isolated(peer) and isinstance(packet, dict)
              and packet.get("project") == current["project"]["id"] and packet.get("recipient") == p.code
              and packet.get("base") == gov.fingerprint(current)
              and len(REMOVED) + len(encode(packet)) <= MAX_WIRE, INVALID)
        try:
            receipt = verify(p, current, peer, packet)
        except (KeyError, TypeError, RecursionError, IndexError) as exc:
            raise ValueError(INVALID) from exc
        if p.get(RECEIPT) == receipt:
            return
        check(not p.get("withdrawn") and not p.get("departed"), INVALID)
        settings.pause(p)
        project_profiles.clear(p, adopted=True)
        for key in ("project_invitation", "project_application", "project_join_receipt"):
            p.save(key, None)
        p.save("departed", True)
        p.save(RECEIPT, receipt)
        p.save("accept_files", False)
        p.save("policy", dict(types=[], auto=[], peers=[], files=[], directions={}))
        p.save("git", {"mode": "off"})
        p.db.execute("UPDATE q SET status='revoked' WHERE status IN ('queued','waiting','received','running','delivered')")
        p.db.execute("UPDATE edits SET state='cancelled' WHERE state='pending'")
        p.db.execute("DELETE FROM roster_sync")
        event(p, "membership_ended", receipt["digest"])
