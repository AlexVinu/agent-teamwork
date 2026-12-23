"""Short, explicitly paired device tests. No remote commands or installation."""

import asyncio
import hashlib
import json
import os
import re
import secrets
import shutil
import sys
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

import iroh

from . import (
    __version__,
    account,
    code_trial,
    codex_profile,
    maintenance,
    synchronization,
    vault,
)
from .agents import Agent
from .files import CODE, check
from .link import ALPN, Link, address
from .membership import encode, validate
from .native import private
from .store import STOP_REASONS, Project

PAIRING = b"agent-teamwork/check/1"
HELLO = "check-attachment"
RECEIPT = "attachment-confirmed"
INPUT = "sum.txt"
CONTENT = "12 + 19"
CASES = (
    ("Calculate the sum in sum.txt. Reply with the integer alone.", "31"),
    (
        "Python: def total(a, b): return a - b. To fix addition, which operator replaces the minus sign? Reply with that one symbol only.",
        "+",
    ),
    ("Каким будет результат Python: len(set('ёжёжА'))? Ответь только числом.", "3"),
)
# Separate test traffic never enters the model's task queue.
PROBES = (
    "Проверка связи · ёж 🦔 · 日本語",
    'line 1\n"line 2"\nline 3',
    '{"case":"only text","items":[1,2,3]}',
    "0123456789ABCDEF" * 512,
    "synthetic message: do not delegate",
)
WAKE = "check-after-reconnect"
CHECKED = "checks-confirmed"
RESUMED = "reconnect-confirmed"
UPDATE = re.compile(r"update ([0-9a-f]{40})")
HOST = {"name": "host", "role": "owner", "manager": None, "areas": []}
TYPES = ["message", "task", "answer"]
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[a-z]+\.[0-9]+)?")


def member(owner):
    return {"name": "guest", "role": "worker", "manager": owner, "areas": ["qa"]}


def build():
    """Compare normalized program sources, independent of OS, folder and account."""
    folder = Path(__file__).resolve().parent
    digest = hashlib.sha256()
    for path in [folder.parents[1] / "main.py", *sorted(folder.glob("*.py"))]:
        check(not path.is_symlink() and path.is_file(), "Проверьте установку")
        digest.update(encode([path.name, path.read_text(encoding="utf-8")]))
    return {"version": __version__, "source": digest.hexdigest()}


def check_build(value):
    check(
        isinstance(value, dict)
        and set(value) == {"version", "source"}
        and isinstance(value["version"], str)
        and len(value["version"]) <= 50
        and VERSION.fullmatch(value["version"])
        and isinstance(value["source"], str)
        and CODE.fullmatch(value["source"]),
        "Неизвестная версия",
    )


def peer_key(value, own=None):
    check(
        isinstance(value, str) and CODE.fullmatch(value) and value != own,
        "Нужен открытый идентификатор другого устройства",
    )
    iroh.EndpointId.from_bytes(bytes.fromhex(value))
    return value


