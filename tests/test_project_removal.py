"""An excluded offline peer can get its signed stop without the new directory."""

import asyncio
import copy
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from codex_pair import consent, governance as gov, project_removal as removal
from codex_pair import project_roster as roster, screens, settings, synchronization as sync, team_controls, tools
from codex_pair.local import LocalLink
from codex_pair.membership import encode
from codex_pair.store import Project
from test_governance import permit
from test_project_join import Fixture
from test_project_profiles import confirm, update


def remove(p, member):
    p.adopt(roster.manage(p, member.code, "remove"), p.doc["owner"])


def notice(head, guest):
    return removal.reply(head, guest.code, guest.doc["revision"], gov.fingerprint(guest.doc))


class Removal(Fixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.a, self.b = await self.new("owner", "listed"), await self.new("worker")
        self.enroll(self.a, self.b, "artist")
        for p, peer in ((self.a, self.b), (self.b, self.a)):
            (p.root / "sample.txt").write_text("Private palette")
            p.configure(["message", "task", "answer"], ["sample.txt"], [], accept_files=True,
                        directions={peer.code: ["out.task", "out.message", "out.answer", "out.file",
                                                "in.task", "in.message", "in.answer", "in.file"]})
        confirm(self.a, self.b)

    async def reopen(self, p):
        p.db.close()
        again = Project(p.root, p.state)
        await again.verify()
        self.addCleanup(again.db.close)
        return again

    async def test_restart_both_sides_with_queued_attachments_only_sends_hello_and_proof(self):
        a, b = self.a, self.b
        owner_job = a.send("task", "Send first", file="sample.txt", to="artist")[0]["id"]
        guest_job = b.send("task", "Send second", file="sample.txt", to="lead")[0]["id"]
        self.assertIn(b"Private palette", b.prepare_delivery(a.code, guest_job))
        b = await self.reopen(b)
        remove(a, b)
        self.assertNotIn(b.code, a.team)
        self.assertIsNone(a.prepare_delivery(b.code, owner_job))
        self.assertEqual(a.db.execute("SELECT status FROM q WHERE id=?", (owner_job,)).fetchone()[0], "revoked")
        self.assertFalse(a.db.execute("SELECT 1 FROM q WHERE peer=? AND status='queued'", (b.code,)).fetchone())
        c = await self.new("later")
        self.enroll(a, c, "later", role="New collaborator")
        a = await self.reopen(a)
        packets = []
        real = sync.write

        async def record(stream, data, **kw):
            packets.append(data)
            return await real(stream, data, **kw)

        owner, member = await self.links(a, b)
        with (patch.object(sync, "write", side_effect=record), patch.object(b, "prepare_delivery") as prepare,
              patch.object(a, "receive") as receive, self.assertRaisesRegex(ValueError, "исключены")):
            await asyncio.wait_for(member.deliver(a.code, guest_job), 15)
        prepare.assert_not_called()
        receive.assert_not_called()
        self.assertEqual(len(packets), 2)
        self.assertTrue(packets[1].startswith(removal.REMOVED))
        self.assertNotIn(b.code, owner.contacts)
        self.assertNotIn(a.code, member.contacts)
        for hidden in ["Private palette", "sample.txt", "Send second", "New collaborator", "artist",
                       c.code, gov.fingerprint(a.doc), guest_job, owner_job]:
            self.assertNotIn(hidden.encode(), b"".join(packets))
        self.assertTrue(b.paused() and b.get("departed"))
        self.assertFalse(b.allowed(a.code))
        self.assertIsNone(b.prepare_delivery(a.code, guest_job))
        self.assertEqual(b.db.execute("SELECT status FROM q WHERE id=?", (guest_job,)).fetchone()[0], "cancelled")
        owner_events = [e for e in a.audit() if e["event"] == "member_removed"]
        guest_events = [e for e in b.audit() if e["event"] == "membership_ended"]
        self.assertEqual(len(owner_events), 1)
        self.assertEqual(guest_events[0]["id"], owner_events[0]["id"])
        for p, item in ((a, guest_job), (b, owner_job)):
            self.assertNotIn(item, str(p.audit()))
            self.assertFalse(any(row["attachment"] and row["event"] in ("received", "delivered")
                                 for row in p.audit()))
        self.assertEqual(b.get(removal.RECEIPT)["revision"], 3)
        self.assertEqual(a.doc["revision"], 4)

    async def test_local_rejoin_with_only_a_manual_sync_and_no_other_permissions(self):
        a, b = self.a, self.b
        b.configure(["message"], [], [], directions={})
        remove(a, b)
        hub = SimpleNamespace(links={}, known=set())
        first, second = LocalLink(a, 0, hub), LocalLink(b, 0, hub)
        for link in (first, second):
            await link.start()
            self.addCleanup(link.lock.close)
        settings.act(b, "sync", settings.activity(b, "sync", peer=a.code), peer=a.code)
        with self.assertRaisesRegex(ValueError, "исключены"):
            await second.deliver(a.code, self.queued(b, a))
        panel = dict(screens.snapshot(b), running=False)
        self.assertEqual(screens.overview(panel).connection, removal.ENDED)
        self.assertFalse(screens.overview(panel).can_start)
        self.assertIn("Подписанное исключение", team_controls.details(panel))
        with self.assertRaises(ValueError):
            settings.activity(b, "resume")

    async def test_replay_is_idempotent_and_reopened_profile_cannot_revive_old_permissions(self):
        a, b = self.a, self.b
        await consent.submit(b, "send", dict(text="Awaiting review", to="lead"), force_review=True)
        self.assertTrue(consent.pending(b))
        remove(a, b)
        message = notice(a, b)
        old = b.doc
        removal.accept(b, a.code, message)
        b = await self.reopen(b)
        entries = b.audit()
        removal.accept(b, a.code, message)
        self.assertEqual(b.audit(), entries)
        self.assertTrue(b.paused())
        self.assertFalse(b.get("accept_files") or b.policy["files"] or b.policy["directions"])
        self.assertFalse(consent.pending(b))
        self.assertFalse(b.confirmed(a.code))
        self.assertEqual(b.get("git")["mode"], "off")
        self.assertEqual(settings.current_status(b)["removal"], b.get(removal.RECEIPT))
        self.assertEqual(tools.status(b)["membership"], "removed")
        self.assertFalse(any(row["status"] in ("queued", "waiting") for row in b.history()))
        for action in (lambda: b.send("task", "Attempt", to="lead"), lambda: permit(b, a),
                       lambda: settings.activity(b, "resume"), lambda: b.adopt(old, a.code),
                       lambda: b.backup("a temporary fake password")):
            with self.assertRaises(ValueError):
                action()

    async def test_wrong_recipient_unrelated_revocation_and_unsigned_tail_do_nothing(self):
        a, b = self.a, self.b
        third = await self.new("peer")
        self.enroll(a, third, "peer")
        b.adopt(roster.for_peer(a.doc, b.code), a.code)
        remove(a, third)
        false = dict(notice(a, third), recipient=b.code)
        with self.assertRaises(ValueError):
            removal.accept(b, a.code, false)
        remove(a, b)
        valid = notice(a, b)
        altered = copy.deepcopy(valid)
        altered["events"][-1]["revoked"] = []
        duplicate = copy.deepcopy(valid)
        duplicate["events"] += [duplicate["events"][-1]]
        for packet in (altered, duplicate, {}, dict(valid, project="a" * 64), dict(valid, base="f" * 64),
                       dict(valid, recipient=third.code), dict(valid, extra=42), dict(valid, events=[]),
                       dict(valid, events=valid["events"][1:])):
            with self.assertRaises(ValueError):
                removal.accept(b, a.code, packet)
        with self.assertRaises(ValueError):
            removal.accept(b, third.code, valid)
        self.assertFalse(b.paused())
        self.assertTrue(b.allowed(a.code))
        removal.accept(b, a.code, valid)
        self.assertTrue(b.paused())

    async def test_only_creator_can_redact_an_unseen_lead_for_an_earlier_member(self):
        a, b = self.a, self.b
        h, other = await self.new("assistant"), await self.new("outsider")
        self.enroll(a, h, "assistant", head=True)
        remove(a, b)
        self.assertFalse(removal.recognized(a, other.code))
        for key, base, version in ((other.code, gov.fingerprint(b.doc), 2),
                                   (b.code, "b" * 64, 2), (b.code, gov.fingerprint(b.doc), True)):
            with self.assertRaises(ValueError):
                removal.reply(a, key, version, base)
        self.assertNotIn(h.code, str(screens.snapshot(b)))
        self.assertFalse(a.allowed(b.code))
        redacted = notice(a, b)
        self.assertIn("signature", redacted)
        self.assertNotIn(h.code, str(redacted))
        self.assertNotIn("events", redacted)
        for change in (dict(revision=7), dict(admission="a" * 64), dict(signature="b" * 128),
                       dict(digest="f" * 64), dict(events=a.doc["proof"])):
            with self.assertRaises(ValueError):
                removal.accept(b, a.code, redacted | change)
        self.assertFalse(b.paused())
        removal.accept(b, a.code, redacted)
        self.assertEqual(b.get(removal.RECEIPT)["revision"], 4)
        self.assertNotIn(h.code, str(screens.snapshot(b)))

    async def test_known_second_lead_can_only_send_a_complete_proof(self):
        a, b = self.a, self.b
        h = await self.new("assistant")
        self.enroll(a, h, "assistant", head=True)
        b.adopt(roster.for_peer(a.doc, b.code), a.code)
        settings.act(b, "approve-heads", settings.activity(b, "approve-heads"))
        remove(h, b)
        proof = notice(h, b)
        self.assertIn("events", proof)
        forged = dict(project=proof["project"], recipient=b.code, base=proof["base"],
                      admission=gov.digest(b.doc["admissions"][b.code]), revision=4, digest=gov.fingerprint(h.doc))
        forged["signature"] = roster.sign(h.key, removal.PURPOSE, forged)
        with self.assertRaises(ValueError):
            removal.accept(b, h.code, forged)
        self.assertFalse(b.paused())
        removal.accept(b, h.code, proof)
        self.assertTrue(b.paused())

    async def test_creator_revokes_a_head_and_all_outstanding_invitations(self):
        from codex_pair import project_join as join

        a = self.a
        h, applicant = await self.new("other-head"), await self.new("applicant")
        self.enroll(a, h, "assistant", head=True)
        secret, application = self.request(h, applicant, "writer")
        self.assertTrue(join.pending(h))
        remove(a, h)
        message = notice(a, h)
        self.assertNotIn(h.code, message["events"][-1]["heads"])
        removal.accept(h, a.code, message)
        self.assertTrue(h.get("departed"))
        self.assertIsNone(h.get("project_invitation"))
        with self.assertRaises(ValueError):
            join.submit(h, secret, application, applicant.code)
        with self.assertRaises(ValueError):
            join.configure(h, "replacement")
        self.assertNotIn(applicant.code, a.team)

    async def test_all_mode_checks_a_head_before_a_worker_with_a_newer_directory(self):
        a, b, c = await self.new("shared", "all"), await self.new("artist"), await self.new("writer")
        self.enroll(a, c, "writer")
        self.enroll(a, b, "artist")
        c.adopt(a.doc, a.code)
        remove(a, b)
        c.adopt(a.doc, a.code)
        hub = SimpleNamespace(links={}, known=set())
        worker, head, returning = (LocalLink(p, 0, hub) for p in (c, a, b))
        for link in (worker, head, returning):
            await link.start()
            self.addCleanup(link.lock.close)
        self.assertNotIn(b.code, c.team)
        with self.assertRaisesRegex(ValueError, "исключены"):
            returning.synchronize()
        self.assertTrue(b.get("departed"))
        self.assertFalse(a.paused() or c.paused())

    async def test_local_connection_stops_after_receiving_proof(self):
        a, b = self.a, self.b
        task = b.send("task", "Check this", to="lead")[0]["id"]
        remove(a, b)
        hub = SimpleNamespace(links={}, known=set())
        first, second = LocalLink(a, 0, hub), LocalLink(b, 0, hub)
        await first.start()
        self.addCleanup(first.lock.close)
        await second.start()
        await asyncio.wait_for(second.serve(), 8)
        self.assertNotIn(b.code, hub.links)
        self.assertIn(a.code, hub.links)
        restored = await self.reopen(b)
        self.assertTrue(restored.paused())
        self.assertIsNone(restored.prepare_delivery(a.code, task))
        with self.assertRaisesRegex(ValueError, "исключены"):
            await LocalLink(restored, 0, hub).start()

    async def test_returning_after_profile_change_and_repeated_removal_of_other_peers(self):
        a, b = self.a, self.b
        stale = b.doc
        update(a, b, status="Ready")
        remove(a, b)
        c = await self.new("other")
        self.enroll(a, c, "other")
        remove(a, c)
        first = removal.reply(a, b.code, stale["revision"], gov.fingerprint(stale))
        self.assertEqual(first["events"][-1]["revision"], 4)
        self.assertEqual(removal.last(stale["proof"] + first["events"],
                                      gov.digest(stale["admissions"][b.code])), 4)
        self.assertNotIn(c.code, str(first))
        with self.assertRaises(ValueError):
            removal.accept(b, a.code, first)
        removal.accept(b, a.code, notice(a, b))
        self.assertEqual(b.get(removal.RECEIPT)["revision"], 4)
