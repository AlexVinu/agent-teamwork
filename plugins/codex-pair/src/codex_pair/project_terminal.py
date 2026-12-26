"""Terminal front end to the same short-lived project invitations as the native panel."""

import getpass
import sys
import time
import warnings

from . import consent, governance, project_connection as net, project_dialogs as dialogs
from . import project_join as join, project_roster as roster, terminal
from .agents import DESKTOP_CLIENTS
from .files import check


def arguments(init, sub):
    init.add_argument("--title", help="Название нового проекта с отдельным ID. Укажите также --name")
    init.add_argument("--visibility", choices=roster.VISIBILITY,
                      help="all — все контакты, listed — главы и список имён, heads — только главы (по умолчанию)")
    sub.add_parser("project-id", help="Показать ID проекта для независимой сверки")
    host = sub.add_parser("project-invite", help="Открыть одноразовое приглашение в проект")
    host.add_argument("name")
    host.add_argument("--role", help="Публичное название роли")
    host.add_argument("--area", action="append", default=[])
    host.add_argument("--minutes", type=int, default=30)
    mode = host.add_mutually_exclusive_group()
    mode.add_argument("--automatic", action="store_true", help=dialogs.AUTOMATIC)
    mode.add_argument("--head", action="store_true", help="Пригласить нового главу с ручным подтверждением")
    guest = sub.add_parser("project-join", help="Проверить приглашение и вступить. Ссылка вводится скрыто")
    guest.add_argument("--expect-id", help="Сверить ID до подключения")
    guest.add_argument("--route", metavar="IP:PORT", help="Прямой адрес главы")
    for cmd in (host, guest):
        choice = cmd.add_mutually_exclusive_group(required=True)
        choice.add_argument("--listen", metavar="IP:PORT", help="Свой прямой адрес без публичных ретрансляторов")
        choice.add_argument("--internet", action="store_true", help=dialogs.INTERNET)


def interactive():
    check(sys.stdin.isatty() and sys.stdout.isatty() and sys.stderr.isatty(), "Нужен интерактивный терминал")


def identifier(p):
    check(roster.active(p.doc), "Выберите проект с отдельным ID")
    print(p.doc["project"]["id"])


async def create(p, *, owner, management, title, visibility):
    check(owner and title and management in (None, "managed"),
          "Для проекта с ID укажите --name и --title. Режим управления — managed.")
    check(not p.config.exists() and not (p.state / "team.sqlite").exists(), "Профиль уже существует")
    await p.create(owner, project_title=title, visibility=visibility or roster.HEADS)
    print(consent.display(dict(project_id=p.doc["project"]["id"], profile=p.code,
                               visibility=p.doc["project"]["visibility"])))


def transport(options):
    if options["internet"]:
        return dialogs.INTERNET
    lines = [dialogs.DIRECT, "Мой адрес · " + options["listen"]]
    if "remote" in options:
        lines.append("Адрес главы · " + options["remote"])
    return "\n".join(lines)


def display(link, expires):
    """The secret is printed once, exclusively to the user's live terminal."""
    interactive()
    print("Ссылка действует до", time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(expires)))
    print("Передайте её только приглашённому человеку. Оставьте терминал открытым. Ctrl+C отзывает ссылку.")
    print(link, flush=True)


async def decide(item):
    from .device_check import terminal as reader

    interactive()
    code = item["application"]["code"]
    print(consent.escaped(dialogs.grant_summary(item["offer"])))
    print("Заявка на вступление · " + code)
    print("Сверьте открытый ключ. Для принятия введите его последние 8 символов. Enter отклонит заявку.",
          flush=True)
    # Ongoing polls need the event loop while a human reviews the applicant.
    read = reader()
    while True:
        answer = await read()
        if answer is not None:
            return answer.lower() == code[-8:]


def result(outcome):
    print({
        "joined": "Участник подключён. " + dialogs.LIMITS,
        "unconfirmed": "Состав обновлён, подтверждение доставки не получено. Проверьте синхронизацию.",
        "declined": "Вступление отклонено.",
    }[outcome])
    return outcome


async def invite(p, *, name, role, area, minutes, head, automatic, listen, internet):
    interactive()
    options = net.network(guest=False, internet=internet, listen=listen)
    await net.preflight(p)
    grant = join.configure(p, name, role=role, areas=area, automatic=automatic, head=head, minutes=minutes)
    preview = [
        str(p.root), dialogs.grant_summary(grant, heads=governance.heads(p.doc)), transport(options),
        "Срок ссылки в минутах · " + str(minutes), dialogs.AUTOMATIC if automatic else dialogs.MANUAL,
        "Получатель увидит название проекта, условия и открытые ключи глав из подписанной истории.",
        "Новая ссылка заменит прежнее приглашение. Сверьте ID проекта по отдельному каналу.",
    ]
    await terminal.approve(p, "Открыть это одноразовое приглашение?", "\n\n".join(preview))
    try:
        return result(await net.host(p, grant, display, decide, **options))
    except (TimeoutError, net.iroh.IrohError, OSError):
        raise ValueError("Не удалось завершить приглашение. Проверьте состав и сетевой адрес.") from None


def read_link():
    interactive()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            return getpass.getpass("Вставьте одноразовую ссылку (ввод скрыт) · ").strip()
    except (EOFError, OSError, getpass.GetPassWarning):
        raise ValueError("Скрытый ввод ссылки недоступен. Откройте интерактивный терминал.") from None


async def enter(p, *, expect_id, listen, route, internet):
    interactive()
    options = net.network(guest=True, internet=internet, listen=listen, remote=route)
    check(p.provider not in DESKTOP_CLIENTS, "Для профилей чата доступно только локальное подключение")
    existing = p.config.exists()
    if existing:
        await net.preflight(p)
        check(not p.doc, "Этот профиль уже состоит в проекте")
    else:
        check(not (p.state / "team.sqlite").exists(), "Проверьте существующий профиль")
    link = read_link()
    project, channel, _ = net.parse(link, expected_id=expect_id)
    first = [
        str(p.root), p.provider, "ID проекта · " + project, "Временный адрес приглашения · " + channel,
        transport(options), "Для проверки условий по ссылке будет использован временный идентификатор.",
        "Открытый ключ профиля будет отправлен только после отдельного согласия.",
    ]
    if not existing:
        first.append("Будет создан локальный профиль. При отказе от вступления он останется пустым.")
    print(consent.escaped("\n\n".join(first)))
    check(input("Проверить приглашение по этому адресу? [yes/N] ").strip() == "yes", "Отменено")
    if not existing:
        await p.create()
    try:
        preview = await net.preview(p, link, expected_id=expect_id, **options)
        offer = preview["offer"]
        info = [
            "ID проекта совпадает с указанным." if expect_id else "Сверьте ID проекта с главой по другому каналу.",
            preview["root"], "Мой открытый ключ · " + preview["local"],
            dialogs.grant_summary(offer), dialogs.AUTOMATIC if offer["automatic"] else dialogs.MANUAL,
            transport(options),
        ]
        await terminal.approve(p, "Передать подписанную заявку и вступить в проект?", "\n\n".join(info))
        return result(await net.enroll(p, link, preview,
                                      lambda: print("Ожидается решение главы.", flush=True), **options))
    except (TimeoutError, net.iroh.IrohError, OSError):
        raise ValueError(net.OFFLINE) from None
