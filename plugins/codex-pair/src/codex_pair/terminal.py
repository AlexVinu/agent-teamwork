"""Interactive review of local commands with visible side effects."""

import secrets
import sys

from . import (
    changes,
    consent,
    controls,
    governance,
    member_editor,
    review,
    roles,
    settings,
)
from .files import check
from .membership import join_notice, validate
from .native import worker_lock
from .tools import status


async def approve(p, question, view):
    check(sys.stdin.isatty() and sys.stdout.isatty(), "Нужен интерактивный терминал")
    print(consent.escaped(view) if isinstance(view, str) else consent.display(view))
    check(input(question + " [yes/N] ").strip() == "yes", "Отменено")
    await p.verify()


async def plan(p, jobs, order, apply):
    proposed = await consent.group(p, jobs)
    view = {"order": order, "preview": proposed}
    if not apply:
        print(consent.display(view))
        return
    await approve(p, "Отправить проверенную группу этим получателям?", view)
    result = await consent.group(p, jobs, proposed)
    print(consent.display({"order": order, "tasks": result}))


async def policy(p, args):
    with p.transaction():
        state = dict(status(p), policy_state=p.policy_state())
        directions = state["policy"].get("directions")
        if args["grant"] or args["close_directions"]:
            directions = {}
            for name, direction in args["grant"] or ():
                directions.setdefault(p.resolve(name), []).append(direction)
        fields = {
            "types": args["types"],
            "files": args["file"],
            "auto": args["auto_from"],
            "accept": args["accept_files"],
            "peers": args["peer"],
            "fallback": args["fallback"],
            "daily": args["daily"],
            "per_sender": args["per_sender"],
            "repeats": args["repeats"],
            "shares": [(path, name) for path, name in args["share"]],
            "accept_from": args["accept_from"],
            "directions": directions,
        }
        confirmed = controls.validate_form(state, fields)
        diff = controls.policy_diff(state, fields)
    if not diff:
        print("Права не изменились")
        return
    await approve(p, "Применить права?", diff)
    confirmed["accept_files"] = confirmed.pop("accept")
    p.configure(**confirmed)


async def git_action(p, op, args):
    if op == "reference":
        params = args["mode"], args["file"], args["repo"]
        delivery = args.get("delivery")
        with p.transaction():
            plan = changes.reference_plan(p, *params, delivery=delivery)
        await approve(p, "Изменить эталон и отменить перечисленные задания?", plan)
        result = changes.configure(p, *params, delivery=delivery, confirmed=plan)
    elif op == "assemble":
        plan = review.assembly_plan(p, args["ids"])
        await approve(p, "Создать локальную ветку без слияния и публикации?", plan)
        result = review.assemble(p, args["ids"], confirmed=plan)
    elif op == "worktree":
        plan = review.worktree_plan(p, args["id"], args["destination"])
        await approve(p, "Создать рабочую копию всего коммита в этом каталоге?", plan)
        result = review.worktree(p, args["id"], args["destination"], confirmed=plan)
    elif op == "rollback":
        plan = review.rollback_plan(p, args["id"])
        await approve(p, "Создать локальную ветку с обратной правкой?", plan)
        result = review.rollback(p, args["id"], confirmed=plan)
    else:
        check(op == "release", "Неизвестная команда")
        with p.transaction():
            plan = changes.release_plan(p, args["id"])
        await approve(
            p, "Освободить файл и прекратить ожидание правки? Коммиты сохранятся.", plan
        )
        changes.release(p, args["id"], confirmed=plan)
        return
    print(consent.display(result))


def patch_view(plan):
    return consent.display({k: v for k, v in plan.items() if k != "diff"}) + "\n" + plan["diff"]


