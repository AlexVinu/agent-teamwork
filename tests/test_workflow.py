"""Audit the reviewed workflow as data. Never execute it from this test."""

import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
# Compare with the public repository, the license and the actual runner log on updates.
ACTIONS = {
    "actions/checkout": "d23441a48e516b6c34aea4fa41551a30e30af803",
    "actions/setup-python": "ece7cb06caefa5fff74198d8649806c4678c61a1",
    "actions/setup-node": "249970729cb0ef3589644e2896645e5dc5ba9c38",
    "actions/upload-artifact": "ea165f8d65b6e75b540449e92b4886f43607fa02",
}


class Workflow(unittest.TestCase):
    def setUp(self):
        path = ROOT / ".github/workflows/native.yml"
        # Preserve on, yes and false as scalar text, including quoted names.
        self.workflow = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        self.jobs = self.workflow["jobs"]

    def test_only_reviewed_action_commits_and_no_checkout_credentials(self):
        seen = set()
        for job in self.jobs.values():
            self.assertNotIn("uses", job)
            for step in job["steps"]:
                if "uses" not in step:
                    continue
                repo, _, sha = step["uses"].partition("@")
                self.assertIn(repo, ACTIONS)
                self.assertRegex(sha, r"^[0-9a-f]{40}$")
                self.assertEqual(sha, ACTIONS[repo])
                seen.add(repo)
                if repo == "actions/checkout":
                    self.assertEqual(step["with"]["persist-credentials"], "false")
                if repo == "actions/upload-artifact" and job is self.jobs["test"]:
                    self.assertEqual(step.get("if"), "github.event_name == 'workflow_dispatch'")
        self.assertEqual(seen, set(ACTIONS))
        steps = self.jobs["test"]["steps"]
        checkout, = [s for s in steps if s.get("uses", "").startswith("actions/checkout@")]
        self.assertEqual(checkout["with"]["fetch-depth"], "2")
        audit, = [s for s in steps if s.get("run") == "python scripts/license_audit.py --compare-parent"]
        self.assertEqual(audit["if"], "github.event_name == 'push' && matrix.os == 'ubuntu-24.04'")
        self.assertLess(steps.index(checkout), steps.index(audit))

    def test_push_is_read_only_and_cannot_enable_the_external_trial(self):
        self.assertEqual(set(self.workflow["on"]), {"push", "workflow_dispatch"})
        self.assertEqual(self.workflow["permissions"], {"contents": "read"})
        self.assertEqual(set(self.jobs), {"test", "interop"})
        self.assertEqual(self.jobs["test"].get("permissions", self.workflow["permissions"]), {"contents": "read"})
        trial = self.jobs["interop"]
        self.assertEqual(trial["permissions"], {"contents": "read", "actions": "read"})
        self.assertEqual(trial["if"], "github.event_name == 'workflow_dispatch' && inputs.internet_test && github.run_attempt == 1")
        for field in ("internet_test", "project_test", "git_handoff", "claude_test"):
            switch = self.workflow["on"]["workflow_dispatch"]["inputs"][field]
            self.assertEqual((switch["type"], switch["default"]), ("boolean", "false"))
