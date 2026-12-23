"""Mac guest for an already active chat. Only use beside a reviewed plugin checkout."""

import asyncio
import os
import secrets
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/codex-pair/src"))

from codex_pair import code_trial, maintenance, submission
from codex_pair import device_check as trial
from codex_pair.agents import binding
from codex_pair.files import check

# All variables are argv data, never AppleScript source. No app control.
DIALOG = """
on run argv
    set options to {"Не участвовать", "1 задание", "2 задания", "3 задания"}
    if (item 2 of argv) is "transport" then set end of options to "0 · Только связь"
    with timeout of 150 seconds
        try
            set selectionResult to choose from list options with title "Agent Teamwork" with prompt (item 1 of argv) default items {"Не участвовать"} OK button name "Подтвердить" cancel button name "Отказ" without multiple selections allowed and empty selection allowed
            if selectionResult is false then return "no"
            set picked to (item 1 of selectionResult) as text
            if picked is "Не участвовать" then return "no"
            if options contains picked then return first character of picked
        on error number errNum
            if errNum is -1712 then return "timeout"
            if errNum is -128 then return "no"
            return "error"
        end try
    end timeout
    return "error"
end run
"""


async def consent(body, *, transport=False):
    """Only the computer owner can decide. There is no stdin or CLI approval flag."""
    proc = await asyncio.create_subprocess_exec(
        "/usr/bin/osascript",
        "-e",
        DIALOG,
        body,
        "transport" if transport else "review",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={"PATH": "/usr/bin:/bin"},
    )
    try:
        async with asyncio.timeout(155):
            value, _ = await proc.communicate()
    except TimeoutError:
        log("Окно согласия закрыто по тайм-ауту. Разрешение не выдано.")
        return None
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    return decision(proc.returncode, value.strip(), transport=transport)


def decision(status, value, *, transport):
    if status == 0:
        if value in (b"1", b"2", b"3") or (transport and value == b"0"):
            return int(value)
        if value == b"no":
            log("На этом Mac выбран отказ.")
            return None
        if value == b"timeout":
            log("Решение не получено вовремя. Разрешение не выдано.")
            return None
    log("Не удалось подтвердить выбор в окне macOS. Ничего не разрешено.")
    return None


def introduction(host):
    trial.peer_key(host)
    return (
        "Временная связь с главой теста на 45 минут. Проверьте его открытый ID\n"
        + host
        + "\n\nСлужбы iroh/n0 увидят адрес и открытый ID. Ключ теста хранится временно в Связке ключей. "
        "Собеседник получит открытый ID, версию, отпечаток программы, квитанции и результаты проверки. "
        "Ваш активный чат Codex в OpenAI увидит вывод терминала и тесты. Возможен расход лимита чата. "
        "Сценарий не входит в аккаунт и не запускает модели. Авторство ответа не удостоверяется.\n\n"
        "Разрешены только служебные сообщения, sum.txt (12 + 19), пробы связи и первые N заданий "
        "(сумма, оператор сложения, уникальные символы). Код потребует отдельного согласия.\n"
        "Выберите лимит и нажмите «Подтвердить». Без выбора задания не отправляются."
    )


def log(text):
    if text == code_trial.notice():
        text = "Хост предложил проверку кода. Решение принимает владелец Mac в отдельном окне."
    elif text.startswith("Попыток Codex"):
        text = text.replace("Попыток Codex", "Заданий для чата")
    print(text, flush=True)


async def read_line():
    loop = asyncio.get_running_loop()
    ready = loop.create_future()
    fd = sys.stdin.fileno()

    def receive():
        if not ready.done():
            ready.set_result(os.read(fd, 2048))

    loop.add_reader(fd, receive)
    try:
        raw = await ready
    finally:
        loop.remove_reader(fd)
    check(raw.endswith(b"\n") and raw.count(b"\n") == 1, "Нужна одна строка")
    return raw.decode("utf-8").strip()


class OpenChat:
    """A session-bound device, not a verified identity or background provider."""

    provider = "interactive-chat"

    def __init__(self, base):
        self.home = self.base = base
        self.session = secrets.token_hex(16)

    async def identity(self, secret):
        return binding(self.provider, self.session, secret)

    async def solve(self, task):
        text = task["text"]
        example = {}
        if text == trial.CASES[0][0]:
            example = {"name": trial.INPUT, "content": trial.CONTENT}
        elif text not in dict(trial.CASES):
            code_trial.index(text)
        check(task.get("file", {}) == example, "Вложение не соответствует тесту")
        token = secrets.token_hex(4)
        submission.before_send()
        log(f"TASK {token}\n{text}")
        if example:
            log(trial.INPUT + " · " + trial.CONTENT)
        log(f"Ответьте одной строкой в этот же терминал · ANSWER {token} <ответ>")
        async with asyncio.timeout(240):
            while True:
                line = await read_line()
                prefix = "ANSWER " + token + " "
                if line.startswith(prefix) and 0 < len(line[len(prefix) :]) <= 768:
                    return line[len(prefix) :]
                log(f"Ожидается ANSWER {token} и ответ в одну строку")


async def code_decision():
    count = await consent(
        "Новое предложение по P2P. Дополнительные задания Python в этом же чате Codex. "
        "OpenAI увидит синтетический код и ответы, возможен расход лимита чата. "
        "Хост получит только выбранные выражения и короткие тестовые примеры. Код не исполняется.\n\n"
        "1. Исправить расчёт объединения интервалов.\n"
        "2. Предложить ошибку двоичного поиска и контрпример.\n"
        "3. Проверить исправление на примере с повторами.\n\n"
        "Выберите первые 1, 2 или 3 задания и нажмите «Подтвердить». "
        "Отказ или отсутствие ответа отменит эту часть."
    )
    return f"yes {count}" if count else "no"


async def guest(host):
    check(
        sys.platform == "darwin" and sys.stdin.isatty() and sys.stdout.isatty(),
        "Запустите из интерактивного терминала на Mac",
    )
    log("Подтверждение на экране владельца Mac. Ctrl+C завершает сеанс.")
    count = await consent(introduction(host), transport=True)
    if count is None:
        log("Нет подтверждения, соединение не открыто.")
        return
    maintenance.ready()
    with tempfile.TemporaryDirectory(prefix="teamwork-chat-") as root:
        agent = OpenChat(Path(root))
        async with trial.temporary_project(host=False, agent=agent) as p:
            log(
                "Ваш временный открытый идентификатор для второго устройства\n" + p.code
            )
            async with asyncio.timeout(45 * 60):
                ep = await trial.endpoint(p)
                try:
                    other = await trial.accept_project(ep, p, host, count)
                    check(p.same_build, "Разные версии исходников")
                    log(f"Подключено · {other['source'][:12]} · заданий {p.limit}")
                    async with trial.online(ep, p, host) as link:
                        await trial.guest_session(p, log, link=link, read=code_decision)
                finally:
                    if not ep.is_closed():
                        await ep.close()
    log("Связь закрыта, проверено удаление временного ключа.")


if __name__ == "__main__":
    os.umask(0o077)
    if len(sys.argv) != 2:
        raise SystemExit("guest_chat.py HOST_PUBLIC_ID")
    try:
        asyncio.run(guest(sys.argv[1]))
    except KeyboardInterrupt:
        raise SystemExit("Сеанс прерван") from None
    except Exception as exc:  # noqa: BLE001 - never echo paths, packets or provider output
        raise SystemExit("Проверка прервана · " + type(exc).__name__) from None