async def git_task(p, op, args):
    from . import git_data, git_tasks

    if op.endswith("-review") and op != "git-review":
        from . import git_review
        if op == "git-show-review":
            print(consent.escaped(patch_view(git_review.show(p, args["id"]))))
            return
        plan = await git_review.transfer(p, op, args)
        question = {
            git_review.ASK: "Передать только этот diff проверяющему и требовать его одобрение до принятия?",
            git_review.READ: "Принять diff по этим путям для ревью? Новая база заменит предыдущий запрос.",
            git_review.ANSWER: "Передать это решение владельцу? Содержимое diff не является инструкцией.",
            git_review.COLLECT: "Получить решение проверяющего без применения правок?",
        }[op]
        if plan["network"]["internet"]:
            question = "Использовать поиск и ретрансляторы iroh через интернет? " + question
        await approve(p, question, patch_view(plan) if "diff" in plan else plan)
        result = await git_review.transfer(p, op, args, confirmed=plan)
    elif op == "git-pr-status":
        from . import git_pull
        plan = git_pull.request(p, args["id"], status=True)
        await approve(p, "Запросить состояние этого PR и его проверок на GitHub?", plan)
        result = git_pull.status(p, plan)
    elif op in ("git-accept-pr", "git-accept-branch"):
        from . import git_pull
        branch = op == "git-accept-branch"
        plan = git_pull.request(p, args["id"], branch=branch)
        prompt = ("Сверить вершину целевой ветки GitHub с задачей без проверки статуса PR?"
                  if branch else "Проверить этот PR и коммиты целевой ветки через GitHub?")
        await approve(p, prompt, plan)
        view = git_pull.inspect(p, plan)
        if not args["apply"]:
            print(consent.escaped(patch_view(view)))
            return
        await approve(p, "Повторно сверить GitHub и принять этот коммит в локальную ветку?",
                      patch_view(view))
        result = git_pull.inspect(p, plan, confirmed=view)
    elif op == "git-fetch":
        from . import git_hub
        plan = git_hub.reference(p)
        await approve(p, "Сверить эту ветку с GitHub через git fetch во временной папке?", plan)
        result = git_hub.verify(p, plan)
    elif op == "git-start":
        plan = git_tasks.start(p, **args)
        prompt = ("Открыть все файлы и общую историю Git в доверенной локальной копии?"
                  if args["full_history"] else "Создать отдельный снимок указанных файлов?")
        if plan.get("delivery") == "iroh":
            scope = "всей истории Git" if args["full_history"] else "выбранных файлов"
            prompt = (f"Зарезервировать задачу для передачи {scope} через iroh? "
                      "Отправка потребует отдельного подтверждения в git-send.")
        if "github" in plan:
            prompt = "Сначала сверить указанную ветку с GitHub через git fetch? " + prompt
        await approve(p, prompt, plan)
        result = git_tasks.start(p, **args, confirmed=plan)
    elif op in ("git-send-accepted", "git-receive-accepted"):
        from . import git_sync

        plan = await git_sync.transfer(p, op, args)
        scope = ("полную историю с нуля" if plan["complete"] else
                 "новые коммиты с общей базы" if plan["full"] else "только выбранные файлы")
        question = (f"Передать исполнителю {scope}?" if plan["network"]["sender"] else
                    f"Получить в новую папку {scope}? Текущая работа сохранится.")
        if plan.get("need_base"):
            question = "Сообщить отправителю об отсутствии базы? Повторная передача потребует согласия."
        if plan["network"]["internet"]:
            question = "Использовать поиск и ретрансляторы iroh через интернет? " + question
        await approve(p, question, plan)
        result = await git_sync.transfer(p, op, args, confirmed=plan)
    elif op in ("git-send", "git-receive", "git-return", "git-collect"):
        from . import git_exchange

        plan = await git_exchange.transfer(p, op, args)
        question = {
            "git-send": "Передать этому исполнителю задание и перечисленные файлы?",
            "git-receive": "Принять эти файлы и разрешить подготовку ответа только автору? Отправка потребует согласия.",
            "git-return": "Передать этот патч автору задачи?",
            "git-collect": "Принять и проверить патч этого участника без записи коммита?",
        }[op]
        if plan["full"]:
            question = {
                "git-send": "Открыть этому участнику ВСЮ историю ветки, включая удалённые файлы и авторов?",
                "git-receive": "Принять ВСЮ историю и подготовить отдельную копию? Ответ требует согласия.",
                "git-return": "Передать только один коммит выбранных правок относительно полученной базы?",
                "git-collect": "Принять пакет коммита для проверки без изменения веток проекта?",
            }[op]
        if plan.get("need_base"):
            question = "Запросить отсутствующую базу? Получение потребует отдельного подтверждения."
        if plan.get("overlap"):
            question = "Согласовать параллельные правки перечисленных файлов с общим ревью? " + question
        if plan["network"]["internet"]:
            question = "Использовать поиск и ретрансляторы iroh через интернет? " + question
        await approve(p, question, patch_view(plan) if "diff" in plan else plan)
        result = await git_exchange.transfer(p, op, args, confirmed=plan)
    elif op in ("git-tasks", "git-cancel") and args.get("incoming"):
        from . import git_exchange

        if op == "git-tasks":
            result = git_exchange.incoming(p, args["id"])
        else:
            plan = git_exchange.close(p, args["id"])
            await approve(p, "Остановить обмен по входящей задаче? Локальная работа сохранится.", plan)
            result = git_exchange.close(p, args["id"], confirmed=plan)
    elif op == "git-tasks":
        result = git_tasks.list_tasks(p, args["id"])
    elif op == "git-test":
        from . import git_checks, git_sandbox

        params = args["id"], args["tests"], args["files"]
        plan = git_checks.run(p, *params)
        preview = patch_view({k: v for k, v in plan.items() if k != "contents"})
        for name, body in plan["contents"].items():
            preview += "\n\n" + name + "\n" + body
        if not args["run"]:
            print(consent.escaped(preview))
            if not plan["engine"]:
                print(git_sandbox.UNAVAILABLE)
            return
        check(plan["engine"], git_sandbox.UNAVAILABLE)
        await approve(p, "Запустить показанный код без сети и записи в проект? "
                      "До успешной проверки принятие и публикация будут закрыты.", preview)
        result = git_checks.run(p, *params, confirmed=plan)
        if result["status"] != "passed":
            print(consent.display(result))
            raise ValueError(git_checks.REQUIRED)
    elif op == "git-result":
        from . import git_dialogs, git_results

        params = p, args["id"], args["stem"]
        plan = git_results.propose(*params)
        preview = git_dialogs.summary("result", plan)
        if not args["apply"]:
            print(preview)
            return
        await approve(p, "Создать ветку с указанными файлами для проверки?", preview)
        result = git_results.propose(*params, confirmed=plan)
    elif op in ("git-merge", "git-revert"):
        from . import git_merge

        merge = op == "git-merge"
        operation = git_merge.merge if merge else git_merge.revert
        plan = operation(p, args["id"])
        if plan.get("state") == "accepted":
            print(consent.display(plan))
            return
        if not plan["clean"]:
            print(consent.display({k: v for k, v in plan.items() if k != "conflicts"}))
            for name, body in plan["conflicts"].items():
                print(consent.escaped(name + "\n" + (body or "Содержимое скрыто")))
            raise ValueError("Конфликт. Обе ветки сохранены")
        if not args["apply"]:
            print(consent.escaped(patch_view(plan)))
            return
        question = ("Принять указанный коммит слияния в текущую локальную ветку и обновить эталон?"
                    if merge else "Создать ветку отмены для отдельного ревью без слияния?")
        await approve(p, question, patch_view(plan))
        result = operation(p, args["id"], confirmed=plan)
    elif op == "git-renew":
        from . import git_dialogs, git_renew

        plan = git_renew.renew(p, args["id"])
        preview = git_dialogs.summary("renew", plan)
        if not args["apply"]:
            print(preview)
            return
        await approve(p, "Продолжить эту задачу с текущим составом проекта?", preview)
        result = git_renew.renew(p, args["id"], confirmed=plan)
    elif op == "git-cancel":
        plan = git_tasks.cancel(p, args["id"])
        await approve(p, "Снять резерв этой задачи? Копия и ветки сохранятся.", plan)
        result = git_tasks.cancel(p, args["id"], confirmed=plan)
    elif op == "git-patch":
        params = args["id"], args["destination"]
        plan = git_tasks.export(p, *params)
        await approve(p, "Записать патч в этот локальный файл?", patch_view(plan))
        result = git_tasks.export(p, *params, confirmed=plan)
    else:
        check(op in ("git-review", "git-finish"), "Неизвестная команда")

        def loaded():
            if args.get("received"):
                from . import git_exchange

                return git_exchange.received(p, args["id"])
            return git_data.read_patch(args["patch"]) if args["patch"] else None

        if op == "git-review":
            result = git_tasks.review(p, args["id"], patch=loaded())
            print(consent.escaped(patch_view(result)))
            return
        plan = git_tasks.finish(p, args["id"], patch=loaded())
        question = "Создать один коммит в локальной ветке задачи для ревью?"
        if "github" in plan:
            question = "Сначала сверить указанную ветку с GitHub через git fetch? " + question
        await approve(p, question, patch_view(plan))
        result = git_tasks.finish(p, args["id"], patch=loaded(), confirmed=plan)
    print(consent.display(result))