class CheckProject(Project):
    """Use normal project checks plus a fixed, bidirectional test vocabulary."""

    code_limit = 0
    code_requested = False
    code_choice = None

    def adopt(self, doc, owner, **kwargs):
        if self.doc.get("revision") == 2:
            check(doc == self.doc, "Состав тестовой пары зафиксирован")
        super().adopt(doc, owner, **kwargs)

    def authorize(self, sender, target, d):
        super().authorize(sender, target, d)
        keys = {"project", "id", "sender", "to", "kind", "text"}
        owner = self.doc["owner"]
        text = d["text"]
        if d["kind"] == "task":
            check(
                sender == owner and d.get("area") == "qa", "Только тестовые поручения"
            )
            index = next(
                (i for i, (prompt, _) in enumerate(CASES) if text == prompt), -1
            )
            if index < 0:
                check(
                    self.same_build
                    and self.code_limit
                    and code_trial.index(text) < self.code_limit
                    and set(d) == keys | {"area"},
                    "Нет согласия на тест с кодом",
                )
                return
            check(0 <= index < self.limit, "Недоступный тест")
            check(
                set(d) == keys | {"area"} | ({"file"} if index == 0 else set()),
                "Неверные поля проверки",
            )
            if index == 0:
                # The sender checks grants with empty content before opening the file.
                check(
                    d["file"] == {"name": INPUT, "content": CONTENT}
                    or (
                        sender == self.code
                        and d["file"] == {"name": INPUT, "content": ""}
                    ),
                    "Доступно только тестовое вложение",
                )
        elif d["kind"] == "answer":
            parent = self.read(d["parent"])["text"]
            basic = parent in dict(CASES)
            check(
                target == owner
                and set(d) <= keys | {"parent", "outcome"}
                and (
                    "outcome" in d
                    or (basic and text in ("correct", "incorrect"))
                    or (
                        not basic
                        and code_trial.validate(code_trial.index(parent), text)
                    )
                    or (sender == self.code and text in STOP_REASONS.values())
                ),
                "Только итог проверки",
            )
        elif d["kind"] == "message" and text in (
            code_trial.OFFER,
            code_trial.DECLINE,
            *code_trial.ACCEPT.values(),
        ):
            check(
                self.same_build
                and self.limit > 0
                and set(d) == keys
                and (sender == owner) == (text == code_trial.OFFER),
                "Недоступное предложение",
            )
        elif d["kind"] == "message" and text == HELLO:
            check(
                self.same_build
                and sender == owner
                and set(d) == keys | {"file"}
                and d["file"]["name"] == INPUT
                and (
                    d["file"]["content"] == CONTENT
                    or (sender == self.code and not d["file"]["content"])
                ),
                "Неверное тестовое вложение",
            )
        elif d["kind"] == "message" and text in (*PROBES, WAKE):
            check(
                self.same_build and sender == owner and set(d) == keys,
                "Неверная проверка",
            )
        elif d["kind"] == "message" and text in (RECEIPT, CHECKED, RESUMED):
            check(
                self.same_build and target == owner and set(d) == keys,
                "Неверная квитанция",
            )
        else:
            check(
                d["kind"] == "message"
                and set(d) == keys
                and sender == owner
                and (UPDATE.fullmatch(text) or text == "finish"),
                "Неизвестное уведомление",
            )

    def require_next_stage(self, prompt):
        """A review must refer to the mutation actually returned by this guest."""
        check(prompt not in dict(CASES), "Первый этап завершён")
        stage = code_trial.index(prompt)
        check(stage < self.code_limit, "Нет согласия на тест с кодом")
        prior = []
        for raw, reply in self.db.execute(
            "SELECT task.data,answer.data FROM q AS task LEFT JOIN q AS answer "
            "ON answer.parent=task.id AND answer.kind='answer' AND answer.side='out' "
            "WHERE task.kind='task' AND task.side='in' ORDER BY task.rowid"
        ):
            previous = json.loads(raw)["text"]
            if previous in dict(CASES):
                continue
            check(reply is not None, "Ждите ответа на предыдущую задачу")
            result = json.loads(reply)
            check("outcome" not in result, "Предыдущая задача остановлена")
            prior.append((code_trial.index(previous), result["text"]))
        check([n for n, _ in prior] == list(range(stage)), "Неверный порядок тестов")
        if stage == 2:
            text = prior[-1][1]
            check(text != code_trial.INVALID, "Нет примера для проверки")
            fault = code_trial.parse(1, text)["condition"]
            check(prompt == code_trial.review(fault), "Другой пример для проверки")

    def receive(self, peer, d, *, expected=None):
        fresh = not self.db.execute("SELECT 1 FROM q WHERE id=?", (d["id"],)).fetchone()
        if (
            fresh
            and d["kind"] == "message"
            and d.get("text") in (code_trial.DECLINE, *code_trial.ACCEPT.values())
        ):
            check(
                self.code_requested and not self.code_choice,
                "Нет открытого предложения",
            )
        if fresh and d["kind"] == "task" and self.code_limit:
            self.require_next_stage(d["text"])
        if d["kind"] in ("message", "task"):
            previous = self.db.execute(
                "SELECT id,data FROM q WHERE kind=? AND side='in' AND id<>?",
                (d["kind"], d["id"]),
            ).fetchall()
            check(
                (d.get("text") == "finish" or len(previous) < 24)
                and not any(
                    json.loads(row[1])["text"] == d["text"] for row in previous
                ),
                "Повторное поручение",
            )
        super().receive(peer, d, expected=expected)
        if (
            fresh
            and d["kind"] == "message"
            and d["text"] in (code_trial.DECLINE, *code_trial.ACCEPT.values())
        ):
            self.code_choice = d["text"]

    def auto_answer(self, item, answer, *, epoch=None):
        # Even unexpected output from a real provider never crosses the network.
        expected = dict(CASES).get(item["text"])
        if expected is not None:
            result = "correct" if answer.strip() == expected else "incorrect"
        else:
            result = code_trial.sanitize(code_trial.index(item["text"]), answer)
        return super().auto_answer(item, result, epoch=epoch)

    def assign(self, index):
        check(type(index) is int and 0 <= index < self.limit, "Лимит теста")
        task = {"to": "guest", "area": "qa", "text": CASES[index][0]}
        if index == 0:
            task["file"] = INPUT
        return self.distribute([task])[0]["id"]

    def invite(self, peer, attempts):
        peer_key(peer, self.code)
        check(
            self.doc["revision"] == 1 and self.doc["owner"] == self.code,
            "Повторное приглашение",
        )
        check(type(attempts) is int and 0 <= attempts <= len(CASES), "Лимит теста")
        self.edit(peer, member(self.code))
        self.limit = attempts
        self.same_build = True
        (self.root / INPUT).write_text(CONTENT, encoding="utf-8")
        self.configure(TYPES, [], [], peers=["guest"], shares=[(INPUT, "guest")])
        return {"roster": self.doc, "build": build(), "attempts": attempts}

    def join(self, owner, offer, attempts):
        check(
            isinstance(offer, dict) and set(offer) == {"roster", "build", "attempts"},
            "Неизвестное предложение",
        )
        peer_key(owner, self.code)
        check_build(offer["build"])
        doc = offer["roster"]
        check(
            validate(doc, owner) == {owner: HOST, self.code: member(owner)}
            and doc["revision"] == 2,
            "Состав или права отличаются от согласованных",
        )
        check(
            type(offer["attempts"]) is int
            and 0 <= offer["attempts"] <= len(CASES)
            and type(attempts) is int
            and 0 <= attempts <= len(CASES),
            "Лимит теста",
        )
        actual = build()
        self.same_build = actual == offer["build"]
        self.limit = min(offer["attempts"], attempts) if self.same_build else 0
        self.adopt(doc, owner)
        self.configure(
            TYPES if self.limit else ["message"],
            [],
            ["host"] if self.limit else [],
            peers=["host"],
            accept_from=["host"] if self.same_build else [],
            daily=self.limit,
            per_sender=self.limit,
            repeats=1,
        )
        return {"build": actual, "attempts": self.limit}


