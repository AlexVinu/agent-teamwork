import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import iroh
from codex_pair import account, changes
from codex_pair.store import Project


class GitChanges(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "project"
        root.mkdir()
        self.p = p = Project(root, root.parent / "state")
        with patch.object(account, "identity", AsyncMock(return_value="mock")):
            await p.create("owner")
        self.addCleanup(p.db.close)
        self.other = iroh.SecretKey.generate().public().to_bytes().hex()
        p.edit(
            self.other, {"role": "worker", "name": "dev", "manager": None, "areas": []}
        )
        self.file = root / "example.py"
        self.file.write_text("a=1\n")
        for args in [
            ("init", "-b", "main"),
            ("config", "user.name", "Local test"),
            ("config", "user.email", "test@localhost"),
            ("add", "example.py"),
            ("commit", "-m", "base"),
        ]:
            changes.git(p, *args)
        p.configure(["task", "answer"], ["example.py"], [])
        self.cfg = changes.configure(p, "commit", ["example.py"])

    def answer(self, value="a=2\n"):
        p = self.p
        key = changes.assign(p, "example.py", "update")["id"]
        p.receive(
            self.other,
            {
                "id": "b" * 32,
                "kind": "answer",
                "text": json.dumps({"content": value}),
                "sender": self.other,
                "to": p.code,
                "parent": key,
                "project": p.code,
            },
        )
        return key

    async def test_branch(self):
        key = self.answer()
        with self.assertRaises(ValueError):
            changes.assign(self.p, "example.py", "again")
        self.assertEqual(changes.integrate(self.p), "committed")
        self.assertEqual(
            changes.git(self.p, "show", "teamwork/" + key + ":example.py"), b"a=2\n"
        )
        self.assertEqual(changes.git(self.p, "status", "--porcelain"), b"")
        self.assertEqual(
            changes.current(self.p), {k: self.cfg[k] for k in ("base", "branch")}
        )
        self.assertIsNone(changes.integrate(self.p))

    async def test_file_grant_revoked_before_commit(self):
        p = self.p
        p.configure(["task", "answer"], [], [], shares=[("example.py", "dev")])
        self.answer()
        p.configure(["task", "answer"], [], [])
        self.assertEqual(changes.integrate(p), "blocked")
        self.assertEqual(changes.git(p, "branch", "--list", "teamwork/*"), b"")

    async def test_stale(self):
        self.answer()
        self.file.write_text("a=3\n")
        self.assertEqual(changes.integrate(self.p), "blocked")
        self.assertEqual(self.file.read_text(), "a=3\n")

    async def test_invalid(self):
        self.answer("bad syntax]")
        self.assertEqual(changes.integrate(self.p), "blocked")

    async def test_disable_cancels_queued_file(self):
        p = self.p
        task = changes.assign(p, "example.py", "change")
        changes.configure(p, "off", [])
        self.assertIsNone(p.prepare_delivery(self.other, task["id"]))
        self.assertEqual(p.history()[0]["status"], "cancelled")

    async def test_rejection_releases_reservation(self):
        p = self.p
        job = changes.assign(p, "example.py", "change")
        p.change(job["id"], "queued", "rejected")
        self.assertEqual(
            p.db.execute("SELECT state FROM edits").fetchone()[0], "cancelled"
        )
        changes.assign(p, "example.py", "retry")

    async def test_single_destination(self):
        p = self.p
        url = "https://github.com/demo/repo.git"
        changes.git(p, "remote", "add", "origin", url)
        with patch.object(changes.shutil, "which", return_value="gh"):
            self.assertEqual(changes.remote(p), "demo/repo")
            changes.git(p, "config", "remote.origin.mirror", "true")
            with self.assertRaises(ValueError):
                changes.remote(p)
            changes.git(p, "config", "remote.origin.mirror", "false")
            changes.git(p, "config", "remote.origin.pushurl", url + "-other")
            with self.assertRaises(ValueError):
                changes.remote(p)
            changes.git(p, "config", "--add", "remote.origin.pushurl", url)
            with self.assertRaises(ValueError):
                changes.remote(p)

    async def test_pr(self):
        p = self.p
        with patch.object(changes, "remote", return_value="demo/repo"):
            with self.assertRaises(ValueError):
                changes.configure(p, "pr", ["example.py"], "wrong/repo")
            changes.configure(p, "pr", ["example.py"], "demo/repo")
            self.answer()
            with patch.object(changes, "publish", return_value="draft") as call:
                self.assertEqual(changes.integrate(p), "published")
                call.assert_called_once()
