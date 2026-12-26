"""Roster changes must not turn a previous Git approval into renewed authority."""

import json
import unittest
from pathlib import Path
from unittest.mock import patch

from codex_pair import changes, contact_access, git_checks, git_dialogs, git_merge, git_panel, git_renew, git_review
from codex_pair import git_tasks as tasks, permissions, project_roster as roster, settings, terminal, tools
from test_git_edits import CODE, CONFIG, INITIAL, OTHER, UPDATED, seed
from test_project_join import Fixture
from test_project_profiles import confirm, update


class Renewal(Fixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.a, self.b = await self.new("a", "all"), await self.new("b")
        self.enroll(self.a, self.b, "artist")
        self.base = seed(self.a)
        self.grants(self.b)
        self.sync(self.b)

    def grants(self, *workers):
        self.a.configure(["message", "task", "answer"], list(INITIAL), [], accept_from=[
            self.a.team[w.code]["name"] for w in workers
        ], directions={w.code: list(permissions.CODES) for w in workers})
        for worker in workers:
            worker.configure(["task", "answer", "message"], [], [], accept_from=["lead"],
                             directions={self.a.code: list(permissions.CODES)})

    def sync(self, *workers):
        for worker in workers:
            worker.adopt(roster.for_peer(self.a.doc, worker.code), self.a.code)
            confirm(self.a, worker)

    async def join(self, label="other", *, sync=True):
        new = await self.new(label)
        self.enroll(self.a, new, label)
        if sync:
            self.sync(self.b)
        return new

    def send(self, *, single=False, delivered=True):
        a, b = self.a, self.b
        key = changes.assign(a, CODE, "Update jump", to="artist", also=None if single else [CONFIG])["id"]
        if delivered:
            packet = json.loads(a.prepare_delivery(b.code, key))
            b.receive(a.code, packet)
            a.finish_delivery(b.code, key, accepted=True)
        return key

    def answer(self, key, *, single=False):
        a, b = self.a, self.b
        body = {"content": UPDATED[CODE]} if single else {"files": UPDATED}
        response, = b.send("answer", json.dumps(body), parent=key)
        a.receive(b.code, b.read(response["id"]))
        return response["id"]

    def result(self, *, single=False):
        key = self.send(single=single)
        self.answer(key, single=single)
        self.assertEqual(changes.integrate(self.a), "committed")
        return key

    def renew(self, key):
        plan = git_renew.renew(self.a, key)
        git_renew.renew(self.a, key, confirmed=plan)
        return plan

    def disallowed(self, key):
        task = tasks.record(self.a, key)
        self.assertFalse(git_renew.available(self.a, task))
        with self.assertRaises(ValueError):
            git_renew.renew(self.a, key)
        with self.assertRaises(ValueError):
            git_merge.merge(self.a, key)
        self.assertEqual(changes.current(self.a)["base"], self.base)

    async def test_unrelated_join_needs_fresh_sync_human_preview_and_separate_merge(self):
        a = self.a
        key = self.result()
        original = tasks.record(a, key)
        old = git_merge.merge(a, key)
        newcomer = await self.join(sync=False)
        self.assertFalse(a.allowed(newcomer.code))
        with self.assertRaisesRegex(ValueError, "синхронизацию"):
            git_renew.renew(a, key)
        self.assertFalse(tasks.cards(a))
        self.assertTrue(tasks.cards(a, panel=True)[0]["renewable"])
        self.sync(self.b)
        args = {"id": key}
        with self.assertRaises(ValueError):
            await tools.action(a, "renew", args)
        view = git_panel.perform(a, "renew", args)
        plan = view["plan"]
        self.assertIn("Power = 2", git_dialogs.summary("renew", plan))
        self.assertEqual(plan["result"], original["result"])
        self.assertEqual((plan["previous_revision"], plan["revision"]), (2, 3))
        self.assertNotIn(newcomer.code, str(plan))
        for bad in (dict(view, action="merge"), dict(view, plan=dict(plan, diff=""))):
            with self.assertRaises(ValueError):
                git_panel.perform(a, "renew", args, confirmed=bad)
        with self.assertRaises(ValueError):
            git_merge.merge(a, key, confirmed=old)
        self.assertEqual(git_panel.perform(a, "renew", args, confirmed=view)["state"], "review")
        self.assertFalse(tasks.cards(a, panel=True)[0]["renewable"])
        self.assertNotIn("renewable", tasks.cards(a)[0])
        self.assertEqual(a.db.execute("SELECT item FROM audit WHERE event='git_renewed'").fetchall(), [(key,)])
        with self.assertRaises(ValueError):
            git_renew.renew(a, key, confirmed=plan)
        with self.assertRaises(ValueError):
            git_merge.merge(a, key, confirmed=old)
        self.assertEqual(changes.current(a)["base"], self.base)
        self.assertEqual((a.root / CODE).read_bytes(), INITIAL[CODE].encode())
        self.assertEqual(tasks.ref_tip(a.root, original["branch"]), original["result"])
        git_merge.merge(a, key, confirmed=git_merge.merge(a, key))
        self.assertEqual((a.root / CODE).read_bytes(), UPDATED[CODE].encode())
        self.assertFalse(a.allowed(newcomer.code))

    async def test_delivered_answer_racing_join_waits_and_does_not_prevent_other_work(self):
        a = self.a
        key = self.send()
        await self.join()
        earlier = git_renew.renew(a, key)
        self.assertEqual(earlier["delivery_state"], "delivered")
        answer = self.answer(key)
        self.assertIsNone(changes.integrate(a))
        self.assertEqual(tasks.record(a, key)["state"], "pending")
        with self.assertRaises(ValueError):
            git_renew.renew(a, key, confirmed=earlier)
        other = changes.assign(a, OTHER, "Score", to="artist", also=[])["id"]
        self.b.receive(a.code, a.read(other))
        text = json.dumps({"files": {OTHER: INITIAL[OTHER].replace("= 0", "= 2")}})
        reply, = self.b.send("answer", text, parent=other)
        a.receive(self.b.code, self.b.read(reply["id"]))
        self.assertEqual(changes.integrate(a), "committed")
        self.assertEqual(tasks.record(a, other)["state"], "review")
        self.assertEqual(self.renew(key)["answer"], answer)
        self.assertFalse(tasks.ref_tip(a.root, "teamwork/" + key))
        self.assertEqual(changes.integrate(a), "committed")
        self.assertIsNone(changes.integrate(a))
        self.assertEqual(tasks.record(a, key)["state"], "review")
        self.assertEqual(changes.current(a)["base"], self.base)

    async def test_never_redeliver_queued_work_or_revive_regranted_files(self):
        key = self.send(delivered=False)
        await self.join()
        self.disallowed(key)
        self.assertIsNone(self.a.prepare_delivery(self.b.code, key))
        self.assertEqual(tasks.record(self.a, key)["state"], "cancelled")
        key = self.result()
        await self.join("third")
        self.a.configure(["message"], [], [])
        self.grants(self.b)
        self.disallowed(key)
        await self.join("fourth")
        self.disallowed(key)

    async def test_single_file_needs_its_original_queue_epoch_across_multiple_joins(self):
        a = self.a
        key = self.result(single=True)
        epoch = a.get("edit_epoch/" + key)
        await self.join()
        early = git_renew.renew(a, key)
        await self.join("fourth")
        with self.assertRaises(ValueError):
            git_renew.renew(a, key, confirmed=early)
        plan = self.renew(key)
        self.assertEqual(plan["previous_roster"], early["previous_roster"])
        self.assertEqual(plan["revision"], 4)
        await self.join("fifth")
        self.renew(key)
        self.assertEqual(tasks.record(a, key)["original_epoch"], epoch)
        with a.transaction():
            a.save("edit_epoch/" + key, a.grant_epoch())
        with self.assertRaisesRegex(ValueError, "исходное задание"):
            git_merge.merge(a, key)
        with a.transaction():
            a.save("edit_epoch/" + key, epoch)
        git_merge.merge(a, key, confirmed=git_merge.merge(a, key))
        self.assertEqual(a.db.execute("SELECT state FROM edits WHERE id=?", (key,)).fetchone(), ("accepted",))

    async def test_snapshot_cli_requires_owner_and_current_tree_and_is_local_only(self):
        a = self.a
        args = a, "artist", self.home / "copy", [CODE], "Jump"
        preview = tasks.start(*args, delivery="local")
        task = tasks.start(*args, delivery="local", confirmed=preview)
        key = task["id"]
        (Path(task["directory"]) / CODE).write_bytes(UPDATED[CODE].encode())
        tasks.finish(a, key, confirmed=tasks.finish(a, key))
        await self.join()
        with patch("builtins.print") as show, patch.object(terminal, "approve") as approve:
            await terminal.git_task(a, "git-renew", dict(id=key, apply=False))
            self.assertIn("Power = 2", str(show.call_args))
            approve.assert_not_called()
        plan = git_renew.renew(a, key)
        (a.root / OTHER).write_bytes(b"busy")
        with self.assertRaises(ValueError):
            git_renew.renew(a, key, confirmed=plan)
        (a.root / OTHER).write_bytes(INITIAL[OTHER].encode())
        with patch.object(terminal.sys.stdin, "isatty", return_value=False), self.assertRaises(ValueError):
            await terminal.git_task(a, "git-renew", dict(id=key, apply=True))
        with patch.object(terminal, "approve") as approve, patch("builtins.print"):
            await terminal.git_task(a, "git-renew", dict(id=key, apply=True))
            approve.assert_awaited_once()
        self.assertEqual(tasks.record(a, key)["delivery"], "local")
        self.assertEqual(changes.current(a)["base"], self.base)

    async def test_hold_then_release_does_not_restore_review(self):
        a = self.a
        key = self.result()
        await self.join()
        for action in ("hold", "release"):
            a.adopt(roster.manage(a, self.b.code, action), a.code)
        self.sync(self.b)
        self.disallowed(key)

    async def test_description_change_preserves_review_but_routing_does_not(self):
        key = self.result()
        update(self.a, self.b, status="Ready")
        self.sync(self.b)
        self.assertEqual(self.renew(key)["agent_version"], 2)
        update(self.a, self.b, areas=["art"])
        self.sync(self.b)
        self.disallowed(key)

    async def test_replaced_ref_and_closed_task_are_not_renewed(self):
        key = self.result()
        await self.join()
        a = self.a
        preview = git_renew.renew(a, key)
        changes.git(a, "update-ref", "refs/heads/" + preview["branch"], self.base, preview["result"])
        with self.assertRaisesRegex(ValueError, "Ветка результата"):
            git_renew.renew(a, key, confirmed=preview)
        tasks.cancel(a, key, confirmed=tasks.cancel(a, key))
        self.disallowed(key)

    def exchange(self, key, reviewer, *, decision=None):
        args = dict(id=key, listen="127.0.0.1:34011", internet=False)
        other = dict(args, listen="127.0.0.1:34012")
        if decision:
            src, dst = reviewer, self.a
            send = git_review.ANSWER, dict(other, route=args["listen"], decision=decision, text="Checked")
            receive = git_review.COLLECT, args
        else:
            src, dst = self.a, reviewer
            send = git_review.ASK, dict(args, route=other["listen"], reviewer="reviewer")
            receive = git_review.READ, dict(other, sender="lead", files=sorted(UPDATED))
        plan, raw = git_review.prepare(src, *send)
        view, _ = git_review.prepare(dst, *receive)
        git_review.note(src, plan, False)
        git_review.persist(dst, view, plan["header"], raw)
        git_review.note(src, plan, True)
        return plan["header"], raw

    async def test_old_approval_cannot_pass_even_for_identical_commit_and_target(self):
        a = self.a
        reviewer = await self.join("reviewer")
        self.grants(self.b, reviewer)
        self.sync(self.b, reviewer)
        key = self.result()
        original, _ = self.exchange(key, reviewer)
        old, data = self.exchange(key, reviewer, decision="approve")
        previous = git_merge.merge(a, key)
        self.assertEqual(previous["checks"]["peer_review"]["response"]["decision"], "approve")
        await self.join()
        self.sync(reviewer)
        self.assertEqual(self.renew(key)["reviewer"], reviewer.code)
        with self.assertRaises(ValueError):
            git_review.show(reviewer, key)
        args = dict(id=key, listen="127.0.0.1:34011", internet=False)
        with self.assertRaises(ValueError):
            git_review.prepare(a, git_review.COLLECT, args)
        with self.assertRaisesRegex(ValueError, "одобрение"):
            git_merge.merge(a, key, confirmed=git_merge.merge(a, key))
        fresh, _ = self.exchange(key, reviewer)
        self.assertNotEqual(fresh["roster"], original["roster"])
        for field in ("commit", "target", "tree", "sha256", "author", "to", "files"):
            self.assertEqual(fresh[field], original[field])
        view, _ = git_review.prepare(a, git_review.COLLECT, args)
        with self.assertRaises(ValueError):
            git_review.persist(a, view, old, data)
        with self.assertRaisesRegex(ValueError, "одобрение"):
            git_merge.merge(a, key, confirmed=git_merge.merge(a, key))
        self.exchange(key, reviewer, decision="approve")
        accepted = git_merge.merge(a, key, confirmed=git_merge.merge(a, key))
        self.assertEqual(accepted["accepted"]["checks"]["peer_review"]["request"], git_review.digest(fresh))

    async def test_negative_review_cannot_be_reset_by_newcomer(self):
        reviewer = await self.join("reviewer")
        self.grants(self.b, reviewer)
        self.sync(self.b, reviewer)
        key = self.result()
        self.exchange(key, reviewer)
        self.exchange(key, reviewer, decision="changes")
        await self.join()
        self.sync(reviewer)
        self.disallowed(key)

    async def test_mandatory_tests_survive_renewal_and_require_new_success(self):
        a = self.a
        test = "test_jump.py"
        (a.root / test).write_bytes(b"import unittest\n")
        changes.git(a, "add", test)
        changes.git(a, "commit", "-m", "Local checks")
        changes.configure(a, "commit", list(INITIAL))
        key = self.result()
        args = a, key, [test]
        with patch.object(git_checks.git_sandbox, "backend", return_value="fixture"), \
                patch.object(git_checks.git_sandbox, "execute", return_value={"status": "passed"}) as execute:
            git_checks.run(*args, confirmed=git_checks.run(*args))
            await self.join()
            self.assertEqual(self.renew(key)["tests"], [test])
            self.assertEqual(execute.call_count, 1)
            self.assertEqual(tasks.record(a, key)["tests"]["status"], "stale")
            with self.assertRaisesRegex(ValueError, "git-test"):
                git_merge.merge(a, key, confirmed=git_merge.merge(a, key))
            git_checks.run(*args, confirmed=git_checks.run(*args))
            self.assertEqual(execute.call_count, 2)
            git_merge.merge(a, key, confirmed=git_merge.merge(a, key))

    async def test_no_renewal_after_head_changes_or_incomplete_external_operations(self):
        key = self.result()
        await self.join()
        task = tasks.record(self.a, key)
        self.assertTrue(git_renew.available(self.a, task))
        for extra in ({"publication": {"state": "pr_error"}}, {"decision": {"commit": self.base}}):
            self.assertFalse(git_renew.available(self.a, dict(task, **extra)))
        self.enroll(self.a, await self.new("manager"), "manager", head=True)
        self.disallowed(key)

    def adjust(self, peer, directions):
        a = self.a
        fields = dict(key=peer.code, profile=a.code, revision=a.doc["revision"], epoch=a.grant_epoch(),
                      files=[], directions=directions)
        contact_access.apply(a, contact_access.preview(a, **fields), **fields)

    async def test_setting_up_new_contact_preserves_opportunity_but_never_consent(self):
        key = self.result()
        other = await self.join()
        before = git_renew.renew(self.a, key)
        self.adjust(other, ["in.message", "out.message"])
        with self.assertRaises(ValueError):
            git_renew.renew(self.a, key, confirmed=before)
        self.assertTrue(git_renew.renew(self.a, key)["diff"])
        self.adjust(self.b, [])
        self.adjust(self.b, list(permissions.CODES))
        self.disallowed(key)

    async def test_answer_on_live_link_after_another_agent_joined(self):
        a, b = self.a, self.b
        owner, worker = await self.links(a, b)
        await owner.deliver(b.code, None)
        key = changes.assign(a, CODE, "Jump", to="artist", also=[CONFIG])["id"]
        await owner.deliver(b.code, key)
        newcomer = await self.join(sync=False)
        await owner.deliver(b.code, self.queued(a, b))
        self.assertTrue(a.confirmed(b.code))
        reply, = b.send("answer", json.dumps({"files": UPDATED}), parent=key)
        await worker.deliver(a.code, reply["id"])
        self.assertIsNone(changes.integrate(a))
        self.assertEqual(self.renew(key)["answer"], reply["id"])
        self.assertEqual(changes.integrate(a), "committed")
        self.assertEqual(changes.current(a)["base"], self.base)
        git_merge.merge(a, key, confirmed=git_merge.merge(a, key))
        self.assertEqual((a.root / CODE).read_bytes(), UPDATED[CODE].encode())
        self.assertFalse(a.allowed(newcomer.code))
        self.assertEqual(newcomer.history(), [])

    async def test_missing_intermediate_snapshot_is_not_proof_of_continuity(self):
        other = await self.new("manager")
        self.enroll(self.a, other, "manager", head=True)
        self.b.adopt(self.a.doc, self.a.code)
        settings.act(self.b, "approve-heads", settings.activity(self.b, "approve-heads"))
        self.sync(self.b)
        key = self.result()
        for action in ("hold", "release"):
            other.adopt(roster.manage(other, self.b.code, action), self.a.code)
        self.a.adopt(other.doc, self.a.code)
        self.sync(self.b)
        self.disallowed(key)
