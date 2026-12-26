"""Agent Teamwork CLI. Owner operations are deliberately absent from MCP."""

import argparse
import asyncio
import getpass
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))
from codex_pair import (
    __version__,
    blender_assets,
    blender_process,
    changes,
    codex_profile,
    consent,
    jobs,
    maintenance,
    project_terminal,
    reassignment,
    terminal,
    transfer,
)
from codex_pair import settings as team_settings
from codex_pair.agents import DESKTOP_CLIENTS, PROVIDERS, Agent
from codex_pair.link import Link
from codex_pair.membership import private_file
from codex_pair.privacy import safe_error
from codex_pair.store import Project, check
from codex_pair.tools import OPERATIONS, action, arguments


def parse():
    cli = argparse.ArgumentParser(description="Agent Teamwork")
    if "project-join" in sys.argv and any("teamwork://project/" in arg for arg in sys.argv[1:]):
        cli.error("Не передавайте ссылку аргументом. Вставьте её в скрытое поле после запуска.")
    cli.add_argument("--version", action="version", version="Agent Teamwork " + __version__)
    cli.add_argument("--provider", choices=PROVIDERS, default="codex")
    cli.add_argument("--local-settings", type=json.loads, help="JSON параметров локальной модели")
    cli.add_argument("--agent-id", help=argparse.SUPPRESS)
    cli.add_argument("--project", type=Path, default=Path.cwd())
    sub = cli.add_subparsers(dest="op", required=True)
    update = sub.add_parser("update", help="Проверить подписанный пакет")
    update.add_argument("package", type=Path)
    update.add_argument("--catalog", action="store_true", help="Выбрать обновление из локальной папки TUF")
    update.add_argument("--apply", action="store_true")
    update.add_argument("--refresh-codex", action="store_true",
                        help="Отдельно подтвердить обновление локальной копии Codex после установки")
    refresh = sub.add_parser("refresh-codex", help="Проверить настройки и обновить копию плагина в Codex")
    refresh.add_argument("--apply", action="store_true", help="Запросить подтверждение обновления копии")
    sub.add_parser("stop-auto", help="Остановить автоответы профиля и оставить связь включённой")
    sub.add_parser("stop-all", help="Остановить все панели и связь этой установки")
    sub.add_parser("update-window",help="Выбрать подписанный пакет в отдельном окне")
    sub.add_parser("ui")
    sub.add_parser("desktop")
    sub.add_parser("desktop-mcp").add_argument("client", choices=DESKTOP_CLIENTS)
    sub.add_parser("codex-login", help="Отдельный вход ChatGPT для автоответов")
    sub.add_parser("codex-logout", help="Завершить сессию автоответов Codex")
    sub.add_parser("guest-logout", help="Повторить неудавшийся выход из гостевого профиля").add_argument("tag")
    trial = sub.add_parser("device-check", help="Временная проверка с другим Codex")
    trial.add_argument("--guest", metavar="HOST_PUBLIC_ID")
    trial.add_argument("--minutes", type=int, default=30)
    trial.add_argument("--attempts", type=int, choices=range(4), default=0)
    trial.add_argument("--report", action="store_true", help="Показать локальную сводку без ключей и сообщений")
    init = sub.add_parser("init")
    init.add_argument("--owner", "--name", metavar="NAME")
    init.add_argument("--management", choices=("managed","equal"))
    project_terminal.arguments(init, sub)
    team_settings.arguments(sub)
    add = sub.add_parser("invite")
    add.add_argument("name")
    add.add_argument("key")
    add.add_argument("--role")
    skills = add.add_mutually_exclusive_group()
    skills.add_argument("--skill", action="append")
    skills.add_argument("--clear-skills", dest="skill", action="store_const", const=[],
                        help="Удалить все навыки участника")
    add.add_argument("--status")
    add.add_argument("--instructions")
    add.add_argument("--routing", nargs="*", choices=("assign", "work"),
                     help="Назначать и/или выполнять задания. Для новой произвольной роли по умолчанию оба действия закрыты.")
    areas = add.add_mutually_exclusive_group()
    areas.add_argument("--area", action="append", help="Задать новые области работы. Можно повторять.")
    areas.add_argument("--clear-areas", dest="area", action="store_const", const=[],
                       help="Разрешить задания во всех областях")
    manager = add.add_mutually_exclusive_group()
    manager.add_argument("--manager")
    manager.add_argument("--clear-manager", action="store_true", help="Снять ограничение по руководителю")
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
    run.add_argument("--blender-from", metavar="NAME",
                     help="Только моделирование в Blender для одного доверенного главы на этот запуск")
    run.add_argument("--blender-program", type=Path, help="Свой абсолютный путь к локальному Blender")
    run.add_argument("--report-stops", action="store_true", help="Сообщать отправителям об остановке автоответов. До 50 уведомлений о лимите или сбое за запуск, без подробностей")
    run.add_argument("--grant-epoch", type=int, help=argparse.SUPPRESS)
    run.add_argument("--gemini-text", action="store_true", help="Разрешить Gemini CLI передавать в Google прямые текстовые задания, дату, ОС и путь к временной папке")
    cfg = sub.add_parser("reference")
    cfg.add_argument("mode", choices=["commit", "branch", "pr", "off"],
                     help="commit для локальной работы, branch для GitHub через Git, pr для черновика через gh")
    cfg.add_argument("--repo", metavar="OWNER/REPO")
    cfg.add_argument("--file", action="append", default=[])
    checkout = sub.add_parser("worktree")
    checkout.add_argument("id")
    checkout.add_argument("destination", type=Path)
    sub.add_parser("rollback").add_argument("id")
    sub.add_parser("git-fetch", help="Сверить целевую ветку GitHub без изменения проекта")
    status_pr = sub.add_parser("git-pr-status", help="Проверить состояние PR, ревью и результаты CI")
    status_pr.add_argument("id")
    accepted_pr = sub.add_parser("git-accept-pr", help="Проверить уже слитый PR и результат в GitHub")
    accepted_pr.add_argument("id")
    accepted_pr.add_argument("--apply", action="store_true", help="Подтвердить локальное принятие")
    accepted_branch = sub.add_parser("git-accept-branch", help="Сверить результат с вершиной ветки GitHub без gh")
    accepted_branch.add_argument("id")
    accepted_branch.add_argument("--apply", action="store_true", help="Подтвердить локальное принятие")
    start = sub.add_parser("git-start", help="Подготовить задачу Git без отправки")
    for parser in (cfg, start):
        parser.add_argument("--delivery", choices=("manual", "local", "iroh"),
                            help="manual — копия с отдельным согласием на обмен, local — без P2P, "
                                 "iroh — передача по команде git-send без копии у владельца")
    start.add_argument("to")
    start.add_argument("destination", type=Path, nargs="?", help="Папка локальной копии, кроме iroh")
    start.add_argument("--file", action="append", required=True, dest="files")
    start.add_argument("--text", required=True)
    start.add_argument("--area", help="Согласованная область работы исполнителя")
    start.add_argument("--full-history", action="store_true",
                       help="Весь проект с историей, только при полном доверии")
    start.add_argument("--parallel", action="store_true", help="Разрешить показанные пересечения")
    listing = sub.add_parser("git-tasks", help="Состояние локальных задач Git")
    result = sub.add_parser("git-result", help="Проверить файлы ответа перед созданием ветки")
    result.add_argument("id", help="ID задания или ответа с файлами")
    result.add_argument("stem", help="Путь от корня проекта без расширения")
    result.add_argument("--apply", action="store_true", help="Запросить подтверждение локальной ветки")
    listing.add_argument("id", nargs="?")
    closing = sub.add_parser("git-cancel", help="Освободить резерв задачи, сохранив работу")
    closing.add_argument("id")
    renew = sub.add_parser("git-renew", help="Перепроверить задачу после изменения состава проекта")
    renew.add_argument("id")
    renew.add_argument("--apply", action="store_true", help="Запросить подтверждение владельца")
    for command in (listing, closing):
        command.add_argument("--incoming", action="store_true", help="Полученные копии исполнителя")
    export = sub.add_parser("git-patch", help="Записать единый патч в новый локальный файл")
    export.add_argument("id")
    export.add_argument("destination", type=Path)
    test = sub.add_parser("git-test", help="Просмотреть и проверить результат пробного слияния в изоляции")
    test.add_argument("id")
    test.add_argument("--test", action="append", required=True, dest="tests", metavar="TEST.py",
                      help="Файл unittest из проверяемой версии. Можно указать несколько")
    test.add_argument("--file", action="append", default=[], dest="files",
                      help="Дополнительный входной файл из Git только для локального теста")
    test.add_argument("--run", action="store_true", help="Запросить согласие на запуск с блокировкой слияния")
    for action_name in ("git-review", "git-finish"):
        command = sub.add_parser(action_name)
        command.add_argument("id")
        source = command.add_mutually_exclusive_group()
        source.add_argument("--patch", type=Path, help="Проверить патч вместо локальных файлов")
        source.add_argument("--received", action="store_true", help="Проверить полученный по P2P патч")
    sub.add_parser("git-show-review", help="Показать полученный запрос независимого ревью").add_argument("id")
    for action_name, message in (
        ("git-request-review", "Передать проверяющему итоговый diff перед принятием"),
        ("git-receive-review", "Принять запрос ревью без применения изменений"),
        ("git-answer-review", "Вернуть владельцу решение по конкретной версии"),
        ("git-collect-review", "Принять решение проверяющего без слияния"),
        ("git-send", "Передать исполнителю снимок разрешённых файлов"),
        ("git-receive", "Принять снимок в новый отдельный каталог"),
        ("git-return", "Передать автору задачи проверенный патч"),
        ("git-collect", "Принять патч без создания коммита"),
        ("git-send-accepted", "Вернуть принятую версию исполнителю задачи"),
        ("git-receive-accepted", "Принять итог в новую рабочую копию"),
    ):
        command = sub.add_parser(action_name, help=message)
        if not action_name.endswith("-review"):
            command.add_argument("--full-history", action="store_true",
                                 help="Согласовать Git bundle со всей историей ветки вместо выбранных файлов")
        if action_name in ("git-receive", "git-receive-review"):
            command.add_argument("sender")
        command.add_argument("id")
        if action_name in ("git-receive", "git-request-review", "git-receive-review"):
            command.add_argument("--area", help="Согласованная область задания или ревью")
        if action_name == "git-request-review":
            command.add_argument("reviewer")
        if action_name == "git-receive-review":
            command.add_argument("--file", action="append", required=True, dest="files")
        if action_name == "git-answer-review":
            command.add_argument("--decision", choices=("approve", "changes"), required=True)
            command.add_argument("--text", default="")
        if action_name.endswith("-accepted"):
            command.add_argument("--version", metavar="SHA",
                                 help="Согласовать текущий принятый коммит для полной истории")
            command.add_argument("--complete", action="store_true",
                                 help="Повторно согласовать всю историю при отсутствии общей базы")
        if action_name == "git-receive-accepted":
            command.add_argument("destination", type=Path)
        if action_name in ("git-send", "git-receive"):
            command.add_argument("--since", metavar="ID", help="От общей принятой версии предыдущей задачи")
            command.add_argument("--overlap", action="append", metavar="PATH",
                                 help="Согласовать параллельную работу над этим файлом с обеих сторон")
        if action_name == "git-receive":
            command.add_argument("destination", type=Path)
            command.add_argument("--file", action="append", required=True, dest="files")
        mode = command.add_mutually_exclusive_group(required=True)
        mode.add_argument("--internet", action="store_true")
        mode.add_argument("--listen", metavar="IP:PORT")
        if action_name in ("git-send", "git-return", "git-send-accepted",
                           "git-request-review", "git-answer-review"):
            command.add_argument("--route", metavar="IP:PORT")
    for action_name, message in (
        ("git-merge", "Проверить слияние в целевую ветку"),
        ("git-revert", "Проверить отмену принятой задачи в новой ветке для ревью"),
    ):
        command = sub.add_parser(action_name, help=message)
        command.add_argument("id")
        command.add_argument("--apply", action="store_true", help="Запросить подтверждение владельца")
    sub.add_parser("audit").add_argument("--limit", type=int, default=100)
    sub.add_parser("report", help="Показать локальную сводку очереди и связи без ключей и сообщений")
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
    cancel = sub.add_parser("cancel-task", help="Отменить задание и заблокировать зависимые шаги")
    cancel.add_argument("id")
    cancel.add_argument("--apply", action="store_true", help="Запросить подтверждение владельца")
    edit = sub.add_parser("edit")
    edit.add_argument("file")
    edit.add_argument("text")
    edit.add_argument("--area")
    edit.add_argument("--to")
    edit.add_argument("--create-script", action="store_true",
                      help="Новый Assets/Имя.cs и .meta в одной ветке Unity. --also только для чтения.")
    batch = edit.add_mutually_exclusive_group()
    batch.add_argument("--also", action="append", metavar="FILE",
                       help="Дополнительный разрешённый файл в той же правке Git. Можно повторять.")
    batch.add_argument("--patch", action="store_const", const=[], dest="also",
                       help="Разрешить ответ в виде diff Git для одного файла до 64 КиБ")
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
    model = sub.add_parser("blender", help="Поручить участнику моделирование в Blender")
    model.add_argument("to")
    model.add_argument("text")
    model.add_argument("--area")
    save = sub.add_parser("blender-save", help="Сохранить полученные .blend и .glb в новую папку")
    save.add_argument("id")
    save.add_argument("destination", type=Path)
    save.add_argument("--repository", action="store_true", help="Сохранить как отдельный репозиторий Git")
    sub.add_parser("blender-discard", help="Удалить модель из локальной очереди").add_argument("id")
    sub.add_parser("distribute").add_argument("jobs")
    plan = sub.add_parser("plan", help="Проверить и упорядочить план без отправки")
    plan.add_argument("jobs", help="Массив JSON с id, text и необязательными after, review_of и criteria")
    plan.add_argument("--apply", action="store_true", help="Запросить подтверждение отправки всей группы")
    collect = sub.add_parser("collect")
    collect.add_argument("batch")
    collect.add_argument("--seconds", type=int, default=30)
    sub.add_parser("progress").add_argument("batch", nargs="?")
    sub.add_parser("read").add_argument("id")
    sub.add_parser("wait").add_argument("id")
    for name in ("status", "inbox", "revoke", "mcp"):
        sub.add_parser(name)
    args = vars(cli.parse_args())
    if args["op"] in ("distribute", "plan"):
        try:
            data = jobs.loads(args["jobs"])
            if args["op"] == "plan":
                args["order"], args["jobs"] = jobs.ordered(data)
            else:
                args["jobs"] = jobs.validate(data)
        except ValueError as exc:
            cli.error(str(exc))
    return args


