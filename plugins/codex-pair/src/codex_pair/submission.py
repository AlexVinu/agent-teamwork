"""Recheck a reserved task at the final handoff to a text provider."""

import asyncio
import threading
from concurrent.futures import Future
from contextvars import ContextVar

from .files import check

_current = ContextVar("teamwork_submission", default=None)
CLOSED = "Задание отменено или уже передано модели"


class Handoff:
    def __init__(self, verify):
        self.loop = asyncio.get_running_loop()
        self.thread = threading.get_ident()
        self.verify = verify

    def take(self):
        # Only the owning event loop can access the project's SQLite connection.
        check(self.verify is not None, CLOSED)
        verify, self.verify = self.verify, None
        verify()

    def authorize(self):
        if threading.get_ident() == self.thread:
            self.take()
            return
        # asyncio.to_thread propagates context to the local HTTP adapter. Do
        # not transfer the SQLite connection or block the owning event loop.
        ready = Future()

        def dispatch():
            if ready.set_running_or_notify_cancel():
                try:
                    self.take()
                except Exception as exc:  # noqa: BLE001 - return the original denial to the caller
                    ready.set_exception(exc)
                else:
                    ready.set_result(None)

        self.loop.call_soon_threadsafe(dispatch)
        try:
            ready.result(timeout=3)
        finally:
            ready.cancel()


async def run(verify, solve, task):
    handoff = Handoff(verify)
    token = _current.set(handoff)
    try:
        return await solve(task)
    finally:
        # Delayed helpers might still hold a copied context after cancellation.
        handoff.verify = None
        _current.reset(token)


def before_send():
    """Only automatic attempts have an active reservation. Probes carry no task."""
    handoff = _current.get()
    if handoff is not None:
        handoff.authorize()
