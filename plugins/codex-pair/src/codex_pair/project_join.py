"""Admission to a named project. Only a verified head can redeem one signed application."""

import hmac
import re
import secrets
import time

from . import governance as gov, project_roster as roster
from .files import check
from .privacy import secret_check

PENDING = "project_invitation"
CLAIM = "project_application"
DONE = "project_join_receipt"
INVALID = "Приглашение истекло, отозвано или уже использовано"
OFFER = {"project", "issuer", "name", "member", "head", "automatic", "base", "revision", "history",
         "expires", "ticket", "channel", "signature"}


def authorize(p):
    doc = p.doc
    check(roster.active(doc) and p.code in gov.heads(doc) and not p.paused()
          and not p.get("settings_forks"), gov.AUTHORITY)
    return doc


def configure(p, name, *, role=None, areas=(), automatic=False, head=False, minutes=30):
    """Reviewable grant. No key, file access or standing network permission is created."""
    doc = authorize(p)
    check(type(automatic) is bool and type(head) is bool and type(minutes) is int
          and 1 <= minutes <= 1440 and isinstance(areas, (tuple, list)), INVALID)
    check(not head or (p.code == doc["owner"] and not automatic),
          "Добавить главу может только создатель с ручным подтверждением")
    check(all(m["name"] != name for m in doc["members"].values()), "Имя уже занято")
    member = roster.profile(name, list(areas), head=head, role=role)
    for text in (name, member["role"], *member["areas"]):
        secret_check(text, key=p.key)
    return dict(project=doc["project"], issuer=p.code, name=doc["members"][p.code]["name"],
                member=member, head=head, automatic=automatic, minutes=minutes,
                base=gov.fingerprint(doc), revision=doc["revision"])


def refreshed(p, grant):
    member = grant["member"]
    actual = configure(p, member["name"], role=member["role"], areas=member["areas"],
                       head=grant["head"], automatic=grant["automatic"], minutes=grant["minutes"])
    check(actual == grant, roster.STALE)
    return actual


def bearer(secret):
    check(isinstance(secret, str) and re.fullmatch("[a-f0-9]{48}", secret), INVALID)
    return gov.digest(["project-invitation", secret])


def issue(p, grant, channel, *, confirmed=False):
    """The host keeps only a digest of the one-use capability in local storage."""
    check(confirmed is True and gov.identifier(channel), INVALID)
    with p.transaction():
        offer = refreshed(p, grant)
        secret = secrets.token_hex(24)
        expires = int(time.time()) + 60 * offer.pop("minutes")
        offer.update(ticket=bearer(secret), expires=expires, channel=channel, history=p.doc["proof"])
        offer["signature"] = roster.sign(p.key, b"offer:", offer)
        p.save(PENDING, {"offer": offer, "application": None})
        return secret


def validate(offer, *, now=None):
    now = time.time() if now is None else now
    check(isinstance(offer, dict) and set(offer) == OFFER
          and all(gov.identifier(offer[k]) for k in ("issuer", "channel", "ticket", "base"))
          and type(offer["automatic"]) is bool and type(offer["head"]) is bool
          and type(offer["revision"]) is int and offer["revision"] >= 1
          and type(offer["expires"]) is int and now < offer["expires"] <= now + 86400
          and isinstance(offer["member"], dict), INVALID)
    roster.check_spec(offer["project"])
    roster.verify_history(offer["project"], offer["history"])
    last = offer["history"][-1]
    check(offer["revision"] == last["revision"] and offer["base"] == gov.digest(last)
          and offer["issuer"] in last["heads"], INVALID)
    check(not offer["head"] or (not offer["automatic"] and offer["issuer"] == offer["project"]["creator"]),
          INVALID)
    member = offer["member"]
    check(roster.profile(member.get("name"), member.get("areas"), head=offer["head"],
                         role=member.get("role")) == member, INVALID)
    roster.profile(offer["name"], [])
    roster.verify(offer["issuer"], b"offer:", {k: v for k, v in offer.items() if k != "signature"},
                  offer["signature"])
    return offer


def pending(p, secret=None):
    doc = authorize(p)
    item = p.get(PENDING)
    check(item, INVALID)
    offer = validate(item["offer"])
    check(offer["project"] == doc["project"] and offer["issuer"] == p.code
          and offer["base"] == gov.fingerprint(doc) and offer["revision"] == doc["revision"], INVALID)
    if secret is not None:
        check(hmac.compare_digest(bearer(secret), offer["ticket"]), INVALID)
    return item


def revoke(p, ticket):
    with p.transaction():
        item = p.get(PENDING)
        check(item and item["offer"]["ticket"] == ticket, INVALID)
        p.save(PENDING, None)


