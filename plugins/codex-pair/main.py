"""Agent Teamwork CLI. Owner operations are deliberately absent from MCP."""

import argparse
import asyncio
import getpass
import json
import os
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))
from codex_pair import (
    __version__,
    changes,
    codex_profile,
    consent,
    maintenance,
    reassignment,
    review,
    transfer,
)
from codex_pair import settings as team_settings
from codex_pair.agents import DESKTOP_CLIENTS, PROVIDERS, Agent
from codex_pair.link import Link
from codex_pair.membership import encode, join_notice, private_file
from codex_pair.native import worker_lock
from codex_pair.privacy import safe_error
from codex_pair.store import Project, check
from codex_pair.tools import action


def parse():
    cli = argparse.ArgumentParser(description="Agent Teamwork")
    cli.add_argument("--version", action="version", version="Agent Teamwork " + __version__)
    cli.add_argument("--provider", choices=PROVIDERS, default="codex")
    cli.add_argument("--local-settings", type=json.loads, help="JSON параметров локальной модели")
    cli.add_argument("--agent-id", help=argparse.SUPPRESS)
    cli.add_argument("--project", type=Path, default=Path.cwd())
    sub = cli.add_subparsers(dest="op", required=True)
    update = sub.add_parser("update", help="Проверить подписанный пакет")
    update.add_argument("package", type=Path)
    update.add_argument("--apply", action="store_true")
    sub.add_parser("stop-auto", help="Остановить автоответы профиля и оставить связь включённой")
    sub.add_parser("stop-all", help="Остановить все панели и связь этой установки")
    sub.add_parser("update-window",help="Выбрать подписанный пакет в отдельном окне")
    sub.add_parser("ui")
    sub.add_parser("desktop")
    sub.add_parser("desktop-mcp").add_argument("client", choices=DESKTOP_CLIENTS)
    sub.add_parser("codex-login", help="Отдельный вход ChatGPT для автоответов")
    sub.add_parser("codex-logout", help="Завершить сессию автоответов Codex")
    trial = sub.add_parser("device-check", help="Временная проверка с другим Codex")
    trial.add_argument("--guest", metavar="HOST_PUBLIC_ID")
    trial.add_argument("--minutes", type=int, default=30)
    trial.add_argument("--attempts", type=int, choices=range(4), default=0)
    init = sub.add_parser("init")
    init.add_argument("--owner", "--name", metavar="NAME")
    init.add_argument("--management", choices=("managed","equal"))
    team_settings.arguments(sub)
    add = sub.add_parser("invite")
    add.add_argument("name")
    add.add_argument("key")
    add.add_argument("--role", choices=["worker", "lead", "observer"], default="lead")
    add.add_argument("--area", action="append", default=[])
    add.add_argument("--manager")
    sub.add_parser("remove").add_argument("name")
    sub.add_parser("roster").add_argument("output")
    join = sub.add_parser("join")
    join.add_argument("input", type=Path)
    join.add_argument("--owner-key", required=True)
    policy = sub.add_parser("policy")
    policy.add_argument(
        "--types",
        nargs="*",
        choices=["message", "task", "answer"],
        default=["message", "task", "answer"],
    )
    policy.add_argument(
        "--share", nargs=2, metavar=("FILE", "NAME"), action="append", default=[]
    )
    policy.add_argument("--accept-from", action="append", default=[])
    policy.add_argument("--file", action="append", default=[])
    policy.add_argument("--daily", type=int)
    policy.add_argument("--per-sender", type=int)
    policy.add_argument("--repeats", type=int)
    policy.add_argument("--auto-from", action="append", default=[])
    policy.add_argument("--fallback", action="append", default=[])
    policy.add_argument("--peer", action="append")
    policy.add_argument("--accept-files", action="store_true")
    grants=policy.add_mutually_exclusive_group()
    grants.add_argument("--grant", nargs=2, action="append",metavar=("NAME","DIRECTION"),
                        help="Разрешить указанное направление. Например, --grant ben in.task --grant ben out.answer. Остальные направления будут закрыты.")
    grants.add_argument("--close-directions", action="store_true",help="Закрыть обмен со всеми контактами")
    run = sub.add_parser("run")
    mode = run.add_mutually_exclusive_group(required=True)
    mode.add_argument("--internet", action="store_true")
    mode.add_argument("--listen")
    run.add_argument("--route", action="append", default=[], metavar="NAME=IP:PORT")
    run.add_argument("--presence", action="store_true")
    run.add_argument("--share-slot", action="store_true", help="Сообщать разрешённым отправителям о свободном месте вместе с --presence")
    run.add_argument("--auto", type=int, default=0)
    run.add_argument("--report-stops", action="store_true", help="Сообщать отправителям об остановке автоответов. До 50 уведомлений о лимите или сбое за запуск, без подробностей")
    run.add_argument("--grant-epoch", type=int, help=argparse.SUPPRESS)
    run.add_argument("--gemini-text", action="store_true", help="Разрешить Gemini CLI передавать в Google прямые текстовые задания, дату, ОС и путь к временной папке")
    cfg = sub.add_parser("reference")
    cfg.add_argument("mode", choices=["commit", "pr", "off"])
    cfg.add_argument("--repo", metavar="OWNER/REPO")
    cfg.add_argument("--file", action="append", default=[])
    checkout = sub.add_parser("worktree")
    checkout.add_argument("id")
    checkout.add_argument("destination", type=Path)
    sub.add_parser("rollback").add_argument("id")
    sub.add_parser("audit").add_argument("--limit", type=int, default=100)
    sub.add_parser("requests")
    sub.add_parser("approve-request").add_argument("id")
    sub.add_parser("decline-request").add_argument("id")
    sub.add_parser("review").add_argument("id")
    sub.add_parser("publish").add_argument("id")
    sub.add_parser("assemble").add_argument("ids", nargs="+")
    sub.add_parser("release").add_argument("id")
    replace = sub.add_parser("reassign")
    replace.add_argument("id")
    replace.add_argument("--to", required=True)
    edit = sub.add_parser("edit")
    edit.add_argument("file")
    edit.add_argument("text")
    edit.add_argument("--area")
    edit.add_argument("--to")
    sub.add_parser("cancel-move")
    for name in ("backup", "restore", "move", "import-move"):
        sub.add_parser(name).add_argument("path", type=Path)
    for name in ("send", "delegate", "answer"):
        cmd = sub.add_parser(name)
        if name == "answer":
            cmd.add_argument("id")
        else:
            cmd.add_argument("--to", required=name == "send")
        if name == "delegate":
            cmd.add_argument("--area")
            cmd.add_argument("--source")
        cmd.add_argument("text")
        cmd.add_argument("--file")
    sub.add_parser("distribute").add_argument("jobs", type=json.loads)
    collect = sub.add_parser("collect")
    collect.add_argument("batch")
    collect.add_argument("--seconds", type=int, default=30)
    sub.add_parser("progress").add_argument("batch", nargs="?")
    sub.add_parser("read").add_argument("id")
    sub.add_parser("wait").add_argument("id")
    for name in ("status", "inbox", "revoke", "mcp"):
        sub.add_parser(name)
    return vars(cli.parse_args())


