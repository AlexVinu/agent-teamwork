"""Two-party changes to an existing project profile over a confirmed contact."""

import secrets

from . import governance as gov, permissions, project_revisions as revisions, project_roster as roster
from .files import MAX_WIRE, check
from .membership import encode

PENDING = "project_profile_review"
SIGNED = "project_profile_authorization"
SEEN = "project_profile_seen"
STALE = "Изменились профиль, согласие или состав проекта. Проверьте заново."
BUSY = "Сначала завершите текущее изменение профиля"
CHAT = "Для обмена предложениями оба участника должны разрешить переписку друг с другом."
INVALID = revisions.INVALID
PACKET = {"offer", "signature"}
ANSWER = {"decision", "response"}


def available(doc, author, target):
    return (roster.active(doc) and author in gov.heads(doc) and target in doc["members"]
            and (target == author or target not in gov.heads(doc)) and target not in doc["suspended"])


def contact(p, peer):
    check(not p.paused() and not p.get("departed"), gov.AUTHORITY)
    if peer != p.code:
        check(p.allowed(peer) and all(permissions.allowed(p.policy, peer, side, "message")
                                     for side in ("in", "out")), CHAT)


def _check(p, packet):
    doc = p.doc
    check(isinstance(packet, dict) and set(packet) in (PACKET, PACKET | ANSWER), INVALID)
    offer = packet["offer"]
    revisions.offer_fields(offer)
    key, author = offer["target"], offer["author"]
    check(available(doc, author, key) and p.code in (author, key)
          and offer["project"] == doc["project"]["id"] and offer["base"] == gov.fingerprint(doc)
          and offer["head"] == (key in gov.heads(doc))
          and offer["prior"] == gov.digest(doc["admissions"][key]), STALE)
    candidate = offer["member"]
    revisions.validate(candidate, offer["head"], key=p.key)
    revisions.check_update(doc["members"][key], candidate)
    roster.verify(author, revisions.PROPOSAL, offer, packet["signature"])
    if "decision" in packet:
        check(packet["decision"] in ("accept", "decline"), INVALID)
        action = revisions.ACCEPT if packet["decision"] == "accept" else revisions.DECLINE
        roster.verify(key, action, [offer, packet["signature"]], packet["response"])
    return offer


def _issue(p, packet):
    doc = p.doc
    offer = _check(p, packet)
    key = offer["target"]
    check(offer["author"] == p.code and packet.get("decision") == "accept", STALE)
    grant = revisions.receipt(offer, packet["signature"], packet["response"])
    changes = {offer["prior"]: dict(next=gov.digest(grant),
                                    scope=revisions.scope(doc["members"][key], offer["member"]))}
    return roster.publish(p.key, doc, doc["project"], {**doc["members"], key: offer["member"]},
                          gov.heads(doc), {**doc["admissions"], key: grant}, doc["suspended"], profiles=changes)


def _peer(p, offer):
    return offer["target"] if offer["author"] == p.code else offer["author"]


def _state(p, packet, item=None):
    p.save(PENDING, dict(packet=packet, delivery=item))


def cancel_delivery(p, peer=None):
    active = p.get(PENDING)
    if active and active["delivery"] and (peer is None or peer == _peer(p, active["packet"]["offer"])):
        p.db.execute("UPDATE q SET status='cancelled' WHERE kind='roster' AND id=? AND status='queued'",
                     (active["delivery"],))


def clear(p, *, adopted=False):
    """Stop only this local proposal. An already transmitted signature cannot be recalled."""
    active = p.get(PENDING)
    if active:
        cancel_delivery(p)
        p.save(PENDING, None)
    if adopted:
        for name in (SIGNED, SEEN):
            if p.get(name):
                p.save(name, None)


def _send(p, packet):
    offer = _check(p, packet)
    peer = _peer(p, offer)
    check(peer != p.code and (p.code == offer["author"]) == ("decision" not in packet), INVALID)
    contact(p, peer)
    clear(p)
    item = secrets.token_hex(16)
    p.insert(peer, "out", dict(kind="roster", id=item, profile=packet))
    _state(p, packet, item)


def wire(p, peer, data):
    """A settings envelope cannot carry an arbitrary message, job or attachment."""
    active = p.get(PENDING)
    check(set(data) == {"kind", "id", "profile"} and active and active["packet"] == data["profile"]
          and active["delivery"] == data["id"] and p.confirmed(peer), STALE)
    offer = _check(p, data["profile"])
    check(peer == _peer(p, offer) and peer != p.code
          and (p.code == offer["author"]) == ("decision" not in data["profile"]), INVALID)
    contact(p, peer)
    return encode(data)


