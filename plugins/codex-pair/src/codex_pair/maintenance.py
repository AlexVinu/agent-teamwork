"""Cooperative shutdown across processes sharing one installation."""

import asyncio
import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from . import __version__
from .files import check
from .native import check_database, worker_lock

BASE = Path.home() / ".local/share/codex-teamwork"
PLUGIN = BASE / "market/plugins/codex-pair"


def stopping():
    return any((BASE / name).exists() for name in ("maintenance/stop", "pending-install", "pending-plugin"))


def ready():
    check(not stopping(), "Обновление. Перезапустите клиент после завершения.")


def gate(base, *, starting=False):
    folder = base / "maintenance"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    check(not folder.is_symlink() and not getattr(folder, "is_junction", lambda: False)(),
          "Небезопасный каталог обслуживания")
    deadline = time.monotonic() + 0.5
    while True:
        # Concurrent client launches briefly serialize registration. Never
        # queue a launch behind an actual shutdown or an interrupted install.
        if starting:
            ready()
        try:
            return worker_lock(folder)
        except OSError as exc:
            if not starting or time.monotonic() >= deadline:
                raise ValueError("Установка занята. Повторите позже.") from exc
            time.sleep(0.01)


@contextmanager
def session(mode):
    # Source-tree tools are not part of the installed application.
    if Path(__file__).resolve().parents[2] != PLUGIN.resolve():
        yield
        return
    with gate(BASE, starting=True):
        ready()
        manifest = json.loads((PLUGIN / ".codex-plugin/plugin.json").read_bytes())
        check(manifest["version"] == __version__, "Перезапустите устаревший клиент")
        folder = BASE / "maintenance" / f"{mode}-{os.getpid()}"
        folder.mkdir(mode=0o700, exist_ok=True)
        check(not folder.is_symlink() and not getattr(folder, "is_junction", lambda: False)(),
              "Небезопасный каталог процесса")
        lock = worker_lock(folder)
    with lock:
        yield


def sessions(base):
    active = []
    for folder in (base / "maintenance").glob("*-*"):
        check(
            not folder.is_symlink()
            and not getattr(folder, "is_junction", lambda: False)(),
            "Небезопасный каталог процесса",
        )
        if not folder.is_dir():
            continue
        try:
            worker_lock(folder).close()
        except OSError:
            active.append(folder.name)
        else:
            (folder / "active.lock").unlink(missing_ok=True)
            folder.with_suffix(".lock").unlink(missing_ok=True)
            folder.rmdir()
    return sorted(active)


def connections(base):
    result = []
    for pattern in ("projects/*", "agents/*/projects/*"):
        for state in base.glob(pattern):
            if not (state / "team.sqlite").is_file():
                continue
            check(
                state.resolve().is_relative_to(base.resolve())
                and not state.is_symlink()
                and not (state / "team.sqlite").is_symlink(),
                "Небезопасный каталог проекта",
            )
            try:
                worker_lock(state).close()
            except OSError:
                info = state / "status.json"
                mode = json.loads(info.read_bytes())["mode"] if info.exists() else "?"
                check_database(state / "team.sqlite")
                db = sqlite3.connect(state.as_uri() + "/team.sqlite?mode=ro", uri=True)
                try:
                    running = [
                        r[0]
                        for r in db.execute(
                            "SELECT id FROM q WHERE status='running' ORDER BY id"
                        )
                    ]
                finally:
                    db.close()
                result.append((state.relative_to(base).as_posix(), mode, running))
    return sorted(result)


@contextmanager
def shutdown(base, timeout=30):
    """Caller owns the gate throughout preview, shutdown and replacement."""
    marker = base / "maintenance/stop"
    check(
        not any((base / name).exists() for name in ("pending-plugin", "pending-install")),
        "Сначала восстановите прерванное обновление",
    )
    check(not marker.exists() and not marker.is_symlink(), "Обновление уже выполняется")
    marker.touch(exist_ok=False)
    try:
        deadline = time.monotonic() + timeout
        while sessions(base) or connections(base):
            if time.monotonic() >= deadline:
                raise TimeoutError("Не все процессы остановлены. Файлы не заменены.")
            time.sleep(0.1)
        yield
    finally:
        if not (base / "pending-plugin").exists():
            marker.unlink(missing_ok=True)


class StopRequested(Exception):
    """End the worker task group without reporting a connection error."""


async def watch():
    while not stopping():
        await asyncio.sleep(0.3)
    raise StopRequested


@contextmanager
def interruptible_stdin():
    """Deliver EOF to the SDK without requiring the external host to disconnect.

    Only used in a dedicated stdio process. The SDK reads complete lines in
    a shielded thread, so cancelling its asyncio task cannot wake a blocked
    read. Forward bytes unchanged through a bounded OS pipe. No protocol parsing.
    """
    original = os.dup(0)
    reader, writer = os.pipe()
    output = os.fdopen(writer, "wb", buffering=0)
    stopped = threading.Event()
    writing = threading.Lock()

    def finish():
        stopped.set()
        # A writer under backpressure must not block the shutdown watcher.
        if writing.acquire(blocking=False):
            try:
                output.close()
            finally:
                writing.release()

    def forward(source):
        try:
            while not stopped.is_set():
                chunk = os.read(source, 16384)
                if not chunk:
                    return
                with writing:
                    while chunk and not stopped.is_set():
                        chunk = chunk[output.write(chunk):]
        except OSError:
            # The host closed its pipe.
            pass
        finally:
            os.close(source)
            finish()

    try:
        os.dup2(reader, 0)
        # The reader holds only a private, non-inheritable duplicate. It may
        # wait on the host until this single-purpose process exits.
        threading.Thread(target=forward, args=(os.dup(original),), daemon=True).start()
        yield finish
    finally:
        finish()
        os.dup2(original, 0)
        os.close(original)
        os.close(reader)


async def serve_stdio(server, mode):
    """Track the server even while a client keeps an idle stdio pipe open."""
    if Path(__file__).resolve().parents[2] != PLUGIN.resolve():
        return await server.run_async(transport="stdio", show_banner=False, log_level="CRITICAL")
    with session(mode), interruptible_stdin() as finish:
        serving = asyncio.create_task(
            server.run_async(transport="stdio", show_banner=False, log_level="CRITICAL")
        )
        stopping_task = asyncio.create_task(watch())
        try:
            done, _ = await asyncio.wait(
                (serving, stopping_task), return_when=asyncio.FIRST_COMPLETED
            )
            if stopping_task in done:
                try:
                    await stopping_task
                except StopRequested:
                    return
            await serving
        finally:
            finish()
            serving.cancel()
            stopping_task.cancel()
            await asyncio.gather(serving, stopping_task, return_exceptions=True)