async def main():
    args = parse()
    if args["op"] == "stop-all":
        with maintenance.gate(maintenance.BASE), maintenance.shutdown(maintenance.BASE):
            print("Связь остановлена для всех профилей")
        return
    if args["op"] == "update-window":
        from codex_pair.update import window
        return window()
    if args["op"] == "update":
        from codex_pair.update import run
        return run(args["package"], args["apply"])
    if args["op"] == "desktop-mcp":
        from codex_pair.desktop_chat import serve

        return await serve(args["client"])
    if args["op"] == "mcp":
        return await execute(args)
    with maintenance.session(args["op"]):
        return await execute(args)


async def execute(args):
    root = args.pop("project").resolve(strict=True)
    op = args.pop("op")
    provider = args.pop("provider")
    expected = args.pop("agent_id")
    settings = args.pop("local_settings")
    if op in ("desktop", "ui"):
        from codex_pair.desktop import launch

        return launch()
    if op == "mcp":
        check(provider != "local", "Используйте панель или CLI для локальной модели")
        from codex_pair.mcp_server import serve

        return await serve(root, provider, expected)
    if op == "device-check":
        from codex_pair.device_check import run
        check(provider == "codex", "Для проверки выберите Codex")
        return await run(args["guest"], args["minutes"], args["attempts"])
    if op in ("codex-login", "codex-logout"):
        check(provider == "codex", "Выберите Codex")
        login = op == "codex-login"
        prompt = codex_profile.LOGIN if login else codex_profile.LOGOUT
        check(sys.stdin.isatty() and sys.stdout.isatty()
              and input(prompt + " [yes/N] ").strip() == "yes", "Отменено")
        agent = await Agent.connect(provider) if login else None
        check(not login or not expected or expected == agent.id, "Сменился аккаунт")
        await codex_profile.manage(maintenance.BASE, login=login, agent=agent)
        print("Отдельный вход подтверждён" if login else "Сессия автоответов завершена")
        return
    agent = await Agent.connect(provider, settings=settings)
    check(not expected or expected == agent.id, "Сменился аккаунт")
    p = Project(root, agent=agent)
    try:
        if op == "init":
            check(not args.get("management") or args["owner"], "Укажите имя участника")
            await p.create(args["owner"],model=args.get("management"))
            print(p.code)
            return
        if op == "cancel-move":
            await p.verify(allow_moved=True)
            stamp = p.get("moved")
            check(stamp, "Нет активного переноса")
            print(p.code, root, stamp)
            check(sys.stdin.isatty() and input(
                "Сначала отключите другие копии и удалите неиспользованный архив. Для возврата введите ID переноса: "
            ).strip()==stamp, "Возврат отменён")
            await p.verify(allow_moved=True)
            transfer.resume(p,stamp)
            print("Профиль снова доступен. Связь выключена.")
            return
        if op in ("restore","import-move"):
            check(sys.stdin.isatty(), "Вводите пароль в терминале")
            blob=transfer.read_archive(args["path"])
            password=getpass.getpass("Пароль: ")
            approved=None
            if op=="import-move":
                approved=await transfer.inspect_archive(p,blob,password)
                print(transfer.summary(approved))
                check(input("Сверьте профиль, права и карантин. Введите ID переноса: ").strip()==approved["id"],
                      "Перенос отменён")
            await p.create(backup=blob,password=password,approved=approved)
            print(p.code)
            return
        if op == "revoke":
            check(p.config.is_file(), "Нет проекта")
            with worker_lock(p.state):
                p.state.rename(
                    p.state.with_name(p.state.name + ".revoked-" + secrets.token_hex(4))
                )
            print("Проект отключён локально, архив сохранён")
            return
        await p.verify()
        if op == "settings":
            return await team_settings.cli(p, **args)
        if op == "stop-auto":
            p.stop_auto()
            print("Автоответы отключены до нового запуска связи")
        elif op == "reference":
            print(changes.configure(p, args["mode"], args["file"], args["repo"]))
        elif op == "audit":
            print(json.dumps(p.audit(args["limit"])))
        elif op == "requests":
            print(json.dumps(consent.receipts(p), indent=2))
        elif op in ("approve-request", "decline-request"):
            key = args["id"]
            check(sys.stdin.isatty() and sys.stdout.isatty(), "Нужен интерактивный терминал")
            if op == "approve-request":
                plan = await consent.decide(p, key)
                print(consent.summary(plan))
                check(input("Для отправки введите ID запроса\n").strip() == key, "Отправка отменена")
                await p.verify()
                print(json.dumps(await consent.decide(p, key, plan)))
            else:
                consent.dismiss(p, key)
                print("Запрос отклонён")
        elif op == "worktree":
            print(json.dumps(review.worktree(p, args["id"], args["destination"])))
        elif op == "rollback":
            print(json.dumps(review.rollback(p, args["id"])))
        elif op == "assemble":
            print(json.dumps(review.assemble(p, args["ids"]), ensure_ascii=False))
        elif op == "publish":
            preview = changes.publication(p, args["id"])
            print(json.dumps(preview, ensure_ascii=False, indent=2))
            check(sys.stdin.isatty() and input(
                "Отправить эту ветку на GitHub и создать черновик PR? Введите SHA коммита: "
            ).strip() == preview["commit"], "Публикация отменена")
            await p.verify()
            print(changes.publication(p, args["id"], preview))
        elif op == "reassign":
            preview = reassignment.plan(p, args["id"], args["to"])
            print(reassignment.summary(preview))
            check(sys.stdin.isatty() and input(
                "Для переназначения введите имя нового исполнителя\n"
            ).strip() == args["to"], "Переназначение отменено")
            await p.verify()
            print(json.dumps(reassignment.apply(p, args["id"], args["to"], preview)))
        elif op == "release":
            changes.release(p, args["id"])
        elif op == "invite":
            member = {
                "name": args["name"],
                "role": args["role"],
                "areas": args["area"],
                "manager": p.resolve(args["manager"]) if args["manager"] else None,
            }
            p.edit(args["key"], member)
        elif op == "remove":
            p.edit(p.resolve(args["name"]), None)
        elif op == "roster":
            check(p.doc, "Нет состава")
            private_file(args["output"], encode(p.doc))
        elif op == "join":
            doc = json.loads(args["input"].read_bytes())
            print(join_notice(doc, args["owner_key"], p.code), file=sys.stderr)
            check(sys.stdin.isatty() and input("Принять условия и вступить? [yes/N] ").strip() == "yes",
                  "Вступление требует подтверждения пользователя")
            p.adopt(doc, args["owner_key"])
        elif op == "policy":
            if args.get("grant") or args.get("close_directions"):
                from codex_pair import controls
                from codex_pair.tools import status

                state = dict(status(p), policy_state=p.policy_state())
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
                    "shares": args["share"],
                    "accept_from": args["accept_from"],
                    "directions": {},
                }
                for name, direction in args.get("grant") or ():
                    fields["directions"].setdefault(p.resolve(name), []).append(
                        direction
                    )
                confirmed = controls.validate_form(state, fields)
                print(controls.policy_diff(state, fields))
                check(
                    sys.stdin.isatty()
                    and sys.stdout.isatty()
                    and input("Применить права? [yes/N] ").strip() == "yes",
                    "Отменено",
                )
                await p.verify()
                confirmed["accept_files"] = confirmed.pop("accept")
                p.configure(**confirmed)
                return
            p.configure(
                args["types"],
                args["file"],
                args["auto_from"],
                args["accept_files"],
                args["peer"],
                args["fallback"],
                daily=args["daily"],
                per_sender=args["per_sender"],
                repeats=args["repeats"],
                shares=args["share"],
                accept_from=args["accept_from"],
            )
        elif op == "move":
            plan = transfer.export_plan(p,args["path"])
            print(transfer.summary(plan))
            check(sys.stdin.isatty() and input(
                "Сохранить зашифрованный ключ, права и состав. Эта копия профиля будет приостановлена. Введите открытый ключ профиля: "
            ).strip()==p.code, "Перенос отменён")
            password=getpass.getpass("Пароль от 14 символов: ")
            check(password == getpass.getpass("Повторите пароль: "), "Пароли различаются")
            await p.verify()
            print(transfer.export(p,args["path"],password,plan))
        elif op == "backup":
            check(sys.stdin.isatty(), "Вводите пароль в терминале")
            check(p.doc, "Сначала войдите в команду")
            check(
                not args["path"].resolve().is_relative_to(root),
                "Храните ключ вне проекта",
            )
            pw = getpass.getpass("Пароль (от 14 символов): ")
            check(pw == getpass.getpass("Повторите пароль: "), "Пароли различаются")
            private_file(args["path"], p.backup(pw))
        elif op == "run":
            check(0 <= args["auto"] <= 100, "Лимит от 0 до 100")
            routes = {}
            for route in args["route"]:
                name, addr = route.split("=", 1)
                routes[p.resolve(name)] = addr
            check(
                args["internet"] != bool(routes),
                "Нужен --internet или --listen с --route",
            )
            check(not args["share_slot"] or args["presence"], "Для --share-slot включите --presence")
            await Link(p, args["auto"], share_slot=args["share_slot"], gemini_text=args["gemini_text"],
                       report_stops=args["report_stops"],epoch=args["grant_epoch"]).run(
                internet=args["internet"],
                listen=args["listen"],
                routes=routes,
                presence=args["presence"],
            )
        else:
            result = await action(
                p, op, {k: v for k, v in args.items() if v is not None}
            )
            print(json.dumps(result, indent=2, ensure_ascii=False))
    finally:
        if p.db:
            p.db.close()


if __name__ == "__main__":
    if os.name == "nt":
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8")
    os.umask(0o077)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception as exc:  # noqa: BLE001 - command boundary
        while isinstance(exc, ExceptionGroup):
            exc = exc.exceptions[0]
        print("Agent Teamwork:", safe_error(exc), file=sys.stderr)
        sys.exit(1)
