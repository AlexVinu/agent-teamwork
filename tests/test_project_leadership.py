"""Human consent to continue working after a signed change of project leads."""

import asyncio
import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import iroh

from codex_pair import governance as gov, project_dialogs as dialogs, project_join as join
from codex_pair import project_leadership as leaders, project_roster as roster
from codex_pair import screens, settings, synchronization as sync, team_controls, tools
from codex_pair.store import Project
from test_governance import permit
from test_project_join import Fixture

REVIEW = "approve-heads"


class Leadership(Fixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.a, self.b, self.h = await self.new("a", "heads"), await self.new("b"), await self.new("h")
        self.enroll(self.a, self.b, "artist")
        permit(self.a, self.b)
        permit(self.b, self.a)

    def revise(self):
        self.enroll(self.a, self.h, "second", head=True)
        self.assertFalse(self.a.paused() or self.h.paused())
        sync.reconcile(self.b, self.a.code, roster.for_peer(self.a.doc, self.b.code))
        self.assertTrue(self.b.paused())
        return settings.activity(self.b, REVIEW)

    async def concurrent_update(self, read):
        """Commit a valid new roster exactly after the reader got its old revision."""
        a, b, h = self.a, self.b, self.h
        self.enroll(a, h, "second", head=True)
        next_doc = roster.for_peer(a.doc, b.code)
        # WAL allows another connection to commit while this reader still has a snapshot.
        self.assertEqual(b.db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        writer = Project(b.root, b.state)
        await writer.verify()
        self.addCleanup(writer.db.close)
        original = b.sync_status

        def between_reads():
            sync.reconcile(writer, a.code, next_doc)
            self.assertTrue(writer.paused())
            return original()

        with patch.object(b, "sync_status", side_effect=between_reads) as changed:
            before = read(b)
        changed.assert_called_once()
        after = read(b)
        self.assertFalse(b.db.in_transaction)
        self.assertEqual((before["revision"], after["revision"]), (2, 3))
        self.assertEqual((before["paused"], after["paused"]), (False, True))
        self.assertEqual(before["heads"], [a.code])
        self.assertEqual(set(after["heads"]), {a.code, h.code})
        return before, after

    async def test_panel_reads_revision_approval_and_hold_from_one_commit(self):
        before, after = await self.concurrent_update(screens.snapshot)
        for state in (before, after):
            self.assertEqual(state["policy_state"]["revision"], state["revision"])
            self.assertEqual(state["invite"]["revision"], state["revision"])
            self.assertEqual(state["team"], state["invite"]["members"])
            self.assertEqual(bool(state["participation"]["leadership"]), state["paused"])
        self.assertIn(leaders.REVIEW, screens.overview(dict(after, running=True)).connection)
        self.assertNotIn(leaders.REVIEW, screens.overview(dict(before, running=True)).connection)

    async def test_agent_status_never_combines_earlier_revision_and_later_pause(self):
        await self.concurrent_update(tools.status)

    async def test_cli_status_reads_the_same_leadership_and_revision(self):
        before, after = await self.concurrent_update(settings.current_status)
        self.assertFalse(before["leadership_review"])
        self.assertTrue(after["leadership_review"])

    async def test_preview_identifies_all_leads_but_never_other_workers(self):
        a, b, h = self.a, self.b, self.h
        self.enroll(a, h, "second", head=True)
        user = await self.new("c")
        secret, _ = self.request(h, user, "reader")
        offer = join.pending(h, secret)["offer"]
        text = dialogs.grant_summary(offer)
        self.assertIn(leaders.AUTHORITY, text)
        self.assertIn(a.code, text)
        self.assertIn(h.code, text)
        self.assertNotIn(b.code, text)
        self.assertNotIn("artist", text)
        other = await self.new("local", root=a.root)
        plan = join.local_plan(a, other, join.configure(a, "tester"))
        self.assertEqual(plan["heads"], gov.heads(a.doc))
        self.assertIn(h.code, dialogs.local_summary(plan))
        with self.assertRaises(ValueError):
            join.local_join(a, other, plan["grant"], confirmed=dict(plan, heads=[a.code]))
        self.assertFalse(other.doc)

    async def test_membership_must_match_the_people_shown_at_confirmation(self):
        a, h = self.a, self.h
        self.enroll(a, h, "second", head=True)
        guest = await self.new("guest")
        secret, request = self.request(a, guest, "guest")
        before = a.doc
        offer = join.pending(a, secret)["offer"]
        members = {**before["members"], guest.code: offer["member"]}
        receipts = {**before["admissions"], guest.code: request["receipt"]}
        del members[h.code], receipts[h.code]
        # An authorized founder can remove a lead, but this was not what the guest reviewed.
        revised = roster.publish(a.key, before, before["project"], members, [a.code], receipts, [])
        with self.assertRaises(ValueError):
            join.finish(guest, roster.for_peer(revised, guest.code))
        self.assertFalse(guest.doc)

    async def test_approval_is_local_survives_restart_and_requires_fresh_sync(self):
        from codex_pair import consent

        a, b, h = self.a, self.b, self.h
        sync.record(b, a.code, b.doc, "current")
        requested = await consent.submit(b, "send", dict(text="Review", to="lead"), force_review=True)
        self.assertIn("request", requested)
        key = b.send("task", "Check textures", to="lead")[0]["id"]
        previous = b.policy
        view = self.revise()
        self.assertEqual(view["prior"]["heads"], [a.code])
        self.assertEqual(set(view["leaders"]), {a.code, h.code})
        text = leaders.summary(view)
        for expected in [a.code, h.code, "second", key, b.doc["project"]["id"]]:
            self.assertIn(expected, text)
        self.assertFalse(b.allowed(a.code))
        self.assertFalse(b.db.execute("SELECT id FROM approvals").fetchone())
        with self.assertRaises(ValueError):
            b.backup("a temporary fake password")
        self.assertIsNone(b.prepare_delivery(a.code, key))
        self.assertIn(leaders.REVIEW, team_controls.details(screens.snapshot(b)))
        self.assertNotIn("leadership", tools.status(b))
        with self.assertRaises(ValueError):
            await tools.action(b, REVIEW, {})
        with self.assertRaises(ValueError):
            settings.act(b, REVIEW, dict(view, targets=[]))
        with self.assertRaises(ValueError):
            settings.activity(b, "sync")
        b.db.close()
        resumed = Project(b.root, b.state)
        await resumed.verify()
        self.addCleanup(resumed.db.close)
        self.assertTrue(resumed.paused())
        self.assertEqual(settings.activity(resumed, REVIEW), view)
        settings.act(resumed, REVIEW, view)
        with self.assertRaises(ValueError):
            await consent.decide(resumed, requested["request"])
        self.assertFalse(resumed.paused())
        self.assertEqual(resumed.policy, previous)
        self.assertFalse(resumed.allowed(h.code))
        self.assertTrue(resumed.allowed(a.code))
        self.assertFalse(resumed.confirmed(a.code))
        self.assertIsNone(resumed.prepare_delivery(a.code, key))
        with self.assertRaises(ValueError):
            settings.act(resumed, REVIEW, view)
        sync.record(resumed, a.code, resumed.doc, "current")
        self.assertTrue(resumed.prepare_delivery(a.code, key))
        self.assertEqual(len([r for r in resumed.audit() if r["event"] == "heads_accepted"]), 1)

    async def test_synthetic_iroh_pair_holds_delivery_until_approval(self):
        a, b, h = self.a, self.b, self.h
        owner, member = await self.links(a, b)
        await owner.deliver(b.code, self.queued(a, b))
        task = a.send("task", "Review scene", to="artist")[0]["id"]
        self.enroll(a, h, "second", head=True)
        packet = self.queued(a, b)
        with self.assertRaises((ValueError, iroh.IrohError, OSError)):
            await asyncio.wait_for(owner.deliver(b.code, packet), 15)
        self.assertTrue(b.paused())
        self.assertIsNone(a.prepare_delivery(b.code, task))
        self.assertFalse(b.db.execute("SELECT id FROM q WHERE id=?", (task,)).fetchone())
        settings.act(b, REVIEW, settings.activity(b, REVIEW))
        await member.deliver(a.code, self.queued(b, a))
        await owner.deliver(b.code, packet)
        await owner.deliver(b.code, task)
        self.assertEqual(b.visible(b.read(task))["text"], "Review scene")
        self.assertFalse(b.allowed(h.code))
        self.assertEqual(b.db.execute("SELECT count(*) FROM q WHERE id=?", (task,)).fetchone()[0], 1)

    async def test_quarantine_withdrawal_and_newer_revision_cannot_be_overridden(self):
        a, b = self.a, self.b
        old = self.revise()
        a.adopt(roster.manage(a, b.code, "hold"), a.code)
        b.adopt(roster.for_peer(a.doc, b.code), a.code)
        with self.assertRaises(ValueError):
            settings.act(b, REVIEW, old)
        with self.assertRaises(ValueError):
            settings.activity(b, REVIEW)
        a.adopt(roster.manage(a, b.code, "release"), a.code)
        b.adopt(roster.for_peer(a.doc, b.code), a.code)
        with self.assertRaises(ValueError):
            settings.act(b, REVIEW, old)
        current = settings.activity(b, REVIEW)
        self.assertEqual(current["prior"], old["prior"])
        settings.pause(b)
        with self.assertRaises(ValueError):
            settings.activity(b, REVIEW)
        settings.resume(b, settings.resume_plan(b))
        self.assertTrue(b.paused())
        with self.assertRaises(ValueError):
            settings.act(b, REVIEW, current)
        settings.act(b, REVIEW, settings.activity(b, REVIEW))
        self.assertFalse(b.paused())

    async def test_review_resynchronizes_workers_with_open_tasks_but_not_idle_contacts(self):
        lead = await self.new("founder", "all")
        x, y, z = [await self.new(n) for n in ("worker", "client", "idle")]
        for p, name in ((x, "worker"), (y, "client"), (z, "idle")):
            self.enroll(lead, p, name)
        x.adopt(lead.doc, lead.code)
        y.adopt(lead.doc, lead.code)
        permit(x, y, z)
        permit(y, x)
        for p, peer in ((x, y), (y, x)):
            sync.record(p, peer.code, p.doc, "current")
        task = y.send("task", "Check textures", to="worker")[0]["id"]
        x.receive(y.code, y.read(task))
        self.enroll(lead, self.h, "second", head=True)
        x.adopt(lead.doc, lead.code)
        view = settings.activity(x, REVIEW)
        self.assertEqual(view["inbox"], {task: y.code})
        self.assertEqual(set(view["targets"]), {lead.code, self.h.code, y.code})
        self.assertNotIn(z.code, leaders.summary(view))
        settings.act(x, REVIEW, view)
        self.assertEqual({k for k, in x.db.execute(
            "SELECT peer FROM q WHERE kind='roster' AND status='queued'")}, set(view["targets"]))
        self.assertFalse(x.confirmed(y.code))
        sync.record(x, y.code, x.doc, "current")
        self.assertEqual(x.visible(x.read(task))["text"], "Check textures")

    async def test_new_lead_cannot_receive_git_files_or_reuse_a_previous_merge_approval(self):
        from codex_pair import changes, git_merge, permissions
        from test_git_edits import CODE, CONFIG, INITIAL, UPDATED, seed

        a, b, h = self.a, self.b, self.h
        settings.act(b, REVIEW, self.revise())
        base = seed(h)
        h.configure(["task", "answer"], list(INITIAL), [], directions={b.code: list(permissions.CODES)})
        b.configure(["task", "answer"], [], [], directions={h.code: list(permissions.CODES)},
                    accept_from=["second"])
        for p, peer in ((h, b), (b, h)):
            sync.record(p, peer.code, p.doc, "current")
        task = changes.assign(h, CODE, "Edit both", to="artist", also=[CONFIG])["id"]
        b.receive(h.code, h.read(task))
        reply = b.send("answer", json.dumps({"files": UPDATED}), parent=task)[0]["id"]
        h.receive(b.code, b.read(reply))
        self.assertEqual(changes.integrate(h), "committed")
        approval = git_merge.merge(h, task)
        third = await self.new("third")
        self.enroll(a, third, "third", head=True)
        h.adopt(a.doc, a.code)
        self.assertTrue(h.paused())
        with self.assertRaises(ValueError):
            git_merge.merge(h, task, confirmed=approval)
        settings.act(h, REVIEW, settings.activity(h, REVIEW))
        self.assertFalse(h.paused())
        for peer in (third, b):
            sync.record(h, peer.code, h.doc, "current")
        with self.assertRaises(ValueError):
            git_merge.merge(h, task, confirmed=approval)
        with self.assertRaises(ValueError):
            changes.assign(h, CODE, "Read", to="third")
        self.assertFalse(h.allowed(third.code))
        self.assertFalse(h.file_allowed(third.code, CODE))
        self.assertEqual(changes.current(h)["base"], base)
        self.assertEqual((h.root / CODE).read_bytes(), INITIAL[CODE].encode())

    async def test_temporary_head_between_offline_revisions_and_terminal_consent(self):
        a, b, h = self.a, self.b, self.h
        self.enroll(a, h, "second", head=True)
        a.adopt(roster.manage(a, h.code, "remove"), a.code)
        b.adopt(roster.for_peer(a.doc, b.code), a.code)
        self.assertTrue(b.paused())
        self.assertNotIn(h.code, b.team)
        view = settings.activity(b, REVIEW)
        self.assertEqual([x["revision"] for x in view["changes"]], [3, 4])
        self.assertEqual(view["targets"], [a.code])
        with (redirect_stdout(io.StringIO()) as output,
              patch.object(sys.stdin, "isatty", return_value=True),
              patch.object(sys.stdout, "isatty", return_value=True),
              patch("builtins.input", return_value="no") as answer):
            with self.assertRaises(ValueError):
                await settings.cli(b, REVIEW)
            self.assertTrue(b.paused())
            self.assertIn(h.code, output.getvalue())
            answer.return_value = "yes"
            await settings.cli(b, REVIEW)
        self.assertFalse(b.paused())
        self.assertNotIn(h.code, b.policy["directions"])
