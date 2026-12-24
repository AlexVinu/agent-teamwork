"""Real Git, temporary repositories, no remote access or project code execution."""

import os
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import iroh
from codex_pair import account, changes, git_data as data, git_tasks as tasks, terminal, tools
from codex_pair.store import Project
from fake_vault import use_test_vault


class TaskFixture:
    async def asyncSetUp(self):
        use_test_vault(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.root = self.home / "project"
        self.root.mkdir()
        self.p = p = Project(self.root, self.home / "state")
        login = patch.object(account, "identity", AsyncMock(return_value="mock"))
        login.start()
        self.addCleanup(login.stop)
        await p.create("owner")
        self.addCleanup(p.db.close)
        for name in ("dev", "qa"):
            p.edit(iroh.SecretKey.generate().public().to_bytes().hex(),
                   {"role": "worker", "name": name, "manager": None, "areas": []})
        self.names = ["code.py", "lib/settings.json"]
        self.expected = {self.names[0]: b"n = 2\n", self.names[1]: b'{"value": 2}\n'}
        (self.root / "lib").mkdir()
        (self.root / self.names[0]).write_bytes(b"n = 1\n")
        (self.root / self.names[1]).write_bytes(b'{"value": 1}\n')
        (self.root / "other.txt").write_bytes(b"keep this out\n")
        for args in [
            ("init", "-b", "main"), ("config", "core.autocrlf", "false"),
            ("config", "user.name", "Local test"), ("config", "user.email", "test@localhost"),
            ("add", "."), ("commit", "-m", "private subject"),
        ]:
            changes.git(p, *args)
        p.configure(["task", "answer"], self.names, [])
        self.base = changes.configure(p, "commit", self.names)["base"]

    def start(self, folder="task", who="dev", **options):
        args = self.p, who, self.home / folder, self.names, "Change both"
        preview = tasks.start(*args, **options)
        self.assertFalse((self.home / folder).exists())
        return tasks.start(*args, **options, confirmed=preview)

    def edit(self, task):
        for name, raw in self.expected.items():
            (Path(task["directory"]) / name).write_bytes(raw)
        return task["id"]

    def finish(self, key, **options):
        preview = tasks.finish(self.p, key, **options)
        return tasks.finish(self.p, key, **options, confirmed=preview)

    def cancel(self, key):
        return tasks.cancel(self.p, key, confirmed=tasks.cancel(self.p, key))


class GitTasks(TaskFixture, unittest.IsolatedAsyncioTestCase):
    async def test_delivery_cli_and_reservation_require_exact_project_and_recipient(self):
        parse = runpy.run_path(str(Path(__file__).resolve().parents[1] / "plugins/codex-pair/main.py"))["parse"]
        with patch("sys.argv", ["pair", "git-start", "dev", "--delivery", "iroh", "--file",
                               "code.py", "--text", "Edit"]):
            args = parse()
        self.assertEqual((args["delivery"], args["destination"]), ("iroh", None))
        p = self.p
        params = p, "dev", None, self.names, "Change both"
        with patch.object(changes, "snapshots") as read:
            with self.assertRaisesRegex(ValueError, "приём"):
                tasks.start(*params, delivery="iroh")
            read.assert_not_called()
        with self.assertRaisesRegex(ValueError, "каталог"):
            tasks.start(*params)
        with self.assertRaisesRegex(ValueError, "исполнитель"):
            self.start(delivery="iroh")
        plan = changes.reference_plan(p, "commit", self.names, delivery="iroh")
        with self.assertRaises(ValueError):
            changes.configure(p, "commit", self.names, delivery="local", confirmed=plan)
        p.configure(["task", "answer"], self.names, [], accept_from=["dev"])
        preview = tasks.start(*params, delivery="iroh")
        with self.assertRaises(ValueError):
            tasks.start(*params, delivery="iroh", full_history=True, confirmed=preview)
        p.configure(["task", "answer"], self.names, [])
        with self.assertRaises(ValueError):
            tasks.start(*params, delivery="iroh", confirmed=preview)
        self.assertEqual(tasks.active(p), [])

    async def test_batched_reads_require_exact_entries_even_for_duplicate_blobs(self):
        files = {f"part-{i}.txt": ("100644", b"same\n" if i % 2 else b"") for i in range(20)}
        tree = data.write_tree(self.root, files)
        with patch.object(data, "git", wraps=data.git) as commands:
            self.assertEqual(data.blobs(self.root, tree, list(reversed(files)), self.p.key), files)
            self.assertEqual([call.args[1] for call in commands.call_args_list], ["ls-tree", "cat-file"])
        with self.assertRaises(ValueError):
            data.blobs(self.root, tree, ["absent.txt", "part-0.txt"], self.p.key)
        with self.assertRaises(ValueError):
            data.blobs(self.root, self.base, ["lib"], self.p.key)
        large = data.write_tree(self.root, {"large.txt": ("100644", b"a" * (data.MAX_FILE + 1))})
        with patch.object(data, "git", wraps=data.git) as commands:
            with self.assertRaises(ValueError):
                data.blobs(self.root, large, ["large.txt"], self.p.key)
            self.assertEqual(commands.call_count, 1)

    async def test_only_selected_files_and_one_review_commit(self):
        p = self.p
        (self.root / "erased.txt").write_bytes(b"deleted before delegation\n")
        changes.git(p, "add", "erased.txt")
        changes.git(p, "commit", "-m", "temporary")
        old_blob = changes.git(p, "rev-parse", "HEAD:erased.txt").strip()
        (self.root / "erased.txt").unlink()
        changes.git(p, "commit", "-am", "retired")
        self.base = changes.configure(p, "commit", self.names)["base"]
        (self.root / "other.txt").write_bytes(b"staged unrelated\n")
        changes.git(p, "add", "other.txt")
        index = changes.git(p, "ls-files", "-s")
        task = self.start()
        folder = Path(task["directory"])
        self.assertEqual(task["scope"], "snapshot")
        self.assertNotEqual(task["snapshot"], self.base)
        self.assertEqual(data.git(folder, "rev-list", "--all", "--parents").split(), [task["snapshot"].encode()])
        objects = data.git(folder, "rev-list", "--all", "--objects")
        self.assertNotIn(b"other.txt", objects)
        self.assertNotIn(b"erased.txt", objects)
        self.assertNotIn(old_blob, objects)
        self.assertNotIn(old_blob, data.git(folder, "cat-file", "--batch-check", "--batch-all-objects"))
        self.assertNotIn(self.base.encode(), objects)
        self.assertNotIn(b"private subject", data.git(folder, "log"))
        self.assertEqual(data.git(folder, "remote"), b"")
        self.assertEqual(set(changes.reservations(p)), set(self.names))
        self.assertEqual(p.history(), [])
        key = self.edit(task)
        view = tasks.review(p, key)
        self.assertEqual(view["diff"].count("diff --git "), 2)
        self.assertIsNone(tasks.ref_tip(self.root, task["branch"]))
        # Reopen using the same profile. No local paths enter the public status.
        reopened = Project(self.root, p.state)
        await reopened.verify()
        self.addCleanup(reopened.db.close)
        self.assertEqual(tasks.list_tasks(reopened, key), task)
        self.assertNotIn(str(folder), str(tools.status(p)))
        finished = tasks.finish(reopened, key, confirmed=view)
        self.assertEqual(finished["state"], "review")
        self.assertEqual(tasks.review(p, key)["diff"], view["diff"])
        self.assertNotIn("diff", finished)
        for name, raw in self.expected.items():
            self.assertEqual(data.git(self.root, "show", finished["result"] + ":" + name), raw)
            self.assertNotEqual((self.root / name).read_bytes(), raw)
        self.assertEqual(data.git(self.root, "show", finished["result"] + ":other.txt"), b"keep this out\n")
        self.assertEqual(changes.current(p)["base"], self.base)
        self.assertEqual(changes.git(p, "ls-files", "-s"), index)
        with self.assertRaises(ValueError):
            tasks.finish(p, key, confirmed=view)
        self.assertEqual(self.cancel(key)["state"], "closed")
        self.assertEqual(changes.reservations(p), {})
        self.assertEqual(tasks.ref_tip(self.root, task["branch"]), finished["result"])

    async def test_three_parallel_copies_and_selective_release(self):
        p = self.p
        a = self.start(full_history=True)
        with self.assertRaisesRegex(ValueError, "parallel"):
            self.start("b")
        with self.assertRaisesRegex(ValueError, "занят"):
            changes.assign(p, self.names[0], "again", to="dev")
        b = self.start("b", parallel=True)
        c = self.start("c", "qa", parallel=True, full_history=True)
        self.assertEqual({holder["id"] for holder in c["overlap"][self.names[0]]}, {a["id"], b["id"]})
        for i, task in enumerate((a, b, c)):
            (Path(task["directory"]) / "code.py").write_bytes(f"n = {10+i}\n".encode())
        self.cancel(b["id"])
        self.assertEqual([held["id"] for held in tasks.list_tasks(p, a["id"])["overlap"]["code.py"]],
                         [c["id"]])
        for i, task in enumerate((a, b, c)):
            self.assertEqual((Path(task["directory"]) / "code.py").read_bytes(), f"n = {10+i}\n".encode())
        self.assertEqual((self.root / "code.py").read_bytes(), b"n = 1\n")
        active = changes.reservations(p)["code.py"]
        self.assertEqual({active["id"], active["also"][0]["id"]}, {a["id"], c["id"]})
        self.assertEqual(self.finish(a["id"])["state"], "review")
        self.assertIn("+n = 12", tasks.review(p, c["id"])["diff"])
        with self.assertRaises(ValueError):
            tasks.review(p, b["id"])

    async def test_file_round_trip_and_mutated_patch(self):
        task = self.start()
        key = self.edit(task)
        path = self.home / "edits.patch"
        preview = tasks.export(self.p, key, path)
        self.assertFalse(path.exists())
        tasks.export(self.p, key, path, confirmed=preview)
        with self.assertRaises(ValueError):
            tasks.export(self.p, key, path, confirmed=preview)
        original = data.read_patch(path)
        view = tasks.finish(self.p, key, patch=original)
        with self.assertRaises(ValueError):
            tasks.finish(self.p, key, confirmed=view)
        for bad in (original + b"\nextra\n", original.replace(b"lib/settings.json", b"other.txt"),
                    original.replace(b"code.py", b"../code.py"), original[:-10], b"\0", b""):
            with self.assertRaises(ValueError):
                tasks.finish(self.p, key, patch=bad)
            self.assertIsNone(tasks.ref_tip(self.root, task["branch"]))
        self.assertEqual(tasks.finish(self.p, key, patch=original, confirmed=view)["state"], "review")

    async def test_recheck_files_rights_and_grant_epoch(self):
        p = self.p
        task = self.start()
        key = self.edit(task)
        view = tasks.finish(p, key)
        (self.home / "task/code.py").write_bytes(b"n = 3\n")
        with self.assertRaisesRegex(ValueError, "изменились"):
            tasks.finish(p, key, confirmed=view)
        self.edit(task)
        p.configure(["task"], self.names, [])
        with patch.object(changes, "snapshots") as read:
            with self.assertRaises(ValueError):
                tasks.finish(p, key, confirmed=view)
            read.assert_not_called()
        p.configure(["task", "answer"], self.names, [])
        with self.assertRaisesRegex(ValueError, "права"):
            tasks.finish(p, key, confirmed=view)
        self.assertIsNone(tasks.ref_tip(self.root, task["branch"]))
        self.cancel(key)
        self.assertEqual(changes.reservations(p), {})

    async def test_incomplete_or_extra_edits_never_reach_history(self):
        p = self.p
        task = self.start()
        folder = Path(task["directory"])
        key = self.edit(task)
        target = folder / "code.py"
        extra = folder / "other.txt"
        extra.write_bytes(b"not agreed")
        with self.assertRaisesRegex(ValueError, "Лишний"):
            tasks.finish(p, key)
        extra.unlink()
        for bad in (b"n =\n", b"a\x00b", b"x" * 65537, b"password = 'example-value-1234'\n"):
            target.write_bytes(bad)
            with self.assertRaises(ValueError):
                tasks.finish(p, key)
        target.unlink()
        os.link(self.root / "code.py", target)
        with self.assertRaises(ValueError):
            tasks.finish(p, key)
        if os.name != "nt":
            target.unlink()
            target.symlink_to(self.root / "other.txt")
            with self.assertRaises((ValueError, OSError)):
                tasks.finish(p, key)
        self.assertIsNone(tasks.ref_tip(self.root, task["branch"]))
        self.assertEqual(changes.current(p)["base"], self.base)
        self.assertEqual(tasks.record(p, key)["state"], "working")

    async def test_snapshot_metadata_is_untrusted_and_worktree_is_checked(self):
        p = self.p
        task = self.start()
        key = self.edit(task)
        # Discarded Git metadata must not be used, even to calculate a diff.
        (Path(task["directory"]) / ".git/config").write_bytes(b"broken config\n")
        self.assertIn("+n = 2", tasks.review(p, key)["diff"])
        other = self.start("trusted", parallel=True, full_history=True)
        other_key = self.edit(other)
        folder = Path(other["directory"])
        (folder / "other.txt").write_bytes(b"extra change\n")
        with self.assertRaisesRegex(ValueError, "пределами"):
            tasks.finish(p, other_key)
        data.git(folder, "add", "other.txt")
        data.git(folder, "commit", "-m", "unapproved")
        with self.assertRaisesRegex(ValueError, "пределами"):
            tasks.finish(p, other_key)

    async def test_assignment_review_binds_all_paths_and_reference(self):
        p = self.p
        args = p, "dev", self.home / "task", self.names, "Change both"
        preview = tasks.start(*args)
        with self.assertRaises(ValueError):
            tasks.start(*args, full_history=True, confirmed=preview)
        with self.assertRaises(ValueError):
            tasks.start(p, "dev", self.root / "src", self.names, "wrong folder")
        with self.assertRaises(ValueError):
            tasks.start(p, "dev", self.home / "bad", ["code.py", "Code.py"], "aliases")
        before = changes.reference_plan(p, "commit", self.names)
        task = tasks.start(*args, confirmed=preview)
        with self.assertRaises(ValueError):
            changes.configure(p, "commit", self.names, confirmed=before)
        new = changes.reference_plan(p, "commit", self.names)
        self.assertEqual(new["cancel"], [task["id"]])
        changes.configure(p, "commit", self.names, confirmed=new)
        self.assertEqual(tasks.record(p, task["id"])["state"], "closed")
        self.assertTrue((self.home / "task/code.py").exists())
        self.assertFalse(changes.reservations(p))

    async def test_foreign_ref_and_changed_target_cannot_be_overwritten(self):
        p = self.p
        task = self.start()
        key = self.edit(task)
        view = tasks.finish(p, key)
        changes.git(p, "branch", task["branch"], self.base)
        with self.assertRaisesRegex(ValueError, "занята"):
            tasks.finish(p, key, confirmed=view)
        self.assertEqual(tasks.ref_tip(p.root, task["branch"]), self.base)
        changes.git(p, "commit", "--allow-empty", "-m", "next")
        with self.assertRaisesRegex(ValueError, "устарел"):
            tasks.finish(p, key, confirmed=view)
        self.assertEqual(tasks.ref_tip(p.root, task["branch"]), self.base)

    async def test_recover_after_creating_branch_before_saving_receipt(self):
        p = self.p
        task = self.start()
        key = self.edit(task)
        view = tasks.finish(p, key)
        with patch.object(tasks, "save", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                tasks.finish(p, key, confirmed=view)
        tip = tasks.ref_tip(p.root, task["branch"])
        self.assertTrue(tip)
        self.assertEqual(tasks.record(p, key)["state"], "working")
        self.assertEqual(tasks.finish(p, key, confirmed=view)["result"], tip)
        self.assertEqual(data.git(self.root, "rev-list", "--count", self.base + ".." + tip).strip(), b"1")
        data.git(p.root, "update-ref", "refs/heads/" + task["branch"], self.base, tip)
        with self.assertRaisesRegex(ValueError, "изменилась"):
            tasks.review(p, key)

    async def test_cli_only_full_history_requires_confirmation_and_reloads_patch(self):
        parse = runpy.run_path(str(Path(__file__).resolve().parents[1] / "plugins/codex-pair/main.py"))["parse"]
        with patch("sys.argv", ["pair", "git-start", "dev", str(self.home / "cli"),
                                "--file", "code.py", "--file", "lib/settings.json", "--text", "Edit",
                                "--full-history"]):
            args = parse()
        self.assertTrue(args["full_history"])
        self.assertFalse(any(op.startswith("git-") for op in tools.OPERATIONS))
        params = {k: args[k] for k in ("to", "destination", "files", "text", "full_history", "parallel")}
        with patch("sys.stdin.isatty", return_value=False):
            with self.assertRaisesRegex(ValueError, "терминал"):
                await terminal.git_task(self.p, "git-start", params)
        self.assertFalse(tasks.list_tasks(self.p))
        task = self.start()
        key = self.edit(task)
        first = tasks.review(self.p, key)["diff"].encode()
        (self.home / "task/code.py").write_bytes(b"n = 9\n")
        second = tasks.review(self.p, key)["diff"].encode()
        with patch.object(terminal, "approve", AsyncMock()), patch.object(data, "read_patch", side_effect=[first, second]):
            with self.assertRaisesRegex(ValueError, "изменились"):
                await terminal.git_task(self.p, "git-finish", {"id": key, "patch": self.home / "task.patch"})
        self.assertIsNone(tasks.ref_tip(self.root, task["branch"]))

    async def test_outgoing_file_rights_before_reads_and_repository_drivers(self):
        p = self.p
        p.configure(["task", "answer"], ["code.py"], [], shares=[("lib/settings.json", "qa")])
        with patch.object(changes, "snapshots") as read:
            with self.assertRaises(ValueError):
                self.start()
            read.assert_not_called()
        p.configure(["task", "answer"], self.names, [])
        changes.git(p, "config", "filter.custom.required", "true")
        with self.assertRaisesRegex(ValueError, "фильтры"):
            self.start()
        with patch.object(data.shutil, "which", return_value=None):
            with self.assertRaisesRegex(ValueError, "Установите Git"):
                self.start()
        self.assertFalse(tasks.active(p))