async def main():
    args = parse()
    if args["op"] == "stop-all":
        with maintenance.gate(maintenance.BASE), maintenance.shutdown(maintenance.BASE):
            print("Связь остановлена для всех профилей")
        return
    if args["op"] == "update-window":
        from codex_pair.update import window
        return await window()
    if args["op"] == "refresh-codex":
        from codex_pair import codex_refresh
        return await codex_refresh.run(args["apply"])
    if args["op"] == "update":
        from codex_pair import codex_refresh
        from codex_pair.update import run
        if run(args["package"], args["apply"], catalog=args["catalog"]):
            if args["refresh_codex"]:
                await codex_refresh.run(True)
            elif (maintenance.PLUGIN / ".mcp.json").is_file():
                print("Копию Codex можно обновить отдельно · pair refresh-codex --apply")
        return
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
    if op == "guest-logout":
        from codex_pair.device_check import retry_logout

        check(provider == "codex", "Для проверки выберите Codex")
        return await retry_logout(args["tag"])
    if op == "device-check":
        from codex_pair.device_check import run
        check(provider == "codex", "Для проверки выберите Codex")
        return await run(args["guest"], args["minutes"], args["attempts"], report=args["report"])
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
    # Interactive plan has its own parser and confirmation. MCP accepts named drafts only.
    if op in OPERATIONS and op != "plan":
        args = arguments(op, {k: v for k, v in args.items() if v is not None})
    if op in ("project-invite", "project-join"):
        project_terminal.interactive()
    agent = await Agent.connect(provider, settings=settings)
    check(not expected or expected == agent.id, "Сменился аккаунт")
    p = Project(root, agent=agent)
    try:
        if op == "init":
            check(not args.get("management") or args["owner"], "Укажите имя участника")
            if args.get("title") is not None or args.get("visibility") is not None:
                return await project_terminal.create(p, **args)
            await p.create(args["owner"],model=args.get("management"))
            print(p.code)
            return
        if op == "project-join":
            return await project_terminal.enter(p, **args)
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
        await p.verify()
        if op == "project-invite":
            return await project_terminal.invite(p, **args)
        if op == "project-id":
            return project_terminal.identifier(p)
        if op == "blender-save":
            result = blender_assets.export(p, args["id"], args["destination"], repository=args["repository"])
            print(json.dumps(result))
            print("Внешние файлы. Открывайте с отключённым автозапуском скриптов.")
            return
        if op == "blender-discard":
            check(sys.stdin.isatty() and input(
                "Удалить полученную модель из очереди на этом устройстве? [yes/N] "
            ).strip() == "yes", "Отменено")
            blender_assets.discard(p, args["id"])
            return
        if op == "revoke":
            return await terminal.archive(p)
        if op == "settings":
            return await team_settings.cli(p, **args)
        if op == "stop-auto":
            p.stop_auto()
            print("Автоответы отключены до нового запуска связи")
        elif op in ("reference", "worktree", "rollback", "assemble", "release"):
            return await terminal.git_action(p, op, args)
        elif op.startswith("git-"):
            return await terminal.git_task(p, op, args)
        elif op == "audit":
            print(json.dumps(p.audit(args["limit"])))
        elif op == "report":
            from codex_pair.diagnostics import report

            print(json.dumps(report(p), indent=2))
        elif op == "plan":
            await terminal.plan(p, **args)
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
        elif op == "publish":
            from codex_pair import git_hub, git_tasks
            publish = git_hub.publication if p.get(git_tasks.PREFIX + args["id"]) else changes.publication
            check(sys.stdin.isatty() and sys.stdout.isatty(), "Нужен интерактивный терминал")
            preview = publish(p, args["id"])
            print(consent.escaped(terminal.patch_view(preview)))
            prompt = ("Отправить ветку в GitHub через Git без создания PR? Введите SHA коммита "
                      if "helper" in preview else
                      "Сверить GitHub, отправить ветку и создать черновик PR при необходимости? Введите SHA коммита ")
            check(input(prompt).strip() == preview["commit"], "Публикация отменена")
            await p.verify()
            print(publish(p, args["id"], preview))
        elif op == "cancel-task":
            plan = reassignment.cancellation(p, args["id"])
            summary = reassignment.cancel_summary(plan)
            if not args["apply"]:
                print(summary)
                return
            await terminal.approve(p, "Отменить это задание?", summary)
            print(json.dumps(reassignment.cancel(p, args["id"], plan)))
        elif op == "reassign":
            check(sys.stdin.isatty() and sys.stdout.isatty(), "Нужен интерактивный терминал")
            preview = reassignment.plan(p, args["id"], args["to"])
            print(reassignment.summary(preview))
            check(input(
                "Для переназначения введите имя нового исполнителя\n"
            ).strip() == args["to"], "Переназначение отменено")
            await p.verify()
            print(json.dumps(reassignment.apply(p, args["id"], args["to"], preview)))
        elif op in ("invite", "remove"):
            return await terminal.member(p, op, args)
        elif op == "roster":
            return await team_settings.cli(p, "export", path=args["output"], current=True)
        elif op == "join":
            return await terminal.join(p, args["input"], args["owner_key"])
        elif op == "policy":
            return await terminal.policy(p, args)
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
            blender = None
            check(not args["blender_program"] or args["blender_from"], "Укажите --blender-from")
            if args["blender_from"] is not None:
                check(args["blender_from"] and not args["share_slot"], "Нужен один глава без --share-slot")
                path = args["blender_program"] or blender_process.find()
                check(path, blender_process.MISSING)
                blender = args["blender_from"], path
            await Link(p, args["auto"], share_slot=args["share_slot"], gemini_text=args["gemini_text"],
                       report_stops=args["report_stops"],epoch=args["grant_epoch"],blender=blender).run(
                internet=args["internet"],
                listen=args["listen"],
                routes=routes,
                presence=args["presence"],
            )
        else:
            result = await action(p, op, args)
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
