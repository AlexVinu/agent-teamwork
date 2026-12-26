"""Admission and contact visibility with disposable profiles and real loopback transport."""

import copy
import json
import secrets
import tempfile
import unittest
from contextlib import AsyncExitStack
from pathlib import Path
from unittest.mock import patch

from codex_pair import account, consent, git_review, governance as gov, project_join as join
from codex_pair import project_roster as roster, settings, synchronization as sync, tools
from codex_pair.membership import encode, validate
from codex_pair.privacy import secret_check
from codex_pair.store import Project
from fake_vault import use_test_vault
from test_governance import permit
from test_network_processes import addresses, listening
from test_team import identity


class Fixture:
    async def asyncSetUp(self):
        use_test_vault(self)
        self.enterContext(patch.object(account, "identity", identity))
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    async def new(self, label, mode=None, *, root=None):
        root = root or self.home / label
        root.mkdir(exist_ok=True)
        project = Project(root, self.home / (label + "-state"))
        if mode:
            await project.create("lead", project_title="Game", visibility=mode)
        else:
            await project.create()
        self.addCleanup(project.db.close)
        return project

    def request(self, owner, user, name, **options):
        grant = join.configure(owner, name, **options)
        secret = join.issue(owner, grant, secrets.token_hex(32), confirmed=True)
        offer = join.pending(owner, secret)["offer"]
        view = join.preview(user, offer)
        return secret, join.apply(user, offer, confirmed=view)

    def enroll(self, owner, user, name, **options):
        secret, request = self.request(owner, user, name, **options)
        result = join.submit(owner, secret, request, user.code)
        if not options.get("automatic"):
            self.assertIsNone(result)
            self.assertNotIn(user.code, owner.team)
            result = join.decide(owner, join.pending(owner), approve=True)
        self.assertEqual(join.submit(owner, secret, request, user.code), result)
        join.finish(user, result)
        self.assertEqual(sync.digest(owner.doc), sync.digest(user.doc))
        self.assertFalse(user.allowed(owner.code))
        return result

    def queued(self, p, peer):
        return p.db.execute("SELECT id FROM q WHERE kind='roster' AND peer=? AND status='queued'",
                            (peer.code,)).fetchone()[0]

    async def links(self, *projects):
        routes = addresses(projects)
        stack = await self.enterAsyncContext(AsyncExitStack())
        return [await stack.enter_async_context(listening(p, routes[p.code], routes)) for p in projects]


