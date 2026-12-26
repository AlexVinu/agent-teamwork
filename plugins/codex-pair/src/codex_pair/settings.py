"""Human-only proposals and consent for signed team settings."""

import json

from . import governance as gov
from . import roles
from .files import MAX_WIRE, check
from .language import tr

CHANGED = "Настройки или согласие изменились. Проверьте заново"
WITHDRAWN = "Участие приостановлено на этом устройстве"
PENDING = "pending_settings"
FORKS = "settings_forks"


def rules(p, model, leaders):
    current = p.doc
    check(current and p.code in current["members"], gov.AUTHORITY)
    team = current["members"]
    if not gov.modern(current):
        check(
            p.code == current["owner"] and not current.get("suspended"), gov.AUTHORITY
        )
        team = {
            k: dict(
                roles.migrate(m),
                version=m.get("version", 0) + 1,
                routing=[flag for flag in roles.routing(m) if flag != "across"],
            )
            for k, m in team.items()
        }
    return gov.build(current, p.code, team, model=model, leaders=leaders)


def member(p, key, fields):
    doc = p.doc
    check(gov.modern(doc) and gov.identifier(key), gov.AUTHORITY)
    team = doc["members"].copy()
    if fields is None:
        check(key in team, gov.AUTHORITY)
        del team[key]
    else:
        check(
            isinstance(fields, dict)
            and set(fields) == (roles.BASIC | roles.DETAILS) - {"version"},
            "Проверьте поля профиля",
        )
        team[key] = dict(fields, version=team.get(key, {}).get("version", 0) + 1)
    return gov.build(doc, p.code, team)


def hold(p, key, enabled):
    current = p.doc
    check(
        gov.modern(current) and p.code in gov.heads(current) and type(enabled) is bool,
        gov.AUTHORITY,
    )
    suspended = set(current["suspended"])
    check((key in suspended) != enabled, CHANGED)
    if enabled:
        suspended.add(key)
    else:
        suspended.remove(key)
    return gov.build(current, p.code, current["members"], suspended=suspended)


def resolve(p):
    doc = p.doc
    forks = p.get(FORKS, {})
    check(
        gov.modern(doc) and forks and max(forks.values()) <= doc["revision"],
        gov.CONFLICT,
    )
    return gov.build(doc, p.code, doc["members"], resolves=list(forks))


def plan(p, offered):
    check(isinstance(offered, dict) and "project" not in offered and "project" not in p.doc,
          "Используйте подключение к проекту")
    check(not p.get("withdrawn"), WITHDRAWN)
    check(isinstance(offered, dict) and gov.modern(offered), gov.INVALID)
    current = p.doc
    project = current.get("owner", offered.get("owner"))
    missing = gov.inspect(offered, project, partial=True)
    event = offered["proof"][-1]
    signatures = event["signatures"]
    check(
        p.code in offered["members"] or p.code in current.get("members", {}),
        gov.AUTHORITY,
    )
    if current:
        gov.linked(current, offered, partial=True)
        check(offered["revision"] > current["revision"], CHANGED)
        if p.get(FORKS):
            check(not gov.unresolved(p, offered), gov.CONFLICT)
    else:
        # A new profile can join only with a proof that includes its own approval.
        check(p.code in missing or p.code in signatures, gov.AUTHORITY)
    if missing:
        check(
            p.code in missing
            and (p.code == event["author"] or event["author"] in signatures),
            gov.AUTHORITY,
        )
    for profile in offered["members"].values():
        roles.verify(profile, False, key=p.key)
    if p.code in missing:
        check(not current or not p.get("owner_hold"), gov.AUTHORITY)
    return {
        "project": project,
        "local": p.code,
        "root": str(p.root),
        "epoch": p.grant_epoch(),
        "prior": gov.fingerprint(current) if current else None,
        "variants": p.get("settings_variants", {}),
        "old_mode": gov.mode(current) if current else None,
        "old_heads": gov.heads(current),
        "before": current.get("members", {}),
        "previous_hold": current.get("suspended", []),
        "offered": offered,
        "sign": p.code in missing,
        "remaining": sorted(missing - {p.code}),
    }


def approve(p, offered, confirmed):
    with p.transaction():
        actual = plan(p, offered)
        check(confirmed == actual, CHANGED)
        result = gov.sign(offered, p.key) if actual["sign"] else offered
        partial = bool(actual["remaining"])
        removed = p.code not in result["members"]
        if not partial and not removed:
            p.adopt(result, result["owner"], publish=True)
        if removed:
            pause(p)
            p.save("departed", True)
        p.save(PENDING, result if partial or removed else None)
        p.db.execute(
            "INSERT INTO audit(ts,event,item) VALUES(strftime('%s','now'),?,?)",
            (
                "settings_signed" if actual["sign"] else "settings_accepted",
                gov.fingerprint(result)[:16],
            ),
        )
        return result