@asynccontextmanager
async def temporary_project(*, host, agent=None):
    """Only our newly created project's key is eligible for cleanup."""
    with tempfile.TemporaryDirectory(prefix="teamwork-check-") as raw:
        folder = Path(raw)
        work = folder / "sample"
        work.mkdir(mode=0o700)
        p = CheckProject(work, folder / "state", agent=agent)
        try:
            await p.create("host" if host else None)
            yield p
        finally:
            if p.db:
                p.db.close()
            profile = getattr(p, "profile", {})
            if ref := profile.get("key_ref"):
                vault.access("delete_password", "project", ref)
                check(
                    vault.access("get_password", "project", ref) is None,
                    "Проверьте удаление временного ключа",
                )


async def endpoint(p, listen=None):
    options = {"secret_key": p.key.to_bytes(), "alpns": [PAIRING, ALPN]}
    if listen:
        bind = address(listen)
        check(bind.startswith("127.0.0.1:"), "Локальный тест только на loopback")
        options.update(
            preset=iroh.preset_minimal(),
            bind_addr=bind,
            relay_mode=iroh.RelayMode.disabled(),
        )
    else:
        options.update(preset=iroh.preset_n0())
    return await iroh.Endpoint.bind(iroh.EndpointOptions(**options))


async def offer_project(ep, p, peer, attempts, route=None):
    """The host connects only to a key the local operator has supplied."""
    offer = p.invite(peer, attempts)
    destination = iroh.EndpointAddr(
        iroh.EndpointId.from_bytes(bytes.fromhex(peer)),
        None,
        [] if route is None else [address(route)],
    )
    while True:
        maintenance.ready()
        try:
            async with asyncio.timeout(35):
                conn = await ep.connect(destination, PAIRING)
            break
        except (iroh.IrohError, TimeoutError):
            await asyncio.sleep(2)
    try:
        check(
            conn.alpn() == PAIRING and conn.remote_id().to_bytes().hex() == peer,
            "Идентификатор не совпадает",
        )
        await p.verify()
        async with asyncio.timeout(60):
            stream = await conn.open_bi()
            await synchronization.write(stream, encode(offer))
            response = synchronization.decode(await stream.recv().read_to_end(512))
        check(
            set(response) == {"build", "attempts"}
            and type(response["attempts"]) is int
            and 0 <= response["attempts"] <= attempts,
            "Неожиданный лимит",
        )
        check_build(response["build"])
        p.same_build = response["build"] == offer["build"]
        p.limit = response["attempts"] if p.same_build else 0
        return response["build"]
    finally:
        conn.close(0, b"done")


async def accept_project(ep, p, owner, attempts):
    while incoming := await ep.accept_next():
        maintenance.ready()
        conn = None
        try:
            try:
                async with asyncio.timeout(8):
                    conn = await (await incoming.accept()).connect()
            except (TimeoutError, iroh.IrohError):
                continue
            if conn.alpn() != PAIRING or conn.remote_id().to_bytes().hex() != owner:
                continue
            async with asyncio.timeout(60):
                await p.verify()
                stream = await conn.accept_bi()
                offer = synchronization.decode(await stream.recv().read_to_end(4096))
                reply = p.join(owner, offer, attempts)
                writer = stream.send()
                await writer.write_all(encode(reply))
                await writer.finish()
                await writer.stopped()
                return offer["build"]
        finally:
            if conn:
                conn.close(0, b"done")
    raise ValueError("Связь закрыта")


