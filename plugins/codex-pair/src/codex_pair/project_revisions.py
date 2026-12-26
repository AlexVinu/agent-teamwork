"""Link participant-approved profile versions without publishing worker keys in the shared proof."""

import re
import unicodedata

from . import governance as gov, roles
from .files import check
from .membership import LABEL
from .privacy import secret_check

INVALID = "Проверьте профиль, обе подписи и предыдущую версию"
PROPOSAL = b"profile-offer:"
ACCEPT = b"profile-accept:"
DECLINE = b"profile-decline:"
FIELDS = {"project", "base", "prior", "author", "target", "head", "member", "id"}


def validate(member, head, *, key=None):
    from .project_roster import label

    check(isinstance(member, dict) and set(member) == roles.BASIC | roles.DETAILS
          and member["manager"] is None, INVALID)
    check(isinstance(member["name"], str) and LABEL.fullmatch(member["name"])
          and isinstance(member["areas"], list)
          and len(member["areas"]) <= 32
          and all(isinstance(a, str) and LABEL.fullmatch(a) for a in member["areas"])
          and len(set(member["areas"])) == len(member["areas"]), "Проверьте имя и области работы")
    check((label(member["role"]) == "Head") == head, "Роль главы назначается отдельно")
    roles.verify(member, False, key=key)
    for text in [member["role"], member["status"], *member["skills"], member["instructions"]]:
        clean = unicodedata.normalize("NFKC", text)
        check(not re.search(r"[0-9a-fA-F]{64}", clean), "Уберите ключи из общих полей профиля")
    for value in [member["name"], *member["areas"]]:
        secret_check(value, key=key)


def offer_fields(offer):
    check(isinstance(offer, dict) and set(offer) == FIELDS
          and all(gov.identifier(offer[k]) for k in FIELDS - {"head", "member"})
          and type(offer["head"]) is bool, INVALID)
    validate(offer["member"], offer["head"])


def receipt(offer, signature, consent):
    # The current member fields are already in the recipient's roster.
    return {k: v for k, v in offer.items() if k != "member"} | dict(signature=signature, consent=consent)


def check_update(before, after):
    """Only public task routing may change, never the identity or leadership."""
    check(before["name"] == after["name"] and before["manager"] == after["manager"]
          and after["version"] == before["version"] + 1
          and after != dict(before, version=after["version"]), INVALID)


def scope(before, after):
    return gov.profile(before)[2] != gov.profile(after)[2]


def combine(proofs):
    """An edge is opaque outside the parties allowed to see this profile."""
    forward, backward = {}, {}
    for proof in proofs:
        supplied = set()
        for event in proof:
            if "profiles" not in event:
                continue
            edges = event["profiles"]
            check(isinstance(edges, dict) and edges and (event["resolves"] or len(edges) == 1), INVALID)
            for prior, link in edges.items():
                check(gov.identifier(prior) and isinstance(link, dict) and set(link) == {"next", "scope"}
                      and gov.identifier(link["next"]) and type(link["scope"]) is bool, INVALID)
                nxt = link["next"]
                check(prior not in supplied and prior != nxt and forward.get(prior, link) == link
                      and backward.get(nxt, prior) == prior, gov.CONFLICT)
                supplied.add(prior)
                forward[prior], backward[nxt] = link, prior
    # A fork can import several successive changes. Input order is not authority.
    visited = set()
    for start in forward.keys() - backward.keys():
        item = start
        while item in forward:
            visited.add(item)
            item = forward[item]["next"]
    check(visited == forward.keys(), INVALID)
    return forward, backward


def invalidated(proof, forward, backward):
    """Removing any version retires the whole chain, including on an offline branch."""
    retired = {value for event in proof for value in event["revoked"]}
    remaining = list(retired)
    while remaining:
        item = remaining.pop()
        for other in (backward.get(item), forward.get(item, {}).get("next")):
            if other and other not in retired:
                retired.add(other)
                remaining.append(other)
    return retired


def verify(doc, key, backward):
    from .project_roster import verify as signed

    member, grant = doc["members"][key], doc["admissions"][key]
    check(isinstance(grant, dict) and set(grant) == (FIELDS - {"member"}) | {"signature", "consent"}, INVALID)
    offer = {k: v for k, v in grant.items() if k in FIELDS} | dict(member=member)
    offer_fields(offer)
    prior = offer["prior"]
    token = gov.digest(grant)
    check(offer["project"] == doc["project"]["id"] and offer["target"] == key
          and offer["head"] == (key in gov.heads(doc)) and backward.get(token) == prior, INVALID)
    version = 1
    while token in backward:
        token = backward[token]
        version += 1
    check(member["version"] == version, INVALID)
    event = next(e for e in doc["proof"] if prior in e.get("profiles", {}))
    # A founder can explicitly ratify another signed branch. Otherwise both
    # parties must have reviewed the precise parent of this publication.
    if event["resolves"]:
        prior_events = doc["proof"][:event["revision"]]
        base = next((e for e in prior_events if gov.digest(e) == offer["base"]), None)
        check(event["author"] == doc["owner"] and
              (offer["author"] in base["heads"] if base else
               any(offer["base"] in e["resolves"] for e in prior_events)), INVALID)
    else:
        check(event["author"] == offer["author"] and event["previous"] == offer["base"], INVALID)
    signed(offer["author"], PROPOSAL, offer, grant["signature"])
    signed(key, ACCEPT, [offer, grant["signature"]], grant["consent"])


def transition(before, after):
    """Validate visible replacements, including upgrades missed while offline."""
    forward, _ = combine([after["proof"]])
    reset = set()
    for key in before["members"].keys() & after["members"].keys():
        initial, final = before["members"][key], after["members"][key]
        token = gov.digest(before["admissions"][key])
        end = gov.digest(after["admissions"][key])
        if token == end:
            check(initial == final, INVALID)
            continue
        check(initial["name"] == final["name"] and (key in gov.heads(before)) == (key in gov.heads(after)), INVALID)
        count = 0
        while token in forward:
            edge = forward[token]
            if edge["scope"]:
                reset.add(key)
            token = edge["next"]
            count += 1
        check(token == end and count and initial["version"] + count == final["version"], INVALID)
        if count == 1:
            check_update(initial, final)
            check(scope(initial, final) == (key in reset), INVALID)
        if scope(initial, final):
            reset.add(key)
    return reset
