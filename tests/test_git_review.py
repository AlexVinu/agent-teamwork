"""Reviewed Git diffs for a third participant. No code execution, model or external network."""

import unittest
from unittest.mock import patch

from codex_pair import changes, git_data as data, git_merge as merge
from codex_pair import git_review as review, git_tasks as tasks, terminal
from test_git_exchange import ExchangeFixture
from test_network_processes import addresses


class Independent(ExchangeFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cancel(self.key)
        task = self.start("author", who="dev")
        self.key = self.edit(task)
        self.task = self.finish(self.key)

    def pair(self, reply=False, decision="approve", note="Checked", *, network=False):
        first, second = (self.worker, self.p) if reply else (self.p, self.worker)
        routes = (addresses([first, second]) if network else
                  {first.code: "127.0.0.1:34011", second.code: "127.0.0.1:34012"})
        send = dict(id=self.key, internet=False, listen=routes[first.code], route=routes[second.code])
        recv = dict(id=self.key, internet=False, listen=routes[second.code])
        if reply:
            send.update(decision=decision, text=note)
            return (first, review.ANSWER, send), (second, review.COLLECT, recv)
        send.update(reviewer="helper")
        recv.update(sender="owner", files=self.names)
        return (first, review.ASK, send), (second, review.READ, recv)

    def deliver(self, *args):
        sender, receiver = self.pair(*args)
        plan, raw = review.prepare(*sender)
        view, _ = review.prepare(*receiver)
        review.note(sender[0], plan, False)
        review.persist(receiver[0], view, plan["header"], raw)
        review.note(sender[0], plan, True)
        return plan

    async def test_real_loopback_diff_decision_and_lost_ack(self):
        p = self.p
        first = await self.transport(*self.pair(network=True), review.transfer)
        self.assertGreater(first["transferred"], 0)
        duplicate = await self.transport(*self.pair(network=True), review.transfer)
        self.assertEqual(duplicate["transferred"], 0)
        received = review.show(self.worker, self.key)
        self.assertEqual(received["request"]["commit"], self.task["result"])
        self.assertEqual(received["request"]["author"], p.resolve("dev"))
        self.assertIn("n = 2", received["diff"])
        self.assertNotIn("other.txt", str(received))
        self.assertNotIn("private subject", str(received))
        self.assertFalse((self.worker.root / "code.py").exists())
        self.assertEqual(self.worker.history(), [])
        waiting = merge.merge(p, self.key)
        self.assertIsNone(waiting["checks"]["peer_review"]["response"])
        with self.assertRaisesRegex(ValueError, "одобрение"):
            merge.merge(p, self.key, confirmed=waiting)
        with patch.object(review.stream, "acknowledge", side_effect=ConnectionError("lost ack")):
            with self.assertRaisesRegex(ConnectionError, "lost ack"):
                await self.transport(*self.pair(True, network=True), review.transfer)
        self.assertFalse(review.show(self.worker, self.key)["delivered"])
        replay = await self.transport(*self.pair(True, network=True), review.transfer)
        self.assertEqual(replay["transferred"], 0)
        self.assertTrue(review.show(self.worker, self.key)["delivered"])
        self.assertEqual(changes.current(p)["base"], self.base)
        with self.assertRaises(ValueError):
            merge.merge(p, self.key, confirmed=waiting)
        plan = merge.merge(p, self.key)
        approved = merge.merge(p, self.key, confirmed=plan)
        receipt = approved["accepted"]["checks"]["peer_review"]
        self.assertEqual(receipt["reviewer"], self.worker.code)
        self.assertEqual(receipt["commit"], self.task["result"])
        self.assertEqual(receipt["diff_sha256"], plan["diff_sha256"])
        self.assertEqual(receipt["response"]["decision"], "approve")
        self.assertEqual(changes.current(p)["base"], plan["commit"])

    async def test_reviewer_is_different_from_author_and_both_must_allow_files(self):
        send, receive = self.pair()
        for name in ("dev", "owner"):
            with self.assertRaises(ValueError):
                review.prepare(self.p, send[1], dict(send[2], reviewer=name))
        self.worker.configure(["task", "answer"], [], [], accept_from=[])
        with self.assertRaises(ValueError):
            review.prepare(*receive)
        self.p.configure(["task", "answer"], [], [])
        with self.assertRaises(ValueError):
            review.prepare(*send)

    async def test_refusal_prevents_acceptance_and_verdict_replacement(self):
        self.deliver()
        with self.assertRaises(ValueError):
            review.prepare(*self.pair(True, "changes", "")[0])
        self.deliver(True, "changes", "Please update the implementation")
        with self.assertRaises(ValueError):
            review.prepare(*self.pair(True, "approve")[0])
        view = merge.merge(self.p, self.key)
        self.assertEqual(view["checks"]["peer_review"]["response"]["decision"], "changes")
        with self.assertRaisesRegex(ValueError, "одобрение"):
            merge.merge(self.p, self.key, confirmed=view)
        self.assertEqual(changes.current(self.p)["base"], self.base)

    async def test_previous_verdict_does_not_cover_a_new_target(self):
        self.deliver()
        old = self.deliver(True)
        (self.root / "other.txt").write_bytes(b"separate change\n")
        changes.git(self.p, "commit", "-am", "another task")
        view = merge.merge(self.p, self.key)
        with self.assertRaisesRegex(ValueError, "одобрение"):
            merge.merge(self.p, self.key, confirmed=view)
        replaced = self.deliver()
        self.assertNotEqual(review.digest(replaced["header"]), old["request"])
        collect, _ = review.prepare(*self.pair(True)[1])
        with self.assertRaises(ValueError):
            review.validate(self.p, collect, old["header"])
        self.deliver(True)
        fresh = merge.merge(self.p, self.key)
        merge.merge(self.p, self.key, confirmed=fresh)
        self.assertEqual((self.root / "other.txt").read_bytes(), b"separate change\n")

    async def test_local_task_refuses_independent_transfer_before_diff_or_connection(self):
        self.cancel(self.key)
        task = self.start("local", who="dev", delivery="local")
        self.key = self.finish(self.edit(task))["id"]
        send, _ = self.pair()
        with patch.object(merge, "evaluate") as preview, patch.object(review.stream, "bind") as bind:
            with self.assertRaisesRegex(ValueError, "локально"):
                await review.transfer(*send)
            preview.assert_not_called()
            bind.assert_not_called()
        self.assertNotIn("peer_review", tasks.record(self.p, self.key))

    async def test_revocation_after_preview_or_decision_disables_review(self):
        self.deliver()
        self.deliver(True)
        view = merge.merge(self.p, self.key)
        self.worker.configure([], [], [])
        with self.assertRaises(ValueError):
            review.show(self.worker, self.key)
        self.p.configure(["task", "answer"], self.names, [], peers=["dev"])
        with self.assertRaises(ValueError):
            merge.merge(self.p, self.key, confirmed=view)
        self.assertEqual(changes.current(self.p)["base"], self.base)

    async def test_declined_terminal_preview_does_not_add_a_gate_or_connect(self):
        sender, _ = self.pair()
        with patch.object(terminal, "approve", side_effect=ValueError("decline")), \
                patch.object(review.stream, "bind") as bind, self.assertRaises(ValueError):
            await terminal.git_task(*sender)
        bind.assert_not_called()
        self.assertNotIn("peer_review", tasks.record(self.p, self.key))

    async def test_partial_or_mislabeled_diff_and_replayed_answer_are_rejected(self):
        send, receive = self.pair()
        plan, raw = review.prepare(*send)
        view, _ = review.prepare(*receive)
        for changed in (dict(size=True), dict(author=self.worker.code), dict(files=self.names[:1]),
                        dict(commit="bad"), dict(to=self.p.code), dict(roster="0" * 64)):
            with self.assertRaises(ValueError):
                review.validate(self.worker, view, dict(plan["header"], **changed))
        with self.assertRaises(ValueError):
            review.persist(self.worker, view, plan["header"], raw[:-1])
        fake = raw.replace(b"code.py", b"hidden.py")
        header = dict(plan["header"], size=len(fake), sha256=data.digest(fake))
        with self.assertRaises(ValueError):
            review.persist(self.worker, view, header, fake)
        self.assertIsNone(review.received(self.worker, self.key, required=False))
        self.deliver()
        reply = self.deliver(True)
        receive, _ = review.prepare(*self.pair(True)[1])
        with self.assertRaises(ValueError):
            review.validate(self.p, receive, dict(reply["header"], request="0" * 64))

    async def test_ref_moved_after_preview_blocks_send_before_network(self):
        send, _ = self.pair()
        preview = await review.transfer(*send)
        changes.git(self.p, "update-ref", "refs/heads/" + self.task["branch"], self.base)
        with patch.object(review.stream, "bind") as bind, self.assertRaises(ValueError):
            await review.transfer(*send, confirmed=preview)
        bind.assert_not_called()
        self.assertNotIn("peer_review", tasks.record(self.p, self.key))

    async def test_pr_branch_cannot_be_published_until_requested_review_arrives(self):
        from codex_pair import git_hub as hub
        p = self.p
        with patch.object(changes, "remote", return_value="demo/repo"):
            changes.configure(p, "pr", self.names, "demo/repo")
            with patch.object(hub, "verify") as verify:
                self.task = self.finish(self.edit(self.start("github", who="dev")))
                self.key = self.task["id"]
                self.assertEqual(verify.call_count, 2)
            self.deliver()
            with self.assertRaisesRegex(ValueError, "одобрение"):
                hub.publication(p, self.key)
            self.deliver(True, "approve", "Private reviewer note")
            preview = hub.publication(p, self.key)
            self.assertEqual(preview["peer_review"]["commit"], self.task["result"])
            self.assertNotIn("Private reviewer note", preview["body"])
            self.assertNotIn("Private reviewer note", preview["title"])

    async def test_review_requested_between_approval_and_write_stops_the_merge(self):
        p = self.p
        plan = merge.merge(p, self.key)
        complete = merge.complete

        def late_review(*args):
            self.deliver()
            return complete(*args)

        with patch.object(merge, "complete", side_effect=late_review):
            with self.assertRaisesRegex(ValueError, "одобрение"):
                merge.merge(p, self.key, confirmed=plan)
        self.assertEqual(changes.current(p)["base"], self.base)
        self.assertEqual(tasks.record(p, self.key)["state"], "review")

    async def test_reviewer_file_deny_is_checked_before_reading_any_patch(self):
        self.p.configure(["task", "answer"], self.names[1:], [], accept_from=["helper"],
                         shares=[("code.py", "dev")])
        self.task = self.finish(self.edit(self.start("restricted", who="dev", parallel=True)))
        self.key = self.task["id"]
        with patch.object(merge, "evaluate") as preview, self.assertRaises(ValueError):
            review.prepare(*self.pair()[0])
        preview.assert_not_called()
