"""Text-only adapter for an explicitly selected loopback inference service."""

import asyncio
import http.client
import json
import socket
import threading
from contextlib import suppress
from dataclasses import dataclass

from .account import prompt_for
from .files import check
from .native import worker_lock
from .privacy import secret_check

LIMIT = 1024 * 1024


@dataclass(frozen=True)
class Model:
    model: str
    port: int = 11434
    timeout: int = 120
    context: int = 16384

    def __post_init__(self):
        check(
            isinstance(self.model, str)
            and self.model.isprintable()
            and self.model.strip() == self.model
            and 0 < len(self.model) <= 160,
            "Укажите имя локальной модели",
        )
        secret_check(self.model)
        for value, low, high in (
            (self.port, 1024, 65535),
            (self.timeout, 1, 600),
            (self.context, 1024, 131072),
        ):
            check(
                type(value) is int and low <= value <= high,
                f"Нужно число от {low} до {high}",
            )

    @property
    def identity(self):
        return f"127.0.0.1:{self.port}/{self.model}"

    def request(self, sockets, cancelled, prompt=None):
        # No URL parsing, proxies, redirects, API keys, or inherited client settings.
        conn = http.client.HTTPConnection(
            "127.0.0.1",
            self.port,
            timeout=min(5, self.timeout) if prompt is None else self.timeout,
        )
        try:
            conn.connect()
            # Keep a handle even if the server responds with Connection: close.
            with conn.sock.dup() as handle:
                sockets.append(handle)
                check(not cancelled.is_set(), "Запрос отменён")
                return self.exchange(conn, prompt)
        except (
            OSError,
            http.client.HTTPException,
            UnicodeError,
            json.JSONDecodeError,
            KeyError,
            IndexError,
            TypeError,
            AttributeError,
            RecursionError,
        ) as exc:
            raise ValueError(
                "Локальная модель недоступна или вернула неверный ответ"
            ) from exc
        finally:
            conn.close()

    def exchange(self, conn, prompt):
        if prompt is None:
            conn.request("GET", "/v1/models")
        else:
            body = json.dumps(
                {
                    "model": self.model,
                    "stream": False,
                    "max_tokens": 2048,
                    "messages": [{"role": "user", "content": prompt}],
                }
            )
            conn.request(
                "POST",
                "/v1/chat/completions",
                body,
                {"Content-Type": "application/json"},
            )
        with conn.getresponse() as response:
            check(
                response.status == 200,
                f"Локальный сервер вернул HTTP {response.status}",
            )
            raw = response.read(LIMIT + 1)
            check(len(raw) <= LIMIT, "Превышен размер ответа")
            data = json.loads(raw)
            if prompt is None:
                check(
                    any(row["id"] == self.model for row in data["data"]),
                    "Модель не найдена на локальном сервере",
                )
                return
            message = data["choices"][0]["message"]
            answer = message["content"]
            check(
                not message.get("tool_calls")
                and not message.get("function_call")
                and isinstance(answer, str)
                and 0 < len(answer.strip()) <= 16000,
                "Нужен текстовый ответ локальной модели",
            )
            return answer.strip()

    async def call(self, prompt=None, base=None):
        sockets = []
        cancelled = threading.Event()

        def invoke():
            if prompt is None:
                return self.request(sockets, cancelled)
            folder = base / f"model-{self.port}"
            folder.mkdir(mode=0o700, exist_ok=True)
            with worker_lock(folder):
                return self.request(sockets, cancelled, prompt)

        try:
            return await asyncio.wait_for(
                asyncio.to_thread(invoke), 6 if prompt is None else self.timeout
            )
        finally:
            cancelled.set()
            if sockets:
                with suppress(OSError):
                    sockets[0].shutdown(socket.SHUT_RDWR)

    async def probe(self):
        await self.call()

    async def solve(self, task, base):
        check("file" not in task, "Локальная модель принимает только текст")
        prompt = prompt_for(task)
        check(
            len(prompt.encode()) <= self.context, "Превышен лимит входных данных модели"
        )
        return await self.call(prompt, base)
