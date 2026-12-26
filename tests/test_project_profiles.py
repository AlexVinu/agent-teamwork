"""Changing signed project profiles without a second invitation or new permissions."""

import copy
import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from codex_pair import governance as gov, project_profiles as profiles, project_revisions as revisions
from codex_pair import project_roster as roster, settings, synchronization as sync, tools
from codex_pair.membership import encode, validate
from codex_pair.store import Project
from test_governance import permit
from test_project_join import Fixture


def fields(p, **changes):
    return {k: v for k, v in p.team[p.code].items() if k != "version"} | changes


def decide(p, decision, **options):
    plan = profiles.plan(p, decision, **options)
    return profiles.act(p, decision, plan, **options)


def confirm(p, other):
    for mine, peer in ((p, other), (other, p)):
        sync.record(mine, peer.code, mine.doc, "current")


def pending(p):
    return p.get(profiles.PENDING)["delivery"]


def deliver(sender, target, *, ack=True):
    item = pending(sender)
    raw = sender.prepare_delivery(target.code, item, expected=sender.doc)
    assert raw is not None
    target.receive(sender.code, json.loads(raw), expected=target.doc)
    if ack:
        sender.finish_delivery(target.code, item, accepted=True)
    return json.loads(raw)


def update(author, target, **changes):
    confirm(author, target)
    decide(author, "propose", target=target.code, member=fields(target, **changes))
    deliver(author, target)
    decide(target, "accept")
    deliver(target, author)
    decide(author, "publish")
    target.adopt(roster.for_peer(author.doc, target.code), author.doc["owner"])


