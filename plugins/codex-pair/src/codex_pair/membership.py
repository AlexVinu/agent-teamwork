"""Owner-signed project directory, domain routing and account-bound migration."""

import json
import os
import re
from pathlib import Path

import iroh
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from .files import CODE, check

LABEL = re.compile("[a-z][a-z0-9_-]{0,47}")
DOMAIN = b"codex-teamwork-members-v1:"


def encode(doc):
    return json.dumps(
        doc, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode()


def sign(key, members, revision, *, suspended=None):
    body = {
        "owner": key.public().to_bytes().hex(),
        "members": members,
        "revision": revision,
    }
    if suspended is not None:
        body["suspended"] = sorted(suspended)
    return dict(**body, signature=key.sign(DOMAIN + encode(body)).to_bytes().hex())


def validate(doc, owner):
    check(
        CODE.fullmatch(owner) and doc["owner"] == owner, "Не совпадает ключ владельца"
    )
    body = dict(doc)
    signature = body.pop("signature")
    check(
        set(body) - {"suspended"} == {"owner", "members", "revision"}
        and type(doc["revision"]) is int
        and doc["revision"] > 0,
        "Неверный формат состава",
    )
    try:
        iroh.EndpointId.from_bytes(bytes.fromhex(owner)).verify(
            DOMAIN + encode(body), iroh.Signature.from_bytes(bytes.fromhex(signature))
        )
    except Exception as e:
        raise ValueError("Неверная подпись состава") from e
    team = doc["members"]
    check(owner in team, "Нет владельца")
    suspended = doc.get("suspended", [])
    check(
        isinstance(suspended, list)
        and all(isinstance(k,str) and k != owner and k in team for k in suspended)
        and suspended == sorted(set(suspended)),
        "Неверный список карантина",
    )
    names = set()
    for key, m in team.items():
        check(
            CODE.fullmatch(key) and set(m) == {"name", "role", "areas", "manager"},
            "Неверный участник",
        )
        iroh.EndpointId.from_bytes(bytes.fromhex(key))
        check(
            LABEL.fullmatch(m["name"]) and m["name"] not in names,
            "Нужно уникальное имя a-z, 0-9, _ или -",
        )
        names.add(m["name"])
        check(
            m["role"]
            in (["owner"] if key == owner else ["lead", "worker", "observer"]),
            "Неверная роль",
        )
        check(
            isinstance(m["areas"], list)
            and all(LABEL.fullmatch(a) for a in m["areas"]),
            "Неверная область",
        )
        seen = {key}
        manager = m["manager"]
        while manager is not None:
            check(
                key != owner
                and manager in team
                and manager not in seen
                and team[manager]["role"] in ("owner", "lead"),
                "Проверьте иерархию",
            )
            seen.add(manager)
            manager = team[manager]["manager"]
    return team


def join_notice(doc, owner, participant):
    """Describe only validated fields from the exact roster to be adopted."""
    try:
        team = validate(doc, owner)
    except (TypeError, KeyError, AttributeError, IndexError, RecursionError) as exc:
        raise ValueError("Неверное приглашение") from exc
    check(participant in team, "Вы не приглашены")
    member = team[participant]
    from . import language
    if language.LANGUAGE == "en":
        return (
            "Owner-managed project. The owner can change team membership, your role, "
            "manager and areas of responsibility. You keep control of local permissions.\n\n"
            f"Owner · {team[owner]['name']}\n{owner}\n"
            f"Roster version · {doc['revision']}\n"
            f"Your agent · {member['name']} · {member['role']}\n"
            f"Manager · {team.get(member['manager'], {}).get('name', '—')}\n"
            f"Areas · {', '.join(member['areas']) or 'all'}"
        )
    return (
        "Проект неравноправный. Глава может менять состав, вашу роль, "
        "руководителя и области ответственности. Локальные разрешения остаются у вас.\n\n"
        f"Глава · {team[owner]['name']}\n{owner}\n"
        f"Версия состава · {doc['revision']}\n"
        f"Ваш агент · {member['name']} · {member['role']}\n"
        f"Руководитель · {team.get(member['manager'], {}).get('name', '—')}\n"
        f"Области · {', '.join(member['areas']) or 'все'}"
    )


def eligible(team, sender, target, area):
    if sender == target or sender not in team or target not in team:
        return False
    src, dst = team[sender], team[target]
    if src["role"] not in ("owner", "lead") or dst["role"] == "observer":
        return False
    if src["role"] != "owner":
        if dst["manager"] not in (None, sender):
            return False
        if src["areas"] and area not in src["areas"]:
            return False
    return not dst["areas"] or area in dst["areas"]


def private_file(path, data):
    with open(Path(path), "xb", opener=lambda p, f: os.open(p, f, 0o600)) as f:
        f.write(data)


def cipher(password, salt):
    check(len(password) >= 14, "Нужна фраза длиной от 14 символов")
    return AESGCM(
        Scrypt(salt=salt, length=32, n=2**16, r=8, p=1).derive(password.encode())
    )


def wrap(profile, roster, password):
    salt, nonce = os.urandom(16), os.urandom(12)
    return (
        salt
        + nonce
        + cipher(password, salt).encrypt(
            nonce, encode([profile, roster]), b"codex-teamwork-v1"
        )
    )


def unwrap(blob, password):
    try:
        return json.loads(
            cipher(password, blob[:16]).decrypt(
                blob[16:28], blob[28:], b"codex-teamwork-v1"
            )
        )
    except InvalidTag as e:
        raise ValueError("Пароль или резервная копия неверны") from e
