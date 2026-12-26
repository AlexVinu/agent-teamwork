"""The chosen Git request changes recipient once, never the approved contents or target."""

import json
import runpy
import unittest
from pathlib import Path
from unittest.mock import patch

from codex_pair import changes, controls, git_merge, git_tasks as tasks, project_roster as roster, screens
from codex_pair import reassignment as replace, synchronization as sync, tools
from test_contact_access import ASSIGN, WORK, change
from test_git_edits import CODE, CONFIG, OTHER, INITIAL, UPDATED, seed
from test_git_unity import BODY, SCRIPT, META
from test_project_join import Fixture


class Reassigned(Fixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.a, self.b, self.c = await self.new("a", "heads"), await self.new("b"), await self.new("c")
        a, b, c = self.a, self.b, self.c
        self.enroll(a, b, "artist")
        self.enroll(a, c, "writer")
        b.adopt(roster.for_peer(a.doc, b.code), a.code)
        self.base = seed(a)
        a.configure(["task", "answer"], [], [])
        for peer in (b, c):
            change(a, peer, ASSIGN + ["out.file"], [CODE, CONFIG])
            change(peer, a, WORK + ["in.file"])
            sync.record(a, peer.code, a.doc, "current")
            sync.record(peer, a.code, peer.doc, "current")

    def send(self, single=False):
        return changes.assign(self.a, CODE, "Edit", "artist", also=None if single else [CONFIG])["id"]

    def assign(self, key):
        args = self.a, key, "writer"
        preview = replace.plan(*args)
        self.assertEqual(self.a.read(key)["to"], self.b.code)
        self.assertEqual(replace.apply(*args, preview), dict(id=key, to="writer", status="queued"))
        return preview

    def deliver(self, key, peer, *, ack=True):
        packet = json.loads(self.a.prepare_delivery(peer.code, key))
        self.assertEqual(packet["to"], peer.code)
        peer.receive(self.a.code, packet)
        if ack:
            self.a.finish_delivery(peer.code, key, accepted=True)
        return packet

    @staticmethod
    def answer(peer, key, contents):
        reply, = peer.send("answer", json.dumps(contents), parent=key)
        return peer.read(reply["id"])

    def accept(self, key):
        a = self.a
        self.assertEqual(changes.integrate(a), "committed")
        self.assertIsNone(changes.integrate(a))
        self.assertEqual(changes.current(a)["base"], self.base)
        task = tasks.record(a, key)
        self.assertEqual(task["peer"], self.c.code)
        self.assertEqual(task["agent"], "writer")
        return git_merge.merge(a, key, confirmed=git_merge.merge(a, key))

    async def test_old_ack_and_old_response_cannot_finish_the_replacement(self):
        a, b, c = self.a, self.b, self.c
        key = self.send()
        old = self.deliver(key, b, ack=False)
        late = self.answer(b, key, {"files": {CODE: "stale"}})
        plan = self.assign(key)
        self.assertEqual(plan["status"], "queued")
        self.assertEqual(plan["git"]["base"], self.base)
        self.assertEqual(set(plan["git"]["paths"]), {CODE, CONFIG})
        for item in (b.code, c.code, CODE, CONFIG, "Power = 1", "сохранить файлы"):
            self.assertIn(item, replace.summary(plan))
        self.assertNotIn(OTHER, replace.summary(plan))
        self.assertEqual(a.finish_delivery(b.code, key, accepted=True), 0)
        self.assertIsNone(a.prepare_delivery(b.code, key))
        self.assertEqual(changes.reservations(a)[CONFIG]["agent"], "writer")
        with self.assertRaises(ValueError):
            a.receive(b.code, late)
        packet = self.deliver(key, c)
        self.assertEqual(packet, dict(old, to=c.code))
        self.assertNotIn(b.code, str(packet))
        self.assertNotIn(b.code, c.team)
        reply = self.answer(c, key, {"files": UPDATED})
        a.receive(c.code, reply)
        a.receive(c.code, reply)
        with self.assertRaises(ValueError):
            a.receive(b.code, late)
        self.accept(key)
        self.assertEqual((a.root / CODE).read_bytes(), UPDATED[CODE].encode())
        self.assertEqual([r["attachment"] for r in a.audit() if r["event"] == "reassigned"], [1])
        self.assertFalse(changes.reservations(a))

    async def test_disconnected_worker_and_answer_from_replacement_over_real_links(self):
        a, b, c = self.a, self.b, self.c
        lead, artist, writer = await self.links(a, b, c)
        await lead.deliver(b.code, self.queued(a, b))
        await lead.deliver(c.code, self.queued(a, c))
        key = self.send()
        await lead.deliver(b.code, key)
        self.assertEqual(b.read(key)["file"]["name"], CODE)
        sync.invalidate(a, b.code)
        self.assertFalse(a.confirmed(b.code))
        self.assertEqual(self.assign(key)["status"], "delivered")
        await lead.deliver(c.code, key)
        self.assertNotIn(b.code, json.dumps(c.read(key)))
        reply = self.answer(c, key, {"files": UPDATED})
        await writer.deliver(a.code, reply["id"])
        self.assertEqual(self.accept(key)["state"], "accepted")
        self.assertEqual((a.root / CONFIG).read_bytes(), UPDATED[CONFIG].encode())

    async def test_single_file_keeps_original_reservation_and_requires_second_review(self):
        key = self.send(single=True)
        self.deliver(key, self.b)
        self.assertEqual(self.assign(key)["git"]["scope"], "edit")
        self.assertEqual(changes.reservations(self.a)[CODE]["agent"], "writer")
        self.deliver(key, self.c)
        self.a.receive(self.c.code, self.answer(self.c, key, {"content": UPDATED[CODE]}))
        self.assertEqual(self.accept(key)["scope"], "edit")
        self.assertEqual((self.a.root / CODE).read_bytes(), UPDATED[CODE].encode())

    async def test_unity_creation_preserves_the_guid_and_read_only_context(self):
        a = self.a
        key = changes.assign(a, SCRIPT, "Coin", "artist", create_script=True, also=[CONFIG, CODE])["id"]
        guid = tasks.record(a, key)["guid"]
        plan = self.assign(key)
        self.assertIn(META, plan["git"]["paths"])
        packet = self.deliver(key, self.c)
        self.assertNotIn(guid, json.dumps(packet))
        self.assertEqual(tasks.record(a, key)["guid"], guid)
        a.receive(self.c.code, self.answer(self.c, key, {"files": {SCRIPT: BODY}}))
        self.accept(key)
        self.assertEqual((a.root / CODE).read_bytes(), INITIAL[CODE].encode())
        self.assertIn(guid, (a.root / META).read_text())

    async def test_recheck_before_dispatch_blocks_changes_to_base_or_file(self):
        key = self.send()
        self.assign(key)
        (self.a.root / CONFIG).write_bytes(b"{}")
        self.assertIsNone(self.a.prepare_delivery(self.c.code, key))
        self.assertEqual(tasks.record(self.a, key)["state"], "cancelled")
        (self.a.root / CONFIG).write_bytes(INITIAL[CONFIG].encode())
        key = self.send(single=True)
        self.assign(key)
        changes.git(self.a, "commit", "--allow-empty", "-m", "New base")
        self.assertIsNone(self.a.prepare_delivery(self.c.code, key))
        self.assertFalse(changes.reservations(self.a))

    async def test_proposal_checks_every_path_before_opening_any_file(self):
        a, c = self.a, self.c
        change(a, c, ASSIGN + ["out.file"], [CODE])
        key = self.send()
        with patch.object(changes, "snapshots") as snapshot, self.assertRaises(ValueError):
            replace.plan(a, key, "writer")
        snapshot.assert_not_called()
        item = {"id": key, "peer": "artist"}
        self.assertEqual(controls.replacements(screens.snapshot(a), item), [])
        self.assertEqual(tasks.record(a, key)["peer"], self.b.code)
        self.assertFalse(c.history())
        self.assertEqual(a.reroute(self.b.code, {c.code}), 0)
        with self.assertRaises(ValueError):
            await tools.action(a, "reassign", {"id": key, "to": "writer"})

    async def test_cancellation_duplicate_reassignment_and_changes_during_confirmation(self):
        a = self.a
        key = self.send()
        args = a, key, "writer"
        preview = replace.plan(*args)
        item = {"id": key, "peer": "artist"}
        self.assertEqual(controls.replacements(screens.snapshot(a), item), ["writer"])
        for edited in (dict(preview, git={}), dict(preview, content={}), dict(preview, targets={})):
            with self.assertRaises(ValueError):
                replace.apply(*args, edited)
        sync.invalidate(a, self.c.code)
        self.assertEqual(controls.replacements(screens.snapshot(a), item), [])
        with self.assertRaises(ValueError):
            replace.apply(*args, preview)
        sync.record(a, self.c.code, a.doc, "current")
        self.assign(key)
        self.assertEqual(controls.replacements(screens.snapshot(a), dict(item, peer="writer")), [])
        with self.assertRaises(ValueError):
            replace.plan(a, key, "artist")
        tasks.cancel(a, key, confirmed=tasks.cancel(a, key))
        self.assertIsNone(a.prepare_delivery(self.c.code, key))
        self.assertFalse(changes.reservations(a))

    async def test_old_worker_wins_only_if_answer_committed_before_confirmation(self):
        a = self.a
        key = self.send()
        self.deliver(key, self.b)
        proposal = replace.plan(a, key, "writer")
        a.receive(self.b.code, self.answer(self.b, key, {"files": UPDATED}))
        with self.assertRaises(ValueError):
            replace.apply(a, key, "writer", proposal)
        self.assertIsNone(a.prepare_delivery(self.c.code, key))
        self.assertEqual(changes.integrate(a), "committed")
        self.assertEqual(tasks.record(a, key)["peer"], self.b.code)

    async def test_atomic_rollback_when_updated_task_cannot_be_saved(self):
        a = self.a
        key = self.send()
        before = (a.read(key), tasks.record(a, key), a.audit())
        with patch.object(tasks, "save", side_effect=ValueError("interrupted")), self.assertRaises(ValueError):
            self.assign(key)
        self.assertEqual((a.read(key), tasks.record(a, key), a.audit()), before)
        self.assign(key)
        self.assertEqual(a.read(key)["to"], self.c.code)

    async def test_cancel_after_delivery_releases_each_reservation_and_refuses_late_code(self):
        a = self.a
        for single in (True, False):
            key = self.send(single)
            before = replace.cancellation(a, key)
            self.deliver(key, self.b)
            with self.assertRaises(ValueError):
                replace.cancel(a, key, before)
            proposal = replace.cancellation(a, key)
            self.assertTrue(proposal["attachment"])
            self.assertNotIn(INITIAL[CODE], replace.cancel_summary(proposal))
            self.assertFalse(proposal["blocked"])
            self.assertEqual(replace.cancel(a, key, proposal)["status"], "cancelled")
            self.assertFalse(changes.reservations(a))
            late = self.answer(self.b, key, {"content": UPDATED[CODE]} if single else {"files": UPDATED})
            with self.assertRaises(ValueError):
                a.receive(self.b.code, late)
            with self.assertRaises(ValueError):
                replace.cancel(a, key, proposal)
            self.assertIsNone(changes.integrate(a))
            self.assertFalse(tasks.ref_tip(a.root, "teamwork/" + key))
            self.assertEqual(changes.current(a)["base"], self.base)

    async def test_cancel_preview_loses_to_exact_answer_and_cannot_cancel_other_profile(self):
        a = self.a
        key = self.send()
        self.deliver(key, self.b)
        proposal = replace.cancellation(a, key)
        with self.assertRaises(ValueError):
            replace.cancel(self.b, key, proposal)
        with self.assertRaises(ValueError):
            await tools.action(a, "cancel-task", {"id": key})
        a.receive(self.b.code, self.answer(self.b, key, {"files": UPDATED}))
        with self.assertRaises(ValueError):
            replace.cancel(a, key, proposal)
        self.assertEqual(changes.integrate(a), "committed")

    async def test_owner_cli_defaults_to_read_only_and_is_not_an_mcp_operation(self):
        main = runpy.run_path(str(Path(__file__).resolve().parents[1] / "plugins/codex-pair/main.py"))
        for operation in ("git-renew", "cancel-task"):
            self.assertNotIn(operation, tools.OPERATIONS)
            with patch("sys.argv", ["pair", operation, "a" * 32]):
                self.assertFalse(main["parse"]()["apply"])
            with patch("sys.argv", ["pair", operation, "a" * 32, "--apply"]):
                self.assertTrue(main["parse"]()["apply"])

    async def test_withdrawn_worker_has_no_outgoing_file_or_exposed_key_after_restart(self):
        from codex_pair.store import Project

        a, b = self.a, self.b
        key = self.send()
        self.assertFalse(b.history())
        a.adopt(roster.manage(a, b.code, "remove"), a.code)
        reopened = Project(a.root, a.state)
        await reopened.verify()
        self.addCleanup(reopened.db.close)
        self.assertIsNone(reopened.prepare_delivery(b.code, key))
        self.assertEqual(tasks.record(reopened, key)["state"], "cancelled")
        self.assertFalse(reopened.file_allowed(b.code, CODE))
        self.assertNotIn(b.code, str(reopened.history()))
        self.assertEqual(reopened.history()[0]["peer"], "Бывший участник")
        self.assertEqual([row["event"] for row in reversed(reopened.audit()) if row["id"] == key],
                         ["queued", "revoked"])
        self.assertFalse([row for row in b.audit() if row["id"] == key])