def pause(p):
    """Stop exchange immediately. Resuming never reuses an automatic launch."""
    with p.transaction():
        check(p.doc and not p.get("withdrawn"), CHANGED)
        p.stop_auto()
        p.save("withdrawn", gov.fingerprint(p.doc))
        p.save(PENDING, None)
        p.db.execute("DELETE FROM approvals")
        p.db.execute("UPDATE fallback SET active=0 WHERE active=1")
        p.db.execute(
            "UPDATE q SET status='cancelled' WHERE side='out' AND status IN ('queued','waiting') AND kind!='roster'"
        )
        p.db.execute(
            "UPDATE q SET status='interrupted' WHERE side='in' AND status='received' AND kind='task'"
        )
        p.db.execute(
            "INSERT INTO audit(ts,event) VALUES(strftime('%s','now'),'withdrawn')"
        )


def resume_plan(p):
    check(
        p.get("withdrawn") and p.doc and not p.get("owner_hold") and not p.get(FORKS),
        CHANGED,
    )
    check(not p.get("departed"), "Участник вышел из проекта")
    return {
        "root": str(p.root),
        "local": p.code,
        "revision": p.doc["revision"],
        "fingerprint": gov.fingerprint(p.doc),
        "heads": gov.heads(p.doc),
        "mode": gov.mode(p.doc),
        "members": p.team,
        "permissions": p.policy_state(),
    }


def resume(p, confirmed):
    with p.transaction():
        check(resume_plan(p) == confirmed, CHANGED)
        p.save("withdrawn", None)
        p.db.execute(
            "INSERT INTO audit(ts,event) VALUES(strftime('%s','now'),'policy')"
        )


def describe(doc):
    team = doc["members"]
    if "project" in doc:
        from .project_roster import VISIBILITY
        return (doc["project"]["title"] + "\n" + tr(VISIBILITY[doc["project"]["visibility"]])
                + "\n" + tr("Контакты не дают прав на файлы, задания и публикации."))
    if gov.mode(doc) == "equal":
        return tr(
            "Равноправный проект. Глав нет. Каждый меняет только свой профиль. Изменения состава и управления подписывают все участники."
        )
    return (
        tr(
            "Проект неравноправный. Главы назначают роли, статусы, навыки и указания, управляют составом и карантином. Изменения ваших правил назначения требуют вашей подписи."
        )
        + "\n"
        + "\n".join(team[key]["name"] + " · " + key for key in gov.heads(doc))
    )


def summary(view):
    doc = view["offered"]
    before = view["before"]
    after = doc["members"]
    lines = [
        view["root"],
        tr("Мой ключ") + " · " + view["local"],
        tr("Проект · ") + view["project"],
        tr("Состав · версия ") + str(doc["revision"]),
        tr("Автор") + " · " + gov.author(doc),
        describe(doc),
        tr("Прежние главы") + "\n" + ("\n".join(view["old_heads"]) or "—"),
        tr("Карантин")
        + " · "
        + json.dumps(view["previous_hold"])
        + " → "
        + json.dumps(doc["suspended"]),
        tr("Получатели подписанных настроек")
        + "\n"
        + "\n".join(m["name"] + " · " + k for k, m in after.items()),
    ]
    if doc["proof"][-1]["resolves"]:
        lines += [tr("Согласование расходящихся версий"), *doc["proof"][-1]["resolves"]]
        for fingerprint, version in view["variants"].items():
            lines.append(
                fingerprint + "\n" + json.dumps(version, ensure_ascii=False, indent=2)
            )
    for key in sorted(before.keys() | after.keys()):
        if before.get(key) != after.get(key) or doc["proof"][-1]["resolves"]:
            lines += [
                key
                + "\n"
                + tr("Сейчас")
                + "\n"
                + json.dumps(before.get(key), ensure_ascii=False, indent=2)
                + "\n"
                + tr("После изменения")
                + "\n"
                + json.dumps(after.get(key), ensure_ascii=False, indent=2)
            ]
    lines.append(
        tr(
            "Личные права не расширяются. При смене модели или состава глав потребуется новое согласие."
        )
    )
    if view["remaining"]:
        lines.append(tr("Ожидаются подписи") + "\n" + "\n".join(view["remaining"]))
    if view["local"] not in after:
        lines.append(tr("Ваша подпись приостановит участие на этом устройстве."))
    lines.append(
        tr("Подписать эти настройки личным ключом проекта")
        if view["sign"]
        else tr("Применить подписанные настройки")
    )
    return "\n\n".join(lines)


