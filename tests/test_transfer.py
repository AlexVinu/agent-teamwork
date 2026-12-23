import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import iroh
from codex_pair import agents, invites, transfer
from codex_pair.link import Link
from codex_pair.local import LocalHub, LocalLink
from codex_pair.store import Project
from fake_vault import use_test_vault


class Transfer(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.vault = use_test_vault(self)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.login = self.enterContext(
            patch.object(agents, "login", AsyncMock(return_value="local"))
        )
        self.agent = await agents.Agent.connect("codex", self.root / "state")
        self.device = await agents.Agent.connect("codex", self.root / "new-device")
        self.p = p = self.project("before", self.agent)
        await p.create("owner")
        self.peer = iroh.SecretKey.generate().public().to_bytes().hex()
        self.blocked = iroh.SecretKey.generate().public().to_bytes().hex()
        for key, name in ((self.peer, "agent"), (self.blocked, "blocked")):
            p.edit(key, {"name": name, "manager": None, "role": "lead", "areas": []})
        for name in ("notes.txt", "other.txt"):
            (p.root / name).write_bytes(b"synthetic text")
        p.configure(
            ["message", "answer", "task"],
            ["notes.txt"],
            ["agent"],
            peers=["agent"],
            shares=[("other.txt", "agent")],
            accept_from=["agent"],
            daily=4,
            repeats=1,
            per_sender=2,
            directions={self.peer: ["in.task", "out.answer", "out.file"]},
        )
        p.quarantine(self.blocked, True, p.doc["revision"])
        self.path = self.root / "encrypted.teamwork"
        self.password = "synthetic test passphrase"

    def project(self, folder, agent):
        root = self.root / folder
        root.mkdir(exist_ok=True)
        project = Project(root, agent=agent)
        self.addCleanup(lambda: project.db and project.db.close())
        return project

    def export(self):
        view = transfer.export_plan(self.p, self.path)
        self.assertNotIn(self.p.key.to_bytes().hex(), transfer.summary(view))
        self.assertNotIn("synthetic text", transfer.summary(view))
        transfer.export(self.p, self.path, self.password, view)
        return transfer.read_archive(self.path)

    async def test_native_move_suspends_source_and_keeps_quarantine_and_budgets(self):
        p = self.p
        task = {
            "kind": "task",
            "id": "a" * 32,
            "text": "private task",
            "to": p.code,
            "sender": self.peer,
            "project": p.code,
        }
        p.receive(self.peer, task)
        self.assertTrue(p.claim_task(task))
        with self.assertRaisesRegex(ValueError, "Завершите"):
            transfer.export_plan(p, self.path)
        p.change(task["id"], "running", "failed")
        invites.issue(p, 5)
        archive = self.export()
        self.assertNotIn(b"private task", archive)
        self.assertNotIn(p.key.to_bytes().hex().encode(), archive)
        self.assertFalse(p.get(invites.ACTIVE))
        with self.assertRaisesRegex(ValueError, "перенесён"):
            await p.verify()
        with self.assertRaises(ValueError):
            p.send("message", "hi", to="agent")
        other = self.project("after", self.device)
        (other.root / "notes.txt").write_bytes(b"synthetic text")
        (other.root / "other.txt").write_bytes(b"modified")
        args = {
            "agent": self.device,
            "op": "import",
            "path": self.path,
            "root": other.root,
            "password": self.password,
        }
        plan = await transfer.native_operation(**args)
        self.assertNotIn("private task", transfer.summary(plan))
        self.assertNotIn(p.profile["account"], transfer.summary(plan))
        self.assertNotIn(str(p.root), transfer.summary(plan))
        self.assertEqual(plan["disabled"], ["other.txt"])
        self.assertFalse(other.config.exists())
        with self.assertRaises(ValueError):
            await transfer.native_operation(**args, approved=dict(plan, quarantine=[]))
        (other.root / "notes.txt").write_bytes(b"changed")
        with self.assertRaises(ValueError):
            await transfer.native_operation(**args, approved=plan)
        (other.root / "notes.txt").write_bytes(b"synthetic text")
        self.assertEqual(await transfer.native_operation(**args, approved=plan), p.code)
        await other.verify()
        self.assertNotEqual(other.profile["key_ref"], p.profile["key_ref"])
        self.assertNotIn("secret", json.loads(other.config.read_bytes()))
        self.assertTrue(other.isolated(self.blocked))
        self.assertEqual(other.auto_usage()["used"], 1)
        self.assertEqual(other.policy["auto"], [self.peer])
        self.assertEqual(other.policy["directions"], {self.peer: ["in.task", "out.answer", "out.file"]})
        with self.assertRaises(ValueError):
            other.send("message", "unapproved", to="agent")
        self.assertEqual(other.policy["accept_from"], [self.peer])
        self.assertTrue(other.file_allowed(self.peer, "notes.txt"))
        self.assertFalse(other.file_allowed(self.peer, "other.txt"))
        self.assertFalse(other.history())
        self.assertFalse(other.worker_status())
        other.receive(self.peer, dict(task, id="b" * 32))
        self.assertFalse(other.claim_task(dict(task, id="b" * 32)))
        with self.assertRaises(ValueError):
            await transfer.native_operation(**args, approved=plan)

    async def test_recovery_requires_matching_id_and_current_account(self):
        self.export()
        args = {"agent": self.agent, "op": "resume", "root": self.p.root}
        pending = await transfer.native_operation(**args)
        with self.assertRaises(ValueError):
            await transfer.native_operation(**args, approved=dict(pending, id="wrong"))
        self.login.return_value = "different"
        with self.assertRaises(ValueError):
            await transfer.native_operation(**args, approved=pending)
        self.login.return_value = "local"
        await transfer.native_operation(**args, approved=pending)
        await self.p.verify()
        with self.assertRaises(ValueError):
            await transfer.native_operation(**args, approved=pending)

    async def test_changed_consent_write_failure_and_wrong_account(self):
        view = transfer.export_plan(self.p, self.path)
        with self.assertRaisesRegex(ValueError, "изменились"):
            transfer.export(self.p, self.root / "changed", self.password, view)
        with (
            patch("codex_pair.transfer.os.link", side_effect=OSError),
            self.assertRaises(OSError),
        ):
            transfer.export(self.p, self.path, self.password, view)
        await self.p.verify()
        self.assertFalse(self.path.exists())
        archive = self.export()
        other = self.project("after", self.device)
        with self.assertRaises(ValueError):
            await transfer.inspect_archive(other, archive, self.password + "x")
        with self.assertRaises(ValueError):
            await transfer.inspect_archive(
                other, archive[:-1] + bytes([archive[-1] ^ 1]), self.password
            )
        self.login.return_value = "other"
        with self.assertRaises(ValueError):
            await transfer.inspect_archive(other, archive, self.password)
        self.assertFalse(other.config.exists())

    async def test_identity_lock_precedes_both_network_and_local_start(self):
        clone = self.project("clone", self.agent)
        await clone.create(backup=self.p.backup(self.password), password=self.password)
        self.assertEqual(clone.policy["peers"], [])
        first = LocalLink(self.p, 0, LocalHub())
        await first.start()
        self.addCleanup(first.lock.close)
        other = Link(clone)
        with (
            patch.object(other, "bind", AsyncMock()) as bind,
            self.assertRaisesRegex(ValueError, "Копия"),
        ):
            await other.start(internet=True)
        bind.assert_not_awaited()
        duplicate = LocalLink(clone, 0, LocalHub())
        with self.assertRaisesRegex(ValueError, "Копия"):
            await duplicate.start()
        first.lock.close()
        await duplicate.start()
        duplicate.lock.close()

    async def test_block_external_profile_database(self):
        target = self.project("other", self.agent)
        await target.create("other")
        target.db.close()
        db = target.state / "team.sqlite"
        target.db = None
        import os

        os.link(db, self.root / "copy")
        with self.assertRaisesRegex(ValueError, "Небезопасный"):
            await target.verify()