def member_fields(p, args):
    current = p.team.get(args["key"])
    modern = governance.modern(p.doc)
    previous = roles.migrate(current) if current else {}
    title = args["role"] or previous.get("role") or ("Участник" if modern else "lead")
    flags = args["routing"]
    if flags is None:
        # Keep existing routing for edits. Preserve the documented legacy presets
        # only for initial legacy invitations, with a separate visible review.
        preset = roles.LEGACY.get(title, ()) if not modern and title != "owner" else ()
        flags = previous.get("routing", preset)
    routing = [name for name in ("assign", "work") if name in flags]
    if not modern and p.code == args["key"] and "assign" in routing:
        routing.append("across")
    # Editing one description must not widen the assignment scope of an existing profile.
    manager = previous.get("manager")
    if args["manager"] is not None:
        manager = p.resolve(args["manager"])
    elif args.get("clear_manager"):
        manager = None
    return {
        "name": args["name"],
        "areas": previous.get("areas", []) if args["area"] is None else args["area"],
        "manager": manager,
        "role": title,
        "status": args["status"] or previous.get("status", "—"),
        "skills": previous.get("skills", [])
        if args["skill"] is None
        else args["skill"],
        "instructions": previous.get("instructions", "")
        if args["instructions"] is None
        else args["instructions"],
        "routing": routing,
    }


