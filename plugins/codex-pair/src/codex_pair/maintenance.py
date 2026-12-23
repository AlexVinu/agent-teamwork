"""Cooperative shutdown across processes sharing one installation."""

import asyncio
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from . import __version__
from .files import check
from .native import check_database, worker_lock

BASE = Path.home() / ".local/share/codex-teamwork"
PLUGIN = BASE / "market/plugins/codex-pair"


def stopping():
    return (BASE / "maintenance" / "stop").exists() or (BASE / "pending-install").exists()


def ready():
    check(not stopping(), "Обновление. Перезапустите клиент после завершения.")


def gate(base):
    folder = base / "maintenance"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        return worker_lock(folder)
    except OSError as exc:
        raise ValueError("Установка занята. Повторите позже.") from exc


@contextmanager
def session(mode):
    # Source-tree tools are not part of the installed application.
    if Path(__file__).resolve().parents[2] != PLUGIN.resolve():
        yield
        return
    with gate(BASE):
        ready()
        manifest = json.loads((PLUGIN / ".codex-plugin/plugin.json").read_bytes())
        check(manifest["version"] == __version__, "Перезапустите устаревший клиент")
        folder = BASE / "maintenance" / f"{mode}-{os.getpid()}"
        folder.mkdir(mode=0o700, exist_ok=True)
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
        not (base / "pending-plugin").exists(),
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