class ProjectContacts(Fixture, unittest.IsolatedAsyncioTestCase):
    async def test_model_plan_two_private_specialists_receive_only_their_approved_part(self):
        a = await self.new("owner", "heads")
        b, c = await self.new("artist"), await self.new("inspector")
        self.enroll(a, b, "artist", areas=["art"], routing=["work"], automatic=True)
        self.enroll(a, c, "inspector", areas=["qa"], routing=["work"])
        permit(a, b, c)
        permit(b, a)
        permit(c, a)
        owner, worker, reviewer = await self.links(a, b, c)
        for user in (b, c):
            await owner.deliver(user.code, self.queued(a, user))
        draft = [dict(id="verify", text="Independent check", criteria="Report contrast",
                      area="qa", review_of="palette"),
                 dict(id="palette", text="Select colors", criteria="Three swatches", area="art")]
        args = dict(draft=draft, max_tasks=2, max_per_agent=1)
        preview = await tools.action(a, "plan", args)
        self.assertEqual([r["to"] for r in preview["parts"]], ["artist", "inspector"])
        with self.assertRaises(ValueError):
            await tools.action(a, "plan", dict(args, draft=[dict(draft[1], to="inspector")]))
        held = await tools.action(a, "plan", dict(args, request_review=True))
        self.assertFalse(a.progress())
        key = held["request"]
        first, check = await consent.decide(a, key, await consent.decide(a, key))
        self.assertIsNone(a.prepare_delivery(c.code, check["id"]))
        await owner.deliver(b.code, first["id"])
        self.assertIn("Three swatches", b.read(first["id"])["text"])
        self.assertNotIn(c.code, str(b.doc))
        answer, = b.send("answer", "Confidential colors", parent=first["id"])
        await worker.deliver(a.code, answer["id"])
        await owner.deliver(c.code, check["id"])
        packet = c.read(check["id"])
        self.assertIn("Report contrast", packet["text"])
        for value in (b.code, "artist", "Confidential colors", "Three swatches", first["id"]):
            self.assertNotIn(value, str([packet, c.doc, c.history()]))
        reply, = c.send("answer", "Contrast checked", parent=check["id"])
        await reviewer.deliver(a.code, reply["id"])
        self.assertEqual([part["status"] for part in a.progress(first["batch"])], ["answered", "answered"])

    async def test_initial_profile_respects_directory_visibility_including_reconnect(self):
        private = dict(status="On leave", skills=["Terrain", "Particles"], instructions="Use the palette",
                       areas=["scenery"], routing=["work"], role="Artist")
        for mode in roster.VISIBILITY:
            owner = await self.new("owner" + mode, mode)
            a, b = await self.new("a" + mode), await self.new("b" + mode)
            self.enroll(owner, a, "earlier")
            self.enroll(owner, b, "artist", automatic=True, **private)
            self.assertEqual(b.team[b.code], dict(name="artist", version=1, manager=None, **private))
            self.assertEqual(b.team[b.code], owner.team[b.code])
            wire = owner.prepare_delivery(a.code, self.queued(owner, a))
            a.receive(owner.code, sync.decode(wire))
            await a.verify()
            message = wire + encode([a.doc, settings.history(a.doc)])
            for value in (b.code, "On leave", "Terrain", "Particles", "Use the palette", "scenery"):
                self.assertEqual(value.encode() in message, mode == roster.ALL, (mode, value))
            self.assertEqual(b"Artist" in message, mode != roster.HEADS)
            for peer in (owner, a, b):
                view = tools.status(peer)
                self.assertEqual("Use the palette" in str(view), peer is not a or mode == roster.ALL)
                model = tools.mcp_output(peer, "status", view)
                for item in ("Use the palette", "Artist", "On leave", "Terrain", "Particles"):
                    self.assertNotIn(item, model)
            self.assertFalse(owner.allowed(b.code) or b.allowed(owner.code))

    async def test_initial_signed_directions_restrict_tasks_even_after_local_permission(self):
        from codex_pair import contact_access

        for i, flags in enumerate(([], ["assign"], ["work"], ["assign", "work"])):
            a, b = await self.new(f"a{i}", "heads"), await self.new(f"b{i}")
            self.enroll(a, b, "member", role="owner", routing=flags, areas=["art"])
            self.assertNotIn(b.code, gov.heads(b.doc))
            self.assertFalse(a.allowed(b.code) or b.allowed(a.code))
            for code, flag in (("out.task", "assign"), ("in.task", "work")):
                options = dict(key=a.code, profile=b.code, revision=b.doc["revision"], epoch=b.grant_epoch(),
                               files=[], directions=[code])
                if flag in flags:
                    contact_access.preview(b, **options)
                else:
                    with self.assertRaises(ValueError):
                        contact_access.preview(b, **options)
            permit(a, b)
            permit(b, a)
            for me, peer, flag in ((a, b, "work"), (b, a, "assign")):
                sync.record(me, peer.code, me.doc, "current")
                person = peer.team[peer.code]["name"]
                with self.assertRaises(ValueError):
                    me.send("task", "wrong area", to=person, area="other")
                if flag in flags:
                    self.assertTrue(me.send("task", "check scene", to=person, area="art"))
                else:
                    with self.assertRaises(ValueError):
                        me.send("task", "not permitted", to=person, area="art")

    async def test_admission_rejects_noncanonical_profiles_even_with_both_signatures(self):
        a, b = await self.new("one", "heads"), await self.new("two")
        grant = join.configure(a, "analyst", routing=[], status="Review", skills=["Scenes"])
        secret = join.issue(a, grant, secrets.token_hex(32), confirmed=True)
        offer = join.pending(a, secret)["offer"]
        for diff in (dict(version=True), dict(version=2), dict(manager=a.code),
                     dict(routing=["assign", "work", "across"]), dict(routing=["work", "assign"]),
                     dict(routing=["work", "work"]), dict(routing=None), dict(routing=["tool"]),
                     dict(skills=["UI", "ui"]), dict(skills=[a.code]), dict(status=" Review"),
                     dict(role="Head"), dict(instructions="~/example/document"),
                     dict(instructions=a.key.to_bytes().hex()), dict(instructions="S" * 8001),
                     dict(areas=["bad/", "paths"]), dict(extra=True)):
            with self.subTest(field=next(iter(diff))):
                member = {**offer["member"], **diff}
                altered = {k: v for k, v in offer.items() if k != "signature"} | dict(member=member)
                altered["signature"] = roster.sign(a.key, b"offer:", altered)
                receipt = roster.consent(b.key, offer["project"], member, False, gov.digest(altered))
                with self.assertRaises(ValueError):
                    join.preview(b, altered)
                with self.assertRaises(ValueError):
                    roster.verify_consent(b.code, offer["project"], member, False, receipt)
        self.assertNotIn(b.code, a.team)
        self.assertFalse(b.doc)

    async def test_local_initial_directions_bound_to_review_and_both_signatures(self):
        from codex_pair import project_dialogs

        a = await self.new("one", "listed")
        b = await self.new("two", root=a.root)
        grant = join.configure(a, "writer", routing=[], instructions="Background material")
        plan = join.local_plan(a, b, grant)
        self.assertIn("Background material", project_dialogs.local_summary(plan))
        revised = join.configure(a, "writer", routing=["assign"], instructions="Background material")
        with self.assertRaises(ValueError):
            join.local_join(a, b, revised, confirmed=plan)
        self.assertFalse(b.doc)
        join.local_join(a, b, grant, confirmed=plan)
        self.assertEqual(a.team[b.code]["routing"], [])
        self.assertFalse(a.allowed(b.code) or b.allowed(a.code))
        altered = copy.deepcopy(a.doc)
        altered["members"][b.code]["routing"] = ["assign"]
        with self.assertRaises(ValueError):
            roster.verify_consent(b.code, altered["project"], altered["members"][b.code], False,
                                  altered["admissions"][b.code])

    async def test_sync_preview_matches_the_recipients_view_in_each_mode(self):
        from codex_pair import directory, screens

        for mode in roster.VISIBILITY:
            a = await self.new("a" + mode, mode)
            b, c = await self.new("b" + mode), await self.new("c" + mode)
            self.enroll(a, b, "writer")
            self.enroll(a, c, "reader", role="Designer", automatic=True)
            plan = settings.activity(a, "sync", peer=b.code)
            view = roster.for_peer(a.doc, b.code)
            self.assertEqual(plan["targets"], [b.code])
            self.assertEqual(plan["members"], view["members"])
            self.assertEqual(plan["scopes"][b.code]["directory"], view["directory"])
            preview = settings.sync_summary(plan)
            self.assertIn(b.code, preview)
            self.assertIn(a.doc["project"]["id"], preview)
            for content in [preview, json.dumps(plan)]:
                self.assertEqual(c.code in content, mode == roster.ALL)
                self.assertEqual("Designer" in content, mode != roster.HEADS)
                self.assertNotIn("directions", content)
            with self.assertRaises(ValueError):
                settings.act(a, "sync", plan, peer=c.code)
            with self.assertRaises(ValueError):
                settings.act(a, "sync", plan)
            b.adopt(view, a.code)
            state = screens.snapshot(b)
            self.assertTrue(directory.can_sync(state, a.code))
            self.assertFalse(directory.can_sync(state, b.code))
            self.assertEqual(directory.can_sync(state, c.code), mode == roster.ALL)
            self.assertFalse(directory.can_sync(state, "listed/reader"))
            if mode != roster.ALL:
                with self.assertRaises(ValueError):
                    settings.activity(b, "sync", peer=c.code)
            group = settings.activity(a, "sync")
            self.assertEqual(set(group["targets"]), {b.code, c.code})
            self.assertEqual(group["scopes"][b.code], plan["scopes"][b.code])
            self.assertIn(c.code, settings.sync_summary(group))

    async def test_selective_sync_only_invalidates_one_contact_until_an_actual_ack(self):
        from codex_pair import directory, screens, team_controls

        a = await self.new("a", "listed")
        b, c = await self.new("b"), await self.new("c")
        self.enroll(a, b, "writer")
        self.enroll(a, c, "reader")
        permit(a, b, c)
        permit(b, a)
        permit(c, a)
        owner, writer, reader = await self.links(a, b, c)
        for guest in (b, c):
            await owner.deliver(guest.code, self.queued(a, guest))
        jobs = []
        for link in (writer, reader):
            key = link.p.send("task", "Check textures", to="lead")[0]["id"]
            await link.deliver(a.code, key)
            jobs.append(key)
        access = a.policy
        view = settings.activity(a, "sync", peer=b.code)
        for _ in range(2):
            settings.act(a, "sync", view, peer=b.code)
        selected = self.queued(a, b)
        self.assertEqual(a.db.execute("SELECT id FROM q WHERE kind='roster' AND status='queued'").fetchall(),
                         [(selected,)])
        self.assertFalse(a.confirmed(b.code))
        self.assertTrue(a.confirmed(c.code))
        self.assertEqual(a.policy, access)
        with self.assertRaisesRegex(ValueError, "совпадение"):
            a.visible(a.read(jobs[0]))
        self.assertEqual(a.visible(a.read(jobs[1]))["text"], "Check textures")
        state = screens.snapshot(a)
        self.assertEqual(state["previous_sync"], {b.code: 3})
        self.assertNotIn(b.code, state["sync"])
        self.assertNotIn("previous_sync", tools.status(a))
        self.assertIn("В очереди до подключения", directory.card(state, b.code))
        self.assertIn("Последняя подтверждённая версия 3", team_controls.details(state))
        self.assertIn("Ожидает сверки", directory.sync_label(dict(state, running=True), b.code))
        self.assertIn("Согласовано · 3", directory.card(state, c.code))
        await owner.deliver(b.code, selected)
        self.assertTrue(a.confirmed(b.code))
        self.assertFalse(sync.previous(a))
        self.assertEqual(a.visible(a.read(jobs[0]))["text"], "Check textures")
        self.assertEqual(a.policy, access)

    async def test_previous_revision_is_diagnostic_and_forgotten_after_removal(self):
        from codex_pair import directory, screens

        a = await self.new("a", "heads")
        b, c = await self.new("b"), await self.new("c")
        self.enroll(a, b, "writer")
        sync.record(a, b.code, a.doc, "current")
        stale = settings.activity(a, "sync", peer=b.code)
        self.enroll(a, c, "reader")
        with self.assertRaises(ValueError):
            settings.act(a, "sync", stale, peer=b.code)
        self.assertEqual(sync.previous(a), {b.code: 2})
        self.assertFalse(a.confirmed(b.code))
        self.assertIn("Последняя подтверждённая версия 2", directory.card(screens.snapshot(a), b.code))
        with a.db:
            a.db.execute("UPDATE roster_sync SET digest=? WHERE peer=?", ("0"*64, b.code))
        self.assertFalse(sync.previous(a))
        sync.record(a, b.code, a.doc, "current")
        a.adopt(roster.manage(a, b.code, "hold"), a.code)
        self.assertFalse(directory.can_sync(screens.snapshot(a), b.code))
        with self.assertRaises(ValueError):
            settings.activity(a, "sync", peer=b.code)
        self.assertNotIn(b.code, settings.activity(a, "sync")["targets"])
        a.adopt(roster.manage(a, b.code, "remove"), a.code)
        self.assertFalse(sync.previous(a))
        self.assertIsNone(a.db.execute("SELECT 1 FROM roster_sync WHERE peer=?", (b.code,)).fetchone())

    async def test_worker_requests_later_directory_without_opening_data_exchange(self):
        from codex_pair import directory, screens

        a = await self.new("a", "listed")
        b, c = await self.new("b"), await self.new("c")
        self.enroll(a, b, "writer")
        self.enroll(a, c, "reader", role="Artist")
        self.assertEqual(b.doc["revision"], 2)
        head, guest = await self.links(a, b)
        plan = settings.activity(b, "sync", peer=a.code)
        settings.act(b, "sync", plan, peer=a.code)
        await guest.deliver(a.code, self.queued(b, a))
        self.assertEqual(b.doc["revision"], 3)
        self.assertTrue(a.confirmed(b.code) and b.confirmed(a.code))
        self.assertEqual(b.doc["directory"], [dict(name="reader", role="Artist")])
        self.assertNotIn(c.code, json.dumps(screens.snapshot(b)))
        self.assertEqual(directory.contact(screens.snapshot(b), a.code), "Нет обмена")
        self.assertFalse(a.allowed(b.code))
        self.assertFalse(b.allowed(a.code))
        with self.assertRaises(ValueError):
            b.send("task", "Check textures", to="lead")
        await head.deliver(b.code, self.queued(a, b))
        self.assertEqual(set(b.team), {a.code, b.code})

    async def test_visibility_both_ways_including_history_status_and_queued_packets(self):
        for mode in roster.VISIBILITY:
            a = await self.new("a" + mode, mode)
            b, c = await self.new("b" + mode), await self.new("c" + mode)
            self.assertNotEqual(a.doc["project"]["id"], a.code)
            self.enroll(a, b, "writer")
            self.enroll(a, c, "reader", role="Designer", automatic=True)
            self.assertEqual(set(a.team), {a.code, b.code, c.code})
            for user, other, label in ((b, c, "reader"), (c, b, "writer")):
                wire = a.prepare_delivery(user.code, self.queued(a, user))
                user.receive(a.code, sync.decode(wire))
                visible = encode([user.doc, tools.status(user), settings.history(user.doc)]) + wire
                self.assertEqual(other.code.encode() in visible, mode == roster.ALL)
                self.assertEqual(label.encode() in visible, mode != roster.HEADS)
                self.assertEqual(user.doc["directory"] != [], mode == roster.LISTED)
                status = json.loads(tools.mcp_output(user, "status", tools.status(user)))
                self.assertEqual(status["connection"], {"id": a.doc["project"]["id"], "visibility": mode})
                self.assertEqual(status["heads"], [a.code])
                self.assertNotIn("Designer", json.dumps(status))
                self.assertEqual(status["directory"], [{"name": label}] if mode == roster.LISTED else [])
                self.assertEqual(other.code in json.dumps(status), mode == roster.ALL)
                self.assertIn(a.code, user.team)
                self.assertEqual(set(user.team), {a.code, user.code, other.code} if mode == roster.ALL
                                 else {a.code, user.code})
                if mode != roster.ALL:
                    with self.assertRaises(ValueError):
                        user.resolve(label)
                    with self.assertRaises(ValueError):
                        user.adopt(a.doc, a.code)
                    with self.assertRaises(ValueError):
                        roster.for_peer(user.doc, other.code)
                self.assertFalse(user.policy["directions"])

    async def test_authenticated_loopback_update_after_join_and_reply_with_scoped_directory(self):
        a, b, c = await self.new("a", "heads"), await self.new("b"), await self.new("c")
        self.enroll(a, b, "writer")
        permit(a, b)
        permit(b, a)
        owner, worker = await self.links(a, b)
        await owner.deliver(b.code, self.queued(a, b))
        self.assertTrue(a.confirmed(b.code) and b.confirmed(a.code))
        self.enroll(a, c, "tester", automatic=True)
        self.assertFalse(a.confirmed(b.code))
        observed = []
        exchange = sync.exchange

        async def watch(conn, data):
            response = await exchange(conn, data)
            observed.extend([data, response])
            return response

        with patch.object(sync, "exchange", watch):
            await owner.deliver(b.code, self.queued(a, b))
            self.assertTrue(any(b'"members"' in raw for raw in observed))
            self.assertTrue(all(c.code.encode() not in raw and b"tester" not in raw for raw in observed))
        self.assertEqual(sync.digest(a.doc), sync.digest(b.doc))
        job = a.send("task", "Check the scene", to="writer")[0]["id"]
        self.assertEqual(a.read(job)["project"], a.doc["project"]["id"])
        with self.assertRaisesRegex(ValueError, "маршрут"):
            b.receive(a.code, dict(a.read(job), project=a.code))
        await owner.deliver(b.code, job)
        reply = b.send("answer", "Checked", parent=job)[0]["id"]
        await worker.deliver(a.code, reply)
        self.assertEqual(a.read(reply)["text"], "Checked")

    async def test_restricted_unity_task_preserves_privacy_and_git_review(self):
        from codex_pair import changes, git_merge, permissions
        from test_git_edits import ASSET, CODE, CONFIG, INITIAL, META, UPDATED, seed

        a, b, c = await self.new("a", "heads"), await self.new("b"), await self.new("c")
        self.enroll(a, b, "writer")
        self.enroll(a, c, "hidden", automatic=True)
        base = seed(a)
        a.configure(["task", "answer"], list(INITIAL), [], directions={b.code: list(permissions.CODES)})
        b.configure(["task", "answer"], [], [], directions={a.code: list(permissions.CODES)},
                    accept_from=["lead"])
        owner, worker = await self.links(a, b)
        await owner.deliver(b.code, self.queued(a, b))
        task = changes.assign(a, CODE, "Edit both", to="writer", also=[CONFIG])["id"]
        await owner.deliver(b.code, task)
        prompt = account.prompt_for(b.read(task))
        self.assertIn(CONFIG, prompt)
        self.assertNotIn(ASSET, prompt)
        self.assertNotIn(c.code, prompt)
        self.assertNotIn("hidden", prompt)
        reply = b.send("answer", json.dumps({"files": UPDATED}), parent=task)[0]["id"]
        await worker.deliver(a.code, reply)
        self.assertEqual(changes.integrate(a), "committed")
        view = await tools.action(a, "review", {"id": task})
        self.assertEqual(view["paths"], sorted(UPDATED))
        self.assertEqual(changes.current(a)["base"], base)
        result = git_merge.merge(a, task, confirmed=git_merge.merge(a, task))
        self.assertEqual(result["state"], "accepted")
        for path, body in UPDATED.items():
            self.assertEqual((a.root / path).read_bytes(), body.encode())
        self.assertEqual((a.root / META).read_bytes(), INITIAL[META].encode())
        self.assertEqual((a.root / ASSET).read_bytes(), b"fixture\0"*10000)

    async def test_private_project_git_snapshot_and_patch_over_separate_endpoints(self):
        from codex_pair import git_exchange as ex, git_merge, git_tasks, permissions
        from test_git_edits import ASSET, CODE, CONFIG, META, UPDATED, seed
        from test_git_exchange import ExchangeFixture

        a, b, c = await self.new("a", "listed"), await self.new("b"), await self.new("c")
        self.enroll(a, b, "writer")
        self.enroll(a, c, "reader")
        seed(a)
        paths = [CODE, CONFIG]
        a.configure(["task", "answer"], paths, [], accept_from=["writer"],
                    directions={b.code: list(permissions.CODES)})
        b.configure(["task", "answer"], [], [], accept_from=["lead"],
                    directions={a.code: list(permissions.CODES)})
        routes = addresses([a, b])
        async with listening(a, routes[a.code], routes) as lead, listening(b, routes[b.code], routes):
            await lead.deliver(b.code, self.queued(a, b))
            self.assertTrue(a.confirmed(b.code) and b.confirmed(a.code))
        params = (a, "writer", None, paths, "Change both")
        preview = git_tasks.start(*params, delivery="iroh")
        task = git_tasks.start(*params, delivery="iroh", confirmed=preview)
        key, folder = task["id"], self.home / "scratch"

        async def transfer(outbound):
            sender, receiver = (a, b) if outbound else (b, a)
            routes = addresses([a, b])
            send = dict(id=key, listen=routes[sender.code], route=routes[receiver.code], internet=False)
            receive = dict(id=key, listen=routes[receiver.code], internet=False)
            if outbound:
                receive.update(sender="lead", destination=folder, files=paths)
            src = sender, "git-send" if outbound else "git-return", send
            dst = receiver, "git-receive" if outbound else "git-collect", receive
            intent = ex.intent(sender, ex.prepare(*src)[0])
            self.assertEqual(intent["project"], a.doc["project"]["id"])
            self.assertNotIn(c.code.encode(), encode(intent))
            return await ExchangeFixture.transport(self, src, dst, ex.transfer)

        await transfer(True)
        for path in (ASSET, META):
            self.assertFalse((folder / path).exists())
        for path, body in UPDATED.items():
            (folder / path).write_bytes(body.encode())
        await transfer(False)
        patch_data = ex.received(a, key)
        review = git_tasks.finish(a, key, patch=patch_data)
        self.assertEqual(git_tasks.finish(a, key, patch=patch_data, confirmed=review)["origin"], "iroh")
        git_merge.merge(a, key, confirmed=git_merge.merge(a, key))
        for path, body in UPDATED.items():
            self.assertEqual((a.root / path).read_bytes(), body.encode())

    async def test_all_agents_can_contact_each_other_only_with_separate_permissions(self):
        a, b, c = await self.new("a", "all"), await self.new("b"), await self.new("c")
        self.enroll(a, b, "writer")
        self.enroll(a, c, "reviewer", automatic=True)
        owner, writer, reviewer = await self.links(a, b, c)
        await owner.deliver(b.code, self.queued(a, b))
        with self.assertRaises(ValueError):
            b.send("message", "unapproved", to="reviewer")
        permit(b, c)
        permit(c, b)
        await writer.deliver(c.code, None)
        job = b.send("task", "Review", to="reviewer")[0]["id"]
        await writer.deliver(c.code, job)
        reply = c.send("answer", "OK", parent=job)[0]["id"]
        await reviewer.deliver(b.code, reply)
        self.assertEqual(b.read(reply)["text"], "OK")

    async def test_two_heads_and_no_unintended_exposure_via_delegation_or_git(self):
        a, h = await self.new("a", "listed"), await self.new("h")
        b, c = await self.new("b"), await self.new("c")
        self.enroll(a, h, "second", head=True)
        self.enroll(h, b, "writer")
        sync.reconcile(a, h.code, h.doc)
        self.enroll(a, c, "reviewer")
        sync.reconcile(h, a.code, a.doc)
        sync.reconcile(b, h.code, roster.for_peer(h.doc, b.code))
        self.assertEqual(set(b.team), {a.code, h.code, b.code})
        self.assertEqual(set(c.team), {a.code, h.code, c.code})
        self.assertEqual(set(a.team), set(h.team))
        self.assertIn(c.code, h.team)
        permit(a, b, c)
        permit(b, a)
        for peer in (b, c):
            sync.record(a, peer.code, a.doc, "current")
        sync.record(b, a.code, b.doc, "current")
        source = b.send("task", "Delegate", to="lead")[0]["id"]
        a.receive(b.code, b.read(source))
        with self.assertRaisesRegex(ValueError, "цепочки"):
            a.send("task", "Review", to="reviewer", source=source)
        with self.assertRaisesRegex(ValueError, "открытый ключ"):
            a.send("message", b.code.upper(), to="reviewer")
        with self.assertRaisesRegex(ValueError, "ключу"):
            git_review.check_owner(a, {"peer": b.code, "state": "review", "changes": {"code.cs": 1}},
                                   c.code, ["code.cs"])
        with self.assertRaises(ValueError):
            join.configure(h, "third", head=True)
        with self.assertRaises(ValueError):
            join.configure(a, "third", head=True, automatic=True)

    async def test_reject_replacement_expiry_replay_and_wrong_signatures(self):
        a, b, c = await self.new("a", "listed"), await self.new("b"), await self.new("c")
        first, request = self.request(a, b, "artist")
        other, replacement = self.request(a, c, "reviewer")
        with self.assertRaises(ValueError):
            join.submit(a, first, request, b.code)
        with self.assertRaises(ValueError):
            join.submit(a, other, replacement, b.code)
        with self.assertRaises(ValueError):
            join.submit(a, other, dict(replacement, receipt=request["receipt"]), c.code)
        self.assertIsNone(join.submit(a, other, replacement, c.code))
        pending = join.pending(a)
        with self.assertRaises(ValueError):
            join.decide(a, dict(pending, application=request), approve=True)
        join.decide(a, pending, approve=False)
        with self.assertRaises(ValueError):
            join.submit(a, other, replacement, c.code)
        token, entry = self.request(a, b, "writer", minutes=1, automatic=True)
        with patch.object(join.time, "time", return_value=join.pending(a)["offer"]["expires"]):
            with self.assertRaises(ValueError):
                join.submit(a, token, entry, b.code)
        join.revoke(a, join.pending(a)["offer"]["ticket"])
        with self.assertRaises(ValueError):
            join.submit(a, token, entry, b.code)
        token, entry = self.request(a, b, "writer", automatic=True)
        view = join.submit(a, token, entry, b.code)
        with self.assertRaises(ValueError):
            join.submit(a, token, replacement, c.code)
        join.finish(b, view)
        self.assertEqual(set(a.team), {a.code, b.code})
        self.assertNotIn(token.encode(), encode([a.doc, a.get(join.DONE), b.doc, tools.status(a)]))
        with self.assertRaises(ValueError):
            secret_check("teamwork://project/" + "a" * 64)

    async def test_substitution_and_mixed_visibility_fail_closed(self):
        a, b, c = await self.new("a", "heads"), await self.new("b"), await self.new("c")
        self.enroll(a, b, "writer")
        secret, request = self.request(a, c, "reader", automatic=True)
        view = join.submit(a, secret, request, c.code)
        wrong = roster.for_peer(a.doc, b.code)
        for swapped in (wrong, a.doc):
            with self.assertRaises(ValueError):
                join.finish(c, swapped)
        for part in ("members", "proof", "project", "admissions", "seals", "directory"):
            bad = copy.deepcopy(view)
            if part == "directory":
                bad[part] = [{"name": "other", "role": "dev"}]
            elif part == "members":
                bad[part][b.code] = b.team[b.code]
            elif part == "proof":
                bad[part][-1]["author"] = b.code
            elif part == "project":
                bad[part]["visibility"] = "all"
            else:
                bad[part][c.code] = bad[part][c.code].copy() if part == "admissions" else "0" * 128
                if part == "admissions":
                    bad[part][c.code]["ticket"] = "a" * 64
            with self.assertRaises(ValueError):
                validate(bad, a.code)
        self.assertEqual(c.doc, {})
        join.finish(c, view)
        with self.assertRaises(ValueError):
            settings.rules(a, "equal", [])
        with self.assertRaises(ValueError):
            a.edit(c.code, None)

    async def test_parallel_head_invites_need_creator_review_and_keep_private_views(self):
        from codex_pair import project_dialogs, project_resolution as resolution

        a, h = await self.new("a", "listed"), await self.new("h")
        b, c = await self.new("b"), await self.new("c")
        self.enroll(a, h, "second", head=True)
        self.enroll(a, b, "from_a")
        self.enroll(h, c, "from_h")
        for first, other in ((a, h), (h, a)):
            with self.assertRaises(ValueError):
                sync.reconcile(first, other.code, other.doc)
            self.assertTrue(first.paused())
        with self.assertRaises(ValueError):
            resolution.preview(h)
        plan = resolution.preview(a)
        self.assertIn("from_h", project_dialogs.resolution_summary(plan))
        self.assertEqual(plan["added"], [c.code])
        with self.assertRaises(ValueError):
            resolution.apply(a, dict(plan, heads=[c.code]))
        self.assertTrue(a.paused())
        self.assertEqual(resolution.apply(a, plan), 4)
        self.assertFalse(a.paused())
        self.assertFalse(a.get("project_variants"))
        with self.assertRaises(ValueError):
            resolution.apply(a, plan)
        sync.reconcile(h, a.code, a.doc)
        self.assertEqual(h.doc, a.doc)
        self.assertFalse(h.paused())
        for user, other in ((b, c), (c, b)):
            sync.reconcile(user, a.code, roster.for_peer(a.doc, user.code))
            self.assertEqual(set(user.team), {user.code, a.code, h.code})
            self.assertNotIn(other.code.encode(), encode(user.doc))
            self.assertEqual(user.doc["directory"][0]["name"], a.team[other.code]["name"])
            self.assertFalse(user.allowed(other.code))

    async def test_longer_fork_cannot_restore_revoked_or_suspended_contact(self):
        from codex_pair import project_resolution as resolution

        a, h, b, c, d = (await self.new("a", "heads"), await self.new("h"), await self.new("b"),
                         await self.new("c"), await self.new("d"))
        self.enroll(a, h, "second", head=True)
        self.enroll(a, b, "artist")
        self.enroll(a, c, "writer")
        sync.reconcile(h, a.code, a.doc)
        prior = a.doc
        a.adopt(roster.manage(a, b.code, "remove"), a.code)
        h.adopt(roster.manage(h, c.code, "hold"), a.code)
        self.enroll(h, d, "other")
        with self.assertRaises(ValueError):
            sync.reconcile(a, h.code, h.doc)
        plan = resolution.preview(a)
        self.assertEqual(plan["skipped"], {b.code: "artist"})
        self.assertEqual(plan["suspended"], [c.code])
        resolution.apply(a, plan)
        self.assertNotIn(b.code, a.team)
        self.assertTrue(a.isolated(c.code))
        self.assertIn(d.code, a.team)
        sync.reconcile(h, a.code, a.doc)
        self.assertEqual(h.doc, a.doc)
        with self.assertRaises(ValueError):
            roster.add(h, b.code, prior["members"][b.code], False, prior["admissions"][b.code])

    async def test_parallel_head_updates_over_iroh_in_both_directions(self):
        from codex_pair import project_resolution as resolution

        for label, outgoing, longer in (("x", True, True), ("y", False, True),
                                        ("u", True, False), ("v", False, False)):
            a, h = await self.new(label + "a", "heads"), await self.new(label + "h")
            b, c, d = (await self.new(label + "b"), await self.new(label + "c"), await self.new(label + "d"))
            self.enroll(a, h, "second", head=True)
            self.enroll(a, b, "writer")
            self.enroll(a if longer else h, c, "tester")
            self.enroll(h, d, "artist")
            first, second = await self.links(a, h)
            link, sender, peer = (first, a, h) if outgoing else (second, h, a)
            with self.assertRaisesRegex(ValueError, "расходятся"):
                await link.deliver(peer.code, self.queued(sender, peer))
            self.assertTrue(a.paused() and h.paused())
            plan = resolution.preview(a)
            self.assertEqual(set(plan["added"]), {d.code} if longer else {c.code, d.code})
            resolution.apply(a, plan)
            await first.deliver(h.code, self.queued(a, h))
            self.assertTrue(a.confirmed(h.code) and h.confirmed(a.code))
            self.assertEqual(a.doc, h.doc)
            self.assertEqual(set(a.team), {a.code, h.code, b.code, c.code, d.code})
            self.assertFalse(a.paused() or h.paused())

    async def test_same_name_in_two_branches_never_substitutes_an_approved_contact(self):
        from codex_pair import project_resolution as resolution

        a, h, b, c = await self.new("a", "all"), await self.new("h"), await self.new("b"), await self.new("c")
        self.enroll(a, h, "second", head=True)
        self.enroll(a, b, "writer")
        self.enroll(h, c, "writer")
        prior = h.doc
        permit(a, b)
        with self.assertRaises(ValueError):
            sync.reconcile(a, h.code, h.doc)
        plan = resolution.preview(a)
        self.assertEqual(plan["skipped"], {c.code: "writer"})
        resolution.apply(a, plan)
        sync.reconcile(h, a.code, a.doc)
        self.assertEqual(a.resolve("writer"), b.code)
        self.assertEqual(h.resolve("writer"), b.code)
        self.assertNotIn(c.code, a.team)
        self.assertFalse(a.allowed(c.code))
        with self.assertRaises(ValueError):
            roster.add(h, c.code, prior["members"][c.code], False, prior["admissions"][c.code])

    async def test_only_creator_can_remove_another_head(self):
        a, h, b = await self.new("a", "heads"), await self.new("h"), await self.new("b")
        self.enroll(a, h, "second", head=True)
        self.enroll(a, b, "artist")
        for actor, target in ((h, a), (a, a), (h, h)):
            with self.assertRaises(ValueError):
                roster.manage(actor, target.code, "remove")
        a.adopt(roster.manage(a, h.code, "remove"), a.code)
        sync.reconcile(b, a.code, roster.for_peer(a.doc, b.code))
        self.assertEqual(gov.heads(b.doc), [a.code])
        self.assertNotIn(h.code, b.team)
        with self.assertRaises(ValueError):
            roster.for_peer(a.doc, h.code)

    async def test_hold_release_remove_and_reject_stale_invitation(self):
        a, b, c = await self.new("a", "heads"), await self.new("b"), await self.new("c")
        self.enroll(a, b, "writer")
        key, request = self.request(a, c, "guest", automatic=True)
        for operation in ("hold", "release", "remove"):
            doc = roster.manage(a, b.code, operation)
            a.adopt(doc, a.code)
            if operation != "remove":
                b.adopt(roster.for_peer(doc, b.code), a.code)
                self.assertEqual(b.paused(), operation == "hold")
        with self.assertRaises(ValueError):
            join.submit(a, key, request, c.code)
        self.assertNotIn(b.code, a.team)
        with self.assertRaises(ValueError):
            roster.for_peer(a.doc, b.code)

    async def test_admission_rollback_restores_both_contact_caches(self):
        a = await self.new("a", "listed")
        b = await self.new("b", root=a.root)
        grant = join.configure(a, "tester")
        plan = join.local_plan(a, b, grant)
        original = b.adopt

        def interrupted(doc, owner):
            original(doc, owner)
            self.assertIn(b.code, a.team)
            self.assertIn(a.code, b.team)
            raise RuntimeError("interrupted")

        with patch.object(b, "adopt", interrupted), self.assertRaises(RuntimeError):
            join.local_join(a, b, grant, confirmed=plan)
        self.assertFalse(b.doc)
        self.assertNotIn(b.code, a.team)
        self.assertEqual(join.local_join(a, b, grant, confirmed=plan), 2)

    async def test_local_join_binds_destination_and_two_consents(self):
        a = await self.new("a", "heads")
        b, c = await self.new("b", root=a.root), await self.new("c", root=a.root)
        grant = join.configure(a, "actor")
        view = join.local_plan(a, b, grant)
        with self.assertRaises(ValueError):
            join.local_join(a, c, grant, confirmed=view)
        join.local_join(a, b, grant, confirmed=view)
        self.assertEqual(set(a.team), set(b.team))
        self.assertFalse(b.allowed(a.code))
        self.assertEqual(c.doc, {})