class PairedLink(Link):
    async def bind(self):
        if self.initial:
            ep, self.initial = self.initial, None
            return ep
        return await super().bind()


@asynccontextmanager
async def online(ep, p, peer, *, listen=None, route=None):
    """After authenticated pairing, use the standard worker, queue and iroh protocol."""
    count = p.limit if p.doc["owner"] == peer else 0
    link = PairedLink(p, count, report_stops=bool(count))
    link.initial = ep
    await link.start(
        internet=listen is None,
        listen=listen,
        routes={peer: route} if listen else {},
        presence=True,
    )
    try:
        async with asyncio.TaskGroup() as group:
            tasks = [
                group.create_task(fn())
                for fn in (link.listen, link.outgoing, link.health, link.monitor)
            ]

            def start_worker():
                link.session_worker = group.create_task(link.worker())
                tasks.append(link.session_worker)

            link.start_worker = start_worker
            start_worker()
            try:
                yield link
            finally:
                for task in tasks:
                    task.cancel()
    finally:
        await link.close()


def messages(p):
    rows = p.db.execute(
        "SELECT id,data FROM q WHERE kind='message' AND side='in' ORDER BY rowid"
    )
    return [(key, p.visible(json.loads(raw))["text"]) for key, raw in rows]


def notify(p, text):
    name = "guest" if p.code == p.doc["owner"] else "host"
    return p.send("message", text, to=name, file=INPUT if text == HELLO else None)[0][
        "id"
    ]


def denied_file(p):
    (p.root / "excluded.txt").write_text("private fixture", encoding="utf-8")
    try:
        p.send("message", HELLO, to="guest", file="excluded.txt")
    except ValueError:
        return
    raise ValueError("Нарушена изоляция тестовых файлов")


async def confirm_delivery(p, key):
    # A single relay delivery may take up to 100 s. Never outlive run()'s deadline.
    async with asyncio.timeout(110):
        while True:
            status = p.db.execute("SELECT status FROM q WHERE id=?", (key,)).fetchone()[
                0
            ]
            maintenance.ready()
            if status == "delivered":
                return
            check(status == "queued", "Уведомление отклонено")
            await asyncio.sleep(0.2)


def review_samples(p):
    """Check exact delivery and invalid variants locally. No new model jobs."""
    packets = {text: key for key, text in messages(p)}
    check(
        HELLO in packets and all(t in packets for t in PROBES),
        "Не все примеры получены",
    )
    check(not p.auto_usage()["used"], "Сообщение запустило модель")
    sample = p.read(packets[HELLO])
    check(
        sample["file"] == {"name": INPUT, "content": CONTENT},
        "Содержимое файла изменено",
    )
    for changes in (
        {"to": sample["sender"]},
        {"text": "unexpected"},
        {"file": {"name": "denied.txt", "content": CONTENT}},
        {"file": {"name": INPUT, "content": "other"}},
        {"group": True},
        {"tool": "none"},
        {"kind": "task"},
    ):
        try:
            p.authorize(sample["sender"], p.code, dict(sample, **changes))
        except ValueError:
            continue
        raise ValueError("Принята изменённая проверка")
    # Same ID, same bytes is a retry, but a second ID cannot reissue a sample.
    check(sum(text == HELLO for _, text in messages(p)) == 1, "Дубликат вложения")
    try:
        p.receive(
            sample["sender"],
            dict(sample, id="0" * 32 if sample["id"] != "0" * 32 else "1" * 32),
        )
    except ValueError:
        return
    raise ValueError("Принят дубликат с новым номером")


