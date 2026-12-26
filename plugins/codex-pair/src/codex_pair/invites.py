"""One-time owner challenges. No rendezvous server or third-party QR service."""

import re
import secrets
import time

import iroh
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .files import check
from .governance import modern, own_resources
from .membership import encode

PREFIX = "teamwork://invite/"
REPLY = "teamwork://request/"
DOMAIN = b"agent-teamwork:join-request:1:"
ACTIVE = "invitation-v1"


def _cipher(p):
    key = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=b"agent-teamwork:local-invitation:v1",
    ).derive(p.key.to_bytes())
    return AESGCM(key)


def _context(p, data):
    return encode([ACTIVE, p.code, data["revision"], data["expires"]])


def _sealed(p, data):
    token = data["token"]
    check(
        isinstance(token, str) and re.fullmatch("[a-f0-9]{48}", token),
        "Неверное приглашение",
    )
    nonce = secrets.token_bytes(12)
    protected = _cipher(p).encrypt(nonce, bytes.fromhex(token), _context(p, data))
    return {
        "sealed": (nonce + protected).hex(),
        "revision": data["revision"],
        "expires": data["expires"],
    }


def migrate(p):
    data = p.get(ACTIVE)
    if not data or "token" not in data:
        return
    with p.db:
        p.db.execute("BEGIN IMMEDIATE")
        data = p.get(ACTIVE)
        if data and "token" in data:
            active = data["expires"] > time.time() and data["revision"] == p.doc.get(
                "revision"
            )
            p.save(ACTIVE, _sealed(p, data) if active else None)


def issue(p, minutes):
    check("project" not in p.doc, "Откройте приглашение в проект")
    check(type(minutes) is int and 1 <= minutes <= 1440, "Срок от 1 до 1440 минут")
    with p.db:
        p.db.execute("BEGIN IMMEDIATE")
        check(
            own_resources(p.doc, p.code) and not p.paused(),
            "Нет полномочий для приглашения",
        )
        token = secrets.token_hex(24)
        expires = int(time.time()) + minutes * 60
        p.save(
            ACTIVE,
            _sealed(
                p, {"token": token, "expires": expires, "revision": p.doc["revision"]}
            ),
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
    try:
        protected = bytes.fromhex(data["sealed"])
        token = _cipher(p).decrypt(protected[:12], protected[12:], _context(p, data))
    except (InvalidTag, ValueError, KeyError, TypeError):
        raise ValueError("Повреждено приглашение. Создайте новое.") from None
    return PREFIX + p.code + "/" + token.hex() + "/" + str(data["expires"])


def revoke(p, expected):
    with p.db:
        p.db.execute("BEGIN IMMEDIATE")
        check(
            own_resources(p.doc, p.code) and expected and expected == link(p),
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


def check_reply(p, invitation, reply, key, revision):
    check(
        own_resources(p.doc, p.code)
        and not p.paused()
        and p.doc["revision"] == revision,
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


def approve(p, invitation, reply, key, name, revision):
    check(not modern(p.doc), "Подтвердите подписанные настройки")
    check_reply(p, invitation, reply, key, revision)
    members = p.team
    members[key] = {"role": "worker", "manager": p.code, "name": name, "areas": []}
    p.adopt(p.signed_roster(members, revision), p.code, invitation=invitation)


def qr_png(value):
    import base64
    import io

    import segno

    buf = io.BytesIO()
    segno.make_qr(value, error="m").save(buf, kind="png", scale=4, border=4)
    return base64.b64encode(buf.getvalue())
