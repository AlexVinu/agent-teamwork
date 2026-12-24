"""Delivery of accepted Git versions to their original worker, including a lost cache."""

import asyncio
import unittest
from pathlib import Path
from unittest.mock import patch

from codex_pair import changes, git_data as data, git_exchange as ex, git_merge, git_sync as sync
from codex_pair import git_tasks as tasks
from codex_pair.store import Project
from test_git_exchange import ExchangeFixture
from test_network_processes import addresses


class Accepted(ExchangeFixture, unittest.IsolatedAsyncioTestCase):
    full = False
    since = None

    def params(self, outbound, routes):
        pair = super().params(outbound, routes)
        for _, _, args in pair:
            args["full_history"] = self.full
            if self.since and outbound:
                args["since"] = self.since
        return pair

    def setup_history(self):
        self.cancel(self.key)
        self.full = True
        self.task = self.start("trusted", who="helper", full_history=True)
        self.key = self.task["id"]

    def accepted(self):
        self.simulate()
        self.change()
        self.simulate(False)
        self.finish(self.key, patch=ex.received(self.p, self.key))
        receipt = git_merge.merge(self.p, self.key, confirmed=git_merge.merge(self.p, self.key))
        return receipt["accepted"]["commit"]

    def plans(self, routes=None, *, complete=False):
        if not routes:
            routes = {self.p.code: "127.0.0.1:34021", self.worker.code: "127.0.0.1:34022"}
        send, receive = self.params(True, routes)
        first = dict(send[2], complete=complete)
        second = dict(receive[2], complete=complete, destination=self.home / "accepted")
        return (self.p, sync.OPS[0], first), (self.worker, sync.OPS[1], second)

    async def test_only_selected_updated_snapshot_over_loopback(self):
        commit = self.accepted()
        (self.folder / "code.py").write_bytes(b"unfinished = True\n")
        send, receive = self.plans(addresses([self.p, self.worker]))
        view, raw = sync.prepare(*send)
        self.assertNotIn(commit, str(view["header"]))
        self.assertNotIn(b"other.txt", raw)
        result = await self.transport(send, receive, sync.transfer)
        new = Path(result["directory"])
        self.assertNotEqual(result["tip"], commit)
        self.assertEqual(data.git(new, "rev-parse", "HEAD").decode().strip(), result["tip"])
        self.assertFalse((new / "other.txt").exists())
        self.assertEqual((self.folder / "code.py").read_bytes(), b"unfinished = True\n")
        for name, body in self.expected.items():
            self.assertEqual((new / name).read_bytes(), body)
        (new / "code.py").write_bytes(b"local = True\n")
        pair = self.plans(addresses([self.p, self.worker]))
        self.assertEqual((await self.transport(*pair, sync.transfer))["transferred"], 0)
        self.assertEqual((new / "code.py").read_bytes(), b"local = True\n")

    def prepare_remote(self, full):
        self.cancel(self.key)
        self.full = full
        changes.configure(self.p, "commit", self.names, delivery="iroh")
        args = self.p, "helper", None, self.names, "Change both"
        plan = tasks.start(*args, full_history=full)
        self.assertEqual(plan["delivery"], "iroh")
        self.assertIsNone(plan["directory"])
        self.task = tasks.start(*args, full_history=full, confirmed=plan)
        self.key = self.task["id"]
        self.assertNotIn("sent", self.task)
        self.assertNotIn("folder_id", self.task)
        entries = data.git(self.root, "worktree", "list", "--porcelain").splitlines()
        self.assertEqual(sum(row.startswith(b"worktree ") for row in entries), 1)
        with self.assertRaisesRegex(ValueError, "полученного"):
            tasks.finish(self.p, self.key, patch=b"manual")

    async def test_project_iroh_snapshot_never_requires_an_owner_copy(self):
        self.prepare_remote(False)
        await self.exchange()
        self.assertFalse((self.folder / "other.txt").exists())
        self.change()
        await self.exchange(False)
        with self.assertRaisesRegex(ValueError, "отличается"):
            tasks.finish(self.p, self.key, patch=b"manual")
        plan = tasks.review(self.p, self.key)
        self.assertEqual(plan["origin"], "iroh")
        self.assertEqual(tasks.finish(self.p, self.key, confirmed=plan)["state"], "review")
        git_merge.merge(self.p, self.key, confirmed=git_merge.merge(self.p, self.key))
        done = await self.transport(*self.plans(addresses([self.p, self.worker])), sync.transfer)
        self.assertFalse((Path(done["directory"]) / "other.txt").exists())

    async def test_project_iroh_history_acceptance_and_followup_without_an_owner_copy(self):
        self.prepare_remote(True)
        commit = self.accepted()
        done = await self.transport(*self.plans(addresses([self.p, self.worker])), sync.transfer)
        self.assertEqual(done["tip"], commit)
        self.since, self.folder = self.key, self.home / "next"
        args = self.p, "helper", None, self.names, "Next change"
        view = tasks.start(*args, full_history=True)
        self.key = tasks.start(*args, full_history=True, confirmed=view)["id"]
        self.assertEqual((await self.exchange())["transferred"], len(commit))
        self.assertEqual(data.oid(data.git(self.folder, "rev-parse", "HEAD")), commit)

    async def test_local_delivery_forbids_worker_transfer_or_override(self):
        self.cancel(self.key)
        cfg = changes.configure(self.p, "commit", self.names, delivery="local")
        self.assertEqual(changes.configure(self.p, "commit", self.names), cfg)
        for delivery in ("manual", "iroh", "unknown"):
            with self.assertRaises(ValueError):
                self.start("blocked", who="helper", delivery=delivery)
        self.key = self.start("local", who="helper")["id"]
        with self.assertRaisesRegex(ValueError, "только локально"):
            self.simulate()
        self.assertNotIn("sent", tasks.record(self.p, self.key))

    async def test_selected_copies_cannot_request_an_arbitrary_commit(self):
        commit = self.accepted()
        for profile, op, args in self.plans():
            with self.assertRaises(ValueError):
                sync.prepare(profile, op, dict(args, version=commit))

    async def test_two_workers_converge_without_overwriting_an_earlier_copy(self):
        self.cancel(self.key)
        other = self.home / "second"
        other.mkdir()
        second = Project(other, self.home / "second-state")
        await second.create()
        self.addCleanup(second.db.close)
        self.p.edit(second.code, {"name": "builder", "role": "worker", "manager": None, "areas": []})
        workers = [self.worker, second]
        for worker in workers:
            worker.adopt(self.p.doc, self.p.code)
            worker.configure(["task", "answer"], [], [], accept_from=["owner"])
        self.p.configure(["task", "answer"], self.names, [], accept_from=["helper", "builder"])
        self.full = True
        pending = []
        for worker, who, name in zip(workers, ("helper", "builder"), self.names):
            args = (self.p, who, self.home / who, [name], "Independent change")
            task = tasks.start(*args, full_history=True, confirmed=tasks.start(*args, full_history=True))
            self.assertEqual(task["base"], self.base)
            self.names = [name]
            self.worker, self.folder, self.key = worker, self.home / ("external-" + who), task["id"]
            await self.exchange()
            (self.folder / name).write_bytes(self.expected[name])
            await self.exchange(False)
            self.finish(self.key, patch=ex.received(self.p, self.key))
            pending.append((self.worker, self.folder, self.key, self.names))

        async def deliver(index, subfolder, version=None):
            self.worker, self.folder, self.key, self.names = pending[index]
            pair = self.plans(addresses([self.p, self.worker]))
            pair[1][2]["destination"] = self.home / subfolder
            for _, _, args in pair:
                args["version"] = version
            return await self.transport(*pair, sync.transfer)

        def accept(index):
            key = pending[index][2]
            return git_merge.merge(self.p, key, confirmed=git_merge.merge(self.p, key))["accepted"]["commit"]

        first = accept(0)
        self.assertEqual((await deliver(0, "earlier"))["tip"], first)
        retained = self.home / "earlier" / "code.py"
        retained.write_bytes(b"unfinished = 1\n")
        tip = accept(1)
        self.assertEqual((await deliver(1, "final-two"))["tip"], tip)
        self.assertEqual((await deliver(0, "final-one", tip))["tip"], tip)
        self.assertEqual((await deliver(0, "final-one", tip))["transferred"], 0)
        self.assertEqual(retained.read_bytes(), b"unfinished = 1\n")
        for folder in ("final-one", "final-two"):
            self.assertEqual(data.git(self.home / folder, "rev-parse", "HEAD").strip(), tip.encode())
            for name, value in self.expected.items():
                self.assertEqual((self.home / folder / name).read_bytes(), value)
        self.assertEqual(data.git(self.root, "rev-parse", "HEAD").strip(), tip.encode())
        send, receive = self.plans()
        for version in (None, self.base, first, True, "1"*40):
            with self.assertRaises(ValueError):
                sync.prepare(self.p, send[1], dict(send[2], version=version))
        with self.assertRaises(ValueError):
            ex.empty_directory(self.worker, self.home / "earlier" / "nested")
        with self.assertRaises(ValueError):
            sync.prepare(self.worker, receive[1], dict(receive[2], version=first))
        self.since = self.key
        self.folder = self.home / "incremental"
        self.key = self.start("again", who="helper", full_history=True)["id"]
        self.assertEqual((await self.exchange())["transferred"], len(tip))

    async def test_history_delivers_exact_merge_then_reuses_confirmed_objects(self):
        self.setup_history()
        commit = self.accepted()
        send, receive = self.plans(addresses([self.p, self.worker]))
        _, packet = sync.prepare(*send)
        self.assertIn(b"\n-" + self.base.encode(), packet.split(b"\n\n")[0])
        result = await self.transport(send, receive, sync.transfer)
        self.assertEqual(result["tip"], commit)
        copy = Path(result["directory"])
        self.assertEqual(data.git(copy, "rev-parse", "HEAD").decode().strip(), commit)
        self.assertEqual(data.git(self.folder, "rev-parse", "HEAD").decode().strip(), self.base)
        self.assertTrue((copy / "other.txt").exists())
        self.since = self.key
        self.folder = self.home / "next-remote"
        self.task = self.start("next-trusted", who="helper", full_history=True)
        self.key = self.task["id"]
        next_job = await self.exchange()
        self.assertEqual(next_job["transferred"], len(commit))
        self.assertEqual(data.git(self.folder, "rev-parse", "HEAD").decode().strip(), commit)
        (self.folder / "code.py").write_bytes(b"n = 9\n")
        self.simulate(False)
        self.assertIn(b"+n = 9", ex.received(self.p, self.key))

    async def test_missing_base_needs_explicit_full_history_recovery(self):
        self.setup_history()
        commit = self.accepted()
        incoming = ex.remote_task(self.worker, self.key)
        ex.cache(self.worker, "history", incoming["base_bundle"]["sha256"]).unlink()
        send, receive = self.plans(addresses([self.p, self.worker]))
        self.assertTrue(sync.prepare(*receive)[0]["need_base"])
        with self.assertRaisesRegex(ValueError, "complete"):
            await self.transport(send, receive, sync.transfer)
        self.assertFalse((self.home / "accepted").exists())
        send, receive = self.plans(complete=True)
        plan, raw = sync.prepare(*send)
        self.assertNotIn(b"\n-", raw.split(b"\n\n")[0])
        view, _ = sync.prepare(*receive)
        sync.persist(self.worker, view, plan["header"], raw)
        self.assertEqual(data.git(self.home / "accepted", "rev-parse", "HEAD").decode().strip(), commit)

    async def test_interrupted_checkout_never_replaces_worker_edits(self):
        self.setup_history()
        tip = self.accepted()
        send, receive = self.plans()
        plan, raw = sync.prepare(*send)
        view, _ = sync.prepare(*receive)
        (self.folder / "code.py").write_bytes(b"my_edit = True\n")

        def cancel(root, folder, *args):
            folder.mkdir()
            (folder / "partial").write_bytes(b"incomplete")
            raise asyncio.CancelledError

        with patch.object(sync.git_full, "checkout", side_effect=cancel):
            with self.assertRaises(asyncio.CancelledError):
                sync.persist(self.worker, view, plan["header"], raw)
        self.assertFalse((self.home / "accepted").exists())
        self.assertFalse(list(self.home.glob(".teamwork-*")))
        self.assertNotIn("synced", ex.remote_task(self.worker, self.key))
        sync.persist(self.worker, view, plan["header"], raw)
        self.assertEqual(data.oid(data.git(self.home / "accepted", "rev-parse", "HEAD")), tip)
        self.assertEqual((self.folder / "code.py").read_bytes(), b"my_edit = True\n")

    async def test_next_task_transfers_only_changes_from_known_merge(self):
        self.setup_history()
        first = self.accepted()
        await self.transport(*self.plans(addresses([self.p, self.worker])), sync.transfer)
        self.since = self.key
        (self.root / "other.txt").write_bytes(b"new history\n")
        changes.git(self.p, "commit", "-am", "another owner change")
        next_base = changes.configure(self.p, "commit", self.names)["base"]
        self.folder = self.home / "incremental"
        self.task = self.start("next", who="helper", full_history=True)
        self.key = self.task["id"]
        plan, raw = self.simulate()
        self.assertIn(b"\n-" + first.encode(), raw.split(b"\n\n")[0])
        self.assertEqual(plan["header"]["common"], first)
        self.assertEqual(data.git(self.folder, "rev-parse", "HEAD").decode().strip(), next_base)
        self.assertEqual((self.folder / "other.txt").read_bytes(), b"new history\n")
        (self.folder / "code.py").write_bytes(b"n = 9\n")
        self.simulate(False)
        reply = self.finish(self.key, patch=ex.received(self.p, self.key))
        self.assertEqual(reply["base"], next_base)

    async def test_no_history_upgrade_or_delivery_after_local_revocation(self):
        self.accepted()
        send, receive = self.plans()
        approved = await sync.transfer(*send)
        expected = await sync.transfer(*receive)
        with patch.object(sync.stream, "bind") as bind:
            with self.assertRaises(ValueError):
                await sync.transfer(self.p, send[1], dict(send[2], full_history=True), confirmed=approved)
            with self.assertRaises(ValueError):
                await sync.transfer(self.worker, receive[1], dict(receive[2], complete=True), confirmed=expected)
            self.p.configure([], [], [], peers=[])
            with self.assertRaises(ValueError):
                await sync.transfer(*send, confirmed=approved)
            ex.close(self.worker, self.key, confirmed=ex.close(self.worker, self.key))
            with self.assertRaises(ValueError):
                await sync.transfer(*receive, confirmed=expected)
            bind.assert_not_called()
        self.assertFalse((self.home / "accepted").exists())

    async def test_switching_project_to_local_stops_even_an_accepted_transfer(self):
        self.accepted()
        send, _ = self.plans()
        approved = await sync.transfer(*send)
        changes.configure(self.p, "commit", self.names, delivery="local")
        with patch.object(sync.stream, "bind") as bind, patch.object(sync, "outbound") as package:
            with self.assertRaisesRegex(ValueError, "локально"):
                sync.guard(self.p, approved)
            with self.assertRaisesRegex(ValueError, "локально"):
                await sync.transfer(*send, confirmed=approved)
            bind.assert_not_called()
            package.assert_not_called()
        self.assertNotIn("shared", tasks.record(self.p, self.key))

    async def test_unaccepted_or_reverted_version_never_leaves_project(self):
        send, _ = self.plans()
        with self.assertRaises(ValueError):
            sync.prepare(*send)
        self.accepted()
        old = await sync.transfer(*send)
        inverse = git_merge.revert(self.p, self.key, confirmed=git_merge.revert(self.p, self.key))
        key = inverse["id"]
        git_merge.merge(self.p, key, confirmed=git_merge.merge(self.p, key))
        with patch.object(sync.stream, "bind") as bind, self.assertRaises(ValueError):
            await sync.transfer(*send, confirmed=old)
        bind.assert_not_called()

    async def test_partial_snapshot_is_checked_again_after_independent_target_advance(self):
        self.simulate()
        self.change()
        self.simulate(False)
        self.finish(self.key, patch=ex.received(self.p, self.key))
        (self.root / "other.txt").write_bytes(b"new owner-only work\n")
        changes.git(self.p, "commit", "-am", "local")
        self.assertTrue(git_merge.merge(self.p, self.key)["clean"])
        git_merge.merge(self.p, self.key, confirmed=git_merge.merge(self.p, self.key))
        send, receive = self.plans()
        plan, raw = sync.prepare(*send)
        view, _ = sync.prepare(*receive)
        self.assertNotIn(b"new owner-only work", raw)
        for changeset in ({"size": True}, {"sha256": "a"*64}, {"tip": self.base},
                          {"initial": self.base}, {"complete": True}, {"id": "0"*32}):
            with self.assertRaises(ValueError):
                sync.persist(self.worker, view, dict(plan["header"], **changeset), raw)
        self.assertFalse((self.home / "accepted").exists())
        self.assertIsNone(ex.remote_task(self.worker, self.key).get("synced"))
