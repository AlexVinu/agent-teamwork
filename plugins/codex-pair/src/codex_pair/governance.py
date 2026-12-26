"""Signed project settings. Authority comes from a verified transition, never a title.

Every record commits to the preceding record and the changed public profiles.
Historic entries contain digests, not past descriptions. Existing projects keep
their one-owner protocol until their members explicitly approve migration.
"""

import hashlib
import re

import iroh

from .files import CODE, MAX_WIRE, check
from .membership import encode, verify_members

DOMAIN = b"agent-teamwork:project-settings:1:"
SIGNATURE = re.compile("[0-9a-f]{128}")
INVALID = "Неверная подпись или версия настроек"
AUTHORITY = "Нет полномочий менять эти настройки"
CONFLICT = "Версии настроек расходятся. Приостановите обмен и согласуйте общую версию"
INCOMPLETE = "Не все участники подтвердили настройки"
FIELDS = {"owner", "members", "revision", "suspended", "proof"}
RECORD = {
    "author",
    "project",
    "revision",
    "previous",
    "mode",
    "heads",
    "suspended",
    "changes",
    "signatures",
    "resolves",
}


def digest(value):
    return hashlib.sha256(encode(value)).hexdigest()


def public(key):
    return key.public().to_bytes().hex()


def identifier(value):
    return isinstance(value, str) and CODE.fullmatch(value) is not None


def canonical(keys):
    return (
        isinstance(keys, list)
        and all(identifier(k) for k in keys)
        and keys == sorted(set(keys))
    )


def modern(doc):
    return "proof" in doc


def heads(doc):
    if not doc:
        return []
    return doc["proof"][-1]["heads"] if modern(doc) else [doc["owner"]]


def mode(doc):
    if "project" in doc:
        return "managed"
    return doc["proof"][-1]["mode"] if modern(doc) else "managed"


def author(doc):
    return doc["proof"][-1]["author"] if modern(doc) else doc["owner"]


def project_id(doc):
    """Keep the original routing field for teams created before project invitations."""
    return doc["project"]["id"] if "project" in doc else doc["owner"]


def can_edit(doc, user, key):
    if "project" in doc:
        return False
    return (
        user in heads(doc)
        or mode(doc) == "equal"
        and key == user
        and user in doc["members"]
    )


def fingerprint(doc):
    return digest(doc["proof"][-1]) if modern(doc) else digest(doc)


def profile(member):
    # A change in routing, manager, scope or identity needs the affected person.
    access = {name: member[name] for name in ("routing", "areas", "manager", "name")}
    return [member["version"], digest(member), digest(access)]


def payload(event):
    return DOMAIN + encode({k: v for k, v in event.items() if k != "signatures"})


def verify_signers(event, required, partial):
    signatures = event["signatures"]
    check(isinstance(signatures, dict) and signatures.keys() <= required, INVALID)
    if not partial:
        check(signatures.keys() == required, INCOMPLETE)
    body = payload(event)
    for code, signature in signatures.items():
        check(isinstance(signature, str) and SIGNATURE.fullmatch(signature), INVALID)
        try:
            iroh.EndpointId.from_bytes(bytes.fromhex(code)).verify(
                body, iroh.Signature.from_bytes(bytes.fromhex(signature))
            )
        except Exception as exc:
            raise ValueError(INVALID) from exc
    return required - signatures.keys()


