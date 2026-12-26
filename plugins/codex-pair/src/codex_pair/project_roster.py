"""Signed contact directories for new projects. A member never needs a head's full directory."""

import re
import secrets

import iroh

from . import governance as gov, project_revisions as revisions
from .files import MAX_WIRE, check
from .membership import LABEL, encode, verify_members
from .privacy import secret_check

ALL, LISTED, HEADS = "all", "listed", "heads"
VISIBILITY = {
    ALL: "Все участники могут связываться друг с другом",
    LISTED: "Связь только с главами · видны имена и роли остальных",
    HEADS: "Связь только с главами · остальные участники скрыты",
}
INVALID = "Проверьте подпись, видимость и получателя состава проекта"
PRIVATE = "Состав предназначен для другого участника"
STALE = "Состав проекта изменился. Обновите приглашение"
FIELDS = {"owner", "revision", "project", "members", "suspended", "proof", "audience",
          "directory", "admissions", "seals"}
EVENT = {"revision", "previous", "author", "heads", "snapshot", "signature", "revoked", "resolves"}
SCOPE = b"agent-teamwork:projects:1:"


def active(doc):
    return isinstance(doc, dict) and "project" in doc and "proof" in doc


def sign(key, purpose, value):
    return key.sign(SCOPE + purpose + encode(value)).to_bytes().hex()


def verify(code, purpose, value, signature):
    check(gov.identifier(code) and isinstance(signature, str) and gov.SIGNATURE.fullmatch(signature), INVALID)
    try:
        iroh.EndpointId.from_bytes(bytes.fromhex(code)).verify(
            SCOPE + purpose + encode(value), iroh.Signature.from_bytes(bytes.fromhex(signature)))
    except Exception as exc:
        raise ValueError(INVALID) from exc


def label(value):
    check(isinstance(value, str) and 1 <= len(value) <= 72 and value == value.strip()
          and value.isprintable() and not re.search(r"[0-9a-fA-F]{64}|[/\\]", value),
          "Укажите название без путей и ключей")
    secret_check(value)
    return value


def project_id(spec):
    return gov.digest(["agent-teamwork:projects:1", spec["creator"], spec["nonce"], spec["title"],
                       spec["visibility"]])


def check_spec(spec):
    check(isinstance(spec, dict) and set(spec) == {"creator", "nonce", "title", "visibility", "id"}
          and gov.identifier(spec["creator"]) and gov.identifier(spec["nonce"])
          and spec["visibility"] in (ALL, LISTED, HEADS) and label(spec["title"])
          and project_id(spec) == spec["id"], INVALID)


def initial(member, head, *, key=None):
    """Apply the same rules as later profile changes, without permitting a revision at admission."""
    check(type(head) is bool, INVALID)
    revisions.validate(member, head, key=key)
    check(member["version"] == 1, INVALID)
    return member


def profile(name, areas, *, head=False, role=None, routing=None, status="—", skills=(), instructions="", key=None):
    title = ("Head" if head else "Member") if role is None else role
    check(isinstance(skills, (tuple, list)) and (routing is None or isinstance(routing, list)), INVALID)
    flags = ["assign", "work"] if routing is None else list(routing)
    member = dict(name=name, role=title, manager=None, areas=areas, routing=flags,
                  status=status, skills=list(skills), instructions=instructions, version=1)
    return initial(member, head, key=key)


def fields(member):
    return {k: member[k] for k in ("name", "role", "areas", "routing", "status", "skills", "instructions")}


def customized(member):
    return (member["routing"] != ["assign", "work"] or member["status"] != "—"
            or bool(member["skills"]) or bool(member["instructions"]))


def consent(key, spec, member, head, ticket):
    """The entrant signs only their own agreed identity, role, project and disclosure policy."""
    code = gov.public(key)
    body = [spec["id"], code, member, head, ticket]
    return {"ticket": ticket, "signature": sign(key, b"admission:", body)}


def verify_consent(code, spec, member, head, receipt):
    check(isinstance(receipt, dict) and set(receipt) == {"ticket", "signature"}
          and gov.identifier(receipt["ticket"]), INVALID)
    initial(member, head)
    verify(code, b"admission:", [spec["id"], code, member, head, receipt["ticket"]], receipt["signature"])


def snapshot(doc):
    return gov.digest([doc["project"]["id"], doc["members"], doc["suspended"], doc["admissions"]])


def disclosure(doc):
    return [doc["project"]["id"], gov.fingerprint(doc), doc["audience"], doc["members"],
            doc["suspended"], doc["admissions"], doc["directory"]]


def restricted(doc):
    return active(doc) and doc["project"]["visibility"] != ALL


def audience(doc, key):
    return key if restricted(doc) and key not in gov.heads(doc) else "*"


def require_view(doc, key):
    if active(doc):
        check(key in doc["members"] and doc["audience"] == audience(doc, key), PRIVATE)


