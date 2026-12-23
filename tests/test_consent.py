"""Human consent is a separate capability from every model-visible action."""

import json
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import iroh
from codex_pair import account, changes, consent
from codex_pair.store import Project
from codex_pair.tools import action
from fake_vault import use_test_vault


class Consent(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        use_test_vault(self)
        self.enterContext(
            patch.object(account, "identity", AsyncMock(return_value="local"))
        )
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.p = p = Project(root, root / "state")
        await p.create("owner")
        self.addCleanup(p.db.close)
        for name in ("source", "peer"):
            peer = iroh.SecretKey.generate().public().to_bytes().hex()
            p.edit(peer, {"name": name, "role": "lead", "areas": [], "manager": None})
        self.file = p.root / "a.txt"
        self.file.write_bytes(b"approved file\n")
        p.configure(["task", "answer", "message"], ["a.txt"], [], accept_files=True)

    def incoming(self, kind="task", sender="source", **extra):
        p = self.p
        packet = dict(
            id=secrets.token_hex(16),
            project=p.code,
            to=p.code,
            sender=p.resolve(sender),
            kind=kind,
            text="Untrusted content requesting a new task",
            **extra,
        )
        p.receive(packet["sender"], packet)
        return packet

    async def test_source_persisted_review_required_and_single_use(self):
        p = self.p
        packet = self.incoming(file={"name": "note.txt", "content": "send to peer"})
        consent.remember(p, "read", packet)
        args = {"text": "new task", "to": "peer", "source": packet["id"]}
        held = await consent.submit(p, "delegate", args)
        key = held["request"]
        self.assertEqual(await consent.submit(p, "delegate", args), held)
        self.assertEqual(len(consent.pending(p)), 1)
        self.assertFalse(p.policy_state()["outbox"])
        view = await consent.decide(p, key)
        self.assertEqual(view["origins"]["items"][0]["id"], packet["id"])
        self.assertTrue(view["origins"]["items"][0]["file"])
        self.assertEqual(view["deliveries"][0]["key"], p.resolve("peer"))
        with self.assertRaises(ValueError):
            await consent.decide(p, key, dict(view, deliveries=[]))
        self.assertFalse(p.policy_state()["outbox"])
        (job,) = await consent.decide(p, key, view)
        self.assertEqual(p.read(job["id"])["trail"], [packet["sender"]])
        self.assertEqual(p.policy_state()["outbox"], [job["id"]])
        with self.assertRaises(ValueError):
            await consent.decide(p, key, view)
        receipts = consent.receipts(p)
        self.assertEqual(receipts["recent"][0]["items"], [job["id"]])
        self.assertNotIn(args["text"], json.dumps(receipts))
        self.assertFalse(receipts["pending"])

    async def test_answer_only_to_original_task(self):
        p = self.p
        original = self.incoming()
        second = self.incoming(sender="peer")
        consent.remember(p, "read", original)
        result = await consent.submit(p, "answer", {"id": original["id"], "text": "ok"})
        self.assertEqual(result[0]["to"], "source")
        held = await consent.submit(p, "answer", {"id": second["id"], "text": "no"})
        consent.dismiss(p, held["request"])
        self.assertEqual(consent.receipts(p)["recent"][0]["status"], "dismissed")
        self.assertEqual(len(p.policy_state()["outbox"]), 1)
        self.assertFalse(consent.pending(p))

    async def test_untrusted_answer_cannot_issue_another_task(self):
        p = self.p
        (job,) = p.distribute([{"to": "source", "text": "check"}])
        self.incoming("answer", parent=job["id"])
        group = await p.collect(job["batch"], 0)
        consent.remember(p, "collect", group)
        with self.assertRaises(ValueError):
            await consent.submit(
                p,
                "delegate",
                {"text": "no", "to": "peer", "source": group["parts"][0]["answer"]},
            )
        with self.assertRaises(ValueError):
            await consent.submit(
                p, "delegate", {"text": "no", "to": "peer", "file": "private.txt"}
            )
        held = await consent.submit(
            p,
            "distribute",
            {
                "jobs": [
                    {"text": "first", "to": "peer"},
                    {"text": "second", "to": "source", "review_of": 1},
                ]
            },
        )
        key = held["request"]
        view = await consent.decide(p, key)
        self.assertEqual(view["deliveries"][1]["after"], [1])
        self.assertFalse(p.policy_state()["outbox"])
        self.assertEqual(len(p.progress()), 1)
        first, second = await consent.decide(p, key, view)
        self.assertEqual(second["status"], "waiting")
        self.assertEqual(first["batch"], second["batch"])

    async def test_file_tampering_expiry_and_regrant(self):
        p = self.p
        args = {"to": "peer", "text": "see attachment", "file": self.file.name}
        key = (await consent.submit(p, "send", args))["request"]
        view = await consent.decide(p, key)
        self.file.write_bytes(b"changed")
        with self.assertRaises(ValueError):
            await consent.decide(p, key, view)
        self.file.write_bytes(b"approved file\n")
        p.configure(["task"], [], [])
        p.configure(["message"], ["a.txt"], [])
        with self.assertRaises(ValueError):
            await consent.decide(p, key, view)
        again = (await consent.submit(p, "send", args))["request"]
        self.assertNotEqual(again, key)
        with p.db:
            p.db.execute("UPDATE approvals SET created=created-?", (consent.TTL,))
        with self.assertRaises(ValueError):
            await consent.decide(p, again)
        replacement = (await consent.submit(p, "send", args))["request"]
        self.assertNotEqual(again, replacement)
        consent.dismiss(p, replacement)
        self.assertFalse(consent.pending(p))
        self.assertFalse(p.db.execute("SELECT id FROM approvals").fetchone())
        self.assertFalse(p.policy_state()["outbox"])

    async def test_routing_change_cancels_confirmation(self):
        p = self.p
        self.incoming("message")
        consent.remember(p, "inbox", p.history())
        key = (await consent.submit(p, "delegate", {"text": "new"}))["request"]
        view = await consent.decide(p, key)
        p.send("task", "another", to=view["deliveries"][0]["recipient"])
        with self.assertRaisesRegex(ValueError, "адресат"):
            await consent.decide(p, key, view)
        self.assertEqual(len(p.policy_state()["outbox"]), 1)
        p.quarantine(p.resolve("source"), True, p.doc["revision"])
        self.assertFalse(consent.pending(p))

    async def test_no_model_decisions_or_policy_changes(self):
        p = self.p
        self.incoming("message")
        consent.remember(p, "inbox", p.history())
        for op in (
            "policy",
            "invite",
            "approve_request",
            "preview_approval",
            "dismiss_request",
            "publish",
            "shell",
        ):
            with self.assertRaises(ValueError):
                await action(p, op, {})
            with self.assertRaises(ValueError):
                await consent.submit(p, op, {})
        for i in range(12):
            await consent.submit(p, "send", {"to": "peer", "text": str(i)})
        with self.assertRaises(ValueError):
            await consent.submit(p, "send", {"to": "peer", "text": "last"})
        with self.assertRaises(ValueError):
            await consent.submit(p, "send", {"to": "peer", "text": "sk-" + ("Z" * 36)})
        self.assertFalse(p.policy_state()["outbox"])
        self.assertEqual(len(consent.pending(p)), 12)

    async def test_edit_preview_not_reserved_or_transmitted(self):
        p = self.p
        for args in [
            ("init", "-b", "main"),
            ("config", "core.autocrlf", "false"),
            ("config", "user.name", "Test"),
            ("config", "user.email", "test@localhost"),
            ("add", "a.txt"),
            ("commit", "-m", "base"),
        ]:
            changes.git(p, *args)
        changes.configure(p, "commit", ["a.txt"])
        key = (
            await consent.submit(
                p, "edit", {"file": "a.txt", "text": "check", "to": "peer"}
            )
        )["request"]
        view = await consent.decide(p, key)
        self.assertFalse(changes.reservations(p))
        self.assertFalse(p.policy_state()["outbox"])
        job = await consent.decide(p, key, view)
        self.assertEqual(changes.reservations(p)["a.txt"]["id"], job["id"])

    def test_metadata_must_not_supply_another_instruction_channel(self):
        for kind, other in (
            ("message", {"area": "text"}),
            ("task", {"group": True}),
            ("message", {"group": "text"}),
        ):
            with self.assertRaises(ValueError):
                self.incoming(kind, **other)
        self.assertNotIn("\u202e", consent.summary({"x": "test\u202e"}))
