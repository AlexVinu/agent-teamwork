"""Exercise an application update with live SQLite queues and local workers."""

import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

import iroh
from codex_pair import __version__, account, changes, maintenance, submission, update
from codex_pair.local import LocalHub, LocalLink
from codex_pair.store import Project
from fake_vault import use_test_vault
from test_update import OLD, UpdateFixture


class BusyUpdate(UpdateFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.vault = use_test_vault(self)
        self.enterContext(patch.object(maintenance, "BASE", self.base))
        self.enterContext(patch.object(account, "identity", AsyncMock(return_value="local")))
        self.hub = LocalHub()
        self.a = await self.project("owner", self.base / "projects/alpha")
        self.b = await self.project("peer", self.base / "agents/second/projects/beta")
        self.other = await self.project("remote", self.home / "other-state", member=True)

        def lead(name):
            return {"name": name, "role": "lead", "areas": [], "manager": None}

        a, other = self.a, self.other
        self.blocked = iroh.SecretKey.generate().public().to_bytes().hex()
        a.edit(other.code, lead("dev"))
        a.edit(self.blocked, lead("paused"))
        a.quarantine(self.blocked, True, a.doc["revision"])
        other.adopt(a.doc, a.code)
        (a.root / "work.py").write_bytes(b"x = 1\n")
        a.configure(["message", "task", "answer"], ["work.py"], ["dev"], daily=3)
        for args in (
            ("init", "-b", "main"), ("config", "user.name", "Local test"),
            ("config", "user.email", "test@localhost"), ("add", "work.py"),
            ("commit", "-m", "base"),
        ):
            changes.git(a, *args)
        changes.configure(a, "commit", ["work.py"])
        self.edit = changes.assign(a, "work.py", "increment", to="dev")["id"]
        self.head = changes.git(a, "rev-parse", "HEAD")
        self.jobs = a.distribute([
            {"text": "first part", "to": "dev"},
            {"text": "next part", "to": "dev", "after": [1]},
        ])
        self.task = other.send("task", "started once", to="owner")[0]["id"]
        a.receive(other.code, other.read(self.task))
        self.assertTrue(a.isolated(self.blocked))
        self.profile = a.config.read_bytes()
        self.keys = dict(self.vault.items)
        self.policy = a.policy
        self.roster = a.doc

    async def project(self, name, state, *, member=False):
        root = self.home / name
        root.mkdir()
        p = Project(root, state)
        await p.create(None if member else name)
        self.addCleanup(p.db.close)
        return p

    async def exercise(self, *, rollback):
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def hold(item):
            submission.before_send()
            self.assertEqual(item["id"], self.task)
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        model = self.enterContext(patch.object(account, "solve", AsyncMock(side_effect=hold)))
        self.tasks = []
        try:
            for project, limit in ((self.a, 1), (self.b, 0)):
                link = LocalLink(project, limit, self.hub)
                await link.start()
                self.tasks.append(asyncio.create_task(link.serve()))
            await asyncio.wait_for(started.wait(), 10)
            preview = []

            def install(confirm):
                return update.install(self.base, self.package, OLD, lambda: confirm,
                                      preview=lambda *args: preview.append(args))

            def probe(folder, version, providers):
                if folder == self.plugin:
                    self.assertTrue(stopped.is_set())
                    self.assertTrue(maintenance.stopping())
                    with self.assertRaises(ValueError):
                        maintenance.ready()
                    if rollback:
                        raise RuntimeError("after replacement")

            with patch.object(update, "probe", probe):
                self.assertFalse(await asyncio.to_thread(install, False))
                self.assertFalse(stopped.is_set())
                self.assertEqual(set(self.hub.links), {self.a.code, self.b.code})
                if rollback:
                    with self.assertRaisesRegex(RuntimeError, "after replacement"):
                        await asyncio.to_thread(install, True)
                else:
                    self.assertTrue(await asyncio.to_thread(install, True))
            await asyncio.wait_for(asyncio.gather(*self.tasks), 5)
            self.assertEqual(preview[0], preview[1])
            self.assertEqual(sorted(preview[0][3]), [
                ("alpha", "local", [self.task[:10]]), ("beta", "local", []),
            ])
        finally:
            for task in self.tasks:
                task.cancel()
            await asyncio.gather(*self.tasks, return_exceptions=True)

        self.assertFalse(self.hub.links)
        self.assertFalse(maintenance.stopping())
        self.assertEqual(maintenance.connections(self.base), [])
        self.assertEqual(json.loads(self.manifest.read_bytes())["version"], OLD if rollback else __version__)
        self.assertEqual(self.vault.items, self.keys)
        a = Project(self.a.root, self.a.state)
        await a.verify()
        self.addCleanup(a.db.close)
        self.assertEqual(a.config.read_bytes(), self.profile)
        self.assertEqual((a.policy, a.doc), (self.policy, self.roster))
        self.assertTrue(a.isolated(self.blocked))
        self.assertEqual(a.auto_usage()["used"], 1)
        self.assertEqual(changes.git(a, "rev-parse", "HEAD"), self.head)
        self.assertEqual((a.root / "work.py").read_bytes(), b"x = 1\n")
        self.assertEqual(a.db.execute("SELECT state FROM edits WHERE id=?", (self.edit,)).fetchone(), ("pending",))
        self.assertEqual(a.db.execute("SELECT status FROM q WHERE id=?", (self.task,)).fetchone(), ("interrupted",))
        self.assertIsNone(a.worker_status())
        first, second = self.jobs
        self.assertIsNone(a.prepare_delivery(self.other.code, second["id"]))
        # Reconnect manually, repeat delivery of both an interrupted request and
        # a queued request after a simulated lost acknowledgement.
        outgoing = LocalLink(a, 0, self.hub)
        await outgoing.start()
        self.addCleanup(outgoing.lock.close)
        incoming = LocalLink(self.other, 0, self.hub)
        await incoming.start()
        self.addCleanup(incoming.lock.close)
        await incoming.deliver(a.code, self.task)
        self.assertFalse(a.claim_task(a.read(self.task)))
        self.other.receive(a.code, a.read(first["id"]))
        await outgoing.deliver(self.other.code, first["id"])
        self.assertEqual(self.other.db.execute("SELECT count(*) FROM q WHERE id=?", (first["id"],)).fetchone(), (1,))
        answer = self.other.send("answer", "done", parent=first["id"])[0]["id"]
        await incoming.deliver(a.code, answer)
        await outgoing.deliver(self.other.code, second["id"])
        self.assertEqual(self.other.read(second["id"])["text"], "next part")
        self.assertEqual(a.auto_usage()["used"], 1)
        model.assert_awaited_once()

    async def test_success_and_manual_resume(self):
        await self.exercise(rollback=False)

    async def test_rollback_and_manual_resume(self):
        await self.exercise(rollback=True)
