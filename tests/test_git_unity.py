"""Unity asset creation is a separate, explicitly authorized kind of agent task."""

import copy
import json
import runpy
import unittest
from pathlib import Path
from unittest.mock import patch

import test_git_edits as fixtures
from test_git_pull import PullFixture
from codex_pair import account, changes, consent, controls, git_checks, git_data as data
from codex_pair import git_merge as merge, git_tasks as tasks, git_unity as unity, tools

SCRIPT = "Assets/Game Play/Coin.cs"
META = SCRIPT + ".meta"
BODY = "public class Coin : UnityEngine.MonoBehaviour { public int Value = 5; }\n"
PAIR = [SCRIPT, META]


class Unity(unittest.IsolatedAsyncioTestCase):
    new = fixtures.Edits.new
    asyncSetUp = fixtures.Edits.asyncSetUp
    reply = fixtures.Edits.reply

    def send(self, path=SCRIPT, *, also=None):
        return changes.assign(self.a, path, "Create Coin", "beta", also=also, create_script=True)["id"]

    def receive(self, key, *, answer=None):
        answer = {"files": {SCRIPT: BODY}} if answer is None else answer
        self.reply(key, json.dumps(answer))
        return changes.integrate(self.a)

    def accept(self, key):
        return merge.merge(self.a, key, confirmed=merge.merge(self.a, key))

    def undo(self, key):
        return merge.revert(self.a, key, confirmed=merge.revert(self.a, key))["id"]

    async def test_empty_script_placeholder_and_read_only_context_are_approved_together(self):
        a = self.a
        args = dict(file=SCRIPT, create_script=True, also=[fixtures.CODE], text="Create Coin", to="beta")
        receipt = await consent.submit(a, "edit", args)
        self.assertEqual(receipt["status"], "needs_confirmation")
        plan = await consent.decide(a, receipt["request"])
        self.assertFalse(tasks.active(a))
        self.assertIn(META, controls.dispatch_summary(plan))
        key = (await consent.decide(a, receipt["request"], plan))["id"]
        self.assertEqual(set(changes.reservations(a)), {*PAIR, fixtures.CODE})
        packet = json.loads(a.prepare_delivery(self.b.code, key))
        self.assertTrue(packet["file"]["create_script"])
        self.assertEqual(packet["file"]["content"], "")
        self.assertEqual(packet["file"]["related"][0]["content"], fixtures.BODY)
        prompt = account.prompt_for(packet)
        self.assertIn(SCRIPT, prompt)
        self.assertNotIn(tasks.record(a, key)["guid"], prompt)
        self.assertNotIn(fixtures.OTHER, prompt)
        self.assertEqual(self.receive(key), "committed")
        view = await tools.action(a, "review", {"id": key})
        self.assertEqual(view["paths"], PAIR)
        self.assertEqual(view["diff"].count("new file mode 100644"), 2)
        self.assertNotIn(fixtures.CODE, view["diff"])
        self.assertTrue(all(not (a.root / name).exists() for name in PAIR))
        self.assertEqual(changes.current(a)["base"], self.base)
        self.accept(key)
        self.assertEqual((a.root / SCRIPT).read_bytes(), BODY.encode())
        self.assertEqual((a.root / META).read_bytes(), unity.metadata(tasks.record(a, key)["guid"]))
        self.assertEqual((a.root / fixtures.CODE).read_bytes(), fixtures.BODY.encode())
        self.assertFalse(a.file_allowed(self.b.code, SCRIPT))
        self.assertFalse(changes.reservations(a))
        with self.assertRaises(ValueError):
            changes.assign(a, SCRIPT, "read the result", "beta", also=[])

    async def test_new_script_without_existing_grants_is_reserved_and_can_be_reversed(self):
        a = self.a
        a.configure(["task", "answer"], [], [])
        changes.configure(a, "commit", [])
        key = self.send()
        self.assertEqual(set(changes.reservations(a)), set(PAIR))
        for duplicate in (SCRIPT, SCRIPT.replace("Coin", "coin")):
            with self.assertRaises(ValueError):
                self.send(duplicate)
        self.assertIsNotNone(a.prepare_delivery(self.b.code, key))
        self.assertEqual(self.receive(key), "committed")
        self.accept(key)
        metadata = (a.root / META).read_bytes()
        with patch.object(merge, "trial", side_effect=AssertionError("full checkout")):
            undo = self.undo(key)
        self.assertEqual(tasks.review(a, undo)["diff"].count("deleted file mode"), 2)
        self.assertTrue((a.root / SCRIPT).exists())
        self.accept(undo)
        self.assertTrue(all(not (a.root / name).exists() for name in PAIR))
        self.assertEqual(tasks.record(a, key)["undone_by"], undo)
        self.accept(self.undo(undo))
        self.assertEqual((a.root / META).read_bytes(), metadata)
        self.assertEqual((a.root / SCRIPT).read_text(), BODY)

    async def test_empty_unity_folder_with_metadata(self):
        a = self.a
        folder = a.root / "Assets/Пустая"
        folder.mkdir()
        meta = folder.with_suffix(".meta")
        meta.write_bytes(unity.metadata("b" * 32) + b"folderAsset: yes\n")
        changes.git(a, "add", "Assets/Пустая.meta")
        changes.git(a, "commit", "-qm", "Unity folder")
        changes.configure(a, "commit", list(fixtures.INITIAL))
        name = "Assets/Пустая/Coin.cs"
        key = self.send(name)
        self.assertEqual(self.receive(key, answer={"files": {name: BODY}}), "committed")
        self.accept(key)
        self.assertEqual((a.root / name).read_bytes(), BODY.encode())
        self.assertEqual(meta.read_bytes(), unity.metadata("b" * 32) + b"folderAsset: yes\n")

    async def test_creation_rejects_existing_script_ignored_paths_bad_name_and_non_unity(self):
        a = self.a
        for path in (fixtures.CODE, "Assets/Game Play/jump.cs", "Plugins/Coin.cs", "Assets/Go.js",
                     "Assets/Coin.cs.meta", "Assets/Bad-name.cs", "Assets/2Coins.cs",
                     "Assets/../Coin.cs", "Assets/New Folder/Coin.cs", "assets/Coin.cs"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.send(path)
        with self.assertRaises(ValueError):
            self.send(also=[META])
        with self.assertRaises(ValueError):
            self.send(also=[fixtures.ASSET])
        with self.assertRaises(ValueError):
            self.send(also=[SCRIPT])
        with self.assertRaises(ValueError):
            self.send(also=[fixtures.CODE] * 19)
        (a.root / ".git/info").mkdir(exist_ok=True)
        (a.root / ".git/info/exclude").write_text("Coin.cs.meta\n")
        with self.assertRaises(ValueError):
            self.send()
        (a.root / ".git/info/exclude").write_text("")
        (a.root / "ProjectSettings/ProjectVersion.txt").write_text("unrelated\n")
        with self.assertRaises(ValueError):
            self.send()
        self.assertFalse(changes.reservations(a))

    async def test_path_appears_during_approval_delivery_or_merge(self):
        a = self.a
        args = dict(file=SCRIPT, text="Create Coin", to="beta", create_script=True)
        preview = await consent.dispatch(a, "edit", args)
        dest = a.root / META
        dest.write_text("external")
        with self.assertRaises(ValueError):
            await consent.dispatch(a, "edit", args, confirmed=preview)
        dest.unlink()
        key = self.send()
        dest.write_text("external")
        self.assertIsNone(a.prepare_delivery(self.b.code, key))
        self.assertFalse(changes.reservations(a))
        dest.unlink()
        key = self.send()
        self.assertEqual(self.receive(key), "committed")
        plan = merge.merge(a, key)
        dest.write_text("external")
        with self.assertRaises(ValueError):
            merge.merge(a, key, confirmed=plan)
        self.assertEqual(dest.read_text(), "external")
        self.assertFalse((a.root / SCRIPT).exists())
        self.assertEqual(changes.current(a)["base"], self.base)

    async def test_context_metadata_binary_and_unrelated_paths_are_not_writable(self):
        for response in ({"files": {fixtures.CODE: BODY}}, {"files": {SCRIPT: BODY, META: "guid: 1"}},
                         {"files": {SCRIPT: BODY, fixtures.CODE: BODY}}, {"files": {SCRIPT: " \n"}},
                         {"files": {SCRIPT: "version https://git-lfs.github.com/spec/v1\n"}},
                         {"files": {SCRIPT: "bad\0"}}, {"patch": "diff --git wrong"}):
            key = self.send(also=[fixtures.CODE])
            self.assertEqual(self.receive(key, answer=response), "blocked")
            self.assertFalse(tasks.ref_tip(self.a.root, "teamwork/" + key))
            self.assertFalse(changes.reservations(self.a))
        self.assertFalse((self.a.root / SCRIPT).exists())

    async def test_malformed_placeholder_permission_revocation_and_local_only(self):
        a = self.a
        key = self.send()
        for fields in ({"create_script": 1}, {"content": "not empty"}, {"name": "Assets/Coin.py"}):
            packet = copy.deepcopy(a.read(key))
            packet["file"].update(fields)
            with self.assertRaises(ValueError):
                self.b.receive(a.code, packet)
        a.configure(["task", "answer"], [], [])
        self.assertIsNone(a.prepare_delivery(self.b.code, key))
        changes.configure(a, "commit", [], delivery="local")
        with patch.object(unity, "available") as inspected, self.assertRaises(ValueError):
            self.send()
        inspected.assert_not_called()

    async def test_revert_refuses_to_delete_later_work_even_when_committed(self):
        key = self.send()
        self.assertEqual(self.receive(key), "committed")
        self.accept(key)
        (self.a.root / SCRIPT).write_text(BODY.replace("5", "8"))
        changes.git(self.a, "commit", "-qam", "independent work")
        with self.assertRaises(ValueError):
            merge.revert(self.a, key)
        self.assertIn("8", (self.a.root / SCRIPT).read_text())

    async def test_cli_and_task_input_types(self):
        main = runpy.run_path(str(Path(__file__).resolve().parents[1] / "plugins/codex-pair/main.py"))
        with patch("sys.argv", ["pair", "edit", SCRIPT, "Add", "--create-script", "--also", fixtures.CODE]):
            args = main["parse"]()
        self.assertTrue(args["create_script"])
        self.assertEqual(args["also"], [fixtures.CODE])
        with self.assertRaises(ValueError):
            tools.arguments("edit", {"file": SCRIPT, "text": "Add", "create_script": "false"})


class UnityPull(PullFixture, unittest.IsolatedAsyncioTestCase):
    async def test_verified_squash_contains_only_the_script_pair_and_revert_preserves_assets(self):
        p = self.p
        base = fixtures.seed(p)
        self.seed(base, "main")
        changes.configure(p, "pr", list(fixtures.INITIAL), "demo/repo")
        key = changes.assign(p, SCRIPT, "Create Coin", to="dev", also=[fixtures.CODE],
                             create_script=True)["id"]
        peer = p.resolve("dev")
        p.receive(peer, {"id": "b" * 32, "kind": "answer", "parent": key, "sender": peer,
                         "to": p.code, "project": p.code, "text": json.dumps({"files": {SCRIPT: BODY}})})
        self.assertEqual(changes.integrate(p), "committed")
        task = tasks.record(p, key)
        self.assertEqual(sorted(task["changes"]), PAIR)
        plan, _, suite = git_checks.prepare(p, key, ["code.py"], [])
        self.assertEqual(suite[SCRIPT], BODY.encode())
        self.assertNotIn(fixtures.ASSET, plan["files"])
        self.assertFalse(self.network)
        request = self.publish(task)
        tip = self.merged(request, single=True)
        self.assertEqual(self.apply(request)["accepted"]["commit"], tip)
        self.assertEqual((p.root / SCRIPT).read_bytes(), BODY.encode())
        self.assertEqual((p.root / META).read_bytes(), unity.metadata(task["guid"]))
        revert = merge.revert(p, key, confirmed=merge.revert(p, key))
        _, _, suite = git_checks.prepare(p, revert["id"], ["code.py"], [])
        self.assertNotIn(SCRIPT, suite)
        self.assertNotIn(META, suite)
        request = self.publish(revert)
        self.merged(request)
        self.apply(request)
        self.assertFalse((p.root / SCRIPT).exists())
        self.assertFalse((p.root / META).exists())
        self.assertEqual(data.git(p.root, "diff", "--name-only", base, "HEAD"), b"")
