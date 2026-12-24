"""The local owner can inspect a Git plan without executing it or exposing it through MCP."""

import unittest
from pathlib import Path
from unittest.mock import patch

from codex_pair import changes, dashboard, git_dialogs, git_merge, git_panel, git_tasks as tasks, screens, tools
from codex_pair.store import Project
from test_git_tasks import TaskFixture


class GitPanel(TaskFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.panel = dashboard.Panel(self.home / "panel")
        self.panel.remember([str(self.root)])
        self.args = dict(to="dev", destination=str(self.home / "external"), files=self.names,
                         text="Update both files", full_history=False, parallel=False, delivery="local")
        factory = patch.object(dashboard, "Project", lambda root: Project(root, self.p.state))
        factory.start()
        self.addCleanup(factory.stop)

    async def request(self, op, **args):
        return await self.panel.call(dict(root=str(self.root), op=op, revision=self.p.doc["revision"], **args))

    async def apply(self, action, args):
        command = dict(action=action, args=args)
        plan = await self.request("preview_git", **command)
        return await self.request("apply_git", **command, confirmed=plan)

    async def test_native_task_lifecycle_with_review_test_and_reversal(self):
        state = await self.apply("start", self.args)
        key = state["result"]["id"]
        row, = state["edits"]
        self.assertEqual(row["task"]["files"], self.names)
        self.assertEqual(row["task"]["directory"], self.args["destination"])
        self.assertEqual(next(screens.rows(state, "edits"))[0], key)
        self.assertNotIn(self.args["destination"], str(tools.status(self.p)))
        self.edit(row["task"])
        args = dict(id=key, received=False)
        review = await self.request("preview_git", action="review", args=args)
        self.assertEqual(review["plan"]["diff"].count("diff --git "), 2)
        self.assertIsNone(tasks.ref_tip(self.root, row["task"]["branch"]))
        state = await self.apply("finish", args)
        self.assertEqual(state["edits"][0]["task"]["state"], "review")
        with patch("codex_pair.git_sandbox.backend", return_value="fixture"), \
                patch("codex_pair.git_sandbox.execute", return_value={"status": "failed"}) as run:
            params = dict(id=key, tests=["code.py"], files=[])
            view = await self.request("preview_git", action="test", args=params)
            self.assertEqual(view["plan"]["contents"]["code.py"], "n = 2\n")
            run.assert_not_called()
            state = await self.apply("test", params)
            self.assertEqual(state["git_tasks"][0]["tests"], "failed")
            with self.assertRaisesRegex(ValueError, "git-test"):
                await self.apply("merge", dict(id=key))
            run.return_value = {"status": "passed", "total": 1}
            await self.apply("test", params)
        state = await self.apply("merge", dict(id=key))
        commit = state["result"]["commit"]
        self.assertEqual(changes.current(self.p)["base"], commit)
        self.assertEqual(state["edits"][0]["sha"], commit)
        state = await self.apply("revert", dict(id=key))
        self.assertEqual(changes.current(self.p)["base"], commit)
        self.assertEqual(state["result"]["state"], "review")
        undo = state["result"]["id"]
        state = await self.apply("merge", dict(id=undo))
        self.assertEqual((self.root / "code.py").read_bytes(), b"n = 1\n")
        self.assertTrue(next(t for t in state["git_tasks"] if t["id"] == key)["undone"])

    async def test_pending_consent_never_executes_a_different_action_or_result(self):
        command = dict(action="start", args=self.args)
        for confirmed in (None, {}, {"action": "start", "plan": None}):
            with self.assertRaises(ValueError):
                await self.request("apply_git", **command, confirmed=confirmed)
        plan = await self.request("preview_git", **command)
        for fields in ({"full_history": True}, {"to": "qa"}, {"delivery": "manual"}):
            with self.assertRaises(ValueError):
                await self.request("apply_git", action="start", args=dict(self.args, **fields), confirmed=plan)
        self.assertFalse(Path(self.args["destination"]).exists())
        for action in ("git-send", "publish", "shell", "git-accept-pr", "unknown"):
            with self.assertRaises(ValueError):
                await self.request("preview_git", action=action, args={})
        with self.assertRaises(ValueError):
            await self.request("preview_git", action="start", args=dict(self.args, confirmed=plan))
        state = await self.request("apply_git", **command, confirmed=plan)
        key = self.edit(state["edits"][0]["task"])
        args = dict(id=key, received=False)
        plan = await self.request("preview_git", action="finish", args=args)
        (Path(self.args["destination"]) / "code.py").write_bytes(b"n = 99\n")
        with self.assertRaises(ValueError):
            await self.request("apply_git", action="finish", args=args, confirmed=plan)
        with self.assertRaises(ValueError):
            await self.request("apply_git", action="cancel", args={"id": key}, confirmed=plan)
        self.assertEqual(changes.current(self.p)["base"], self.base)
        state = await self.apply("cancel", {"id": key})
        self.assertEqual(state["result"]["state"], "cancelled")
        self.assertTrue(Path(self.args["destination"]).exists())
        self.assertFalse(changes.reservations(self.p))

    async def test_recover_applied_branch_only_after_confirming_exact_receipt(self):
        task = self.finish(self.edit(self.start()))
        command = dict(action="merge", args={"id": task["id"]})
        plan = await self.request("preview_git", **command)
        with patch.object(git_merge, "accept", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                await self.request("apply_git", **command, confirmed=plan)
        self.assertEqual(changes.current(self.p)["base"], plan["plan"]["commit"])
        receipt = await self.request("preview_git", **command)
        self.assertTrue(receipt["plan"]["recovery"])
        self.assertEqual(tasks.record(self.p, task["id"])["state"], "review")
        with self.assertRaises(ValueError):
            await self.request("apply_git", **command, confirmed=plan)
        with patch.object(git_merge, "trial") as trial:
            state = await self.request("apply_git", **command, confirmed=receipt)
            trial.assert_not_called()
        self.assertEqual(state["result"]["commit"], plan["plan"]["commit"])
        self.assertEqual(changes.git(self.p, "rev-list", "--merges", "--count", "HEAD").strip(), b"1")

    async def test_untrusted_control_characters_and_non_actions(self):
        for action, plan in [
            ("review", {"diff": "+\u202etest"}),
            ("test", {"contents": {"code.py": "\u202etest"}, "engine": None}),
            ("merge", {"clean": False, "conflicts": {"code.py": "\u202etest"}}),
        ]:
            with patch.object(git_dialogs.controls, "confirm") as show:
                git_dialogs.preview(None, dict(action=action, plan=plan), lambda: self.fail(action))
                content, submit = show.call_args.args[2:]
                self.assertIsNone(submit)
                self.assertNotIn("\u202e", content)
                self.assertIn(r"\u202etest", content)
        with self.assertRaises(ValueError):
            await self.request("apply_git", action="review", args={"id": "0"*32, "received": False},
                               confirmed=dict(action="review", plan={"id": "0"*32}))

    async def test_reference_delivery_and_mcp_summary_survive_missing_tools(self):
        options = dict(mode="commit", files=self.names, delivery="local")
        view = await self.request("preview_reference", **options)
        with self.assertRaises(ValueError):
            await self.request("reference", **options)
        with self.assertRaises(ValueError):
            await self.request("reference", **dict(options, delivery="iroh"), confirmed=view)
        await self.request("reference", **options, confirmed=view)
        state = await self.apply("start", self.args)
        with patch("shutil.which", return_value=None):
            snapshot = tools.status(self.p)
        self.assertFalse(snapshot["git_runtime"]["git"])
        self.assertFalse(snapshot["git_runtime"]["gh"])
        card, = snapshot["git_tasks"]
        self.assertEqual(card["id"], state["result"]["id"])
        self.assertEqual(card["count"], 2)
        self.assertEqual(card["delivery"], "local")
        self.assertEqual(git_dialogs.guidance(state["edits"][0]["task"], state["git"]), [])
        self.assertEqual(git_dialogs.guidance(dict(state["edits"][0]["task"], delivery="manual"),
                                             state["git"]), [])
        for private in (self.args["text"], self.args["destination"], self.p.resolve("dev"), "code.py"):
            self.assertNotIn(private, str(card))
        self.p.configure([], [], [])
        self.assertEqual(tools.status(self.p)["git_tasks"], [])
        self.assertFalse(screens.snapshot(self.p)["edits"][0]["task"]["live"])
        self.assertFalse(any(name.startswith("git") for name in tools.OPERATIONS))

    async def test_non_desktop_workspace_has_no_access_to_native_git_actions(self):
        workspace = dashboard.Workspace()
        self.addCleanup(workspace.close)
        for op in ("preview_git", "apply_git"):
            with self.assertRaisesRegex(ValueError, "настольную"):
                await workspace.call({"op": op})
        with patch.object(tasks.governance, "own_resources", return_value=False):
            self.assertEqual(tasks.cards(self.p), [])
            with self.assertRaises(ValueError):
                git_panel.perform(self.p, "start", self.args)