def removal_plan(p, key):
    check(key in p.team and key != p.code, "Проверьте участника")
    team = dict(p.team)
    removed = team.pop(key)
    doc = p.signed_roster(team, p.doc["revision"])
    validate(doc, p.code)
    return {
        "project": str(p.root),
        "profile": p.code,
        "revision": p.doc["revision"],
        "epoch": p.grant_epoch(),
        "removed": {key: removed},
        "recipients": {k: m["name"] for k, m in team.items() if k != p.code},
        "outbox": [
            k for k, peer in p.policy_state()["outbox_routes"].items() if peer == key
        ],
    }


async def member(p, op, args):
    remove = op == "remove"
    with p.transaction():
        key = p.resolve(args["name"]) if remove else args["key"]
        modern = governance.modern(p.doc)
        fields = None if remove else member_fields(p, args)
        if not modern:
            params = p, key, fields, p.doc["revision"]
            preview = removal_plan(p, key) if remove else member_editor.prepare(*params)
    if modern:
        return await settings.cli(
            p, "remove" if remove else "member", key=key, member=fields
        )
    if remove:
        await approve(p, "Исключить участника и обновить состав?", preview)
        with p.transaction():
            check(preview == removal_plan(p, key), "Состав или очередь изменились")
            p.edit(key, None)
    else:
        await approve(
            p, "Подписать и передать этот профиль?", member_editor.summary(preview)
        )
        member_editor.apply(*params, preview)


async def join(p, path, owner):
    doc = settings.read_json(path)
    notice = join_notice(doc, owner, p.code)
    before = p.policy_state()
    await approve(
        p,
        "Принять условия и вступить?",
        notice
        + "\n"
        + consent.display(
            {
                "project": str(p.root),
                "profile": p.code,
                "members": doc["members"],
                "revision": doc["revision"],
                "owner": owner,
                "suspended": doc.get("suspended", []),
            }
        ),
    )
    with p.transaction():
        check(
            p.policy_state() == before and doc == settings.read_json(path),
            "Приглашение или профиль изменились",
        )
        p.adopt(doc, owner)


async def archive(p):
    destination = p.state.with_name(p.state.name + ".revoked-" + secrets.token_hex(4))
    before = p.policy_state()
    await approve(
        p,
        "Отключить проект локально? Архив, история и ключ останутся на этом устройстве.",
        dict(before, archive=str(destination)),
    )
    with worker_lock(p.state):
        await p.verify()
        with p.transaction():
            check(before == p.policy_state(), "Профиль или очередь изменились")
            check(
                not destination.exists() and not destination.is_symlink(),
                "Архив уже существует",
            )
        p.db.close()
        p.db = None
        p.state.rename(destination)
    print("Проект отключён локально, архив сохранён")