def preview(p, offer):
    validate(offer)
    check(not p.doc and not p.paused() and offer["issuer"] != p.code, INVALID)
    return {"offer": offer, "local": p.code, "root": str(p.root)}


def apply(p, offer, *, confirmed):
    """Sign the exact viewed project, profile, contact disclosures and ticket."""
    with p.transaction():
        check(preview(p, offer) == confirmed, roster.STALE)
        receipt = roster.consent(p.key, offer["project"], offer["member"], offer["head"], gov.digest(offer))
        request = {"code": p.code, "receipt": receipt}
        p.save(CLAIM, {"offer": offer, "application": request})
        return request


def verify_request(offer, request, peer):
    check(isinstance(request, dict) and set(request) == {"code", "receipt"}
          and request["code"] == peer != offer["issuer"] and gov.identifier(peer), INVALID)
    roster.verify_consent(peer, offer["project"], offer["member"], offer["head"], request["receipt"])
    check(request["receipt"]["ticket"] == gov.digest(offer), INVALID)


def _accept(p, item):
    """Inside the owner's write transaction. Commit roster and consume the grant together."""
    request, offer = item["application"], item["offer"]
    peer = request["code"]
    verify_request(offer, request, peer)
    doc = roster.add(p, peer, offer["member"], offer["head"], request["receipt"])
    p.adopt(doc, doc["owner"])
    p.save(DONE, dict(item, accepted=gov.fingerprint(doc)))
    return roster.for_peer(doc, peer)


def submit(p, secret, request, peer):
    with p.transaction():
        last = p.get(DONE)
        if last and hmac.compare_digest(last["offer"]["ticket"], bearer(secret)):
            # An interrupted reply can be recovered only by the same authenticated applicant.
            doc = authorize(p)
            check(last["application"] == request and last["accepted"] == gov.fingerprint(doc), INVALID)
            verify_request(validate(last["offer"]), request, peer)
            return roster.for_peer(doc, peer)
        item = pending(p, secret)
        offer = item["offer"]
        verify_request(offer, request, peer)
        check(item["application"] in (None, request) and peer not in p.team, INVALID)
        item["application"] = request
        if offer["automatic"]:
            return _accept(p, item)
        p.save(PENDING, item)
        return None


def decide(p, confirmed, *, approve):
    with p.transaction():
        item = pending(p)
        check(item == confirmed and item["application"] and type(approve) is bool, roster.STALE)
        if not approve:
            p.save(PENDING, None)
            return None
        return _accept(p, item)


def finish(p, doc):
    """Never install a full directory for a restricted worker, even if the head signed it."""
    with p.transaction():
        claim = p.get(CLAIM)
        check(claim and not p.doc and isinstance(doc, dict), INVALID)
        offer = validate(claim["offer"])
        verify_request(offer, claim["application"], p.code)
        roster.inspect(doc, offer["project"]["creator"])
        roster.require_view(doc, p.code)
        heads = set(offer["history"][-1]["heads"])
        if offer["head"]:
            heads.add(p.code)
        check(doc["project"] == offer["project"] and doc["revision"] == offer["revision"] + 1
              and doc["proof"][:-1] == offer["history"] and set(gov.heads(doc)) == heads
              and doc["members"].get(offer["issuer"], {}).get("name") == offer["name"]
              and doc["proof"][-1]["previous"] == offer["base"] and gov.author(doc) == offer["issuer"]
              and doc["admissions"][p.code] == claim["application"]["receipt"]
              and doc["members"][p.code] == offer["member"] and (p.code in gov.heads(doc)) == offer["head"]
              and p.code not in doc["suspended"], INVALID)
        p.adopt(doc, doc["owner"])


def local_plan(p, guest, grant):
    refreshed(p, grant)
    check(not guest.doc and guest.code not in p.team and p.root == guest.root and not guest.paused(),
          "Выберите свободный профиль в папке проекта")
    return {"grant": grant, "participant": guest.code, "root": str(p.root), "provider": guest.provider,
            "heads": gov.heads(p.doc)}


def local_join(p, guest, grant, *, confirmed):
    """Both local profiles have given consent in the desktop panel."""
    with p.transaction(), guest.transaction():
        check(local_plan(p, guest, grant) == confirmed, roster.STALE)
        doc = p.doc
        receipt = roster.consent(guest.key, doc["project"], grant["member"], grant["head"], gov.digest(grant))
        result = roster.add(p, guest.code, grant["member"], grant["head"], receipt)
        p.adopt(result, doc["owner"])
        guest.adopt(roster.for_peer(result, guest.code), doc["owner"])
        return result["revision"]
