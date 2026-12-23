"""Send a suspended member only a targeted stop, never an updated directory."""

import time

import iroh

from . import governance
from .files import check
from .membership import encode

DOMAIN = b"agent-teamwork:quarantine:1:"
HOLD = "owner_hold"
PAUSED = "Владелец приостановил обмен и выполнение задач"
INVALID = "Неверное уведомление о карантине"


def notice(p, peer):
    doc = p.doc
    check(
        p.code in governance.heads(doc) and peer in doc.get("suspended", []),
        INVALID,
    )
    body = {
        "purpose": "hold",
        "owner": p.code,
        "recipient": peer,
        "revision": doc["revision"],
    }
    return dict(body, signature=p.key.sign(DOMAIN + encode(body)).to_bytes().hex())


def accept(p, peer, packet):
    """Owner-authenticated, idempotent and durable even with a lost ACK."""
    with p.transaction():
        current = p.doc
        signature = packet.get("signature")
        version = packet.get("revision")
        check(
            set(packet) == {"purpose", "owner", "recipient", "revision", "signature"}
            and packet["purpose"] == "hold"
            and peer in governance.heads(current) and peer == packet["owner"]
            and p.code == packet["recipient"] != peer
            and type(version) is int
            and version >= current["revision"]
            and (
                version > current["revision"] or p.code in current.get("suspended", [])
            )
            and isinstance(signature, str)
            and len(signature) == 128,
            INVALID,
        )
        body = {key: value for key, value in packet.items() if key != "signature"}
        try:
            iroh.EndpointId.from_bytes(bytes.fromhex(peer)).verify(
                DOMAIN + encode(body),
                iroh.Signature.from_bytes(bytes.fromhex(signature)),
            )
        except Exception as exc:
            raise ValueError(INVALID) from exc
        previous = p.get(HOLD) or 0
        check(version >= previous, INVALID)
        if previous == version:
            return
        p.save(HOLD, version)
        p.db.execute("UPDATE fallback SET active=0 WHERE active=1")
        p.db.execute(
            "UPDATE q SET status='interrupted' WHERE side='in' AND status='running'"
        )
        p.db.execute(
            "INSERT INTO audit(ts,event) VALUES(?, 'quarantine')", (int(time.time()),)
        )


def adopt(p, doc):
    """Only a strictly later, owner-signed roster can lift our own hold."""
    revision = doc["revision"]
    hold = p.get(HOLD)
    suspended = doc.get("suspended", [])
    if hold:
        check(
            "suspended" in doc
            and (revision > hold or (revision == hold and p.code in suspended)),
            PAUSED,
        )
    if p.code in suspended:
        p.save(HOLD, revision)
    elif hold:
        p.save(HOLD, None)
        p.db.execute(
            "INSERT INTO audit(ts,event) VALUES(?, 'resume')", (int(time.time()),)
        )
    if "suspended" in doc:
        p.db.execute("DELETE FROM quarantine")
        p.db.executemany(
            "INSERT INTO quarantine VALUES(?)",
            ((key,) for key in suspended if key != p.code),
        )
