"""Real fetch/push against a temporary bare Git repository. The CLI responses are synthetic."""

import json
import os
import unittest
from unittest.mock import patch

from codex_pair import changes, git_data as data, git_hub as hub, git_tasks as tasks, terminal
from test_git_tasks import TaskFixture

URL = "https://github.com/demo/repo.git"
LINK = "https://github.com/demo/repo/pull/42"


class GithubFixture(TaskFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.use_remote()
        changes.configure(self.p, "pr", self.names, "demo/repo")

    def use_remote(self):
        self.remote = self.home / "origin.git"
        self.real = data.git
        self.real(self.home, "init", "-q", "--bare", "--template=", "-b", "main", str(self.remote))
        self.seed(self.base, "main")
        self.network, self.rows = [], []
        self.failure = None
        for stub in (patch.object(changes, "remote", return_value="demo/repo"),
                     patch.object(data, "git", side_effect=self.local),
                     patch.object(hub, "gh", side_effect=self.command)):
            stub.start()
            self.addCleanup(stub.stop)

    def seed(self, tip, branch):
        self.real(self.root, "push", "--", self.remote.as_uri(), tip + ":refs/heads/" + branch,
                  local_fetch=True)

    def local(self, root, *args, **kwargs):
        if kwargs.pop("github", False):
            self.assertFalse(self.p.db.in_transaction)
            self.assertFalse(root.is_relative_to(self.root))
            self.assertIn(args[0], ("fetch", "ls-remote", "push"))
            args = list(args)
            i = args.index("--") + 1
            self.assertEqual(args[i], URL)
            args[i] = self.remote.as_uri()
            self.network.append(args[0])
            if args[0] == "fetch":
                args = ["-c", "fetch.fsckObjects=true", "-c", "fetch.negotiationAlgorithm=noop", *args]
            kwargs["local_fetch"] = True
        return self.real(root, *args, **kwargs)

    def command(self, root, action, *args):
        self.assertFalse(self.p.db.in_transaction)
        self.assertFalse(root.is_relative_to(self.root))
        self.assertIn("github.com/demo/repo", args)
        self.network.append(action)
        if action == "list":
            self.assertEqual(args[args.index("--state") + 1], "all")
            return json.dumps(self.rows).encode()
        self.assertEqual(action, "create")
        self.assertIn("--draft", args)
        branch = args[args.index("--head") + 1]
        self.assertIn(branch.split("/")[1], args[args.index("--title") + 1])
        self.assertNotIn("Change both", str(args))
        if self.failure == "before":
            raise ValueError("lost connection before creating PR")
        self.rows.append(self.row(branch, tasks.ref_tip(self.remote, branch)))
        if self.failure == "after":
            raise ValueError("lost acknowledgement after creating PR")
        return LINK.encode()

    def row(self, branch, tip):
        return dict(number=42, url=LINK, headRefName=branch, headRefOid=tip, baseRefName="main",
                    isCrossRepository=False, state="OPEN", isDraft=True)

    def ready(self):
        return self.finish(self.edit(self.start()))

    def advance(self):
        tree = self.real(self.root, "rev-parse", self.base + "^{tree}").decode().strip()
        tip = self.real(self.root, "commit-tree", tree, "-p", self.base, "-m", "remote").decode().strip()
        self.seed(tip, "main")
        return tip


class Github(GithubFixture, unittest.IsolatedAsyncioTestCase):
    async def test_only_confirmed_start_and_finish_fetch_the_selected_target(self):
        p = self.p
        args = p, "dev", self.home / "assigned", self.names, "Change both"
        preview = tasks.start(*args)
        self.assertEqual(preview["github"]["url"], URL)
        with self.assertRaises(ValueError):
            tasks.start(*args, confirmed=dict(preview, text="stale"))
        self.assertEqual(self.network, [])
        task = tasks.start(*args, confirmed=preview)
        self.assertEqual(self.network, ["fetch"])
        key = self.edit(task)
        view = tasks.review(p, key)
        self.assertEqual(self.network, ["fetch"])
        self.assertEqual(view["github"]["base"], self.base)
        self.advance()
        with self.assertRaises(ValueError):
            tasks.finish(p, key, confirmed=view)
        self.assertEqual(self.network, ["fetch", "fetch"])
        self.assertEqual(tasks.record(p, key)["state"], "working")
        self.assertIsNone(tasks.ref_tip(self.root, task["branch"]))
        self.assertEqual(changes.current(p)["base"], self.base)
        self.assertFalse((self.root / ".git/FETCH_HEAD").exists())

    async def test_new_target_blocks_assignment_before_reserving_files(self):
        self.advance()
        with self.assertRaises(ValueError):
            self.start()
        self.assertEqual(self.network, ["fetch"])
        self.assertEqual(tasks.active(self.p), [])
        self.assertFalse((self.home / "task").exists())

    async def test_only_the_reviewed_task_is_published(self):
        p = self.p
        task = self.ready()
        key = task["id"]
        plan = hub.publication(p, key)
        self.assertEqual(plan["files"], self.names)
        self.assertEqual(plan["commit"], task["result"])
        self.assertIn("n = 2", plan["diff"])
        self.assertIn("teamwork@localhost", plan["metadata"])
        self.assertNotIn("private subject", str(plan))
        for field in ("commit", "repository", "diff", "title", "body", "metadata", "target", "branch"):
            with self.assertRaises(ValueError):
                hub.publication(p, key, dict(plan, **{field: "different"}))
        self.assertEqual(self.network, ["fetch", "fetch"])
        self.assertEqual(hub.publication(p, key, plan), LINK)
        result = tasks.record(p, key)
        self.assertEqual(result["state"], "review")
        self.assertEqual(result["publication"]["url"], LINK)
        self.assertEqual(tasks.ref_tip(self.remote, "main"), self.base)
        self.assertEqual(tasks.ref_tip(self.remote, task["branch"]), task["result"])
        self.assertEqual(self.real(self.remote, "show-ref").count(b"refs/"), 2)
        with self.assertRaises(ValueError):
            hub.publication(p, key, plan)
        self.assertEqual(self.network.count("push"), 1)
        self.assertEqual(self.network.count("create"), 1)

    async def retry(self, when):
        p = self.p
        task = self.ready()
        key = task["id"]
        plan = hub.publication(p, key)
        self.failure = when
        with self.assertRaisesRegex(ValueError, "lost"):
            hub.publication(p, key, plan)
        self.assertEqual(tasks.ref_tip(self.remote, task["branch"]), task["result"])
        self.assertEqual(tasks.record(p, key)["publication"]["state"], "pr_error")
        calls = self.network.copy()
        self.failure = None
        with self.assertRaises(ValueError):
            hub.publication(p, key, plan)
        retry = hub.publication(p, key)
        self.assertEqual(self.network, calls)
        self.assertNotEqual(retry, plan)
        self.assertEqual(hub.publication(p, key, retry), LINK)
        self.assertEqual(self.network.count("push"), 1)
        self.assertEqual(self.network.count("create"), 2 if when == "before" else 1)
        self.assertEqual(len(self.rows), 1)
        self.assertEqual(tasks.record(p, key)["publication"]["attempt"], 2)

    async def test_recover_after_branch_push(self):
        await self.retry("before")

    async def test_recover_after_creation_of_draft(self):
        await self.retry("after")

    async def test_conflicting_head_or_target_never_overwritten(self):
        task = self.ready()
        key = task["id"]
        self.seed(self.base, task["branch"])
        plan = hub.publication(self.p, key)
        with self.assertRaises(ValueError):
            hub.publication(self.p, key, plan)
        self.assertEqual(tasks.ref_tip(self.remote, task["branch"]), self.base)
        self.advance()
        with self.assertRaises(ValueError):
            hub.publication(self.p, key, hub.publication(self.p, key))
        self.assertNotIn("push", self.network)
        self.assertNotIn("create", self.network)

    async def test_ref_created_during_approval_is_protected_even_against_fast_forward(self):
        task = self.ready()
        plan = hub.publication(self.p, task["id"])
        self.seed(self.base, task["branch"])
        scratch = self.home / "scratch"
        scratch.mkdir()
        hub.git_merge.isolated(self.root, scratch)
        with self.assertRaises(ValueError):
            hub.push(scratch, plan)
        self.assertEqual(tasks.ref_tip(self.remote, task["branch"]), self.base)

    async def test_closed_pr_is_not_recreated_and_foreign_or_multiple_prs_are_rejected(self):
        task = self.ready()
        key = task["id"]
        plan = hub.publication(self.p, key)
        match = self.row(plan["branch"], plan["commit"])
        for bad in (dict(isCrossRepository=True), dict(headRefOid=self.base),
                    dict(state="unknown"), dict(url=LINK + "0"), dict(number=True),
                    dict(headRefName="other"), dict(baseRefName="trunk")):
            self.rows = [dict(match, **bad)]
            with self.assertRaises(ValueError):
                hub.pull(self.home, plan)
        self.rows = [match, match]
        with self.assertRaises(ValueError):
            hub.pull(self.home, plan)
        self.rows = [dict(match, state="CLOSED")]
        self.assertEqual(hub.publication(self.p, key, plan), LINK)
        self.assertNotIn("push", self.network)
        self.assertNotIn("create", self.network)

    async def test_revoke_after_upload_blocks_pr_and_invalidates_retry(self):
        task = self.ready()
        p, key = self.p, task["id"]
        plan = hub.publication(p, key)
        push = hub.push

        def revoke(*args):
            push(*args)
            p.configure(["task", "answer"], [], [])

        with patch.object(hub, "push", side_effect=revoke), self.assertRaises(ValueError):
            hub.publication(p, key, plan)
        self.assertNotIn("create", self.network)
        p.configure(["task", "answer"], self.names, [])
        with self.assertRaises(ValueError):
            hub.publication(p, key)

    async def test_terminal_fetch_is_opt_in(self):
        with patch.object(terminal, "approve", side_effect=ValueError("declined")):
            with self.assertRaises(ValueError):
                await terminal.git_task(self.p, "git-fetch", {})
        self.assertEqual(self.network, [])

    async def test_https_is_explicit_only_and_no_caller_credentials_are_copied(self):
        with (patch.dict(os.environ, {"GH_TOKEN": "fixture", "GITHUB_TOKEN": "fixture",
                                      "SSH_AUTH_SOCK": "fixture", "GIT_CONFIG_COUNT": "2"}),
              patch.object(data.git_process, "run") as call,
              patch.object(data.shutil, "which", side_effect=lambda name: "/Program files/" + name)):
            call.return_value.returncode = 0
            call.return_value.stdout = b"[]"
            for url in (URL + "?key=x", URL.replace("github.com", "githubXcom"), "file:///tmp/x"):
                with self.assertRaises(ValueError):
                    data.run(self.home, "fetch", "--", url, github=True)
            with self.assertRaises(ValueError):
                data.run(self.home, "push", "--", URL, local_fetch=True, github=True)
            call.assert_not_called()
            data.run(self.home, "ls-remote", "--", URL, github=True)
            env = call.call_args.kwargs["env"]
            self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "https")
            self.assertTrue(any("auth git-credential" in item for item in call.call_args.args[0]))
            for name in ("GH_TOKEN", "GITHUB_TOKEN", "SSH_AUTH_SOCK", "GIT_CONFIG_COUNT", "CODEX_HOME"):
                self.assertNotIn(name, env)
            data.run(self.home, "status")
            self.assertEqual(call.call_args.kwargs["env"]["GIT_ALLOW_PROTOCOL"], "")
