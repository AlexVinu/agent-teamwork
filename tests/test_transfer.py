import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import iroh
from codex_pair import agents, consent, invites, transfer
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

    async def test_import_and_cancel_are_exclusive_across_folders_and_reopens(self):
        blob = self.export()
        first = self.project("after", self.agent)
        second = self.project("other", self.agent)
        view = await transfer.inspect_archive(first, blob, self.password)
        stale = await transfer.inspect_archive(second, blob, self.password)
        await first.create(backup=blob, password=self.password, approved=view)
        self.assertEqual(self.p.code, first.code)
        with first.connection_lock(), self.assertRaisesRegex(ValueError, "Копия"):
            transfer.resume(self.p, view["id"])
        other = await agents.Agent.connect("codex", self.agent.base)
        with self.assertRaisesRegex(ValueError, "уже применён"):
            await transfer.inspect_archive(self.project("third", other), blob, self.password)
        with self.assertRaisesRegex(ValueError, "уже применён"):
            await second.create(backup=blob, password=self.password, approved=stale)
        with self.assertRaisesRegex(ValueError, "уже применён"):
            transfer.resume(self.p, view["id"])
        self.assertFalse(second.config.exists())
        self.assertEqual(self.p.get("moved"), view["id"])
        await first.verify()
        self.assertFalse(first.worker_status())
        path, _ = transfer.receipt(first, first.code, "e" * 32)
        stored = path.read_bytes()
        for marker in (first.code, view["id"], "notes.txt", str(first.root)):
            self.assertNotIn(marker.encode(), stored)

    async def test_cancel_rejects_reuse_and_invalidates_old_decisions(self):
        p = self.p
        p.configure(["message"], [], [], directions={self.peer: ["out.message"]})
        args = {"text": "test", "to": "agent"}
        proposal = await consent.dispatch(p, "send", args)
        await consent.submit(p, "send", args, force_review=True)
        export = transfer.export_plan(p, self.path)
        blob = self.export()
        other = self.project("other", self.agent)
        view = await transfer.inspect_archive(other, blob, self.password)
        transfer.resume(p, view["id"])
        self.assertGreater(p.grant_epoch(), export["epoch"])
        self.assertFalse(consent.pending(p))
        with self.assertRaises(ValueError):
            await consent.dispatch(p, "send", args, proposal)
        with self.assertRaisesRegex(ValueError, "уже применён"):
            await other.create(backup=blob, password=self.password, approved=view)
        self.assertFalse(other.config.exists())
        self.assertFalse(p.policy_state()["outbox"])

    async def test_failed_decision_does_not_spend_move(self):
        self.export()
        p = self.p
        move_id = p.get("moved")
        with patch.object(p, "save", side_effect=OSError), self.assertRaises(OSError):
            transfer.resume(p, move_id)
        self.assertEqual(p.get("moved"), move_id)
        self.assertEqual([row[1] for row in p.db.execute("PRAGMA database_list") if row[1] == "moves"], [])
        transfer.resume(p, move_id)
        await p.verify()

    async def test_failed_import_leaves_no_grants_and_can_retry(self):
        blob = self.export()
        target = self.project("after", self.device)
        plan = await transfer.inspect_archive(target, blob, self.password)
        before = set(self.vault.items)
        adopt = target.adopt

        def interrupt(*args, **kwargs):
            adopt(*args, **kwargs)
            raise OSError("interrupted")

        with patch.object(target, "adopt", interrupt), self.assertRaises(OSError):
            await target.create(backup=blob, password=self.password, approved=plan)
        self.assertEqual(set(self.vault.items), before)
        self.assertFalse(target.config.exists())
        self.assertFalse((target.state / "team.sqlite").exists())
        await target.create(backup=blob, password=self.password, approved=plan)
        self.assertEqual(self.p.code, target.code)
        self.assertTrue(target.isolated(self.blocked))

    async def test_export_rejects_a_previous_grant_and_unsafe_receipt_storage(self):
        p = self.p
        draft = transfer.export_plan(p, self.path)
        p.quarantine(self.blocked, False, p.doc["revision"])
        p.quarantine(self.blocked, True, p.doc["revision"])
        with self.assertRaisesRegex(ValueError, "изменились"):
            transfer.export(p, self.path, self.password, draft)
        blob = self.export()
        target = self.project("after", self.device)
        folder = target.identity_folder(p.code, create=True)
        import os

        os.link(self.path, folder / "moves.sqlite")
        with self.assertRaisesRegex(ValueError, "Небезопасный"):
            await transfer.inspect_archive(target, blob, self.password)
        self.assertFalse(target.config.exists())
        self.assertEqual(self.path.read_bytes(), blob)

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
