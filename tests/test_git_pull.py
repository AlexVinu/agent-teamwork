"""Read back reviewed PRs against a real local bare Git server and a synthetic CLI."""

import json
import unittest
from unittest.mock import patch

from codex_pair import changes, git_data as data, git_exchange as ex, git_hub as hub, git_merge
from codex_pair import git_pull as pull, git_sync as sync, git_tasks as tasks, terminal
from test_git_hub import GithubFixture, LINK
from test_git_exchange import ExchangeFixture
from test_network_processes import addresses


class PullFixture(GithubFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.real(self.remote, "config", "uploadpack.allowFilter", "true")

    def publish(self, task):
        self.rows = []
        p, key = self.p, task["id"]
        plan = hub.publication(p, key)
        self.assertEqual(hub.publication(p, key, plan), LINK)
        return pull.request(p, key)

    def merged(self, request, *, single=False, tree=None, first=None, message="Accepted change"):
        before, result = request["base"], request["commit"]
        if not tree:
            tree = self.real(self.remote, "rev-parse", result + "^{tree}").decode().strip()
        parents = ["-p", first or before]
        if not single:
            parents.extend(["-p", result])
        tip = self.real(self.remote, "commit-tree", tree, *parents, "-m", message).decode().strip()
        self.real(self.remote, "update-ref", "refs/heads/main", tip, before)
        self.rows[0].update(state="MERGED", isDraft=False, mergeCommit={"oid": tip})
        return tip

    def apply(self, request):
        preview = pull.inspect(self.p, request)
        return pull.inspect(self.p, request, confirmed=preview)


class Pull(PullFixture, unittest.IsolatedAsyncioTestCase):
    async def test_queue_uses_same_draft_receipt_and_squash_acceptance(self):
        p = self.p
        key = changes.assign(p, "code.py", "update", to="dev")["id"]
        peer = p.resolve("dev")
        p.receive(peer, {"id": "b" * 32, "kind": "answer", "parent": key, "sender": peer,
                         "to": p.code, "project": p.code, "text": json.dumps({"content": "n = 2\n"})})
        self.assertEqual(changes.integrate(p), "committed")
        self.assertFalse(self.network)
        self.assertEqual(changes.publication(p, key), hub.publication(p, key))
        request = self.publish(tasks.record(p, key))
        self.assertEqual(p.get("edit_pr/" + key)["url"], LINK)
        self.assertEqual(changes.reservations(p)["code.py"]["state"], "published")
        tip = self.merged(request, single=True)
        self.assertEqual(self.apply(request)["accepted"]["commit"], tip)
        self.assertEqual(changes.current(p)["base"], tip)
        self.assertEqual((self.root / "code.py").read_bytes(), b"n = 2\n")
        self.assertFalse(changes.reservations(p))
        self.assertEqual(self.network.count("create"), 1)

    async def test_only_confirmed_merge_commit_reaches_local_checkout(self):
        p = self.p
        task = self.ready()
        request = self.publish(task)
        with self.assertRaises(ValueError):
            pull.inspect(p, request)
        tip = self.merged(request)
        view = pull.inspect(p, request)
        self.assertEqual(view["commit"], tip)
        self.assertEqual(view["pull"], LINK)
        self.assertIn("n = 2", view["diff"])
        self.assertEqual(view["parents"], [self.base, task["result"]])
        self.assertEqual(self.real(self.root, "rev-parse", "HEAD").strip(), self.base.encode())
        self.assertNotEqual(data.run(self.root, "cat-file", "-e", tip, codes=(0, 1, 128))[1], 0)
        self.assertFalse((self.root / ".git/FETCH_HEAD").exists())
        with self.assertRaises(ValueError):
            pull.inspect(p, request, confirmed=dict(view, diff="not the reviewed diff"))
        response = pull.inspect(p, request, confirmed=view)
        self.assertEqual(response["accepted"]["commit"], tip)
        self.assertEqual(changes.current(p)["base"], tip)
        self.assertEqual(p.get("git")["base"], tip)
        self.assertEqual(self.network.count("push"), 1)
        self.assertEqual(self.network.count("create"), 1)
        self.assertEqual(git_merge.merge(p, task["id"]), response)
        for name, raw in self.expected.items():
            self.assertEqual((self.root / name).read_bytes(), raw)

    async def test_squash_commit_allows_separate_reviewed_revert(self):
        p = self.p
        task = self.ready()
        request = self.publish(task)
        tip = self.merged(request, single=True)
        accepted = self.apply(request)
        git_merge.verify_receipt(self.root, accepted)
        self.assertEqual(accepted["accepted"]["parents"], [self.base])
        view = git_merge.revert(p, task["id"])
        undo = git_merge.revert(p, task["id"], confirmed=view)
        self.assertEqual(changes.current(p)["base"], tip)
        self.assertEqual(hub.publication(p, undo["id"])["branch"], undo["branch"])
        git_merge.merge(p, undo["id"], confirmed=git_merge.merge(p, undo["id"]))
        self.assertEqual((self.root / "code.py").read_bytes(), b"n = 1\n")
        self.assertEqual(tasks.ref_tip(self.remote, "main"), tip)

    async def test_extra_changes_in_merged_tree_are_rejected(self):
        task = self.ready()
        request = self.publish(task)
        tree = data.write_tree(self.root, {"other.txt": ("100644", b"unapproved\n")}, task["result"])
        extra = self.real(self.root, "commit-tree", tree, "-p", task["result"], "-m", "extra").decode().strip()
        self.seed(extra, "unrelated")
        self.merged(request, tree=tree)
        with self.assertRaisesRegex(ValueError, "Содержимое"):
            pull.inspect(self.p, request)
        self.assertEqual(changes.current(self.p)["base"], self.base)
        self.assertEqual((self.root / "other.txt").read_bytes(), b"keep this out\n")

    async def test_mismatched_parent_or_unreachable_merge_is_rejected(self):
        task = self.ready()
        request = self.publish(task)
        self.merged(request, single=True, first=task["result"])
        with self.assertRaisesRegex(ValueError, "Родители"):
            pull.inspect(self.p, request)
        self.rows[0]["mergeCommit"] = {"oid": "3" * 40}
        with self.assertRaisesRegex(ValueError, "не найдено"):
            pull.inspect(self.p, request)
        self.assertEqual(changes.current(self.p)["base"], self.base)

    async def test_later_commits_are_not_imported_and_advances_require_a_new_preview(self):
        task = self.ready()
        request = self.publish(task)
        tip = self.merged(request)
        view = pull.inspect(self.p, request)
        tree = self.real(self.remote, "rev-parse", tip + "^{tree}").decode().strip()
        later = self.real(self.remote, "commit-tree", tree, "-p", tip, "-m", "later").decode().strip()
        self.real(self.remote, "update-ref", "refs/heads/main", later, tip)
        with self.assertRaises(ValueError):
            pull.inspect(self.p, request, confirmed=view)
        latest = pull.inspect(self.p, request)
        self.assertEqual(latest["github_head"], later)
        pull.inspect(self.p, request, confirmed=latest)
        self.assertEqual(changes.current(self.p)["base"], tip)
        self.assertNotEqual(data.run(self.root, "cat-file", "-e", later, codes=(0, 1, 128))[1], 0)

    async def test_review_blocks_dirty_worktree_or_revoked_approval_before_fetch(self):
        p = self.p
        task = self.ready()
        request = self.publish(task)
        self.merged(request)
        view = pull.inspect(p, request)
        calls = self.network.copy()
        (self.root / "other.txt").write_bytes(b"unfinished\n")
        with self.assertRaises(ValueError):
            pull.inspect(p, request, confirmed=view)
        (self.root / "other.txt").write_bytes(b"keep this out\n")
        p.configure(["task", "answer"], [], [])
        with self.assertRaises(ValueError):
            pull.inspect(p, request, confirmed=view)
        self.assertEqual(calls, self.network)
        self.assertEqual(changes.current(p)["base"], self.base)

    async def test_independent_tasks_from_one_parent_keep_their_own_diffs(self):
        queued = []
        for name, who in zip(self.names, ("dev", "qa")):
            args = self.p, who, self.home / who, [name], "Edit only assigned file"
            task = tasks.start(*args, confirmed=tasks.start(*args))
            (self.home / who / name).write_bytes(self.expected[name])
            queued.append(self.finish(task["id"]))
        first = self.publish(queued[0])
        base = self.merged(first)
        self.apply(first)
        second = hub.publication(self.p, queued[1]["id"])
        self.assertEqual(second["base"], base)
        self.assertEqual(second["parent"], self.base)
        self.assertNotIn("code.py", second["diff"])
        request = self.publish(queued[1])
        tree = self.real(self.remote, "merge-tree", "--write-tree", base, request["commit"]).decode().strip()
        tip = self.merged(request, tree=tree)
        self.apply(request)
        self.assertEqual(changes.current(self.p)["base"], tip)
        for name, raw in self.expected.items():
            self.assertEqual((self.root / name).read_bytes(), raw)

    async def test_first_worker_cannot_publish_a_conflict_after_second_merges(self):
        first = self.finish(self.edit(self.start("first")))
        second = self.start("second", who="qa", parallel=True)
        (self.home / "second" / "code.py").write_bytes(b"n = 8\n")
        request = self.publish(self.finish(second["id"]))
        self.merged(request)
        self.apply(request)
        self.network.clear()
        with self.assertRaisesRegex(ValueError, "конфликт"):
            hub.publication(self.p, first["id"])
        self.assertEqual(self.network, [])
        self.assertEqual(tasks.ref_tip(self.root, first["branch"]), first["result"])
        self.assertEqual((self.root / "code.py").read_bytes(), b"n = 8\n")

    async def test_lost_draft_response_can_be_reconciled_without_another_push(self):
        task = self.ready()
        self.failure = "after"
        with self.assertRaisesRegex(ValueError, "lost"):
            self.publish(task)
        plan = pull.request(self.p, task["id"])
        self.assertIsNone(plan["pull"])
        self.merged(plan)
        result = self.apply(plan)
        self.assertEqual(result["publication"]["url"], LINK)
        self.assertEqual(self.network.count("push"), 1)
        self.assertEqual(self.network.count("create"), 1)

    async def test_interrupted_receipt_after_fast_forward_cannot_apply_twice(self):
        task = self.ready()
        request = self.publish(task)
        tip = self.merged(request)
        view = pull.inspect(self.p, request)
        with patch.object(git_merge, "accept", side_effect=OSError("interrupted")), self.assertRaises(OSError):
            pull.inspect(self.p, request, confirmed=view)
        self.assertEqual(changes.current(self.p)["base"], tip)
        calls = self.network.copy()
        saved = git_merge.merge(self.p, task["id"])
        self.assertEqual(saved["accepted"]["pull"], LINK)
        self.assertEqual(git_merge.merge(self.p, task["id"]), saved)
        self.assertEqual(self.network, calls)

    async def test_merged_state_does_not_authorize_unrelated_pr_or_missing_merge_commit(self):
        request = self.publish(self.ready())
        self.merged(request)
        matching = self.rows[0]
        for change in (dict(mergeCommit=None), dict(isDraft=True), dict(isCrossRepository=True),
                       dict(url=LINK[:-1] + "3", number=43), dict(mergeCommit={"oid": "wrong"})):
            self.rows = [dict(matching, **change)]
            with self.assertRaises(ValueError):
                pull.inspect(self.p, request)
        self.assertEqual(changes.current(self.p)["base"], self.base)

    async def test_cli_needs_separate_user_confirmation_before_read_and_apply(self):
        task = self.ready()
        request = self.publish(task)
        tip = self.merged(request)
        args = {"id": task["id"], "apply": True}
        calls = self.network.copy()
        with patch.object(terminal, "approve", side_effect=ValueError("decline")):
            with self.assertRaises(ValueError):
                await terminal.git_task(self.p, "git-accept-pr", args)
        self.assertEqual(self.network, calls)
        with patch.object(terminal, "approve", side_effect=[None, ValueError("decline")]):
            with self.assertRaises(ValueError):
                await terminal.git_task(self.p, "git-accept-pr", args)
        self.assertEqual(changes.current(self.p)["base"], self.base)
        self.assertEqual(tasks.ref_tip(self.remote, "main"), tip)


class Delivery(PullFixture, ExchangeFixture, unittest.IsolatedAsyncioTestCase):
    def params(self, outbound, routes):
        pair = super().params(outbound, routes)
        for _, _, args in pair:
            args["full_history"] = self.task["scope"] == "worktree"
        return pair

    async def test_full_history_accepts_only_the_verified_squash_parent(self):
        self.task = self.start("trusted", who="helper", full_history=True)
        self.key = self.task["id"]
        self.simulate()
        self.change()
        self.simulate(False)
        task = self.finish(self.key, patch=ex.received(self.p, self.key))
        request = self.publish(task)
        tip = self.merged(request, single=True)
        self.apply(request)
        send, receive = self.params(True, addresses([self.p, self.worker]))
        args = (self.p, sync.OPS[0], send[2])
        target = (self.worker, sync.OPS[1], dict(receive[2], destination=self.home / "accepted"))
        plan, raw = sync.prepare(*args)
        view, _ = sync.prepare(*target)
        wrong = plan["header"].copy()
        self.assertEqual(wrong.pop("squash_parent"), request["base"])
        for header in (wrong, dict(wrong, squash_parent=tip), dict(wrong, squash_parent=True)):
            with self.assertRaises(ValueError):
                sync.persist(self.worker, view, header, raw)
        self.assertFalse((self.home / "accepted").exists())
        response = await self.transport(args, target, sync.transfer)
        self.assertEqual(response["tip"], tip)
        self.assertEqual(changes.git(self.p, "rev-parse", "HEAD").strip(), tip.encode())
        self.assertEqual(self.real(self.home / "accepted", "rev-parse", "HEAD").strip(), tip.encode())

    async def test_squashed_pr_returns_only_the_updated_snapshot_to_the_worker(self):
        self.task = self.start("assigned", who="helper")
        self.key = self.task["id"]
        self.simulate()
        self.change()
        self.simulate(False)
        task = self.finish(self.key, patch=ex.received(self.p, self.key))
        request = self.publish(task)
        tip = self.merged(request, single=True)
        self.apply(request)
        (self.folder / "code.py").write_bytes(b"unfinished = 1\n")
        send, receive = self.params(True, addresses([self.p, self.worker]))
        new = self.home / "accepted"
        args = (self.p, sync.OPS[0], dict(send[2], complete=False))
        target = (self.worker, sync.OPS[1], dict(receive[2], destination=new, complete=False))
        response = await self.transport(args, target, sync.transfer)
        self.assertNotEqual(response["tip"], tip)
        self.assertEqual((self.folder / "code.py").read_bytes(), b"unfinished = 1\n")
        self.assertFalse((new / "other.txt").exists())
        for name, raw in self.expected.items():
            self.assertEqual((new / name).read_bytes(), raw)
