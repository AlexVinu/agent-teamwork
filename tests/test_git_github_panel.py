"""Real temporary Git server, synthetic GitHub CLI and native owner requests."""

import copy
import json
import unittest
from unittest.mock import patch

from codex_pair import changes, dashboard, git_dialogs, git_panel as panel
from codex_pair import git_pull as pull, git_tasks as tasks, terminal, tools
from codex_pair.store import Project
from test_git_hub import LINK
from test_git_pull import PullFixture


class GithubPanel(PullFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.panel = dashboard.Panel(self.home / "panel")
        self.panel.remember([str(self.root)])
        self.task = self.ready()
        self.key = self.task["id"]
        self.args = {"id": self.key}
        self.network.clear()
        factory = patch.object(dashboard, "Project", lambda root: Project(root, self.p.state))
        factory.start()
        self.addCleanup(factory.stop)

    async def call(self, action, confirm=None):
        params = dict(action=action, root=str(self.root), revision=self.p.doc["revision"], args=self.args)
        if confirm is None:
            return await self.panel.call(dict(params, op="preview_git"))
        reply = await self.panel.call(dict(params, op="apply_git", confirmed=confirm))
        return reply["result"]

    async def test_publish_inspect_review_then_fast_forward(self):
        preview = await self.call("pr-publish")
        summary = git_dialogs.summary("pr-publish", preview["plan"])
        for expected in (self.task["result"], self.task["branch"], "demo/repo", "diff --git"):
            self.assertIn(expected, summary)
        self.assertFalse(self.network)
        for key in ("repository", "commit", "target", "branch", "metadata", "diff"):
            altered = copy.deepcopy(preview)
            altered["plan"][key] += "2"
            with self.assertRaises(ValueError):
                await self.call("pr-publish", altered)
        self.assertFalse(self.network)
        result = await self.call("pr-publish", preview)
        self.assertEqual(result["pull"], LINK)
        self.assertEqual(self.network.count("push"), 1)
        self.assertEqual(self.network.count("create"), 1)
        self.assertNotIn(LINK, str(tools.status(self.p)))
        self.assertEqual(tasks.cards(self.p, panel=True)[0]["pull"], LINK)
        query = await self.call("pr-inspect")
        self.assertIn(LINK, git_dialogs.summary("pr-inspect", query["plan"]))
        tip = self.merged(query["plan"])
        self.network.clear()
        with self.assertRaises(ValueError):
            await self.call("pr-accept", query)
        self.assertFalse(self.network)
        confirmation = (await self.call("pr-inspect", query))["confirmation"]
        self.assertEqual(confirmation["action"], "pr-accept")
        display = git_dialogs.summary("pr-accept", confirmation["plan"])
        for field in (LINK, tip, "diff --git"):
            self.assertIn(field, display)
        self.assertEqual(changes.current(self.p)["base"], self.base)
        self.assertEqual(self.network.count("fetch"), 1)
        tampered = copy.deepcopy(confirmation)
        tampered["plan"]["view"]["tree"] = "0"*40
        with self.assertRaises(ValueError):
            await self.call("pr-accept", tampered)
        self.assertEqual(changes.current(self.p)["base"], self.base)
        result = await self.call("pr-accept", confirmation)
        self.assertEqual(result["commit"], tip)
        self.assertEqual(changes.current(self.p)["base"], tip)
        self.assertEqual(self.network.count("fetch"), 3)
        self.assertNotIn("push", self.network)

    async def test_explicit_read_shows_only_verified_aggregate_while_checkout_is_dirty(self):
        self.publish(self.task)
        self.network.clear()
        self.rows[0].update(state="OPEN", isDraft=False, reviewDecision="CHANGES_REQUESTED",
                            mergeStateStatus="BLOCKED", title="Not for display",
                            statusCheckRollup=[
                                dict(status="COMPLETED", conclusion="SUCCESS", name="Not for display"),
                                dict(status="QUEUED", conclusion=""), dict(state="PENDING"),
                                dict(state="ERROR"), dict(conclusion="SKIPPED"), dict(status="new"),
                            ])
        (self.root / self.names[0]).write_text("mine")
        original = tasks.record(self.p, self.key)
        query = await self.call("pr-status")
        self.assertFalse(self.network)
        with self.assertRaises(ValueError):
            await self.call("pr-inspect", query)
        self.assertFalse(self.network)
        result = await self.call("pr-status", query)
        self.assertEqual(self.network, ["list"])
        self.assertNotIn("Not for display", json.dumps(result))
        self.assertEqual(result["review"], "CHANGES_REQUESTED")
        self.assertEqual(result["merge_status"], "BLOCKED")
        self.assertEqual(result["checks"], dict(passed=1, skipped=1, pending=2, failed=1, unknown=1))
        with patch.object(git_dialogs.controls, "confirm") as show:
            git_dialogs.outcome(None, "pr-status", result)
            body, confirm = show.call_args.args[2:]
            self.assertIn(LINK, body)
            self.assertIn("BLOCKED", body)
            self.assertIn(" · 2", body)
            self.assertIsNone(confirm)
        self.assertEqual(tasks.record(self.p, self.key), original)
        self.assertEqual((self.root / self.names[0]).read_text(), "mine")

    async def test_no_read_without_consent_or_with_a_different_remote(self):
        self.publish(self.task)
        self.network.clear()
        query = await self.call("pr-status")
        with patch.object(terminal, "approve", side_effect=ValueError("declined")), self.assertRaises(ValueError):
            await terminal.git_task(self.p, "git-pr-status", self.args)
        with patch.object(changes, "remote", return_value="other/repo"), self.assertRaises(ValueError):
            await self.call("pr-status", query)
        with self.assertRaises(ValueError):
            panel.perform(self.p, "pr-publish", dict(self.args, command="push"))
        self.assertFalse(self.network)
        with patch.object(terminal, "approve", return_value=None), patch("builtins.print") as show:
            await terminal.git_task(self.p, "git-pr-status", self.args)
            status = json.loads(show.call_args.args[0])
        self.assertTrue(status["draft"])
        self.assertIsNone(status["checks"])
        self.assertEqual(self.network, ["list"])
        self.assertFalse(set(panel.FIELDS).intersection({"publish", "git-pr-status", "git-accept-pr"}))
        self.assertFalse(set(tools.OPERATIONS).intersection({"publish", "pr-publish", "pr-status", "pr-accept"}))

    async def test_foreign_pr_missing_row_and_moved_head_are_rejected(self):
        self.publish(self.task)
        row = self.rows[0]
        self.network.clear()
        plan = pull.request(self.p, self.key, status=True)
        for rows in ([], [dict(row, headRefOid="0"*40)], [dict(row, isCrossRepository=True)],
                     [dict(row, url=LINK+"0", number=row["number"] * 10)],
                     [dict(row, statusCheckRollup="wrong")], [row, row]):
            self.rows = rows
            with self.assertRaises(ValueError):
                pull.status(self.p, plan)
        self.assertEqual(set(self.network), {"list"})
        self.assertEqual(changes.current(self.p)["base"], self.base)

    async def test_revocation_after_read_disallows_approval(self):
        plan = self.publish(self.task)
        self.merged(plan)
        preview = await self.call("pr-inspect")
        confirmation = (await self.call("pr-inspect", preview))["confirmation"]
        self.network.clear()
        self.p.configure([], [], [])
        with self.assertRaises(ValueError):
            await self.call("pr-accept", confirmation)
        self.assertFalse(self.network)
        self.assertEqual(changes.current(self.p)["base"], self.base)
