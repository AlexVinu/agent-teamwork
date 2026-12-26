"""File replies use the same guarded branches as code. No model account or GitHub access."""

import json
import os
import secrets
import unittest
from unittest.mock import patch

from codex_pair import blender_assets, blender_git, changes, git_checks, git_data as git
from codex_pair import git_hub, git_merge, git_panel, git_results, git_tasks, screens, terminal
from test_blender import binary
from test_git_pull import PullFixture
from test_project_join import Fixture


class NewProjects(Fixture, unittest.IsolatedAsyncioTestCase):
    async def test_empty_reference_does_not_stage_user_data_or_reinitialize(self):
        p = await self.new("new", "heads")
        private = p.root / "private.txt"
        private.write_bytes(b"keep outside history\n")
        plan = git_panel.perform(p, "initialize", {})
        self.assertNotIn("private.txt", str(plan))
        self.assertEqual(list(p.root.iterdir()), [private])
        self.assertIsNone(p.get("git"))
        with self.assertRaises(ValueError):
            git_panel.perform(p, "initialize", {}, confirmed=dict(plan, plan=dict(plan["plan"], folder=[0, 0])))
        self.assertEqual(list(p.root.iterdir()), [private])
        cfg = git_panel.perform(p, "initialize", {}, confirmed=plan)
        self.assertEqual(cfg, p.get("git"))
        self.assertEqual(cfg, plan["plan"]["reference"])
        self.assertEqual(changes.current(p), dict(branch="main", base=cfg["base"]))
        self.assertEqual(cfg["delivery"], "local")
        self.assertFalse(cfg["files"] or git.git(p.root, "remote") or git.git(p.root, "ls-tree", "-r", "HEAD"))
        self.assertEqual(private.read_bytes(), b"keep outside history\n")
        with self.assertRaises(ValueError):
            git_panel.perform(p, "initialize", {}, confirmed=plan)
        nested = await self.new("nested", "heads", root=p.root / "child")
        with self.assertRaises(ValueError):
            git_panel.perform(nested, "initialize", {})
        self.assertFalse((nested.root / ".git").exists())

    async def test_a_repository_appearing_after_preview_is_untouched(self):
        p = await self.new("new", "heads")
        plan = git_panel.perform(p, "initialize", {})
        original = git.seed(p.root, {"readme.txt": ("100644", b"existing\n")}, checkout=True)
        with self.assertRaises(ValueError):
            git_panel.perform(p, "initialize", {}, confirmed=plan)
        self.assertEqual(changes.current(p)["base"], original)
        self.assertIsNone(p.get("git"))


