"""Text-only adapter for an explicitly selected loopback inference service."""

import asyncio
import http.client
import ipaddress
import json
import socket
import threading
from contextlib import suppress
from dataclasses import dataclass

from . import submission
from .account import prompt_for
from .files import check
from .native import worker_lock
from .privacy import secret_check
from .resources import available_mib

LIMIT = 1024 * 1024


class LowMemory(ValueError):
    """No payload was submitted to the model."""


@dataclass(frozen=True)
class Model:
    model: str
    port: int = 11434
    timeout: int = 120
    context: int = 16384
    host: str = "127.0.0.1"
    min_free_mib: int = 512
    max_tokens: int = 2048

    def __post_init__(self):
        check(
            isinstance(self.host, str) and "%" not in self.host, "Нужен адрес loopback"
        )
        try:
            ip = ipaddress.ip_address(self.host)
        except ValueError:
            raise ValueError("Нужен адрес loopback") from None
        check(ip.is_loopback and self.host == str(ip), "Только числовой адрес loopback")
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
            (self.min_free_mib, 0, 1048576),
            (self.max_tokens, 1, 8192),
        ):
            check(
                type(value) is int and low <= value <= high,
                f"Нужно число от {low} до {high}",
            )

    @property
    def identity(self):
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{host}:{self.port}/{self.model}"

    def request(self, sockets, cancelled, prompt=None):
        # No URL parsing, proxies, redirects, API keys, or inherited client settings.
        conn = http.client.HTTPConnection(
            self.host,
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
                    "max_tokens": self.max_tokens,
                    "messages": [{"role": "user", "content": prompt}],
                }
            )
            submission.before_send()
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
            secret_check(answer)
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
                if self.min_free_mib:
                    free = available_mib()
                    if free is None or free < self.min_free_mib:
                        raise LowMemory(
                            "Недостаточно свободной памяти или объём недоступен"
                        )
                # A restarted loopback server must still advertise this exact model.
                self.request(sockets, cancelled)
                return self.request(sockets, cancelled, prompt)

        try:
            return await asyncio.wait_for(
                asyncio.to_thread(invoke), 6 if prompt is None else self.timeout
            )
        finally:
            cancelled.set()
            for handle in sockets:
                with suppress(OSError):
                    handle.shutdown(socket.SHUT_RDWR)

    async def probe(self):
        await self.call()

    async def solve(self, task, base):
        check("file" not in task, "Локальная модель принимает только текст")
        prompt = prompt_for(task)
        check(
            len(prompt.encode()) <= self.context, "Превышен лимит входных данных модели"
        )
        return await self.call(prompt, base)
