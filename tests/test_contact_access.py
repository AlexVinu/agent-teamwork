"""Per-agent consent, revocation and isolated queues in the native project panel."""

import asyncio
import json
import random
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock, patch

from codex_pair import account, changes, consent, contact_access as access, controls, permissions, ui_chat
from codex_pair.link import Link
from codex_pair import project_roster as roster, screens, synchronization as sync, tools
from test_git_edits import ASSET, CODE, CONFIG, OTHER, UPDATED, seed
from test_project_join import Fixture

ASSIGN = ["out.task", "in.answer"]
WORK = ["in.task", "out.answer"]


def fields(p, peer, codes, files=()):
    return dict(key=peer.code, profile=p.code, revision=p.doc["revision"], epoch=p.grant_epoch(),
                directions=codes, files=list(files))


def change(p, peer, codes, files=()):
    args = fields(p, peer, codes, files)
    plan = access.preview(p, **args)
    access.apply(p, plan, **args)
    return plan


class ContactAccess(Fixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.a = await self.new("a", "listed")
        self.b, self.c = await self.new("b"), await self.new("c")
        self.enroll(self.a, self.b, "artist")
        self.enroll(self.a, self.c, "writer")
        self.b.adopt(roster.for_peer(self.a.doc, self.b.code), self.a.code)
        for other in (self.b, self.c):
            sync.record(self.a, other.code, self.a.doc, "current")

    async def test_project_contacts_only_receive_granted_unity_files_and_can_return_edits(self):
        a, b, c = self.a, self.b, self.c
        seed(a)
        a.configure(["task", "answer"], [], [])
        change(a, b, ASSIGN + ["out.file"], [CODE, CONFIG])
        change(a, c, ASSIGN + ["out.file"], [OTHER])
        change(b, a, WORK + ["in.file"])
        self.assertEqual(controls.available_files(screens.snapshot(a), [b.code]), sorted([CODE, CONFIG]))
        self.assertEqual(controls.available_files(screens.snapshot(a), [c.code]), [OTHER])
        self.assertFalse(controls.available_files(screens.snapshot(a), [b.code, c.code]))
        self.assertEqual(b.policy["accept_from"], [a.code])
        self.assertFalse(b.get("accept_files"))
        self.assertFalse(c.allowed(a.code))
        owner, worker = await self.links(a, b)
        await owner.deliver(b.code, self.queued(a, b))
        with self.assertRaises(ValueError):
            changes.assign(a, CODE, "Extra file", to="artist", also=[OTHER])
        job = changes.assign(a, CODE, "Adjust game", to="artist", also=[CONFIG])["id"]
        await owner.deliver(b.code, job)
        with self.assertRaises(ValueError):
            b.send("task", "Extra work", to="lead")
        packet = b.visible(b.read(job))
        self.assertNotIn(OTHER, json.dumps(packet))
        self.assertNotIn(c.code, json.dumps(packet))
        reply = b.send("answer", json.dumps({"files": UPDATED}), parent=job)[0]["id"]
        await worker.deliver(a.code, reply)
        self.assertEqual(changes.integrate(a), "committed")
        self.assertEqual((await tools.action(a, "review", {"id": job}))["paths"], sorted(UPDATED))
        self.assertEqual((a.root / ASSET).read_bytes(), b"fixture\0"*10000)
        self.assertFalse(a.policy["auto"] or b.policy["auto"])

    async def test_direct_chat_never_selects_another_agent_or_grants_itself_access(self):
        a, b, c = self.a, self.b, self.c
        prompt = ui_chat.Draft(str(a.root), a.code, b.code, "artist", "delegate", "", "Check the scene")
        for key in (a.code, b.code, None, "listed/writer"):
            self.assertFalse(ui_chat.routes(screens.snapshot(a), key, "delegate")[0])
        self.assertIn("Права участника", access.guidance(screens.snapshot(a), b.code))
        with self.assertRaises(ValueError):
            prompt.fields(screens.snapshot(a))
        change(a, b, ASSIGN)
        change(a, c, ASSIGN)
        state = screens.snapshot(a)
        self.assertIn("Связь выключена", access.guidance(state, b.code))
        state.update(running=True)
        self.assertIn("неизвестна", access.guidance(state, b.code))
        state.update(worker={"contacts": {b.code: {"path": "direct"}}})
        self.assertIn("Был контакт", access.guidance(state, b.code))
        team = state["team"]
        limited = dict(state, team={**team, b.code: dict(team[b.code], areas=["art"])})
        self.assertEqual(ui_chat.routes(limited, b.code, "delegate")[0], ["art"])
        self.assertEqual(replace(prompt, area="art").fields(limited)["args"]["area"], "art")
        readonly = {**team, a.code: dict(team[a.code], routing=["work"])}
        for changed in (dict(state, team=readonly), dict(state, isolated=[b.code]), dict(state, paused=True),
                        dict(state, sync={b.code: {"state": "conflict"}}), limited):
            with self.assertRaises(ValueError):
                prompt.fields(changed)
        for delta in (dict(peer=c.code), dict(name="*"), dict(mode="send"), dict(mode="blender"),
                      dict(project="other"), dict(profile=b.code), dict(text=" "), dict(text="a"*16001)):
            with self.assertRaises(ValueError):
                replace(prompt, **delta).fields(state)
        args = prompt.fields(state)["args"]
        plan = await consent.dispatch(a, "delegate", args)
        self.assertTrue(prompt.matches(plan))
        alternate = await consent.dispatch(a, "delegate", dict(args, to="writer"))
        self.assertFalse(prompt.matches(alternate))
        self.assertFalse(prompt.matches(dict(plan, deliveries=plan["deliveries"] * 2)))
        self.assertFalse(a.history())
        change(a, b, [])
        with self.assertRaises(ValueError):
            await consent.dispatch(a, "delegate", args, plan)
        self.assertFalse(a.history())

    async def test_chat_prompt_uses_one_approved_worker_and_returns_to_private_conversation(self):
        a, b = self.a, self.b
        change(a, b, [*ASSIGN, "out.message"])
        b.configure(["task", "answer", "message"], [], ["lead"], daily=1,
                    directions={a.code: [*WORK, "in.message"]})
        origin, worker = await self.links(a, b)
        await origin.deliver(b.code, self.queued(a, b))
        prompt = ui_chat.Draft(str(a.root), a.code, b.code, "artist", "delegate", "", "Check the scene")
        model = AsyncMock(return_value="Scene checked")
        with patch.object(account, "solve", model):
            for draft in (replace(prompt, mode="send", text="Hello"), prompt):
                args = draft.fields(screens.snapshot(a))["args"]
                plan = await consent.dispatch(a, draft.mode, args)
                self.assertTrue(draft.matches(plan))
                packet, = await consent.dispatch(a, draft.mode, args, plan)
                await origin.deliver(b.code, packet["id"])
            model.assert_not_awaited()
            task = b.read(packet["id"])
            self.assertEqual(set(task), {"kind", "text", "sender", "to", "id", "project"})
            self.assertEqual(task["text"], prompt.text)
            actor = Link(b, 1)
            self.assertTrue(actor.permitted(task))
            await asyncio.wait_for(actor.worker(), 10)
            model.assert_awaited_once()
            self.assertEqual(model.await_args.args[0]["text"], prompt.text)
        answer = b.db.execute("SELECT id FROM q WHERE parent=?", (task["id"],)).fetchone()[0]
        await worker.deliver(a.code, answer)
        self.assertNotIn("conversations", screens.snapshot(a))
        view = screens.snapshot(a, desktop=True)
        self.assertFalse(view["chat"])
        self.assertEqual([r["text"] for r in view["conversations"]], ["Scene checked", prompt.text, "Hello"])
        self.assertEqual(view["conversations"][0]["parent"], task["id"])
        self.assertNotIn("Scene checked", json.dumps(screens.snapshot(self.c, desktop=True)))
        change(a, b, [])
        self.assertFalse(screens.snapshot(a, desktop=True)["conversations"])

    async def test_files_and_direct_chat_hide_revoked_or_group_content(self):
        a, b = self.a, self.b
        path = a.root / "report.txt"
        path.write_text("Contents not shown in previews")
        change(a, b, ["out.message", "out.file"], [path.name])
        a.send("message", "Everyone", to="*")
        a.send("message", "Just you", to="artist", file=path.name)
        view = screens.snapshot(a, desktop=True)
        self.assertEqual([row["text"] for row in view["conversations"]], ["Just you"])
        self.assertEqual([row["text"] for row in view["chat"]], ["Everyone"])
        self.assertEqual(view["attachments"][0]["filename"], path.name)
        self.assertNotIn("Contents not shown", json.dumps(view["attachments"] + view["conversations"]))
        change(a, b, ["out.message"])
        view = screens.snapshot(a, desktop=True)
        self.assertFalse(view["attachments"])
        self.assertFalse(view["conversations"])

    async def test_approval_is_bound_to_files_queues_profile_and_member(self):
        a, b, c = self.a, self.b, self.c
        change(a, b, ASSIGN)
        path = a.root / "plan.txt"
        path.write_text("demo content")
        args = fields(a, b, ASSIGN + ["out.file"], [path.name])
        plan = access.preview(a, **args)
        self.assertIn(path.name, access.summary(plan))
        self.assertNotIn("demo content", json.dumps(plan))
        for delta in (dict(profile=b.code), dict(key=c.code), dict(revision=1), dict(epoch=-1),
                      dict(directions=WORK + ["out.file"]), dict(files=[])):
            with self.assertRaises(ValueError):
                access.apply(a, plan, **dict(args, **delta))
        with self.assertRaises(ValueError):
            access.apply(a, None, **args)
        path.write_text("changed")
        with self.assertRaises(ValueError):
            access.apply(a, plan, **args)
        path.write_text("demo content")
        key = a.send("task", "Current work", to="artist")[0]["id"]
        with self.assertRaises(ValueError):
            access.apply(a, plan, **args)
        self.assertFalse(a.file_allowed(b.code, path.name))
        current = access.preview(a, **args)
        self.assertEqual(current["cancelled"], [key])
        access.apply(a, current, **args)
        with self.assertRaises(ValueError):
            access.apply(a, current, **args)
        self.assertTrue(a.file_allowed(b.code, path.name))
        path.unlink()
        change(a, b, [])
        self.assertFalse(a.allowed(b.code))
        self.assertFalse(a.file_allowed(b.code, path.name))

    async def test_queue_preview_matches_cascades_and_keeps_unrelated_work(self):
        a, b, c = self.a, self.b, self.c
        change(a, b, ASSIGN)
        change(a, c, ASSIGN)
        a.distribute([dict(text="A", to="artist"), dict(text="B", to="writer", after=[1]),
                      dict(text="C", to="artist", after=[2]), dict(text="D", to="writer")])
        batch = a.progress()[0]["batch"]
        ids = [row["id"] for row in a.progress(batch)]
        old = self.queued(a, b)
        args = fields(a, b, [])
        first = access.preview(a, **args)
        self.assertEqual(first["cancelled"], [ids[0]])
        self.assertEqual(first["blocked"], ids[1:3])
        for key in ids[:3]:
            self.assertIn(key, access.text_preview(first))
        self.assertNotIn(ids[-1], access.summary(first))
        await consent.submit(a, "delegate", dict(text="Review me", to="writer"), force_review=True)
        with self.assertRaises(ValueError):
            access.apply(a, first, **args)
        self.assertEqual([x["status"] for x in a.progress(batch)], ["queued", "waiting", "waiting", "queued"])
        view = change(a, b, [])
        self.assertTrue(view["approvals"])
        self.assertFalse(consent.pending(a))
        self.assertEqual([x["status"] for x in a.progress(batch)], ["cancelled", "blocked", "blocked", "queued"])
        self.assertEqual(self.queued(a, b), old)
        self.assertIsNotNone(a.prepare_delivery(c.code, ids[-1]))
        self.assertFalse(a.allowed(b.code))

    async def test_dependency_chains_match_a_topological_model_of_the_queue(self):
        rng = random.Random(582)
        p = self.a
        change(p, self.b, ASSIGN)
        change(p, self.c, ASSIGN)
        for size in (1, 2, 4, 8, 12, 16, 20):
            for _ in range(10):
                jobs = []
                expected = []
                for i in range(size):
                    after = [j + 1 for j in range(i) if rng.random() < .23]
                    target = rng.choice(["artist", "writer"])
                    job = dict(to=target, text=f"part {i}")
                    if after:
                        job["after"] = after
                    jobs.append(job)
                    if any(expected[j - 1] in ("cancelled", "blocked") for j in after):
                        expected.append("blocked")
                    elif target == "artist":
                        expected.append("cancelled")
                    else:
                        expected.append("waiting" if after else "queued")
                with p.transaction():
                    p.db.execute("SAVEPOINT scenario")
                    parts = p.distribute(jobs)
                    view = change(p, self.b, [])
                    final = p.progress(parts[0]["batch"])
                    self.assertEqual([item["status"] for item in final], expected)
                    for kind in ("cancelled", "blocked"):
                        self.assertEqual(view[kind], [item["id"] for item in final if item["status"] == kind])
                    p.db.execute("ROLLBACK TO scenario")
                    p.db.execute("RELEASE scenario")

    async def test_preserve_other_shares_limits_and_automatic_settings(self):
        a, b, c = self.a, self.b, self.c
        for name in ("only.txt", "common.txt"):
            (a.root / name).write_text("ok")
        a.configure(["message", "task", "answer"], ["common.txt"], ["artist", "writer"],
                    peers=["artist", "writer"], accept_from=["artist", "writer"],
                    shares=[("only.txt", "artist"), ("only.txt", "writer")],
                    daily=7, per_sender=3, repeats=1, fallback=["writer", "artist"],
                    directions={b.code: list(permissions.CODES), c.code: list(permissions.CODES)})
        original = a.policy
        view = change(a, b, ["in.message", "out.message"])
        self.assertIn(access.MANUAL, access.summary(view))
        self.assertFalse(a.file_allowed(b.code, "common.txt"))
        self.assertTrue(a.file_allowed(c.code, "only.txt"))
        self.assertEqual(a.policy["file_peers"], {"only.txt": [c.code]})
        for name in ("daily", "per_sender", "repeats", "types", "files", "peers"):
            self.assertEqual(a.policy[name], original[name])
        for name in ("auto", "fallback", "accept_from"):
            self.assertEqual(a.policy[name], [c.code])
        self.assertTrue(permissions.auto(a.policy, c.code))
        self.assertEqual(a.policy["directions"][c.code], original["directions"][c.code])
        plan = change(a, b, ASSIGN + ["out.file"])
        self.assertIn("common.txt", access.summary(plan))
        self.assertTrue(a.file_allowed(b.code, "common.txt"))
        self.assertFalse(a.file_allowed(b.code, "only.txt"))

    async def test_no_dormant_share_or_role_expansion(self):
        a, b = self.a, self.b
        path = a.root / "file.txt"
        path.write_text("demo")
        a.configure(["message"], [], [], shares=[(path.name, "artist")])
        self.assertFalse(a.file_allowed(b.code, path.name))
        path.unlink()
        view = change(a, b, ["in.message"])
        self.assertEqual(view["removed"], [path.name])
        self.assertIn(path.name, access.summary(view))
        self.assertFalse(a.policy.get("file_peers"))
        team = await self.new("other", "all")
        artist, writer = await self.new("art"), await self.new("code")
        self.enroll(team, artist, "artist", areas=["art"])
        self.enroll(team, writer, "writer", areas=["code"])
        artist.adopt(team.doc, team.code)
        with self.assertRaisesRegex(ValueError, "областью"):
            access.preview(artist, **fields(artist, writer, ASSIGN))
        self.assertFalse(artist.allowed(writer.code))

    async def test_contact_change_rejects_replaced_roster_and_rolls_back(self):
        a, b = self.a, self.b
        args = fields(a, b, ASSIGN)
        before = a.policy_state()
        plan = access.preview(a, **args)
        with patch.object(a, "save", side_effect=ValueError("test")):
            with self.assertRaisesRegex(ValueError, "test"):
                access.apply(a, plan, **args)
        self.assertEqual(a.policy_state(), before)
        self.enroll(a, await self.new("d"), "qa")
        with self.assertRaises(ValueError):
            access.apply(a, plan, **args)
        self.assertFalse(a.allowed(b.code))

    async def test_deny_hidden_members_invalid_files_and_unsupported_actions_before_read(self):
        a, b, c = self.a, self.b, self.c
        self.assertFalse(access.available(screens.snapshot(b), c.code))
        a.configure(["message"], [], [], peers=[])
        fields_b = fields(b, c, ASSIGN + ["out.file"], ["missing"])
        with patch.object(access, "read_file", side_effect=AssertionError("premature file read")):
            with self.assertRaises(ValueError):
                access.preview(b, **fields_b)
            for codes in (ASSIGN, ["out.file"], ["out.message"]*2, ["out.git"], ["out.answer"]):
                with self.assertRaises(ValueError):
                    access.preview(a, **fields(a, b, codes, ["missing"]))
            with self.assertRaises(ValueError):
                await tools.action(a, "apply_contact", {})
        (a.root / "bad.txt").write_text("token=" + "x"*20)
        for name in ("bad.txt", "../test", ".git/config"):
            with self.assertRaises(ValueError):
                access.preview(a, **fields(a, b, ["out.message", "out.file"], [name]))
        plan = change(a, b, ["in.message"])
        self.assertTrue(plan["add_contact"])
        self.assertEqual(a.policy["peers"], [b.code])
        self.assertFalse(a.allowed(c.code))
        a.adopt(roster.manage(a, b.code, "hold"), a.code)
        with self.assertRaises(ValueError):
            access.preview(a, **fields(a, b, ["out.message"]))