class Results(Fixture, PullFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await Fixture.asyncSetUp(self)
        self.p = p = await self.new("owner", "heads")
        self.artist = b = await self.new("worker")
        self.enroll(p, b, "artist", areas=["art"], automatic=True)
        p.configure(["task", "answer"], [], [], accept_from=["artist"],
                    directions={b.code: ["out.task", "in.answer", "in.file"]})
        link, _ = await self.links(p, b)
        await link.deliver(b.code, self.queued(p, b))
        self.root = p.root
        self.base = git.seed(self.root, {"Art/readme.txt": ("100644", b"keep\n")}, checkout=True)
        git.git(self.root, "branch", "-m", "main")
        changes.configure(p, "commit", [])
        self.key = self.reply()
        self.params = dict(id=self.key, stem="Art/Lamp")

    def reply(self, kind="model"):
        p, b = self.p, self.artist
        if kind == "model":
            key = blender_assets.request(p, "artist", "private lamp prompt", "art")["id"]
        else:
            key = p.send("task", "private text prompt", to="artist", area="art")[0]["id"]
        packet = dict(kind="answer", parent=key, sender=b.code, to=p.code, id=secrets.token_hex(16),
                      project=p.read(key)["project"], text="private response")
        model = None
        if kind == "model":
            model = blender_git.create(key, binary())
            packet.update(blender=model.metadata(), text=blender_assets.DONE)
        elif kind == "text":
            packet["file"] = dict(name="worker/path.py", content="new document\n")
        p.receive(b.code, packet, model=model)
        return key

    def branch(self, key=None, stem="Art/Lamp"):
        params = self.p, key or self.key, stem
        return git_results.propose(*params, confirmed=git_results.propose(*params))

    def apply_merge(self, key):
        return git_merge.merge(self.p, key, confirmed=git_merge.merge(self.p, key))

    async def test_preview_branch_review_discard_merge_and_reverse(self):
        p, key = self.p, self.key
        initial = screens.snapshot(p, desktop=True)
        self.assertEqual([row["id"] for row in initial["edits"]], [key])
        self.assertEqual(initial["edits"][0]["incoming"]["kind"], "model")
        self.assertEqual(next(screens.rows(initial, "edits"))[0], key)
        before = git.git(p.root, "count-objects", "-v")
        plan = git_panel.perform(p, "result", self.params)
        view = plan["plan"]
        self.assertEqual(view["files"], ["Art/Lamp.blend", "Art/Lamp.glb"])
        self.assertIn(git.digest(binary()[0]), view["diff"])
        self.assertNotIn("private lamp prompt", json.dumps(view))
        self.assertLess(len(json.dumps(view)), 5000)
        self.assertIsNone(git_tasks.ref_tip(self.root, view["branch"]))
        self.assertEqual(before, git.git(p.root, "count-objects", "-v"))
        self.assertFalse(git_tasks.active(p))
        with self.assertRaises(ValueError):
            git_panel.perform(p, "result", dict(self.params, stem="Other"), confirmed=plan)
        answer = view["artifact"]["answer"]
        row = git_panel.perform(p, "result", self.params, confirmed=plan)
        self.assertEqual(row["result"], view["result"])
        self.assertEqual(git_tasks.ref_tip(p.root, row["branch"]), row["result"])
        self.assertFalse((p.root / "Art/Lamp.blend").exists())
        self.assertEqual(changes.current(p)["base"], self.base)
        self.assertEqual(set(changes.reservations(p)), set(view["files"]))
        entry, = screens.snapshot(p)["edits"]
        self.assertEqual(entry["task"]["id"], key)
        self.assertEqual(entry["incoming"]["id"], answer)
        blender_assets.discard(p, answer)
        self.assertFalse(blender_assets.inbox(p))
        self.assertNotIn("incoming", screens.snapshot(p)["edits"][0])
        self.assertEqual(git_tasks.review(p, key)["diff"], view["diff"])
        with self.assertRaises(ValueError):
            git_checks.prepare(p, key, ["code.py"], [])
        self.apply_merge(key)
        for path, body in zip(view["files"], binary(), strict=True):
            self.assertEqual((self.root / path).read_bytes(), body)
        self.assertFalse(git.git(self.root, "status", "--porcelain"))
        self.assertFalse(changes.reservations(p))
        for expected in (False, True):
            undo = git_merge.revert(p, key, confirmed=git_merge.revert(p, key))
            key = undo["id"]
            self.assertEqual((self.root / "Art/Lamp.glb").exists(), not expected)
            self.apply_merge(key)
            self.assertEqual((self.root / "Art/Lamp.blend").exists(), expected)
            self.assertEqual((self.root / "Art/Lamp.glb").exists(), expected)
        self.assertEqual((self.root / "Art/Lamp.glb").read_bytes(), binary()[1])
        self.assertEqual((self.root / "Art/readme.txt").read_bytes(), b"keep\n")

    async def test_text_file_reply_only_never_prompt_message_or_worker_path(self):
        p = self.p
        with self.assertRaises(ValueError):
            git_results.propose(p, self.reply("chat"), "Note")
        key = self.reply("text")
        shown = screens.snapshot(p)
        self.assertEqual({row["id"] for row in shown["edits"]}, {key, self.key})
        self.assertTrue(any(row["incoming"]["kind"] == "text" for row in shown["edits"]))
        args = dict(id=key, stem="Note", apply=False)
        with patch("builtins.print") as show, patch.object(terminal, "approve") as approve:
            await terminal.git_task(p, "git-result", args)
            self.assertIn("new document", str(show.call_args))
            self.assertNotIn("private", str(show.call_args.args[0]).split("diff --git")[-1])
            approve.assert_not_awaited()
            self.assertFalse(git_tasks.active(p))
            await terminal.git_task(p, "git-result", dict(args, apply=True))
            approve.assert_awaited_once()
        self.assertFalse((self.root / "Note.txt").exists())
        self.assertIn("+new document", git_tasks.review(p, key)["diff"])
        self.apply_merge(key)
        self.assertEqual((self.root / "Note.txt").read_bytes(), b"new document\n")
        self.assertFalse((self.root / "worker").exists())

    async def test_revert_and_restore_text_with_git_crlf_checkout(self):
        git.git(self.root, "config", "core.autocrlf", "true")
        key = self.reply("text")
        self.branch(key, "Note")
        self.apply_merge(key)
        path = self.root / "Note.txt"
        self.assertEqual(path.read_bytes(), b"new document\r\n")
        self.assertEqual(git.git(self.root, "show", "HEAD:Note.txt"), b"new document\n")
        task = git_tasks.record(self.p, key)
        path.write_bytes(b"new DOCument\r\n")
        with self.assertRaises(ValueError):
            git_results.check_target(self.p, task, "HEAD", undo=True)
        path.write_bytes(b"new document\r\n")
        for expected in (False, True):
            undo = git_merge.revert(self.p, key, confirmed=git_merge.revert(self.p, key))
            key = undo["id"]
            self.apply_merge(key)
            self.assertEqual(path.exists(), expected)
        self.assertEqual(path.read_bytes(), b"new document\r\n")
        self.assertFalse(git.git(self.root, "status", "--porcelain"))

    async def test_collision_symlink_ignore_attributes_and_approval_races(self):
        p = self.p
        for stem in ("../Lamp", ".git/Hooks", "Art/../a", "CON", "Art/Lamp.py", "art/Lamp", "Missing/Lamp"):
            with self.subTest(stem=stem), self.assertRaises(ValueError):
                git_results.propose(p, self.key, stem)
        params = p, self.key, "Art/Lamp"
        approval = git_results.propose(*params)
        for name, body in (("Art/lamp.GLB", b"keep"), ("Art/Lamp.blend", b"keep"), (".gitignore", b"*.blend\n"),
                           (".gitattributes", b"*.glb filter=lfs diff=lfs merge=lfs -text\n"),
                           (".gitattributes", b"*.blend text\n")):
            path = self.root / name
            path.write_bytes(body)
            with self.subTest(name=name), self.assertRaises(ValueError):
                git_results.propose(*params, confirmed=approval)
            self.assertEqual(path.read_bytes(), body)
            path.unlink()
        if os.name != "nt":
            path = self.root / "Art/Lamp.glb"
            path.symlink_to(self.home / "missing")
            with self.assertRaises(ValueError):
                git_results.propose(*params, confirmed=approval)
            path.unlink()
        self.assertIsNone(git_tasks.ref_tip(p.root, approval["branch"]))
        git_results.propose(*params, confirmed=approval)
        with self.assertRaises(ValueError):
            self.branch(self.reply(), "Art/LAMP")
        proposal = git_merge.merge(p, self.key)
        path = self.root / "Art/Lamp.glb"
        path.write_bytes(b"local")
        with self.assertRaises(ValueError):
            git_merge.merge(p, self.key, confirmed=proposal)
        self.assertEqual(path.read_bytes(), b"local")
        self.assertEqual(changes.current(p)["base"], self.base)

    def remote_mode(self, mode):
        self.use_remote()
        self.real(self.remote, "config", "uploadpack.allowFilter", "true")
        self.enterContext(patch.object(git, "native_helper", return_value="osxkeychain"))
        changes.configure(self.p, mode, [], "demo/repo")

    async def test_native_branch_and_git_verified_squash(self):
        task = self.branch()
        self.remote_mode("branch")
        self.assertEqual(git_tasks.record(self.p, self.key)["state"], "review")
        args = dict(id=self.key)
        p = self.p
        preview = git_panel.perform(p, "branch-publish", args)
        self.assertFalse(self.network)
        self.assertNotIn("private lamp prompt", str(preview))
        self.assertIn(git.digest(binary()[1]), preview["plan"]["diff"])
        self.assertNotIn("GIT binary patch", str(preview))
        with self.assertRaises(ValueError):
            git_panel.perform(p, "pr-publish", args, confirmed=preview)
        self.assertFalse(self.network)
        result = git_panel.perform(p, "branch-publish", args, confirmed=preview)
        self.assertEqual(result["commit"], task["result"])
        self.assertEqual(self.network.count("push"), 1)
        self.assertNotIn("list", self.network)
        self.assertIn(self.key, changes.reference_plan(p, "commit", [])["cancel"])
        self.assertEqual(git_tasks.ref_tip(self.remote, "main"), self.base)
        self.assertEqual(git_tasks.ref_tip(self.remote, task["branch"]), task["result"])
        self.rows = [{}]
        proposal = git_panel.perform(p, "branch-inspect", args)
        tip = self.merged(proposal["plan"], single=True)
        inspected = git_panel.perform(p, "branch-inspect", args, confirmed=proposal)
        self.assertEqual(changes.current(p)["base"], self.base)
        self.assertFalse((p.root / "Art/Lamp.glb").exists())
        git_panel.perform(p, "branch-accept", args, confirmed=inspected["confirmation"])
        self.assertEqual(changes.current(p)["base"], tip)
        self.assertEqual((p.root / "Art/Lamp.blend").read_bytes(), binary()[0])

    async def test_draft_pr_preserves_both_files_and_blocks_a_different_tree(self):
        self.remote_mode("pr")
        p = self.p
        task = self.branch()
        self.assertFalse(self.network)
        request = self.publish(task)
        self.assertEqual(self.network.count("create"), 1)
        self.assertEqual(self.real(self.remote, "cat-file", "blob", task["result"] + ":Art/Lamp.glb"), binary()[1])
        tree = git.oid(self.real(self.remote, "rev-parse", self.base + "^{tree}"))
        self.merged(request, tree=tree)
        with self.assertRaisesRegex(ValueError, "Содержимое"):
            self.apply(request)
        self.real(self.remote, "update-ref", "refs/heads/main", self.base)
        result = self.merged(request)
        accepted = self.apply(request)
        self.assertEqual(accepted["accepted"]["commit"], result)
        self.assertEqual((p.root / "Art/Lamp.glb").read_bytes(), binary()[1])
        self.assertTrue(git_merge.revert(p, self.key)["clean"])

    async def test_removed_file_permission_blocks_old_preview_publication_and_merge(self):
        self.remote_mode("pr")
        p = self.p
        extra = self.reply("text")
        self.branch()
        plan = git_results.propose(p, extra, "New")
        publication = git_hub.publication(p, self.key)
        merge = git_merge.merge(p, self.key)
        p.configure(["task", "answer"], [], [], directions={self.artist.code: ["out.task", "in.answer"]})
        with self.assertRaises(ValueError):
            git_results.propose(p, extra, "New", confirmed=plan)
        with self.assertRaises(ValueError):
            git_merge.merge(p, self.key, confirmed=merge)
        with self.assertRaises(ValueError):
            git_hub.publication(p, self.key, confirmed=publication)
        self.assertFalse(self.network)
        self.assertEqual(changes.current(p)["base"], self.base)

    async def test_discarded_or_corrupt_bundle_and_replaced_branch_are_refused(self):
        p = self.p
        params = p, self.key, "Logo"
        plan = git_results.propose(*params)
        file, = p.state.glob("git-*.model.bundle")
        raw = file.read_bytes()
        file.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
        with self.assertRaises(ValueError):
            git_results.propose(*params, confirmed=plan)
        file.write_bytes(raw)
        blender_assets.discard(p, self.key)
        with self.assertRaises(ValueError):
            git_results.propose(*params, confirmed=plan)
        key = self.reply()
        task = self.branch(key)
        git.git(self.root, "update-ref", "refs/heads/" + task["branch"], self.base)
        with self.assertRaises(ValueError):
            git_tasks.review(p, key)
        with self.assertRaises(ValueError):
            git_merge.merge(p, key)