class Profiles(Fixture, unittest.IsolatedAsyncioTestCase):
    async def test_profile_created_at_admission_can_be_revised_and_removed(self):
        author, guest = await self.new("boss", "heads"), await self.new("new")
        self.enroll(author, guest, "reviewer", routing=[], role="Expert", skills=["Logic"])
        permit(author, guest)
        permit(guest, author)
        update(author, guest, routing=["work"], status="Available")
        self.assertEqual(guest.team[guest.code]["version"], 2)
        self.assertEqual(guest.team[guest.code]["skills"], ["Logic"])
        self.assertFalse(author.allowed(guest.code) or guest.allowed(author.code))
        change = roster.manage(author, guest.code, "remove")
        self.assertNotIn(guest.code, change["members"])
        validate(change, author.code)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.a, self.b = await self.new("a", "listed"), await self.new("b")
        self.enroll(self.a, self.b, "artist")
        permit(self.a, self.b)
        permit(self.b, self.a)
        confirm(self.a, self.b)

    async def test_real_transport_keeps_private_profile_out_of_the_worker_directory(self):
        a, b = self.a, self.b
        c = await self.new("c")
        self.enroll(a, c, "other")
        owner, worker = await self.links(a, b)
        await owner.deliver(b.code, self.queued(a, b))
        old = a.doc
        changes = fields(b, role="Designer", skills=["scenes"], status="Review", instructions="Art style sheet")
        decide(a, "propose", target=b.code, member=changes)
        self.assertEqual(a.doc, old)
        await owner.deliver(b.code, pending(a))
        self.assertEqual(profiles.state(b)["stage"], "received")
        preview = profiles.plan(b, "accept")
        self.assertNotIn(c.code, str(preview))
        self.assertNotIn("other", preview["contacts"].values())
        self.assertEqual(preview["after"]["skills"], ["scenes"])
        self.assertNotIn("Art style sheet", str(tools.status(b)))
        with self.assertRaises(ValueError):
            await tools.action(b, "apply_project_profile", preview)
        profiles.act(b, "accept", preview)
        self.assertEqual(b.team[b.code]["role"], "Member")
        await worker.deliver(a.code, pending(b))
        self.assertEqual(a.doc, old)
        self.assertEqual(profiles.state(a)["stage"], "approved")
        decide(a, "publish")
        self.assertEqual(a.team[b.code], dict(changes, version=2))
        self.assertFalse(a.confirmed(b.code))
        await owner.deliver(b.code, self.queued(a, b))
        self.assertTrue(b.confirmed(a.code))
        self.assertTrue(b.allowed(a.code))
        self.assertIsNone(profiles.state(b))
        self.assertEqual(b.team[b.code], a.team[b.code])
        view = roster.for_peer(a.doc, c.code)
        c.adopt(view, a.code)
        self.assertEqual(view["directory"], [dict(name="artist", role="Designer")])
        for private in (b.code, "scenes", "Review", "Art style sheet"):
            self.assertNotIn(private.encode(), encode(view))
        self.assertNotIn("Art style sheet", str(tools.mcp_output(a, "status", tools.status(a))))
        self.assertFalse(c.allowed(b.code))

    async def test_description_keeps_grants_and_scope_change_revokes_only_affected_links(self):
        a, b = self.a, self.b
        c = await self.new("c")
        self.enroll(a, c, "other")
        b.adopt(roster.for_peer(a.doc, b.code), a.code)
        permit(a, b, c)
        first = a.send("task", "Art work", to="artist")[0]["id"]
        second = a.send("task", "Another", to="other")[0]["id"]
        update(a, b, status="Ready")
        self.assertTrue(a.allowed(b.code) and b.allowed(a.code))
        update(a, b, routing=["work"], areas=["art"])
        self.assertEqual(b.team[b.code]["version"], 3)
        self.assertNotIn(b.code, a.policy["directions"])
        self.assertFalse(a.allowed(b.code) or b.allowed(a.code))
        self.assertTrue(a.allowed(c.code))
        self.assertFalse(b.get("accept_files"))
        for key, status in ((first, "revoked"), (second, "queued")):
            self.assertEqual(a.db.execute("SELECT status FROM q WHERE id=?", (key,)).fetchone(), (status,))
        with self.assertRaises(ValueError):
            a.send("task", "Not reviewed", to="artist", area="art")

    async def test_offline_roundtrip_change_never_restores_previous_access(self):
        lead, x, y = await self.new("lead", "all"), await self.new("x"), await self.new("y")
        self.enroll(lead, x, "x")
        self.enroll(lead, y, "y")
        x.adopt(lead.doc, lead.code)
        permit(lead, x)
        permit(x, lead)
        permit(y, x, lead)
        before = y.doc
        update(lead, x, routing=["work"], areas=["art"])
        permit(lead, x)
        permit(x, lead)
        update(lead, x, routing=["assign", "work"], areas=[])
        self.assertTrue(y.allowed(x.code))
        y.adopt(lead.doc, lead.code)
        self.assertEqual(y.team[x.code]["version"], 3)
        self.assertFalse(y.allowed(x.code))
        self.assertTrue(y.allowed(lead.code))
        self.assertEqual(gov.removed_since(before, y.doc), {x.code})
        with self.assertRaises(ValueError):
            y.adopt(before, lead.code)

    async def test_reject_duplicate_and_stale_human_decisions(self):
        a, b = self.a, self.b
        request = dict(target=b.code, member=fields(b, role="Writer"))
        original = a.doc
        decide(a, "propose", **request)
        offer = deliver(a, b, ack=False)
        preview = profiles.plan(b, "accept")
        deliver(a, b)
        self.assertEqual(preview, profiles.plan(b, "accept"))
        with self.assertRaises(ValueError):
            profiles.act(b, "accept", dict(preview, after=dict(preview["after"], role="Owner")))
        decide(b, "decline")
        self.assertEqual(profiles.state(b)["stage"], "declined")
        deliver(b, a)
        with self.assertRaises(ValueError):
            decide(a, "publish")
        decide(a, "dismiss")
        decide(b, "dismiss")
        b.receive(a.code, offer, expected=b.doc)
        self.assertIsNone(profiles.state(b))
        decide(a, "propose", **request)
        deliver(a, b)
        with self.assertRaises(ValueError):
            profiles.act(b, "accept", preview)
        self.assertEqual(a.doc, original)

    async def test_approval_survives_restart_but_changed_project_and_revoked_rights_do_not(self):
        a, b = self.a, self.b
        decide(a, "propose", target=b.code, member=fields(b, status="Review"))
        deliver(a, b)
        b.db.close()
        resumed = Project(b.root, b.state)
        await resumed.verify()
        self.addCleanup(resumed.db.close)
        decide(resumed, "accept")
        old = pending(resumed)
        permit(resumed)
        self.assertIsNone(resumed.prepare_delivery(a.code, old))
        with self.assertRaises(ValueError):
            decide(resumed, "resend")
        permit(resumed, a)
        decide(resumed, "resend")
        deliver(resumed, a)
        preview = profiles.plan(a, "publish")
        self.enroll(a, await self.new("joiner"), "joiner")
        with self.assertRaises(ValueError):
            profiles.act(a, "publish", preview)
        resumed.adopt(roster.for_peer(a.doc, resumed.code), a.code)
        self.assertIsNone(profiles.state(resumed))
        self.assertEqual(resumed.team[resumed.code]["status"], "—")

    async def test_only_the_target_and_author_can_confirm_the_exact_update(self):
        a, b = self.a, self.b
        before = a.doc
        for changes in (dict(role="Head"), dict(name="renamed"), dict(manager=a.code), dict(status=b.code),
                        dict(routing=["assign", "across"]), dict(areas=["/art"]), dict(status="—"),
                        dict(instructions="TOKEN=" + "X"*40), dict(version=17)):
            with self.assertRaises(ValueError, msg=str(changes)[:25]):
                decide(a, "propose", target=b.code, member=fields(b, **changes))
        with self.assertRaises(ValueError):
            decide(b, "propose", target=b.code, member=fields(b, role="New"))
        decide(a, "propose", target=b.code, member=fields(b, role="New"))
        original = json.loads(a.prepare_delivery(b.code, pending(a)))
        for key, value in (("role", "Other"), ("instructions", "different"), ("areas", ["art"])):
            altered = copy.deepcopy(original)
            altered["profile"]["offer"]["member"][key] = value
            with self.assertRaises(ValueError):
                b.receive(a.code, altered, expected=b.doc)
            self.assertIsNone(profiles.state(b))
        deliver(a, b)
        decide(b, "accept")
        delivered = deliver(b, a)
        changed = copy.deepcopy(delivered)
        changed["profile"]["decision"] = "decline"
        with self.assertRaises(ValueError):
            a.receive(b.code, changed, expected=a.doc)
        decide(a, "publish")
        tampered = copy.deepcopy(a.doc)
        tampered["members"][b.code]["role"] = "Other"
        with self.assertRaises(ValueError):
            validate(tampered, a.code)
        with self.assertRaises(ValueError):
            roster.publish(a.key, a.doc, a.doc["project"], before["members"], [a.code], before["admissions"], [])
        self.assertEqual(a.team[b.code]["role"], "New")

    async def test_two_successive_edits_do_not_prevent_later_revocation(self):
        a, b = self.a, self.b
        original = a.doc
        update(a, b, role="Writer")
        one = a.doc
        update(a, b, role="Reviewer")
        two = a.doc
        a.adopt(roster.manage(a, b.code, "remove"), a.code)
        for doc in (original, one, two):
            grant = doc["admissions"][b.code]
            self.assertIn(gov.digest(grant), roster.revoked(a.doc))
            with self.assertRaises(ValueError):
                roster.publish(a.key, a.doc, a.doc["project"], doc["members"], [a.code], doc["admissions"], [])

    async def test_local_head_and_messaging_restrictions(self):
        a, b = self.a, self.b
        permit(a)
        with self.assertRaises(ValueError):
            decide(a, "propose", target=b.code, member=fields(b, status="Away"))
        decide(a, "propose", target=a.code, member=fields(a, status="Away"))
        self.assertEqual(a.team[a.code]["status"], "Away")
        b.adopt(roster.for_peer(a.doc, b.code), a.code)
        self.assertFalse(b.paused())
        self.assertEqual(b.team[a.code]["version"], 2)

    async def test_invalid_graph_and_unauthorized_control_are_rejected(self):
        a, b = self.a, self.b
        token = gov.digest(a.doc["admissions"][b.code])
        for update_map in ({token: dict(next=token, scope=False)}, {token: dict(next=a.code, scope=0)},
                           {token: dict(next=b.code, scope=False), b.code: dict(next=token, scope=False)}):
            with self.assertRaises(ValueError):
                revisions.combine([[dict(profiles=update_map, resolves=[a.code])]])
        decide(a, "propose", target=b.code, member=fields(b, skills=["art"]))
        packet = json.loads(a.prepare_delivery(b.code, pending(a)))
        sync.invalidate(b)
        with self.assertRaises(ValueError):
            b.receive(a.code, packet, expected=b.doc)
        confirm(a, b)
        with self.assertRaises(ValueError):
            b.receive(a.code, dict(packet, text="anything"), expected=b.doc)
        permit(b)
        with self.assertRaises(ValueError):
            b.receive(a.code, packet, expected=b.doc)
        self.assertIsNone(profiles.state(b))

    async def test_cli_requires_explicit_human_confirmation_of_each_signature_and_publication(self):
        a, b = self.a, self.b
        path = self.home / "sample.json"
        path.write_bytes(encode(fields(b, status="Testing", skills=["Level design"])))
        proposal = dict(key=b.code, path=path)
        with self.assertRaises(ValueError), patch.object(sys.stdin, "isatty", return_value=False):
            await settings.cli(a, "member", **proposal)
        with (redirect_stdout(io.StringIO()) as stdout,
              patch.object(sys.stdin, "isatty", return_value=True),
              patch.object(sys.stdout, "isatty", return_value=True),
              patch("builtins.input", side_effect=["no", "yes", "yes", "yes"]) as confirm_local):
            with self.assertRaises(ValueError):
                await settings.cli(a, "member", **proposal)
            self.assertFalse(profiles.state(a))
            await settings.cli(a, "member", **proposal)
            deliver(a, b)
            await settings.cli(b, "profile", operation="accept")
            deliver(b, a)
            await settings.cli(a, "profile", operation="publish")
            self.assertEqual(confirm_local.call_count, 4)
        self.assertIn("Level design", stdout.getvalue())
        self.assertEqual(a.team[b.code]["status"], "Testing")
        self.assertIsNone(profiles.state(a))

    async def test_concurrent_head_changes_preserve_consent_and_revocation(self):
        from codex_pair import project_resolution as resolve

        for label, removing, longer in (("x", True, False), ("y", False, False), ("z", False, True)):
            a, h = await self.new(label + "founder", "heads"), await self.new(label + "lead")
            b, c = await self.new(label + "b"), await self.new(label + "c")
            self.enroll(a, h, "second", head=True)
            self.enroll(a, b, "writer")
            h.adopt(a.doc, a.code)
            permit(h, b)
            permit(b, h)
            original = a.doc["admissions"][b.code]
            if removing:
                a.adopt(roster.manage(a, b.code, "remove"), a.code)
            else:
                self.enroll(a, c, "other")
            update(h, b, role="Designer", skills=["Physics"])
            if longer:
                update(h, b, status="Testing")
            with self.assertRaises(ValueError):
                sync.reconcile(a, h.code, h.doc)
            view = resolve.preview(a)
            self.assertEqual(b.code in view["members"], not removing)
            with self.assertRaises(ValueError):
                resolve.apply(a, dict(view, members={}))
            resolve.apply(a, view)
            sync.reconcile(h, a.code, a.doc)
            self.assertEqual(h.doc, a.doc)
            if removing:
                self.assertNotIn(b.code, a.team)
                self.assertIn(gov.digest(original), roster.revoked(a.doc))
            else:
                b.adopt(roster.for_peer(a.doc, b.code), a.code)
                self.assertEqual(b.team[b.code]["version"], 3 if longer else 2)
                self.assertEqual(b.team[b.code]["role"], "Designer")
                self.assertNotIn(b.code.encode(), encode(roster.for_peer(a.doc, c.code)))
                self.assertNotIn(b"Physics", encode(roster.for_peer(a.doc, c.code)))

    async def test_unrelated_branch_never_loses_the_latest_member_profile(self):
        from codex_pair import project_resolution as resolve

        a, h = await self.new("owner", "all"), await self.new("second")
        x, y = await self.new("x"), await self.new("y")
        self.enroll(a, h, "second", head=True)
        self.enroll(a, x, "x")
        self.enroll(a, y, "y")
        h.adopt(a.doc, a.code)
        x.adopt(a.doc, a.code)
        for left, right in ((a, x), (x, a), (h, y), (y, h)):
            permit(left, right)
        update(a, x, role="Writer")
        update(h, y, role="Reviewer", areas=["scenes"])
        with self.assertRaises(ValueError):
            sync.reconcile(a, h.code, h.doc)
        resolve.apply(a, resolve.preview(a))
        for p in (h, x, y):
            p.adopt(a.doc, a.code)
            self.assertEqual(p.team[x.code]["role"], "Writer")
            self.assertEqual(p.team[y.code]["role"], "Reviewer")
            self.assertEqual(p.team[y.code]["areas"], ["scenes"])
        z = await self.new("new")
        self.enroll(a, z, "later")
        self.assertEqual(z.team[x.code]["role"], "Writer")
        self.assertEqual(z.team[y.code]["skills"], [])

    async def test_new_routing_preserves_local_limits_and_allows_scoped_reauthorization(self):
        from codex_pair import contact_access

        a, b = self.a, self.b
        b.configure(["message", "task", "answer"], [], [], daily=3, repeats=2, per_sender=1,
                    directions=b.policy["directions"])
        update(a, b, routing=["work"], areas=["art"])
        self.assertFalse(a.allowed(b.code) or b.allowed(a.code))
        params = dict(key=a.code, profile=b.code, revision=b.doc["revision"], epoch=b.grant_epoch(),
                      files=[], directions=["in.task", "out.answer", "in.message", "out.message"])
        contact_access.apply(b, contact_access.preview(b, **params), **params)
        self.assertTrue(b.allowed(a.code))
        self.assertFalse(a.allowed(b.code))
        self.assertEqual([b.policy[limit] for limit in ("daily", "repeats", "per_sender")], [3, 2, 1])
        self.assertFalse(b.policy["auto"])
        with self.assertRaises(ValueError):
            contact_access.preview(b, **dict(params, epoch=b.grant_epoch(), directions=["out.task"]))

    async def test_interrupted_proposal_can_be_superseded_with_the_original_author(self):
        a, b = self.a, self.b
        decide(a, "propose", target=b.code, member=fields(b, role="Review"))
        deliver(a, b)
        decide(b, "accept")
        previous = json.loads(b.prepare_delivery(a.code, pending(b)))
        for p in (a, b):
            decide(p, "dismiss")
        decide(a, "propose", target=b.code, member=fields(b, role="Design"))
        deliver(a, b)
        with self.assertRaises(ValueError):
            a.receive(b.code, previous, expected=a.doc)
        decide(b, "accept")
        deliver(b, a)
        decide(a, "publish")
        self.assertEqual(a.team[b.code]["role"], "Design")

    async def test_hidden_workers_never_receive_another_workers_profile_changes(self):
        lead = await self.new("hidden", "heads")
        x, y = await self.new("first"), await self.new("second")
        self.enroll(lead, x, "one")
        self.enroll(lead, y, "two")
        x.adopt(roster.for_peer(lead.doc, x.code), lead.code)
        permit(lead, x)
        permit(x, lead)
        update(lead, x, role="DesignTester", status="Running", instructions="private note")
        view = roster.for_peer(lead.doc, y.code)
        y.adopt(view, lead.code)
        for text in (x.code, "DesignTester", "private note", "Running", '"one"'):
            self.assertNotIn(text.encode(), encode(view))
        self.assertFalse(view["directory"])
        self.assertEqual(set(y.team), {y.code, lead.code})