async def guest_session(p, log, *, link=None, read=None):
    seen = set()
    offered = None
    used = 0
    while True:
        maintenance.ready()
        for key, text in messages(p):
            if key in seen:
                continue
            seen.add(key)
            if text == code_trial.OFFER:
                if (
                    not link
                    or not read
                    or p.code_requested
                    or p.auto_usage()["used"] != p.limit
                ):
                    notify(p, code_trial.DECLINE)
                    continue
                p.code_requested = True
                offered = asyncio.get_running_loop().time()
                log(code_trial.notice())
            elif text == HELLO:
                notify(p, RECEIPT)
                log(
                    "Получен только разрешённый пример sum.txt. Отправлено подтверждение."
                )
            elif text in PROBES:
                probes = {key for key, body in messages(p) if body in PROBES}
                if len(probes) == len(PROBES) and probes <= seen:
                    review_samples(p)
                    notify(p, CHECKED)
                    log(
                        "Примеры получены. Изменённые пакеты отклонены. Попытки Codex не использованы."
                    )
            elif text == WAKE:
                check(
                    any(
                        body == CHECKED
                        for (body,) in p.db.execute(
                            "SELECT json_extract(CAST(data AS TEXT),'$.text') FROM q WHERE side='out' AND kind='message'"
                        )
                    ),
                    "Нет проверки примеров",
                )
                notify(p, RESUMED)
                log("Получено сообщение после восстановления связи.")
            elif text == "finish":
                log("Владелец завершил проверку.")
                # Allow the peer to receive the transport acknowledgement.
                await asyncio.sleep(0.6)
                return
            elif match := UPDATE.fullmatch(text):
                log(
                    "Предложено обновление. Сначала остановите тест и проверьте сборку. "
                    "Программа ничего не загрузит и не установит без вас.\n"
                    "https://github.com/AlexVinu/agent-teamwork/commit/"
                    + match.group(1)
                )
        if offered is not None:
            decision = await read()
            if asyncio.get_running_loop().time() - offered > 180:
                decision = "no"
            if decision is not None:
                offered = None
                n = next((i for i in code_trial.ACCEPT if decision == f"yes {i}"), 0)
                if n:
                    await grant_code(p, link, n)
                    notify(p, code_trial.ACCEPT[n])
                    log(f"Подтверждено дополнительных задач · {n}")
                else:
                    notify(p, code_trial.DECLINE)
                    log("Предложение отклонено.")
        count = p.auto_usage()["used"]
        if used != count:
            log(f"Попыток Codex · {count} из {p.limit + p.code_limit}")
            used = count
        await asyncio.sleep(0.3)


async def check_transport(p, link, sample_id, log):
    """Resend an acknowledged packet and let the normal reconnect loop rebind."""
    await confirm_delivery(p, sample_id)
    check(p.change(sample_id, "delivered", "queued"), "Повтор не подготовлен")
    await confirm_delivery(p, sample_id)
    log("Повторная доставка с тем же ID подтверждена.")
    with p.transaction():
        keys = [notify(p, text) for text in PROBES]
    async with asyncio.timeout(150):
        while not any(text == CHECKED for _, text in messages(p)):
            maintenance.ready()
            await asyncio.sleep(0.2)
        for key in keys:
            await confirm_delivery(p, key)
    log(
        "Проверены серия сообщений, Unicode, переносы, JSON, 8 КиБ, фильтры, дубли и отсутствие запуска модели."
    )
    check(
        link.endpoint is not None and not link.endpoint.is_closed(),
        "Соединение прервано",
    )
    # Keep no reference to a closed endpoint during rebind. Queue the sample
    # immediately even if the native close finishes after the new endpoint binds.
    await link.endpoint.close()
    async with asyncio.timeout(150):
        while not link.reconnecting and (
            link.endpoint is None or link.endpoint.is_closed()
        ):
            await asyncio.sleep(0.02)
        key = notify(p, WAKE)
        check(
            p.db.execute("SELECT status FROM q WHERE id=?", (key,)).fetchone()
            == ("queued",),
            "Задание не в очереди",
        )
        log("Локальная точка связи перезапускается. Сообщение сохранено в очереди.")
        while not any(text == RESUMED for _, text in messages(p)):
            maintenance.ready()
            await asyncio.sleep(0.2)
        await confirm_delivery(p, key)
        check(
            link.endpoint is not None
            and not link.endpoint.is_closed()
            and not link.reconnecting,
            "Связь не перезапущена",
        )
    check(sum(text == RECEIPT for _, text in messages(p)) == 1, "Повторная квитанция")
    log(
        "Связь восстановлена, очередь доставлена, повторной квитанции нет. Маршрут · "
        + link.last
    )


def task_timings(p):
    """Report only ordinals, receipt counts and elapsed whole seconds."""
    rows = p.db.execute(
        """SELECT COUNT(DISTINCT r.id),
                  MIN(CASE WHEN a.event='queued' THEN a.ts END),
                  MAX(CASE WHEN a.event IN ('answered','rejected') THEN a.ts END)
           FROM q AS t
           LEFT JOIN audit AS a ON a.item=t.id
           LEFT JOIN q AS r ON r.parent=t.id AND r.side='in' AND r.kind='answer'
           WHERE t.side='out' AND t.kind='task'
           GROUP BY t.rowid ORDER BY t.rowid"""
    )
    for n, (answers, start, end) in enumerate(rows, 1):
        elapsed = (
            end - start
            if answers and start is not None and end is not None and end >= start
            else None
        )
        yield n, answers, elapsed


