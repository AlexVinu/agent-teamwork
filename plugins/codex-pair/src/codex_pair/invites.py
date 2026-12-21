"""One-time owner challenges. No rendezvous server or third-party QR service."""

import re
import secrets
import time

import iroh

from .files import check
from .membership import sign

PREFIX = "teamwork://invite/"
REPLY = "teamwork://request/"
DOMAIN = b"agent-teamwork:join-request:1:"
ACTIVE = "invitation-v1"


def issue(p, minutes):
    check(type(minutes) is int and 1 <= minutes <= 1440, "Срок от 1 до 1440 минут")
    with p.db:
        p.db.execute("BEGIN IMMEDIATE")
        check(p.doc.get("owner") == p.code, "Только владелец")
        token = secrets.token_hex(24)
        expires = int(time.time()) + minutes * 60
        p.save(
            ACTIVE, {"token": token, "expires": expires, "revision": p.doc["revision"]}
        )
        return link(p)


def link(p):
    data = p.get(ACTIVE)
    if (
        not data
        or data["expires"] <= time.time()
        or data["revision"] != p.doc.get("revision")
    ):
        return None
    return PREFIX + p.code + "/" + data["token"] + "/" + str(data["expires"])


def revoke(p, expected):
    with p.db:
        p.db.execute("BEGIN IMMEDIATE")
        check(
            p.doc.get("owner") == p.code and expected and expected == link(p),
            "Приглашение изменилось или истекло",
        )
        p.save(ACTIVE, None)


def respond(p, invitation, owner):
    check(not p.doc, "Профиль уже в команде")
    match = re.fullmatch(
        re.escape(PREFIX) + r"([a-f0-9]{64})/[a-f0-9]{48}/([0-9]{10})", invitation
    )
    check(
        match and match[1] == owner and owner != p.code,
        "Сверьте ссылку и отдельный ключ владельца",
    )
    check(
        time.time() < int(match[2]) <= time.time() + 86400, "Проверьте срок приглашения"
    )
    signature = p.key.sign(DOMAIN + invitation.encode()).to_bytes().hex()
    return REPLY + p.code + "/" + signature


def approve(p, invitation, reply, key, name, revision):
    check(
        p.doc.get("owner") == p.code and p.doc["revision"] == revision,
        "Проверьте состав",
    )
    check(invitation and invitation == link(p), "Ссылка истекла, заменена или отозвана")
    match = re.fullmatch(re.escape(REPLY) + r"([a-f0-9]{64})/([a-f0-9]{128})", reply)
    check(
        match and match[1] == key and key not in p.team,
        "Проверьте ключ нового участника",
    )
    try:
        iroh.EndpointId.from_bytes(bytes.fromhex(key)).verify(
            DOMAIN + invitation.encode(),
            iroh.Signature.from_bytes(bytes.fromhex(match[2])),
        )
    except Exception as exc:
        raise ValueError("Заявка не подходит к приглашению") from exc
    members = p.team
    members[key] = {"role": "worker", "manager": p.code, "name": name, "areas": []}
    p.adopt(sign(p.key, members, revision + 1), p.code, invitation=invitation)


def qr_png(value):
    import base64
    import io

    import segno

    buf = io.BytesIO()
    segno.make_qr(value, error="m").save(buf, kind="png", scale=4, border=4)
    return base64.b64encode(buf.getvalue())