def arguments(sub):
    from pathlib import Path

    parser = sub.add_parser("settings", help="Подписанные настройки проекта")
    action = parser.add_subparsers(dest="decision", required=True)
    for name in ("show", "resolve", "pause", "resume", "discard", "sync"):
        action.add_parser(name)
    rule = action.add_parser("rules")
    rule.add_argument("management", choices=("managed", "equal"))
    rule.add_argument("--head", action="append", default=[], metavar="PUBLIC_ID")
    for name in ("remove", "hold", "release", "member"):
        target = action.add_parser(name)
        target.add_argument("key", metavar="PUBLIC_ID")
        if name == "member":
            target.add_argument("path", type=Path, metavar="PROFILE_JSON")
    action.add_parser("review").add_argument("path", type=Path)
    export = action.add_parser("export")
    export.add_argument("path", type=Path)
    export.add_argument("--current", action="store_true")


def read_json(path):
    check(
        not path.is_symlink() and path.is_file() and path.stat().st_size <= MAX_WIRE,
        gov.INVALID,
    )
    with path.open("rb") as stream:
        return parse_object(stream.read(MAX_WIRE + 1).decode())


def parse_object(raw):
    check(isinstance(raw, str) and len(raw.encode()) <= MAX_WIRE, gov.INVALID)
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise ValueError(gov.INVALID) from exc
    check(isinstance(data, dict), gov.INVALID)
    return data


def prepare(p, decision, **options):
    if decision == "rules":
        return rules(p, options["management"], options["head"])
    if decision in ("member", "remove"):
        return member(
            p, options["key"], options["member"] if decision == "member" else None
        )
    if decision in ("hold", "release"):
        return hold(p, options["key"], decision == "hold")
    if decision == "resolve":
        return resolve(p)
    check(decision == "review", gov.INVALID)
    return options["offered"]


def pending(p, *, current=False):
    draft = None if current else p.get(PENDING)
    if draft:
        gov.inspect(draft, draft["owner"], partial=True)
    doc = draft or p.doc
    check(doc, "Нет подписанных настроек")
    return doc


def history(doc, limit=50):
    if "project" in doc:
        return [{k: row[k] for k in ("revision", "author", "heads", "previous")}
                for row in doc["proof"][-limit:]]
    return [
        {
            "revision": e["revision"],
            "author": e["author"],
            "digest": gov.digest(e),
            "previous": e["previous"],
            "changed": sorted(e["changes"]),
            "heads": e["heads"],
            "mode": e["mode"],
            "suspended": e["suspended"],
        }
        for e in doc.get("proof", [])[-limit:]
    ]


def discard(p, expected):
    with p.transaction():
        check(p.get(PENDING) and gov.digest(p.get(PENDING)) == expected, CHANGED)
        p.save(PENDING, None)


async def cli(p, decision, **args):
    import sys

    from .membership import encode, private_file

    def display(value):
        print(json.dumps(value, ensure_ascii=False, indent=2))

    def confirm():
        check(
            sys.stdin.isatty()
            and sys.stdout.isatty()
            and input("Подтвердите действие [yes/N] ").strip() == "yes",
            "Отменено",
        )

    if decision == "show":
        doc = p.doc
        display(
            {
                "my_key": p.code,
                "project": doc.get("owner"),
                "mode": gov.mode(doc),
                "heads": gov.heads(doc),
                "revision": doc.get("revision"),
                "paused": p.paused(),
                "pending": bool(p.get(PENDING)),
                "conflicts": p.get(FORKS, {}),
                "history": history(doc),
            }
        )
        return
    if decision == "export":
        doc = pending(p, current=args["current"])
        print("Сохранить открытые профили и подписи", args["path"])
        display(
            {
                "project": doc["owner"],
                "revision": doc["revision"],
                "members": doc["members"],
            }
        )
        confirm()
        await p.verify()
        check(doc == pending(p, current=args["current"]), CHANGED)
        private_file(args["path"], encode(doc))
        return
    if decision in ("pause", "sync"):
        from .terminal import approve as confirm_local

        with p.transaction():
            view = activity(p, decision)
        question = (
            "Остановить участие и отменить ожидающие отправки?"
            if decision == "pause"
            else "Передать подписанные настройки этим участникам?"
        )
        await confirm_local(p, question, view)
        act(p, decision, view)
        return
    if decision == "discard":
        check(p.get(PENDING), "Нет запроса")
        expected = gov.digest(p.get(PENDING))
        print(
            "Убрать локальную копию предложения. Переданные подписи сохраняют силу.",
            expected,
        )
        confirm()
        await p.verify()
        discard(p, expected)
        return
    if decision == "resume":
        before = resume_plan(p)
        display(before)
        print(
            "Возобновить участие с этими настройками. Автоответы останутся выключены."
        )
        confirm()
        await p.verify()
        resume(p, before)
        return
    if decision == "review":
        args["offered"] = read_json(args["path"])
    elif decision == "member" and "path" in args:
        args["member"] = read_json(args["path"])
    with p.transaction():
        proposed = prepare(p, decision, **args)
        view = plan(p, proposed)
    print(summary(view))
    confirm()
    await p.verify()
    result = approve(p, proposed, view)
    display(
        {
            "revision": result["revision"],
            "digest": gov.fingerprint(result),
            "remaining": view["remaining"],
            "applied": p.doc == result,
        }
    )


