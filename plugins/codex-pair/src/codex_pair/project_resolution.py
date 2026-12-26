"""Founder review of concurrent, independently signed project membership changes."""

from . import governance as gov, project_roster as roster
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
    removed = {key for doc in docs for key in roster.revoked(doc)}
    held = {key for doc in docs for key in doc["suspended"]}
    members, admissions, names, skipped = {}, {}, set(), {}
    heads = {key for doc in docs for key in gov.heads(doc)}
    for doc in docs:
        for key, receipt in doc["admissions"].items():
            member = doc["members"][key]
            if gov.digest(receipt) in removed:
                skipped[key] = member["name"]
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
    plan = dict(project=current["project"], root=str(p.root), profile=p.code,
                local=gov.fingerprint(current), variants=forks, base=gov.fingerprint(base),
                members=members, heads=sorted(heads & members.keys()), suspended=sorted(held & members.keys()),
                skipped=skipped, added=sorted(members.keys() - current["members"].keys()))
    return plan, base, admissions, resolves, removed


def preview(p):
    with p.transaction():
        return _combine(p)[0]


def apply(p, confirmed):
    with p.transaction():
        plan, base, admissions, resolves, removed = _combine(p)
        check(plan == confirmed, roster.STALE)
        doc = roster.publish(p.key, base, plan["project"], plan["members"], plan["heads"], admissions,
                             plan["suspended"], resolves=resolves, withdrawn=removed)
        p.adopt(doc, p.code)
        return doc["revision"]