def receive(p, peer, data):
    check(set(data) == {"kind", "id", "profile"} and p.confirmed(peer), STALE)
    packet = data["profile"]
    offer = _check(p, packet)
    check(peer == _peer(p, offer) and peer != p.code
          and (p.code == offer["author"]) == ("decision" in packet), INVALID)
    contact(p, peer)
    active = p.get(PENDING)
    if active and active["packet"] == packet:
        return
    if "decision" in packet:
        check(active and active["packet"] == {k: packet[k] for k in PACKET}, STALE)
        clear(p)
    else:
        seen = p.get(SEEN, None) or []
        if gov.digest(packet) in seen:
            return
        # A lead can replace a dismissed proposal. Never sign two independent
        # leads' updates to the same parent while a signature is outstanding.
        check(not active and p.get(SIGNED) in (None, peer) and len(seen) < 64, BUSY)
        p.save(SEEN, [*seen, gov.digest(packet)])
    _state(p, packet)
    _audit(p, "profile_received", offer)


def _audit(p, event, offer):
    p.db.execute("INSERT INTO audit(ts,event,item) VALUES(strftime('%s','now'),?,?)",
                 (event, offer["id"][:16]))


def state(p):
    active = p.get(PENDING)
    if not active:
        return None
    packet = active["packet"]
    offer = packet["offer"]
    answer = packet.get("decision")
    created = offer["author"] == p.code
    if created:
        stage = {"accept": "approved", "decline": "refused", None: "sent"}[answer]
    else:
        stage = {"accept": "signed", "decline": "declined", None: "received"}[answer]
    row = p.db.execute("SELECT status FROM q WHERE id=? AND kind='roster'", (active["delivery"],)).fetchone()
    return dict(stage=stage, delivery=row[0] if row else None, peer=_peer(p, offer),
                target=offer["target"], id=offer["id"])


def actions(status):
    if not status:
        return []
    choices = {"received": ["accept", "decline"], "approved": ["publish"]}.get(status["stage"], [])
    if status["delivery"] in ("rejected", "cancelled", "delivered"):
        choices.append("resend")
    return [*choices, "dismiss"]


def plan(p, decision, *, target=None, member=None):
    doc = p.doc
    check(roster.active(doc) and not p.paused() and not p.get("departed"), gov.AUTHORITY)
    active = p.get(PENDING)
    status = state(p)
    if decision == "propose":
        check(not active, BUSY)
        check(gov.identifier(target) and available(doc, p.code, target) and isinstance(member, dict)
              and "version" not in member, gov.AUTHORITY)
        current = doc["members"][target]
        after = dict(member, version=current["version"] + 1)
        revisions.validate(after, target in gov.heads(doc), key=p.key)
        revisions.check_update(current, after)
        contact(p, target)
        author = p.code
    else:
        check(target is None and member is None and decision in actions(status), STALE)
        offer = _check(p, active["packet"])
        author, target, after = offer["author"], offer["target"], offer["member"]
        if decision != "dismiss":
            contact(p, status["peer"])
        if decision == "accept":
            check(p.get(SIGNED) in (None, author), BUSY)
    before = doc["members"][target]
    # The target may be a worker with a private, already filtered view.
    direct = roster.contacts(doc, target)
    names = {key: doc["members"][key]["name"] for key in sorted(direct)}
    affected = []
    if revisions.scope(before, after):
        affected = [row[0] for row in p.db.execute(
            "SELECT id FROM q WHERE kind!='roster' AND (? OR peer=?) "
            "AND status IN ('queued','waiting','received','running','delivered') ORDER BY rowid",
            (target == p.code, target))]
    return dict(decision=decision, project=doc["project"], profile=p.code, root=str(p.root),
                revision=doc["revision"], base=gov.fingerprint(doc), author=author, target=target,
                before=before, after=after, scope=revisions.scope(before, after), contacts=names,
                status=status, packet=gov.digest(active["packet"]) if active else None,
                affected=affected, local=p.policy_state())


def act(p, decision, confirmed, **fields):
    with p.transaction():
        view = plan(p, decision, **fields)
        check(view == confirmed, STALE)
        active = p.get(PENDING)
        if decision == "propose":
            key = view["target"]
            offer = dict(project=view["project"]["id"], base=view["base"],
                         prior=gov.digest(p.doc["admissions"][key]), author=p.code,
                         target=key, head=key in gov.heads(p.doc), member=view["after"],
                         id=secrets.token_hex(32))
            packet = dict(offer=offer, signature=roster.sign(p.key, revisions.PROPOSAL, offer))
        else:
            packet = active["packet"]
            offer = packet["offer"]
        own = offer["target"] == offer["author"] == p.code
        if decision in ("accept", "decline") or own:
            answer = "accept" if own else decision
            purpose = revisions.ACCEPT if answer == "accept" else revisions.DECLINE
            response = roster.sign(p.key, purpose, [offer, packet["signature"]])
            packet = dict(packet, decision=answer, response=response)
            if answer == "accept":
                p.save(SIGNED, offer["author"])
        if decision == "dismiss":
            clear(p)
        elif decision == "publish" or own:
            revised = _issue(p, packet)
            check(len(encode(revised)) + 256 <= MAX_WIRE, INVALID)
            p.adopt(revised, revised["owner"])
        else:
            _send(p, packet)
        _audit(p, "profile_" + decision, offer)
        return state(p)