def contacts(doc, key):
    if not restricted(doc) or key in gov.heads(doc):
        return set(doc["members"])
    return {key, *gov.heads(doc)}


def describes(doc, target, other):
    return not restricted(doc) or other in contacts(doc, target)


def _redact(doc, target):
    keep = contacts(doc, target)
    names = []
    if doc["project"]["visibility"] == LISTED:
        names = sorted((m["name"], m["role"]) for k, m in doc["members"].items() if k not in keep)
    return dict(doc, audience=target, members={k: doc["members"][k] for k in keep},
                admissions={k: doc["admissions"][k] for k in keep},
                suspended=[k for k in doc["suspended"] if k in keep],
                directory=[{"name": name, "role": role} for name, role in names], seals={})


def for_peer(doc, peer):
    """Only reconstruct a view attested by the head who issued this revision."""
    if not active(doc):
        return doc
    check(peer in doc["members"], PRIVATE)
    if doc["audience"] != "*":
        check(peer in gov.heads(doc) or peer == doc["audience"], PRIVATE)
        return doc
    if audience(doc, peer) == "*":
        return doc
    return dict(_redact(doc, peer), seals={peer: doc["seals"][peer]})


def compatible(first, second):
    return first == second or (active(first) and active(second)
                                and first["project"] == second["project"]
                                and first["proof"] == second["proof"])


def other_branch(current, mine, peer, revision, fingerprint):
    """Only heads can compare full directories. A known ancestor is simply behind."""
    return (active(current) and mine in gov.heads(current) and peer in gov.heads(current)
            and 0 < revision <= current["revision"]
            and gov.digest(current["proof"][revision - 1]) != fingerprint
            and not any(fingerprint in event["resolves"] for event in current["proof"][revision:]))


def revoked(doc):
    proof = doc.get("proof", [])
    return revisions.invalidated(proof, *revisions.combine([proof]))


def publish(key, before, spec, members, heads, admissions, suspended, *, resolves=(), withdrawn=(), profiles=None):
    sequence = before.get("revision", 0) + 1
    doc = dict(project=spec, owner=spec["creator"], revision=sequence, members=members,
               suspended=sorted(suspended), admissions=admissions, audience="*", directory=[], seals={})
    # Revocation markers allow a creator to combine concurrent updates without
    # bringing back an excluded member or listing past worker keys in the proof.
    dropped = {gov.digest(receipt) for code, receipt in before.get("admissions", {}).items()
               if code not in admissions}
    event = dict(author=gov.public(key), revision=sequence, heads=sorted(heads),
                 revoked=sorted((dropped | set(withdrawn)) - revoked(before)), resolves=sorted(resolves),
                 previous=gov.fingerprint(before) if before else "", snapshot=snapshot(doc))
    if profiles:
        event["profiles"] = profiles
    event["signature"] = sign(key, b"revision:", [spec["id"], event])
    doc["proof"] = [*before.get("proof", []), event]
    if restricted(doc):
        for peer in members.keys() - set(heads):
            doc["seals"][peer] = sign(key, b"contacts:", disclosure(_redact(doc, peer)))
    inspect(doc, spec["creator"])
    return doc


def start(key, name, title, visibility):
    code = gov.public(key)
    spec = dict(title=label(title), creator=code, visibility=visibility, nonce=secrets.token_hex(32))
    spec["id"] = project_id(spec)
    check_spec(spec)
    first = profile(name, [], head=True)
    return publish(key, {}, spec, {code: first}, [code],
                    {code: consent(key, spec, first, True, spec["id"])}, [])


def add(p, code, member, head, receipt):
    current = p.doc
    leaders = gov.heads(current)
    check(active(current) and p.code in leaders and not p.paused() and code not in current["members"]
          and (not head or p.code == current["owner"]), gov.AUTHORITY)
    verify_consent(code, current["project"], member, head, receipt)
    if head:
        leaders = [*leaders, code]
    return publish(p.key, current, current["project"], {**current["members"], code: member}, leaders,
                    {**current["admissions"], code: receipt}, current["suspended"])


def manage(p, target, action):
    doc = p.doc
    heads = gov.heads(doc)
    check(active(doc) and p.code in heads and not p.paused() and target in doc["members"]
          and target != doc["owner"] and action in ("hold", "release", "remove"), gov.AUTHORITY)
    if target in heads:
        check(p.code == doc["owner"] and action == "remove", gov.AUTHORITY)
        heads = [key for key in heads if key != target]
    people, admissions = doc["members"].copy(), doc["admissions"].copy()
    held = set(doc["suspended"])
    if action == "remove":
        people.pop(target)
        admissions.pop(target)
        held.discard(target)
    else:
        check((target in held) == (action == "release"), STALE)
        held.symmetric_difference_update({target})
    return publish(p.key, doc, doc["project"], people, heads, admissions, held)