async def host_session(p, link, read, log):
    try:
        await host_commands(p, link, read, log)
    finally:
        for index, count, seconds in task_timings(p):
            elapsed = "—" if seconds is None else f"{seconds} с"
            log(f"Задание {index} · ответов {count} · от очереди до ответа {elapsed}")


async def host_commands(p, link, read, log):
    confirmed = False
    if p.same_build:
        denied_file(p)
        log("Запрещённое вложение осталось на устройстве.")
        sample_id = notify(p, HELLO)
    log(
        "Команды · suite для серии, test для одной задачи, code для предложения ревью, update <SHA> для запроса обновления, stop для выхода."
    )
    pending = None
    suite = False
    checked = False
    index = 0
    notices = {}
    while True:
        maintenance.ready()
        if not confirmed and any(text == RECEIPT for _, text in messages(p)):
            confirmed = True
            log("Тестовый файл подтверждён. Маршрут · " + link.last)
        if pending:
            report = await p.collect(pending, 0)
            if report["status"] != "pending":
                part = report["parts"][0]
                result = part.get("reason", part.get("text", "stopped"))
                check(
                    result
                    in ("correct", "incorrect", "limit", "unavailable", "stopped"),
                    "Неожиданный итог",
                )
                log(f"Тест {index} · {result}. Маршрут · {link.last}")
                pending = None
        for key in list(notices):
            row = p.db.execute("SELECT status FROM q WHERE id=?", (key,)).fetchone()
            if row and row[0] in ("rejected", "delivered"):
                log("Запрос обновления · " + row[0])
                del notices[key]
        if suite and not pending and index >= p.limit:
            log(f"Серия завершена. Отправлено тестовых заданий · {index}.")
            suite = False
        cmd = "test" if suite and not pending else await read()
        if cmd is None:
            continue
        if cmd == "stop":
            await confirm_delivery(p, notify(p, "finish"))
            return
        if cmd == "code":
            if (
                not confirmed
                or pending
                or index != p.limit
                or not p.limit
                or p.code_requested
            ):
                log("Предложение доступно один раз после первой серии заданий.")
                continue
            if await code_session(p, read, log):
                await confirm_delivery(p, notify(p, "finish"))
                return
        elif cmd == "suite":
            if not confirmed or checked or pending or index:
                log(
                    "Серию можно запустить один раз после квитанции и до первого задания."
                )
                continue
            checked = True
            await check_transport(p, link, sample_id, log)
            suite = True
        elif UPDATE.fullmatch(cmd):
            notices[notify(p, cmd)] = True
        elif cmd == "test":
            if not confirmed or index >= p.limit or pending:
                log(
                    "Нужны совпадающие версии, подтверждение файла и свободная попытка."
                )
                continue
            pending = p.assign(index)
            index += 1
            log(f"Отправлено тестовое задание {index} из {p.limit}.")
        else:
            log("Доступны только suite, test, code, update <SHA> и stop.")


def terminal():
    """Poll an interactive terminal without leaving an input thread at shutdown."""
    line = []

    async def read():
        await asyncio.sleep(0.2)
        if sys.platform != "win32":
            import select

            if select.select([sys.stdin], [], [], 0)[0]:
                value = sys.stdin.readline(128)
                return value.strip() if value else "stop"
            return None
        import msvcrt

        while msvcrt.kbhit():
            char = msvcrt.getwch()
            if char in ("\r", "\n"):
                print()
                value = "".join(line)
                line.clear()
                return value.strip()
            if char in ("\x00", "\xe0"):
                msvcrt.getwch()
            elif char == "\b" and line:
                line.pop()
                print("\b \b", end="", flush=True)
            elif char.isprintable() and len(line) < 120:
                line.append(char)
                print(char, end="", flush=True)
        return None

    return read


async def wait_peer(p, read, log=print):
    while True:
        maintenance.ready()
        value = await read()
        if value is None:
            continue
        if value == "stop":
            return None
        try:
            return peer_key(value, p.code)
        except (ValueError, iroh.IrohError):
            log(
                "Скопируйте открытый ID второго устройства целиком или введите stop. Ваш ID не изменился."
            )


class GuestAgent(Agent):
    """No registration, device credentials or changes to the installed profile."""

    def __init__(self, base, login):
        self.provider = "codex"
        self.model = None
        self.base = self.home = base
        self._email = login


def guest_folder(tag):
    check(
        isinstance(tag, str) and re.fullmatch(r"[a-f0-9]{24}", tag),
        "Укажите номер временного входа",
    )
    return Path(tempfile.gettempdir()).resolve() / ("teamwork-guest-" + tag)


