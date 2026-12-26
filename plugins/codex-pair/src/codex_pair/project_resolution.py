"""Founder review of concurrent, independently signed project membership changes."""

from . import governance as gov, project_revisions as revisions, project_roster as roster
from .files import check


def _combine(p):
    current = p.doc
    check(roster.active(current) and current["owner"] == p.code
          and not p.get("withdrawn") and not p.get("owner_hold"), gov.AUTHORITY)
    versions = p.get("project_variants", {})
    forks = p.get("settings_forks", {})
    check(versions and versions.keys() == forks.keys(), gov.CONFLICT)
    docs = [current]
    for key, doc in sorted(versions.items()):
        roster.inspect(doc, p.code)
        roster.require_view(doc, p.code)
        check(gov.fingerprint(doc) == key and doc["revision"] == forks[key]
              and doc["project"] == current["project"]
              and doc["proof"][0] == current["proof"][0], gov.CONFLICT)
        docs.append(doc)

    # Advance from the longest signed branch. A shorter branch may also have
    # offline readers, so the creator acknowledges each divergent signed prefix.
    base = max(docs, key=lambda doc: doc["revision"])
    known = {gov.digest(event) for event in base["proof"]}
    resolves = {gov.digest(event) for doc in docs for event in doc["proof"]} - known
    proofs = [doc["proof"] for doc in docs]
    forward, backward = revisions.combine(proofs)
    existing, _ = revisions.combine([base["proof"]])
    changes = {key: link for key, link in forward.items() if key not in existing}
    removed = revisions.invalidated([event for proof in proofs for event in proof], forward, backward)
    held = {key for doc in docs for key in doc["suspended"]}
    members, admissions, names, skipped = {}, {}, set(), {}
    heads = {key for doc in docs for key in gov.heads(doc)}
    for doc in docs:
        for key, receipt in doc["admissions"].items():
            member = doc["members"][key]
            if gov.digest(receipt) in removed:
                skipped[key] = member["name"]
                continue
            if gov.digest(receipt) in forward:
                continue
            if key in admissions:
                check(admissions[key] == receipt and members[key] == member, gov.CONFLICT)
                continue
            # Keep the existing identity on a name collision. Neither signed
            # profile may be renamed without a new invitation and consent.
            if member["name"] in names:
                skipped[key] = member["name"]
                removed.add(gov.digest(receipt))
                continue
            names.add(member["name"])
            members[key], admissions[key] = member, receipt
    check(resolves and not members.keys() & skipped.keys(), gov.CONFLICT)
    changed = {key: member for key, member in current["members"].items()
               if key in members and members[key] != member}
    plan = dict(project=current["project"], root=str(p.root), profile=p.code,
                local=gov.fingerprint(current), variants=forks, base=gov.fingerprint(base),
                members=members, heads=sorted(heads & members.keys()), suspended=sorted(held & members.keys()),
                skipped=skipped, added=sorted(members.keys() - current["members"].keys()), changed=changed)
    return plan, base, admissions, resolves, removed, changes


def preview(p):
    with p.transaction():
        return _combine(p)[0]


def apply(p, confirmed):
    with p.transaction():
        plan, base, admissions, resolves, removed, changes = _combine(p)
        check(plan == confirmed, roster.STALE)
        doc = roster.publish(p.key, base, plan["project"], plan["members"], plan["heads"], admissions,
                             plan["suspended"], resolves=resolves, withdrawn=removed, profiles=changes)
        p.adopt(doc, p.code)
        return doc["revision"]