def verify_history(spec, proof):
    check(isinstance(proof, list) and proof, INVALID)
    previous = None
    owner = spec["creator"]
    for number, item in enumerate(proof, 1):
        check(isinstance(item, dict) and set(item) in (EVENT, EVENT | {"profiles"}) and gov.canonical(item["heads"])
              and gov.canonical(item["revoked"]) and gov.canonical(item["resolves"])
              and owner in item["heads"] and gov.identifier(item["snapshot"])
              and type(item["revision"]) is int and number == item["revision"]
              and item["previous"] == (gov.digest(previous) if previous else ""), INVALID)
        if previous is None:
            check(item["heads"] == [owner] and item["author"] == owner and not item["revoked"]
                  and not item["resolves"], INVALID)
        else:
            check(item["author"] in previous["heads"], gov.AUTHORITY)
            if "profiles" in item and not item["resolves"]:
                check(item["heads"] == previous["heads"] and not item["revoked"], INVALID)
            if item["resolves"] or item["heads"] != previous["heads"]:
                check(item["author"] == owner, gov.AUTHORITY)
                if not item["resolves"]:
                    check(len(set(previous["heads"]) ^ set(item["heads"])) == 1, gov.AUTHORITY)
        signature = item["signature"]
        verify(item["author"], b"revision:", [spec["id"],
               {k: v for k, v in item.items() if k != "signature"}], signature)
        previous = item
    check("profiles" not in proof[0], INVALID)
    return revisions.combine([proof])


def inspect(doc, owner):
    """Verify the project, every leadership decision, grant and recipient before storage."""
    check(isinstance(doc, dict) and set(doc) == FIELDS and doc["owner"] == owner
          and type(doc["revision"]) is int and isinstance(doc["proof"], list)
          and len(doc["proof"]) == doc["revision"] > 0 and len(encode(doc)) + 256 <= MAX_WIRE
          and isinstance(doc["admissions"], dict) and isinstance(doc["seals"], dict)
          and isinstance(doc["directory"], list), INVALID)
    spec = doc["project"]
    check_spec(spec)
    check(spec["creator"] == owner, INVALID)
    forward, backward = verify_history(spec, doc["proof"])
    leaders = gov.heads(doc)
    members = verify_members(doc["members"], leaders, doc["suspended"], modern=True)
    check(members.keys() == doc["admissions"].keys(), INVALID)
    removed = revisions.invalidated(doc["proof"], forward, backward)
    for code, member in members.items():
        grant = doc["admissions"][code]
        token = gov.digest(grant)
        check(token not in removed and token not in forward, INVALID)
        if token in backward:
            revisions.verify(doc, code, backward)
        else:
            verify_consent(code, spec, member, code in leaders, grant)
    target = doc["audience"]
    if target == "*":
        check(not doc["directory"] and snapshot(doc) == doc["proof"][-1]["snapshot"], INVALID)
        expected = set(members) - set(leaders) if restricted(doc) else set()
        check(doc["seals"].keys() == expected, INVALID)
        for peer in expected:
            verify(gov.author(doc), b"contacts:", disclosure(_redact(doc, peer)), doc["seals"][peer])
    else:
        check(restricted(doc) and target in members and target not in leaders
              and set(members) == {target, *leaders} and set(doc["seals"]) == {target}
              and (spec["visibility"] == LISTED or not doc["directory"]), INVALID)
        names = {m["name"] for m in members.values()}
        for entry in doc["directory"]:
            check(isinstance(entry, dict) and set(entry) == {"name", "role"}
                  and isinstance(entry["name"], str) and LABEL.fullmatch(entry["name"])
                  and entry["name"] not in names and label(entry["role"]), INVALID)
            names.add(entry["name"])
        verify(gov.author(doc), b"contacts:", disclosure(doc), doc["seals"][target])
    return set()


def linked(current, after):
    check(active(current) and active(after) and current["project"] == after["project"]
          and current["audience"] == after["audience"]
          and len(after["proof"]) > len(current["proof"])
          and after["proof"][0] == current["proof"][0], gov.CONFLICT)
    if after["proof"][:len(current["proof"])] != current["proof"]:
        check(any(gov.fingerprint(current) in event["resolves"] and event["author"] == current["owner"]
                  for event in after["proof"][current["revision"]:]), gov.CONFLICT)
    withdrawn = revoked(after)
    check(revoked(current) <= withdrawn, gov.CONFLICT)
    for key in current["members"].keys() - after["members"].keys():
        check(gov.digest(current["admissions"][key]) in withdrawn, gov.CONFLICT)
    previous, _ = revisions.combine([current["proof"]])
    following, _ = revisions.combine([after["proof"]])
    check(all(following.get(k) == link for k, link in previous.items()), gov.CONFLICT)
    revisions.transition(current, after)