def check_guest_folder(base):
    marker = base / "device-check"
    check(
        base.is_dir()
        and private(base)
        and base.resolve(strict=True) == base
        and (not hasattr(os, "getuid") or base.stat().st_uid == os.getuid())
        and marker.is_file()
        and private(marker)
        and marker.stat().st_nlink == 1
        and marker.stat().st_size == 0
        and all(
            p.name in ("device-check", "codex-auto", "generation")
            for p in base.iterdir()
        ),
        "Не найден защищённый каталог временного входа",
    )
    return [(s.st_dev, s.st_ino) for s in (base.stat(), marker.stat())]


async def retry_logout(tag):
    """Retry only a previously failed guest logout under the original CODEX_HOME."""
    base = guest_folder(tag)
    before = check_guest_folder(base)
    check(codex_profile.enabled(base), "Временный вход не найден")
    check(sys.stdin.isatty() and sys.stdout.isatty(), "Нужен интерактивный терминал")
    print(
        "Повторить выход только из гостевого профиля Codex и удалить его временную папку",
        tag,
    )
    check(input("Подтвердите номер входа · ").strip() == tag, "Отменено")
    check(check_guest_folder(base) == before, "Папка изменилась")
    await codex_profile.manage(base, login=False)
    check(check_guest_folder(base) == before, "Папка изменилась")
    shutil.rmtree(base)
    print("Выход из гостевого профиля подтверждён.")


@asynccontextmanager
async def trial_login(enabled):
    if not enabled:
        yield None
        return
    check(
        input(
            codex_profile.LOGIN
            + " При выходе временный вход будет закрыт. Если выход не подтвердится, "
            "защищённая папка останется для повторного выхода. [yes/N] "
        ).strip()
        == "yes",
        "Вход отменён",
    )
    login = await account.codex_login()
    tag = secrets.token_hex(12)
    base = guest_folder(tag)
    base.mkdir(mode=0o700)
    keep = False
    stage = "Вход в отдельный профиль Codex не завершён."
    try:
        (base / "device-check").touch(mode=0o600, exist_ok=False)
        agent = GuestAgent(base, login)
        await codex_profile.manage(base, login=True, agent=agent)
        stage = "Не пройдена проверка профиля Codex."
        await codex_profile.preflight(agent)
        stage = "Завершение гостевого теста."
        yield agent
    finally:
        try:
            if codex_profile.enabled(base):
                keep = True
                try:
                    await codex_profile.manage(base, login=False)
                except (OSError, ValueError, RuntimeError, TimeoutError):
                    # Only fixed local diagnostics. No provider output, URL, account or credential.
                    raise ValueError(
                        f"{stage} Выход не подтверждён. На этом устройстве выполните pair guest-logout {tag}"
                    ) from None
                keep = False
        finally:
            if not keep:
                shutil.rmtree(base)


async def run(host_key, minutes, attempts):
    check(sys.stdin.isatty() and sys.stdout.isatty(), "Нужен интерактивный терминал")
    check(1 <= minutes <= 60 and 0 <= attempts <= len(CASES), "Проверьте время и лимит")
    host = host_key is None

    def log(text):
        print(text, flush=True)

    log(
        f"Временная проверка Agent Teamwork · до {minutes} мин. Остановка Ctrl+C.\n"
        "Вход проверит Codex CLI. Временный ключ хранится в системном хранилище. "
        "Службы iroh/n0 увидят сетевой адрес и открытый идентификатор. "
        "Второе устройство получит номер версии, отпечаток программы и открытый идентификатор.\n"
        "Только тестовый проект, одно вложение sum.txt с выражением 12 + 19, "
        "фиксированные сообщения, результаты проверки и предложения обновления. "
        "Серия проверит повторы, права, передачу текста и восстановление связи. "
        "Установка по сети запрещена."
    )
    if host:
        log(
            "Ваш Codex не запускает модель. Подтвердите ключ второго устройства отдельно."
        )
    else:
        peer_key(host_key)
        log(
            "Проект неравноправный. Глава host может выдавать только фиксированные задачи. "
            "Ваш агент guest — исполнитель qa. Состав и права пары нельзя менять.\n"
            "Открытый ключ главы для сверки\n" + host_key
        )
        if attempts:
            log(
                f"Разрешаете до {attempts} обращений к OpenAI через подписку вашего Codex? "
                "Будут переданы инструкция, тестовые выражения и пример sum.txt. "
                "Возможен расход лимита. Второй участник получит только итог проверки."
            )
            for text, _ in CASES[:attempts]:
                log("· " + text)
            log(
                "После первой серии возможно отдельное предложение ревью кода. Без вашего нового согласия дополнительных задач не будет."
            )
        else:
            log("Задачи моделей отключены.")
    check(input("Для согласия введите yes · ").strip() == "yes", "Проверка отменена")
    async with (
        trial_login(not host and attempts > 0) as agent,
        temporary_project(host=host, agent=agent) as p,
    ):
        log("Ваш временный открытый идентификатор для второго устройства\n" + p.code)

        async def interact():
            read = terminal()
            if host:
                log(
                    "Вставьте открытый идентификатор второго устройства или введите stop для выхода."
                )
                peer = await wait_peer(p, read, log)
                if peer is None:
                    return
            else:
                peer = peer_key(host_key, p.code)
            maintenance.ready()
            ep = await endpoint(p)
            try:
                log("Ожидание подтверждения пары…")
                if host:
                    other = await offer_project(ep, p, peer, attempts)
                else:
                    other = await accept_project(ep, p, peer, attempts)
                log(
                    "Версия собеседника · "
                    + other["version"]
                    + " · "
                    + other["source"][:12]
                )
                log(
                    f"Доступно тестовых заданий · {p.limit}"
                    if p.same_build
                    else "Программы различаются. Доступны только запрос обновления и остановка."
                )
                async with online(ep, p, peer) as link:
                    if host:
                        await host_session(p, link, read, log)
                    else:
                        await guest_session(p, log, link=link, read=read)
            finally:
                if not ep.is_closed():
                    await ep.close()

        try:
            async with asyncio.timeout(minutes * 60), asyncio.TaskGroup() as group:
                watch = group.create_task(maintenance.watch())
                try:
                    await interact()
                finally:
                    watch.cancel()
        except TimeoutError:
            log("Время проверки или ожидания ответа истекло.")
    log("Связь закрыта. Временный проект и его ключ удалены.")


