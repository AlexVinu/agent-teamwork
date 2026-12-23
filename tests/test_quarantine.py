"""Signed suspension and recovery on active, disconnected and restarted peers."""

import asyncio
import json
import tempfile
import unittest
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

import iroh
from codex_pair import account, quarantine, transfer
from codex_pair.link import Link
from codex_pair.local import LocalHub, LocalLink
from codex_pair.membership import sign, validate
from codex_pair.store import Project
from fake_vault import use_test_vault
from test_interactions import addresses
from test_network_processes import listening


class Quarantine(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        use_test_vault(self)
        self.enterContext(
            patch.object(account, "identity", AsyncMock(return_value="local"))
        )
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.peers = []
        for name in ("owner", "writer", "reader"):
            root = self.root / name
            root.mkdir()
            p = Project(root, root / "state")
            await p.create(name if not self.peers else None)
            self.peers.append(p)
            self.addCleanup(p.db.close)
        self.owner, self.writer, self.reader = self.peers
        for p in (self.writer, self.reader):
            self.owner.edit(
                p.code,
                {"name": p.root.name, "role": "lead", "manager": None, "areas": []},
            )
        for p in (self.writer, self.reader):
            p.adopt(self.owner.doc, self.owner.code)
            p.configure(["message", "answer", "task"], [], ["owner"], daily=2)

    @asynccontextmanager
    async def network(self):
        routes = addresses(self.peers)
        async with asyncio.timeout(30), AsyncExitStack() as stack:
            yield [
                await stack.enter_async_context(listening(p, routes[p.code], routes))
                for p in self.peers
            ]

    def hold(self, enabled=True):
        self.owner.quarantine(self.writer.code, enabled, self.owner.doc["revision"])

    def announcement(self, p):
        return self.owner.db.execute(
            "SELECT id FROM q WHERE kind='roster' AND peer=? AND status='queued'",
            (p.code,),
        ).fetchone()[0]

    async def test_third_party_enforces_stop_after_sync_and_offline_owner(self):
        o, w, r = self.peers
        item = r.send("task", "held", to="writer")[0]["id"]
        self.hold()
        async with self.network() as (owner, _, reader):
            await owner.deliver(r.code, self.announcement(r))
            self.assertTrue(r.isolated(w.code))
            self.assertIsNone(r.prepare_delivery(w.code, item))
            with self.assertRaises(ValueError):
                await reader.deliver(w.code, item)
            with self.assertRaises(ValueError):
                r.send("message", "stop", to="writer")
            with self.assertRaises(ValueError):
                r.receive(
                    w.code, w.read(w.send("message", "stale", to="reader")[0]["id"])
                )
            self.assertTrue(r.send("message", "other", to="owner"))
        self.assertNotIn("held", json.dumps(w.history()))
        resumed = Project(r.root, r.state)
        await resumed.verify()
        self.addCleanup(resumed.db.close)
        self.assertTrue(resumed.isolated(w.code))
        before = resumed.doc
        o.edit(r.code, dict(o.team[r.code], areas=["qa"]))
        self.assertIn(w.code, o.doc["suspended"])
        self.hold(False)
        resumed.adopt(o.doc, o.code)
        self.assertFalse(resumed.isolated(w.code))
        with self.assertRaises(ValueError):
            resumed.prepare_delivery(w.code, item, expected=before)
        self.assertIsNone(resumed.prepare_delivery(w.code, item))

    async def test_signed_notice_is_private_replay_safe_and_survives_restart(self):
        o, w, r = self.peers
        old = o.doc
        self.hold()
        packet = quarantine.notice(o, w.code)
        self.assertNotIn(r.code, json.dumps(packet))
        self.assertNotIn("members", packet)
        for sender, forged in [
            (r.code, packet),
            (o.code, dict(packet, recipient=r.code)),
            (o.code, dict(packet, revision=packet["revision"] + 1)),
            (o.code, dict(packet, extra="deny")),
        ]:
            with self.assertRaises(ValueError):
                quarantine.accept(w, sender, forged)
        self.assertFalse(w.paused())
        async with self.network() as (owner, _, __):
            key = self.announcement(w)
            await owner.deliver(w.code, key)
            self.assertEqual(
                o.db.execute("SELECT status FROM q WHERE id=?", (key,)).fetchone(),
                ("delivered",),
            )
            self.assertTrue(w.paused())
            self.assertEqual(w.doc, old)
            self.assertFalse(w.allowed(o.code))
        reopened = Project(w.root, w.state)
        await reopened.verify()
        self.addCleanup(reopened.db.close)
        self.assertTrue(reopened.paused())
        epoch = reopened.grant_epoch()
        quarantine.accept(reopened, o.code, packet)
        self.assertEqual(reopened.grant_epoch(), epoch)
        with self.assertRaises(ValueError):
            await Link(reopened, 1).check_generation()
        with self.assertRaises(ValueError):
            transfer.export_plan(reopened, self.root / "archive")
        with self.assertRaises(ValueError):
            reopened.send("message", "held", to="reader")
        with self.assertRaises(ValueError):
            reopened.adopt(sign(o.key, o.team, o.doc["revision"], suspended=[]), o.code)
        self.assertTrue(reopened.paused())
        self.hold(False)
        async with self.network() as (owner, _, __):
            await owner.deliver(w.code, self.announcement(w))
        self.assertFalse(reopened.paused())
        with self.assertRaises(ValueError):
            quarantine.accept(reopened, o.code, packet)
        self.assertTrue(reopened.send("message", "resumed", to="reader"))

    async def test_suspension_interrupts_generation_without_automatic_resume(self):
        o, w, _ = self.peers
        key = o.send("task", "initial", to="writer")[0]["id"]
        w.receive(o.code, o.read(key))
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def generating(item):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        self.hold()
        async with self.network() as (owner, _, __), asyncio.timeout(8):
            worker = Link(w, 1)
            with patch.object(account, "solve", side_effect=generating):
                task = asyncio.create_task(worker.worker())
                try:
                    await started.wait()
                    await owner.deliver(w.code, self.announcement(w))
                    await stopped.wait()
                    await task
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            self.assertEqual(
                w.db.execute("SELECT status FROM q WHERE id=?", (key,)).fetchone(),
                ("interrupted",),
            )
            self.assertFalse(w.policy_state()["outbox"])
        self.hold(False)
        w.adopt(o.doc, o.code)
        self.assertFalse(worker.permitted(w.read(key)))
        self.assertEqual(worker.left, 0)
        self.assertEqual(w.auto_usage()["used"], 1)

    async def test_local_stop_and_owner_only_recovery(self):
        o, w, r = self.peers
        hub = LocalHub()
        owner, writer, reader = (LocalLink(p, 0, hub) for p in self.peers)
        hub.links.update({link.p.code: link for link in (owner, writer, reader)})
        self.hold()
        await owner.deliver(w.code, self.announcement(w))
        self.assertTrue(w.paused())
        reader.synchronize()
        self.assertFalse(r.allowed(w.code))
        with self.assertRaises(ValueError):
            writer.synchronize()
        self.hold(False)
        await owner.deliver(w.code, self.announcement(w))
        self.assertFalse(w.paused())
        self.assertEqual(w.doc, o.doc)

    async def test_active_neighbors_pause_even_with_owner_disconnected(self):
        owner, writer, reader = self.peers
        hub = LocalHub()
        for p in (writer, reader):
            hub.links[p.code] = LocalLink(p, 0, hub)
        self.hold()
        notified = await hub._notify_quarantine(
            owner.doc, quarantine.notice(owner, writer.code)
        )
        self.assertCountEqual(notified, (writer.code, reader.code))
        self.assertTrue(writer.paused())
        self.assertFalse(reader.allowed(writer.code))
        self.hold(False)
        await hub._notify_quarantine(owner.doc, None)
        self.assertFalse(writer.paused())
        self.assertTrue(reader.allowed(writer.code))

    def test_signed_roster_rejects_bad_suspensions(self):
        o, w, r = self.peers
        outsider = iroh.SecretKey.generate().public().to_bytes().hex()
        for invalid in ([o.code], [w.code, w.code], [outsider]):
            with self.assertRaises(ValueError):
                validate(
                    sign(o.key, o.team, o.doc["revision"] + 1, suspended=invalid),
                    o.code,
                )
        self.hold()
        with self.assertRaises(ValueError):
            r.adopt(dict(o.doc, suspended=[]), o.code)
        self.assertTrue(r.allowed(w.code))