def step(event, previous, prior, project, *, partial=False):
    check(isinstance(event, dict) and set(event) == RECORD, INVALID)
    user = event["author"]
    seq = event["revision"]
    managers, held = event["heads"], event["suspended"]
    changes = event["changes"]
    check(
        event["project"] == project
        and identifier(user)
        and type(seq) is int
        and 1 <= seq < 2**63
        and event["mode"] in ("managed", "equal")
        and canonical(managers)
        and canonical(held)
        and canonical(event["resolves"])
        and len(event["resolves"]) <= 16
        and isinstance(changes, dict)
        and all(identifier(key) for key in changes),
        INVALID,
    )
    members = prior.copy()
    for key, value in changes.items():
        if value is None:
            check(key in prior, INVALID)
            del members[key]
        else:
            check(
                isinstance(value, list)
                and len(value) == 3
                and type(value[0]) is int
                and 1 <= value[0] < 2**63
                and identifier(value[1])
                and identifier(value[2]),
                INVALID,
            )
            if key in prior:
                check(
                    value[0] == prior[key][0] + 1 and value[1] != prior[key][1], INVALID
                )
            members[key] = value
    check(
        members
        and set(managers) <= members.keys()
        and set(held) <= members.keys() - set(managers)
        and (
            bool(managers) if event["mode"] == "managed" else not managers and not held
        ),
        INVALID,
    )
    if previous is None:
        check(user == project and project in members and not event["resolves"], INVALID)
        if seq == 1:
            check(event["previous"] == "" and set(members) == {project}, INVALID)
        else:
            check(identifier(event["previous"]), INVALID)
        required = set(members)
    else:
        check(
            seq == previous["revision"] + 1 and event["previous"] == digest(previous),
            INVALID,
        )
        check(user in prior and user not in previous["suspended"], AUTHORITY)
        equal = previous["mode"] == "equal"
        leaders = previous["heads"]
        changed_rules = previous["mode"] != event["mode"] or leaders != managers
        added = members.keys() - prior.keys()
        removed = prior.keys() - members.keys()
        edited = changes.keys() & prior.keys() & members.keys()
        affected = {key for key in edited if members[key][2] != prior[key][2]}
        required = {user}
        if event["resolves"]:
            # A fork can be joined only with a fresh unanimous decision.
            check(
                not (added or removed or changed_rules or changes)
                and held == previous["suspended"]
                and not held,
                AUTHORITY,
            )
            required.update(prior)
        elif changed_rules:
            check(
                (equal or user in leaders)
                and not changes
                and not previous["suspended"]
                and not held,
                AUTHORITY,
            )
            required.update(prior)
        elif equal:
            if added or removed:
                check(len(added | removed) == 1 and not edited, AUTHORITY)
                required.update(prior)
                required.update(added)
            else:
                check(set(changes) == {user}, AUTHORITY)
        else:
            check(user in leaders, AUTHORITY)
            if held != previous["suspended"]:
                check(
                    not changes and len(set(held) ^ set(previous["suspended"])) == 1,
                    AUTHORITY,
                )
            else:
                check(len(changes) == 1 and not (set(held) & changes.keys()), AUTHORITY)
                required.update(added)
                required.update(affected)
    missing = verify_signers(event, required, partial)
    return members, missing


def inspect(doc, project, *, partial=False):
    if isinstance(doc, dict) and "project" in doc:
        from . import project_roster
        return project_roster.inspect(doc, project)
    check(
        isinstance(doc, dict)
        and set(doc) == FIELDS
        and identifier(project)
        and doc["owner"] == project
        and type(doc["revision"]) is int
        and isinstance(doc["proof"], list)
        and doc["proof"]
        and len(encode(doc)) + 256 <= MAX_WIRE,
        INVALID,
    )
    previous = None
    snapshot = {}
    for i, record in enumerate(doc["proof"]):
        snapshot, missing = step(
            record,
            previous,
            snapshot,
            project,
            partial=partial and i == len(doc["proof"]) - 1,
        )
        previous = record
    check(
        doc["revision"] == previous["revision"]
        and doc["suspended"] == previous["suspended"],
        INVALID,
    )
    team = verify_members(
        doc["members"], previous["heads"], doc["suspended"], modern=True
    )
    check({key: profile(m) for key, m in team.items()} == snapshot, INVALID)
    return missing