def participation(p):
    """Only for the human's desktop. Excluded from the model's status response."""
    return {
        "withdrawn": bool(p.get("withdrawn")),
        "departed": bool(p.get("departed")),
        "forks": p.get(FORKS, {}),
        "pending": p.get(PENDING),
        "variants": p.get("settings_variants", {}),
    }


def activity(p, decision):
    if decision == "resume":
        return resume_plan(p)
    common = {
        "project": str(p.root),
        "profile": p.code,
        "decision": decision,
        "epoch": p.grant_epoch(),
        "revision": p.doc.get("revision"),
    }
    if decision == "pause":
        check(p.doc and not p.get("withdrawn"), CHANGED)
        return dict(
            common,
            cancel=p.policy_state()["outbox"],
            tasks=[
                k
                for (k,) in p.db.execute(
                    "SELECT id FROM q WHERE kind='task' AND side='in' AND status IN ('received','running') ORDER BY rowid"
                )
            ],
            approvals=[
                k for (k,) in p.db.execute("SELECT id FROM approvals ORDER BY rowid")
            ],
        )
    if decision == "discard":
        check(p.get(PENDING), "Нет запроса")
        return dict(common, proposal=gov.digest(p.get(PENDING)))
    check(decision == "sync" and p.doc and not p.paused(), CHANGED)
    doc = p.doc
    check(gov.modern(doc) or p.code == doc["owner"], gov.AUTHORITY)
    return dict(
        common,
        digest=gov.fingerprint(doc),
        members=doc["members"],
        targets=[key for key in p.team if key != p.code and not p.isolated(key)],
        suspended=doc.get("suspended", []),
    )


def act(p, decision, confirmed):
    from . import synchronization

    with p.transaction():
        view = activity(p, decision)
        check(view == confirmed, CHANGED)
        if decision == "pause":
            pause(p)
        elif decision == "resume":
            resume(p, confirmed)
        elif decision == "discard":
            discard(p, confirmed["proposal"])
        else:
            synchronization.invalidate(p)
            for peer in view["targets"]:
                synchronization.request(p, peer)
        return {"decision": decision}


def proposal(p, params):
    from . import invites

    fields = dict(params)
    operation = fields.pop("decision")
    if operation == "application":
        invites.check_reply(
            p, fields["link"], fields["reply"], fields["key"], fields["revision"]
        )
        offered = member(
            p,
            fields["key"],
            {
                "name": fields["name"],
                "role": tr("Исполнитель"),
                "status": "—",
                "skills": [],
                "instructions": "",
                "manager": None,
                "areas": [],
                "routing": ["work"],
            },
        )
    else:
        if operation == "review":
            doc = fields["offered"]
            if not p.doc:
                check(
                    doc.get("owner") == fields.get("project_key"),
                    "Сверьте ключ проекта",
                )
        offered = prepare(p, operation, **fields)
    return plan(p, offered)


def decide(p, params, confirmed=None):
    from . import invites

    with p.transaction():
        choice = proposal(p, params)
        if confirmed is None:
            return choice
        check(choice == confirmed, CHANGED)
        result = approve(p, choice["offered"], confirmed)
        if params["decision"] == "application":
            p.save(invites.ACTIVE, None)
        return {
            "pending": bool(choice["remaining"]),
            "fingerprint": gov.fingerprint(result),
        }
