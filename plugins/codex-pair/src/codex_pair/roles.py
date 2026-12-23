"""Project roles are display data. Only explicit, signed routing flags affect jobs."""

import json
import re
import unicodedata

from .files import check
from .language import tr
from .privacy import secret_check

# Migration only. Never infer authority from a user-defined title.
LEGACY = {
    "owner": ("assign", "work", "across"),
    "lead": ("assign", "work"),
    "worker": ("work",),
    "observer": (),
}
FLAGS = tuple(LEGACY["owner"])
BASIC = {"role", "name", "areas", "manager"}
DETAILS = {"status", "skills", "instructions", "routing", "version"}
PATH = re.compile(
    r"(?i)(?:^|[\s\"'=(])(?:[/\\](?:users|home|var|private|root|tmp|etc|opt|mnt)[/\\]|"
    r"[a-z]:[/\\]|~[/\\]|file:/|\\\\[^\s\\]+\\|(?:[$]HOME|%userprofile%)[/\\])"
)


def validate(role, status, skills, instructions):
    def label(value):
        check(
            isinstance(value, str)
            and 0 < len(value.strip()) <= 100
            and value.isprintable(),
            tr("Укажите название от 1 до 100 печатных символов"),
        )
        secret_check(value)
        return value.strip()

    check(
        isinstance(skills, list) and len(skills) <= 32, tr("Допускается до 32 навыков")
    )
    names = [label(s) for s in skills]
    check(len({s.casefold() for s in names}) == len(names), tr("Навык указан дважды"))
    check(
        isinstance(instructions, str)
        and len(instructions) <= 8000
        and all(c.isprintable() or c in "\n\t" for c in instructions),
        tr("Указания должны занимать до 8000 символов"),
    )
    secret_check(instructions)
    return {
        "role": label(role),
        "status": label(status),
        "skills": names,
        "instructions": instructions.strip(),
    }


def routing(member):
    if "routing" in member:
        return tuple(member["routing"])
    return LEGACY.get(member["role"], ())


def migrate(member):
    if "routing" in member:
        return dict(member)
    check(member["role"] in LEGACY, "Проверьте роль прежней версии")
    return dict(
        member,
        routing=list(routing(member)),
        status="—",
        skills=[],
        instructions="",
        version=0,
    )


def verify(member, owner, *, key=None):
    if set(member) == BASIC:
        check(
            isinstance(member.get("role"), str)
            and member.get("role") in LEGACY
            and (member["role"] == "owner") == owner,
            "Неверная роль",
        )
        return
    check(set(member) == BASIC | DETAILS, "Неверные поля профиля")
    flags = member["routing"]
    check(
        isinstance(flags, list)
        and flags == [f for f in FLAGS if f in flags]
        and ("across" in flags) == (owner and "assign" in flags),
        "Неверные права назначения",
    )
    check(
        type(member["version"]) is int and member["version"] >= 1,
        "Неверная версия профиля",
    )
    fields = {k: member[k] for k in ("role", "status", "skills", "instructions")}
    check(fields == validate(**fields), "Проверьте поля профиля")
    for value in (
        member["role"],
        member["status"],
        *member["skills"],
        member["instructions"],
    ):
        check(
            not PATH.search(unicodedata.normalize("NFKC", value)),
            "Уберите локальные пути из профиля",
        )
        secret_check(value, key=key)


def transition(before, after):
    """Old installers cannot silently replace a migrated entry with a legacy title."""
    for key in before.keys() & after.keys():
        original, revised = before[key], after[key]
        if "routing" in original and original != revised:
            check(
                "routing" in revised and revised["version"] > original["version"],
                "Нужна новая версия профиля",
            )


def public_view(member):
    """The caller of pair_status sees routing, never free-form instructions or draft text."""
    if "routing" not in member:
        return member
    return {k: member[k] for k in ("name", "areas", "manager", "routing", "version")}


def describe(member):
    item = migrate(member)
    flags = item["routing"]
    return "\n".join(
        (
            tr("Роль") + " · " + item["role"],
            tr("Статус") + " · " + item["status"],
            tr("Навыки") + " · " + (", ".join(item["skills"]) or "—"),
            tr("Выдавать задания") + " · " + tr("да" if "assign" in flags else "нет"),
            tr("Выполнять задания") + " · " + tr("да" if "work" in flags else "нет"),
            tr("Дополнительные указания")
            + " · "
            + json.dumps(item["instructions"], ensure_ascii=False),
        )
    )