def linked(current, candidate, *, partial=False):
    """Check our locally pinned head, including skipped revisions and stable upgrades."""
    if not current:
        return
    if "project" in current or "project" in candidate:
        from . import project_roster
        return project_roster.linked(current, candidate)
    check(current["owner"] == candidate["owner"], CONFLICT)
    if not modern(candidate):
        check(not modern(current), CONFLICT)
        return
    proof = candidate["proof"]
    if not modern(current):
        first = proof[0]
        check(
            first["previous"] == digest(current)
            and first["revision"] == current["revision"] + 1
            and first["changes"].keys() == current["members"].keys(),
            CONFLICT,
        )
        return
    if (
        len(proof) > len(current["proof"])
        and proof[: len(current["proof"])] == current["proof"]
    ):
        return
    # Both sides must have approved an explicit merge. A listed digest alone
    # cannot authorize dropping members or replacing their signatures.
    for event in proof:
        if (
            fingerprint(current) in event["resolves"]
            and event["revision"] > current["revision"]
        ):
            check(
                set(event["signatures"]) == set(current["members"])
                or (
                    partial
                    and event == proof[-1]
                    and set(candidate["members"]) == set(current["members"])
                ),
                CONFLICT,
            )
            return
    raise ValueError(CONFLICT)


def sign(doc, key):
    """Add exactly this identity's signature. Only called following a human decision."""
    missing = inspect(doc, doc["owner"], partial=True)
    signer = public(key)
    event = doc["proof"][-1]
    check(
        signer in missing
        and (signer == event["author"] or event["author"] in event["signatures"]),
        AUTHORITY,
    )
    signed = dict(
        event,
        signatures={
            **event["signatures"],
            signer: key.sign(payload(event)).to_bytes().hex(),
        },
    )
    result = dict(doc, proof=[*doc["proof"][:-1], signed])
    inspect(result, result["owner"], partial=True)
    return result


def build(
    current, user, members, *, model=None, leaders=None, suspended=None, resolves=()
):
    """Build an unsigned proposed transition, suitable for a side-by-side preview."""
    check("project" not in current, "Изменяйте состав через подключение к проекту")
    project = current.get("owner", user)
    chain = current.get("proof", [])
    previous = current.get("members", {}) if chain else {}
    changes = {k: profile(m) for k, m in members.items() if m != previous.get(k)}
    changes.update({k: None for k in previous.keys() - members.keys()})
    revision = current.get("revision", 0) + 1
    blocked = sorted(current.get("suspended", []) if suspended is None else suspended)
    event = {
        "project": project,
        "revision": revision,
        "author": user,
        "previous": fingerprint(current) if current else "",
        "changes": changes,
        "mode": model if model is not None else mode(current),
        "heads": sorted(heads(current) if leaders is None else leaders),
        "suspended": blocked,
        "signatures": {},
        "resolves": sorted(resolves),
    }
    doc = {
        "owner": project,
        "members": members,
        "revision": revision,
        "suspended": blocked,
        "proof": [*chain, event],
    }
    inspect(doc, project, partial=True)
    linked(current, doc)
    return doc


def start(key, name, model):
    code = public(key)
    member = {
        "name": name,
        "role": "Member",
        "status": "—",
        "areas": [],
        "manager": None,
        "skills": [],
        "instructions": "",
        "version": 1,
        "routing": ["assign", "work"],
    }
    proposal = build(
        {},
        code,
        {code: member},
        model=model,
        leaders=[code] if model == "managed" else [],
    )
    return sign(proposal, key)


def unresolved(p, doc):
    forks = set(p.get("settings_forks", {}))
    if not forks:
        return set()
    for event in doc.get("proof", []):
        forks.discard(digest(event))
        forks.difference_update(event.get("resolves", []))
    return forks


def removed_since(before, after):
    """A removed key cannot regain a grant by being re-added between syncs."""
    if "project" in after:
        from . import project_revisions

        return (before["members"].keys() - after["members"].keys()) | project_revisions.transition(before, after)
    revision = before.get("revision", 0)
    return {
        key
        for event in after.get("proof", [])
        if event["revision"] > revision
        for key, value in event["changes"].items()
        if value is None
    }


def own_resources(doc, user):
    """Only locally configured reference files and tasks created by this profile."""
    return bool(doc) and (
        user in heads(doc) or mode(doc) == "equal" and user in doc["members"]
    )
