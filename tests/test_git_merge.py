"""Local Git integration with synthetic trees and independent approval of reversals."""

import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import AsyncMock, patch

from codex_pair import changes, git_data as data, git_merge as merge, git_tasks as tasks, terminal
from test_git_tasks import TaskFixture


class Integration(TaskFixture, unittest.IsolatedAsyncioTestCase):
    def commit(self, file, body):
        (self.root / file).write_bytes(body)
        changes.git(self.p, "add", file)
        changes.git(self.p, "commit", "-m", "unrelated")
        return changes.current(self.p)["base"]

    def approve(self, key):
        plan = merge.merge(self.p, key)
        self.assertTrue(plan["clean"])
        return merge.merge(self.p, key, confirmed=plan)

    async def test_merge_and_inverse_after_an_independent_edit(self):
        p = self.p
        task = self.finish(self.edit(self.start()))
        key = task["id"]
        plan = merge.merge(p, key)
        self.assertTrue(plan["clean"])
        self.assertEqual(set(plan["checks"]["syntax"]), set(self.names))
        self.assertEqual(plan["result"], task["result"])
        self.assertEqual(plan["target"], self.base)
        self.assertEqual(data.git(self.root, "rev-parse", "HEAD").strip(), self.base.encode())
        self.assertEqual(data.run(self.root, "cat-file", "-e", plan["commit"], codes=(1, 128))[0], b"")
        accepted = merge.merge(p, key, confirmed=plan)
        receipt = accepted["accepted"]
        self.assertEqual(receipt["commit"], plan["commit"])
        self.assertEqual(merge.merge(p, key, confirmed=plan), accepted)
        self.assertEqual(data.git(self.root, "rev-list", "--parents", "-1", "HEAD").decode().split(),
                         [plan["commit"], self.base, task["result"]])
        self.assertEqual(p.get("git")["base"], plan["commit"])
        self.assertEqual(changes.reservations(p), {})
        for name, raw in self.expected.items():
            self.assertEqual((self.root / name).read_bytes(), raw)
        head = self.commit("other.txt", b"unrelated later change\n")
        reverse = merge.revert(p, key)
        self.assertTrue(reverse["clean"])
        self.assertEqual(reverse["result"], plan["commit"])
        self.assertEqual(reverse["target"], head)
        proposal = merge.revert(p, key, confirmed=reverse)
        self.assertEqual(proposal["state"], "review")
        self.assertEqual(proposal["undo_of"], key)
        self.assertEqual(changes.current(p)["base"], head)
        self.assertEqual((self.root / "code.py").read_bytes(), b"n = 2\n")
        self.assertEqual(merge.merge(p, proposal["id"])["diff"], reverse["diff"])
        self.approve(proposal["id"])
        self.assertEqual((self.root / "code.py").read_bytes(), b"n = 1\n")
        self.assertEqual((self.root / "lib/settings.json").read_bytes(), b'{"value": 1}\n')
        self.assertEqual((self.root / "other.txt").read_bytes(), b"unrelated later change\n")
        self.assertEqual(tasks.record(p, key)["undone_by"], proposal["id"])
        data.git(self.root, "merge-base", "--is-ancestor", receipt["commit"], "HEAD")
        with self.assertRaises(ValueError):
            merge.revert(p, key)

    async def test_two_independent_tasks_can_finish_on_the_same_original_base(self):
        first = self.start()
        second = self.start("b", "qa", parallel=True)
        (Path(first["directory"]) / "code.py").write_bytes(self.expected["code.py"])
        (Path(second["directory"]) / "lib/settings.json").write_bytes(self.expected["lib/settings.json"])
        self.finish(first["id"])
        accepted = self.approve(first["id"])
        self.assertEqual(changes.reservations(self.p)["code.py"]["id"], second["id"])
        result = self.finish(second["id"])
        self.assertEqual(result["base"], self.base)
        updated = self.approve(second["id"])
        self.assertEqual(updated["accepted"]["target"], accepted["accepted"]["commit"])
        for name, raw in self.expected.items():
            self.assertEqual((self.root / name).read_bytes(), raw)
        self.assertFalse(changes.reservations(self.p))

    async def test_conflict_never_advances_either_branch(self):
        key = self.edit(self.start())
        task = self.finish(key)
        head = self.commit("code.py", b"n = 3\n")
        for fallback in (False, True):
            trial = patch.object(merge, "merge_tree", return_value=None) if fallback else nullcontext()
            with self.subTest(fallback=fallback), trial:
                view = merge.merge(self.p, key)
                self.assertFalse(view["clean"])
                self.assertIn("<<<<<<<", view["conflicts"]["code.py"])
                with self.assertRaises(ValueError):
                    merge.merge(self.p, key, confirmed=view)
                self.assertEqual(changes.current(self.p)["base"], head)
                self.assertEqual(tasks.ref_tip(self.root, task["branch"]), task["result"])
                self.assertEqual(data.git(self.root, "status", "--porcelain"), b"")
                self.assertEqual((self.root / "lib/settings.json").read_bytes(), b'{"value": 1}\n')

    async def test_fallback_conflict_reads_canonical_scratch_path(self):
        key = self.finish(self.edit(self.start()))["id"]
        self.commit("code.py", b"n = 3\n")
        folder = self.home / "canonical"
        folder.mkdir()
        alias = folder / ".." / folder.name
        read = merge.read_file

        def verify_path(root, name):
            self.assertEqual(root, folder)
            return read(root, name)

        with (patch.object(merge, "merge_tree", return_value=None),
              patch.object(merge, "tempfile") as temp,
              patch.object(merge, "read_file", side_effect=verify_path)):
            temp.TemporaryDirectory.return_value = nullcontext(str(alias))
            view = merge.merge(self.p, key)
        self.assertIn("<<<<<<<", view["conflicts"]["code.py"])

    async def test_target_advance_requires_new_consent_even_for_same_diff(self):
        p = self.p
        task = self.finish(self.edit(self.start()))
        key = task["id"]
        plan = merge.merge(p, key)
        current = self.commit("other.txt", b"new parent\n")
        with self.assertRaisesRegex(ValueError, "Изменились"):
            merge.merge(p, key, confirmed=plan)
        fresh = merge.merge(p, key)
        self.assertEqual(fresh["diff"], plan["diff"])
        self.assertEqual(fresh["target"], current)
        self.assertNotEqual(fresh["commit"], plan["commit"])
        self.assertEqual(changes.current(p)["base"], current)
        self.assertEqual(tasks.ref_tip(p.root, task["branch"]), task["result"])
        accepted = merge.merge(p, key, confirmed=fresh)
        self.assertEqual(accepted["accepted"]["target"], current)
        self.assertEqual((self.root / "other.txt").read_bytes(), b"new parent\n")

    async def test_dirty_index_and_revocation_stop_approved_merge(self):
        p = self.p
        task = self.finish(self.edit(self.start()))
        key = task["id"]
        plan = merge.merge(p, key)
        (self.root / "other.txt").write_bytes(b"edited\n")
        with self.assertRaisesRegex(ValueError, "Сохраните"):
            merge.merge(p, key, confirmed=plan)
        changes.git(p, "add", "other.txt")
        with self.assertRaisesRegex(ValueError, "Сохраните"):
            merge.merge(p, key, confirmed=plan)
        self.assertEqual(data.git(self.root, "show", ":other.txt"), b"edited\n")
        p.configure(["task"], self.names, [])
        with patch.object(merge, "trial") as trial:
            with self.assertRaises(ValueError):
                merge.merge(p, key, confirmed=plan)
            trial.assert_not_called()
        self.assertEqual(changes.current(p)["base"], self.base)
        self.assertEqual(tasks.ref_tip(p.root, task["branch"]), task["result"])

    async def test_interrupted_receipt_recovery_never_repeats_merge(self):
        p = self.p
        task = self.finish(self.edit(self.start()))
        key = task["id"]
        plan = merge.merge(p, key)
        with patch.object(merge, "accept", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                merge.merge(p, key, confirmed=plan)
        self.assertEqual(changes.current(p)["base"], plan["commit"])
        self.assertEqual(tasks.record(p, key)["state"], "review")
        with self.assertRaisesRegex(ValueError, "git-merge"):
            tasks.cancel(p, key)
        with self.assertRaisesRegex(ValueError, "git-merge"):
            changes.configure(p, "off", [])
        with patch.object(merge, "trial") as retry:
            self.assertEqual(merge.merge(p, key)["accepted"]["commit"], plan["commit"])
            retry.assert_not_called()
        self.assertEqual(p.get("git")["base"], plan["commit"])
        self.assertEqual(data.git(self.root, "rev-list", "--merges", "--count", "HEAD").strip(), b"1")

    async def test_revert_conflict_keeps_newer_content_and_no_extra_branch(self):
        p = self.p
        key = self.finish(self.edit(self.start()))["id"]
        self.approve(key)
        head = self.commit("code.py", b"n = 4\n")
        refs = data.git(self.root, "show-ref")
        view = merge.revert(p, key)
        self.assertFalse(view["clean"])
        self.assertIn("<<<<<<<", view["conflicts"]["code.py"])
        with self.assertRaises(ValueError):
            merge.revert(p, key, confirmed=view)
        self.assertEqual(data.git(self.root, "show-ref"), refs)
        self.assertEqual(changes.current(p)["base"], head)
        self.assertEqual((self.root / "code.py").read_bytes(), b"n = 4\n")
        self.assertEqual((self.root / "lib/settings.json").read_bytes(), self.expected["lib/settings.json"])

    async def test_fallback_merge_and_revert_keep_later_lines_in_same_file(self):
        p = self.p
        tail = b"# unchanged\n" * 10
        self.commit("code.py", b"n = 1\n" + tail)
        changes.configure(p, "commit", self.names)
        self.expected["code.py"] = b"n = 2\n" + tail
        key = self.finish(self.edit(self.start()))["id"]
        with patch.object(merge, "merge_tree", return_value=None):
            accept = self.approve(key)
        self.assertEqual(accept["state"], "accepted")
        self.commit("code.py", b"n = 2\n" + tail + b"m = 5\n")
        preview = merge.revert(p, key)
        undo = merge.revert(p, key, confirmed=preview)
        self.approve(undo["id"])
        self.assertEqual((self.root / "code.py").read_bytes(), b"n = 1\n" + tail + b"m = 5\n")

    async def test_local_revert_after_revocation_has_no_agent_or_network_authority(self):
        p = self.p
        key = self.finish(self.edit(self.start()))["id"]
        self.approve(key)
        p.configure([], [], [], peers=[])
        view = merge.revert(p, key)
        proposal = merge.revert(p, key, confirmed=view)
        self.assertEqual(proposal["peer"], p.code)
        self.approve(proposal["id"])
        self.assertEqual((self.root / "code.py").read_bytes(), b"n = 1\n")
        self.assertFalse(p.history())

    async def test_commit_and_result_branch_must_match_exactly(self):
        p = self.p
        task = self.finish(self.edit(self.start()))
        key = task["id"]
        plan = merge.merge(p, key)
        with self.assertRaisesRegex(ValueError, "Изменились"):
            merge.merge(p, key, confirmed=dict(plan, commit=self.base))
        data.git(self.root, "update-ref", "refs/heads/" + task["branch"], self.base, task["result"])
        with self.assertRaisesRegex(ValueError, "изменилась"):
            merge.merge(p, key, confirmed=plan)
        self.assertEqual(changes.current(p)["base"], self.base)

    async def test_cli_preview_never_confirms_or_writes_and_revert_requires_second_review(self):
        task = self.finish(self.edit(self.start()))
        key = task["id"]
        approval = AsyncMock()
        with patch.object(terminal, "approve", approval), patch("builtins.print"):
            await terminal.git_task(self.p, "git-merge", {"id": key, "apply": False})
            self.assertEqual(changes.current(self.p)["base"], self.base)
            approval.assert_not_awaited()
            await terminal.git_task(self.p, "git-merge", {"id": key, "apply": True})
            self.assertIn(task["result"], approval.await_args.args[2])
            self.assertIn("diff --git a/code.py", approval.await_args.args[2])
            new = changes.current(self.p)["base"]
            await terminal.git_task(self.p, "git-revert", {"id": key, "apply": False})
            approval.assert_awaited_once()
            self.assertFalse(tasks.active(self.p))
            await terminal.git_task(self.p, "git-revert", {"id": key, "apply": True})
            self.assertEqual(changes.current(self.p)["base"], new)
            proposal, = tasks.active(self.p)
            self.assertEqual(proposal["undo_of"], key)
            self.assertEqual(approval.await_count, 2)
