"""In-process delivery for authenticated agents in the same dashboard session."""

import asyncio
import fcntl
import json
import sqlite3
import threading
import time

from .files import check
from .link import Link
from .store import Project


class LocalLink(Link):
    def __init__(self, project, count, hub):
        super().__init__(project, count)
        self.network = "local"
        self.routes = hub.links

    async def start(self, *, presence=False):
        await self.verify()
        check(self.p.code in self.p.team, "Нужно приглашение")
        check(self.p.code not in self.routes, "Агент уже подключён")
        self.presence = presence
        self.lock = (self.p.state / "active.lock").open("a")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.p.db:
                self.p.db.execute(
                    "UPDATE q SET status='interrupted' WHERE status='running'"
                )
            self.routes[self.p.code] = self
        except BaseException:
            self.lock.close()
            raise

    async def deliver(self, peer, item):
        dest = self.routes[peer]
        await self.verify()
        await dest.verify()
        check(self.routes.get(peer) is dest and dest.p.code == peer, "Агент отключился")
        sender = self.p.code
        if item is None:
            if not (self.can_probe(peer) and dest.can_probe(sender)):
                return
        else:
            wire = self.p.prepare_delivery(peer, item)
            if wire is None:
                return
            try:
                dest.p.receive(sender, json.loads(wire))
            except (ValueError, TypeError, KeyError, sqlite3.IntegrityError):
                self.p.change(item, "queued", "rejected")
                return
            self.p.change(item, "queued", "delivered")
        for link, other in ((self, peer), (dest, sender)):
            link.last = "local"
            if link.can_probe(other):
                link.contacts[other] = {"timestamp": time.time(), "path": "local"}

    async def serve(self):
        try:
            async with asyncio.TaskGroup() as group:
                for fn in (
                    self.outgoing,
                    self.worker,
                    self.health,
                    self.monitor,
                    self.integrate,
                ):
                    group.create_task(fn())
        finally:
            self.routes.pop(self.p.code, None)
            (self.p.state / "status.json").unlink(missing_ok=True)
            self.lock.close()
            self.p.db.close()


class LocalHub:
    def __init__(self):
        self.links = {}
        self.loop = None
        self.tasks = {}

    def start(self, agent, root, count, presence):
        if self.loop is None:
            self.loop = asyncio.new_event_loop()
            self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
            self.thread.start()
        return asyncio.run_coroutine_threadsafe(
            self._start(agent, root, count, presence), self.loop
        ).result()

    async def _start(self, agent, root, count, presence):
        project = Project(root, agent=agent)
        link = LocalLink(project, count, self)
        try:
            await link.start(presence=presence)
        except BaseException:
            if project.db:
                project.db.close()
            raise
        task = self.loop.create_task(link.serve())
        self.tasks[(agent.id, root)] = task

    def running(self, key):
        task = self.tasks.get(key)
        return bool(task and not task.done())

    async def _stop(self, key):
        task = self.tasks.pop(key, None)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def stop(self, key):
        if self.loop:
            asyncio.run_coroutine_threadsafe(self._stop(key), self.loop).result()

    def close(self):
        if self.loop:
            for key in list(self.tasks):
                self.stop(key)
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join()
            self.loop.run_until_complete(self.loop.shutdown_default_executor())
            self.loop.close()
            self.loop = None
