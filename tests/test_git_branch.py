"""GitHub branch workflow over a real local remote, without a CLI or a live account."""

import json
import os
import unittest
from unittest.mock import patch

from codex_pair import changes, git_data as data, git_hub as hub, git_merge as merge
from codex_pair import git_panel as panel, git_pull as pull, git_tasks as tasks, terminal
from test_git_hub import URL
from test_git_pull import PullFixture


class Branch(PullFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.enterContext(patch.object(data, "native_helper", return_value="osxkeychain"))
        self.rows = [{}]
        changes.configure(self.p, "branch", self.names, "demo/repo")
        self.task = self.ready()
        self.key = self.task["id"]
        self.args = {"id": self.key}
        self.network.clear()

    def command(self, *args):
        self.fail("GitHub CLI must not be used by the Git-only workflow")

    def local(self, root, *args, **kwargs):
        if kwargs.get("github"):
            self.assertEqual(kwargs["github"], "osxkeychain")
        return super().local(root, *args, **kwargs)

    def publish_branch(self):
        plan = hub.publication(self.p, self.key)
        self.assertNotIn("title", plan)
        self.assertNotIn("body", plan)
        url = hub.publication(self.p, self.key, plan)
        self.assertEqual(url, "https://github.com/demo/repo/compare/main...teamwork/" + self.key)
        self.assertEqual(self.network.count("push"), 1)
        return pull.request(self.p, self.key, branch=True)

    async def test_native_flow_is_explicit_and_never_creates_a_pr(self):
        p = self.p
        plan = panel.perform(p, "branch-publish", self.args)
        for action in ("pr-publish", "pr-inspect", "branch-accept", "pr-status"):
            with self.assertRaises(ValueError):
                panel.perform(p, action, self.args, confirmed=plan)
        self.assertFalse(self.network)
        self.assertIn("osxkeychain", json.dumps(plan))
        result = panel.perform(p, "branch-publish", self.args, confirmed=plan)
        self.assertNotIn("pull", result)
        self.assertIn(self.task["branch"], result["compare"])
        self.assertEqual(self.network.count("push"), 1)
        self.assertEqual(tasks.ref_tip(self.remote, "main"), self.base)
        self.assertEqual(tasks.ref_tip(self.remote, self.task["branch"]), self.task["result"])
        self.assertEqual(tasks.cards(p, panel=True)[0]["compare"], result["compare"])
        self.assertNotIn("compare", tasks.cards(p)[0])
        self.network.clear()
        prepare = panel.perform(p, "branch-inspect", self.args)
        self.assertFalse(self.network)
        with self.assertRaises(ValueError):
            panel.perform(p, "branch-inspect", self.args, confirmed=prepare)
        self.assertEqual(self.network, ["fetch"])
        tip = self.merged(prepare["plan"])
        pending = panel.perform(p, "branch-inspect", self.args, confirmed=prepare)
        self.assertEqual(changes.current(p)["base"], self.base)
        preview = pending["confirmation"]
        self.assertEqual(preview["action"], "branch-accept")
        self.assertNotIn("pull", preview["plan"]["view"])
        self.assertTrue(preview["plan"]["view"]["branch_verified"])
        self.assertEqual(preview["plan"]["view"]["commit"], tip)
        result = panel.perform(p, "branch-accept", self.args, confirmed=preview)
        self.assertEqual(result["commit"], tip)
        self.assertEqual(self.network, ["fetch"] * 3)
        self.assertEqual(changes.current(p)["base"], tip)
        merge.verify_receipt(p.root, tasks.record(p, self.key))

    async def test_squash_is_verified_by_tree_without_claiming_review_or_pr(self):
        query = self.publish_branch()
        tip = self.merged(query, single=True)
        for status in (True, False):
            with self.assertRaises(ValueError):
                pull.request(self.p, self.key, status=status)
        self.network.clear()
        request = dict(id=self.key, apply=True)
        with patch.object(terminal, "approve", side_effect=[None, ValueError("decline")]):
            with self.assertRaises(ValueError):
                await terminal.git_task(self.p, "git-accept-branch", request)
        self.assertEqual(self.network, ["fetch"])
        self.assertEqual(changes.current(self.p)["base"], self.base)
        result = self.apply(query)
        self.assertEqual(result["accepted"]["commit"], tip)
        self.assertNotIn("pull", result["accepted"])
        self.assertTrue(result["accepted"]["branch_verified"])
        self.assertTrue(merge.revert(self.p, self.key)["clean"])

    async def test_different_tree_or_unrelated_tip_never_reaches_checkout(self):
        query = self.publish_branch()
        wrong = data.oid(self.real(self.remote, "rev-parse", self.base + "^{tree}"))
        self.merged(query, single=True, tree=wrong)
        with self.assertRaisesRegex(ValueError, "Содержимое"):
            pull.inspect(self.p, query)
        self.assertEqual(changes.current(self.p)["base"], self.base)

    async def test_race_at_publication_is_create_only_and_retry_recovers_a_lost_receipt(self):
        p = self.p
        plan = hub.publication(p, self.key)
        branch = self.task["branch"]
        with patch.object(hub, "heads", side_effect=[None, ValueError("network interrupted")]):
            with self.assertRaises(ValueError):
                hub.publication(p, self.key, plan)
        self.assertEqual(tasks.ref_tip(self.remote, branch), self.task["result"])
        self.assertEqual(self.network.count("push"), 1)
        with self.assertRaises(ValueError):
            hub.publication(p, self.key, plan)
        recovery = hub.publication(p, self.key)
        self.assertEqual(hub.publication(p, self.key, recovery), plan["compare"])
        self.assertEqual(self.network.count("push"), 1)
        self.assertEqual(tasks.ref_tip(self.remote, "main"), self.base)

    async def test_existing_remote_branch_cannot_be_overwritten(self):
        self.seed(self.base, self.task["branch"])
        plan = hub.publication(self.p, self.key)
        with self.assertRaises(ValueError):
            hub.publication(self.p, self.key, plan)
        self.assertEqual(tasks.ref_tip(self.remote, self.task["branch"]), self.base)
        self.assertNotIn("push", self.network)

    async def test_approval_is_bound_to_helper_target_and_public_metadata(self):
        view = hub.publication(self.p, self.key)
        for changed in ("compare", "helper", "diff", "target", "repository", "commit"):
            with self.assertRaises(ValueError):
                hub.publication(self.p, self.key, dict(view, **{changed: "other"}))
        with patch.object(data, "native_helper", return_value="manager"), self.assertRaises(ValueError):
            hub.publication(self.p, self.key, view)
        self.assertFalse(self.network)


class ParallelGame(PullFixture, unittest.IsolatedAsyncioTestCase):
    async def test_unity_tasks_by_different_workers_share_only_the_base(self):
        from test_git_edits import ASSET, CODE, CONFIG, INITIAL, OTHER, UPDATED, seed
        from test_git_unity import SCRIPT, META, BODY

        p = self.p
        base = seed(p)
        self.seed(base, "main")
        self.enterContext(patch.object(data, "native_helper", return_value="osxkeychain"))
        changes.configure(p, "branch", list(INITIAL), "demo/repo")
        a = changes.assign(p, CODE, "Edit movement", to="dev", also=[CONFIG])["id"]
        b = changes.assign(p, SCRIPT, "Add pickups", to="qa", create_script=True, also=[OTHER])["id"]
        for key, name, files, answer in ((a, "dev", UPDATED, "a"), (b, "qa", {SCRIPT: BODY}, "b")):
            peer = p.resolve(name)
            self.assertIsNotNone(p.prepare_delivery(peer, key))
            p.receive(peer, {"id": answer * 32, "kind": "answer", "parent": key, "sender": peer,
                             "to": p.code, "project": p.code, "text": json.dumps({"files": files})})
            self.assertEqual(changes.integrate(p), "committed")
            self.assertEqual(tasks.record(p, key)["base"], base)
        self.assertFalse(self.network)
        self.assertEqual(changes.current(p)["base"], base)
        self.rows = [{}]
        for key, files in ((a, sorted(UPDATED)), (b, [SCRIPT, META])):
            plan = hub.publication(p, key)
            self.assertEqual(plan["files"], files)
            self.assertNotIn(ASSET, plan["diff"])
            hub.publication(p, key, confirmed=plan)
            query = pull.request(p, key, branch=True)
            tree = data.oid(self.real(self.remote, "merge-tree", "--write-tree", query["base"], query["commit"]))
            tip = self.merged(query, tree=tree)
            self.assertEqual(self.apply(query)["accepted"]["commit"], tip)
        self.assertEqual(self.network.count("push"), 2)
        self.assertEqual(set(self.network), {"fetch", "ls-remote", "push"})
        self.assertEqual(tasks.ref_tip(self.remote, "main"), changes.current(p)["base"])
        self.assertEqual((self.root / SCRIPT).read_bytes(), BODY.encode())
        self.assertTrue((self.root / META).exists())
        self.assertEqual((self.root / ASSET).read_bytes(), b"fixture\0" * 10000)
        for path, text in UPDATED.items():
            self.assertEqual((self.root / path).read_bytes(), text.encode())


class NativeTransport(unittest.TestCase):
    def test_native_credential_helper_is_fixed_and_no_token_reaches_git(self):
        with (patch.dict(os.environ, {"GH_TOKEN": "fixture", "GITHUB_TOKEN": "fixture",
                                      "GIT_ASKPASS": "fixture", "GIT_SSH_COMMAND": "fixture"}),
              patch.object(data.git_process, "run") as call, patch.object(data.shutil, "which", return_value="git")):
            call.return_value.returncode = 0
            for value in ("!anything", "store", "/tmp/helper", "osxkeychain get", "gh"):
                with self.assertRaises(ValueError):
                    data.run(".", "fetch", "--", URL, github=value)
            call.assert_not_called()
            for backend in data.NATIVE_HELPERS:
                data.run(".", "ls-remote", "--", URL, github=backend)
                argv, env = call.call_args.args[0], call.call_args.kwargs["env"]
                self.assertIn("credential.helper=" + backend, argv)
                self.assertIn("credential.helper=", argv)
                self.assertIn("http.followRedirects=false", argv)
                self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "https")
                self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
                self.assertEqual(env["GCM_INTERACTIVE"], "never")
                self.assertNotIn("fixture", env.values())
                self.assertFalse(any("auth git-credential" in item for item in argv))

    def test_no_helper_does_not_initiate_an_install_or_login(self):
        with patch.object(data, "git", return_value=os.fsencode(os.path.abspath("."))), \
                patch.object(data.shutil, "which", return_value=None), self.assertRaises(ValueError):
            data.native_helper(".")