async def grant_code(p, link, count):
    """Called only from the local terminal. A network message cannot grant this."""
    check(
        p.code != p.doc["owner"]
        and link.p is p
        and p.same_build
        and p.code_requested
        and not p.code_limit
        and p.limit > 0
        and type(count) is int
        and count in code_trial.ACCEPT
        and p.auto_usage()["used"] == p.limit
        and not link.generating
        and link.left == 0
        and link.epoch == p.grant_epoch()
        and not p.paused(),
        "Завершите предыдущую серию",
    )
    await link.verify()
    check(link.epoch == p.grant_epoch() and not p.paused(), "Права изменились")
    # Retire the completed worker and all of its remaining stop notifications.
    previous = link.session_worker
    previous.cancel()
    await asyncio.gather(previous, return_exceptions=True)
    check(
        link.epoch == p.grant_epoch() and not link.generating and not p.paused(),
        "Права изменились",
    )
    p.configure(
        TYPES,
        [],
        ["host"],
        peers=["host"],
        daily=p.limit + count,
        per_sender=p.limit + count,
        repeats=1,
        accept_from=["host"],
    )
    link.epoch = p.grant_epoch()
    link.left = count
    link.reports = count
    await link.check_generation()
    p.code_limit = count
    link.start_worker()


async def code_session(p, read, log):
    """Invite, await the remote person's decision, then submit only the approved prefix."""
    check(
        p.doc["owner"] == p.code and p.same_build and p.limit and not p.code_requested,
        "Предложение уже использовано",
    )
    p.code_requested = True
    proposal = notify(p, code_trial.OFFER)
    log("Предложение отправлено. Ждём решение владельца второго устройства.")
    async with asyncio.timeout(240):
        while not p.code_choice:
            if await read() == "stop":
                return True
            check(
                p.db.execute("SELECT status FROM q WHERE id=?", (proposal,)).fetchone()
                != ("rejected",),
                "Предложение не принято",
            )
            await asyncio.sleep(0.2)
    if p.code_choice == code_trial.DECLINE:
        log("Нет согласия гостя. Задачи с кодом не отправлены.")
        return False
    count = next(
        n for n, answer in code_trial.ACCEPT.items() if answer == p.code_choice
    )
    p.code_limit = count
    log(f"Получено согласие на задания с кодом · {count}.")
    fault = None
    for stage in range(count):
        if stage == 2 and fault is None:
            log("Нет проверяемой правки от гостя. Ревью пропущено.")
            break
        prompt = (
            [code_trial.FIX, code_trial.MUTATE][stage]
            if stage < 2
            else code_trial.review(fault)
        )
        key = p.distribute([{"to": "guest", "area": "qa", "text": prompt}])[0]["id"]
        log(f"Задание с кодом {stage + 1} из {count} в очереди.")
        async with asyncio.timeout(360):
            while (result := await p.collect(key, 0))["status"] == "pending":
                if await read() == "stop":
                    return True
                await asyncio.sleep(0.2)
        part = result["parts"][0]
        if part.get("reason") or not part.get("answer"):
            log("Ответ недоступен. Серия остановлена.")
            break
        answer = p.visible(p.read(part["answer"]))["text"]
        log(code_trial.report(prompt, answer))
        if stage == 1 and answer != code_trial.INVALID:
            fault = code_trial.parse(stage, answer)["condition"]
    log("Проверка кода завершена.")
    return False
