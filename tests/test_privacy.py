import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import iroh
from codex_pair import account, changes, invites
from codex_pair.files import safe_name
from codex_pair.privacy import safe_error, secret_check
from codex_pair.store import Project
from codex_pair.tools import action
from fake_vault import use_test_vault


class Privacy(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        use_test_vault(self)
        self.enterContext(
            patch.object(account, "identity", AsyncMock(return_value="local"))
        )
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.p = Project(root, root / "state")
        await self.p.create("owner")
        self.addCleanup(self.p.db.close)
        self.other = iroh.SecretKey.generate().public().to_bytes().hex()
        self.p.edit(
            self.other,
            {"name": "peer", "role": "worker", "areas": [], "manager": self.p.code},
        )

    def test_disallow_key_files(self):
        for name in (
            "profile.json",
            "test.pfx",
            "ssh/id_ecdsa",
            "agent.kdbx",
            "db.jks",
            "api_key.txt",
        ):
            with self.assertRaises(ValueError, msg=name):
                safe_name(name)

    def test_unrelated_secrets_absent_from_child_processes(self):
        with (
            patch.dict(
                os.environ,
                {
                    "API_KEY": "example",
                    "GITHUB_TOKEN": "example",
                    "CLOUD_SECRET": "example",
                    "GIT_CONFIG_COUNT": "2",
                },
            ),
            patch("codex_pair.git_process.run") as run,
        ):
            run.return_value.returncode = 0
            changes.git(self.p, "status")
            for env in (account.child_env(), run.call_args.kwargs["env"]):
                for key in (
                    "API_KEY",
                    "GITHUB_TOKEN",
                    "CLOUD_SECRET",
                    "GIT_CONFIG_COUNT",
                ):
                    self.assertNotIn(key, env)

    def test_credentials_hidden_from_diagnostics_and_ai_inputs(self):
        marker = "A" * 36
        for data in (
            "refresh_token=" + marker,
            "OPENAI_API_KEY = " + marker,
            json.dumps({"client_secret": marker}),
            "npm_" + marker,
            "glpat-" + marker,
            "Bearer%20" + marker,
            "sk-\u200b" + marker,
            "teamwork://invite/" + marker,
            "http://127.0.0.1:7777/#" + marker,
            "Basic " + marker,
            "Bearer+" + marker,
            "Bearer%2520" + marker,
            r"\u0073k-" + marker,
            r"sk\x2d" + marker,
            r"teamwork:\/\/request\/" + marker,
            "%2573k-%E2%81%A0" + marker,
            "s\u202ek-" + marker,
        ):
            with self.assertRaises(ValueError):
                secret_check(data)
            self.assertNotIn(marker, safe_error(ValueError("." * 230 + data)))
            with self.assertRaises(ValueError):
                account.prompt_for({"text": data})
            with self.assertRaises(ValueError):
                self.p.send("task", data, to="peer")
        self.assertEqual(self.p.history(), [])

    def test_detached_invitation_tokens_are_not_messages_or_diagnostics(self):
        invitation = invites.issue(self.p, 1)
        token = invitation.split("/")[-2]
        self.assertEqual(len(token), 48)
        for value in (token, token.upper(), json.dumps({"payload": token})):
            with self.assertRaises(ValueError):
                self.p.send("message", value, to="peer")
            with self.assertRaises(ValueError):
                account.prompt_for({"text": value})
            self.assertNotIn(token.lower(), safe_error(ValueError(value)).lower())
        self.assertFalse(self.p.history())
        self.assertEqual(invites.link(self.p), invitation)
        for value in (self.other, self.p.code, token[:32], "a" * 40, "b" * 64):
            secret_check(value)

    def test_incoming_webhooks_are_credentials_even_in_patches(self):
        dummy = "X" * 30
        for path in ["hooks.slack.com/services/TEAM/APP/",
                     "hooks.slack-gov.com/services/TEAM/APP/",
                     "discord.com/api/v10/webhooks/123456/",
                     "canary.discordapp.com/api/webhooks/123456/"]:
            raw = "+callback = https://" + path + dummy
            for value in (raw, raw.replace("/", "%2F"), raw.replace("/", "\\/")):
                with self.assertRaises(ValueError):
                    secret_check(value)
                self.assertNotIn(dummy, safe_error(ValueError(value)))
        secret_check("https://hooks.slack.com/services/")

    async def test_exact_key_encodings_and_safe_public_id(self):
        raw = self.p.key.to_bytes()
        for value in (
            raw.hex().upper(),
            base64.b64encode(raw).decode(),
            base64.urlsafe_b64encode(raw).decode(),
            r"\u" + f"{ord(raw.hex()[0]):04x}" + raw.hex()[1:],
            raw.hex()[:24] + "\u2066" + raw.hex()[24:],
        ):
            with self.assertRaises(ValueError):
                self.p.send("message", value, to="peer")
        self.p.send("message", self.p.code, to="peer")
        self.assertEqual(self.p.history()[0]["text"], self.p.code)

    async def test_old_sensitive_packet_never_previewed_or_opened(self):
        marker = "private content"
        with patch("codex_pair.store.secret_check"):
            item = self.p.send(
                "task", marker + " " * 600 + "token=" + "X" * 32, to="peer"
            )[0]
        for rows in (self.p.history(), self.p.timeline("task")):
            self.assertTrue(rows[0]["redacted"])
            self.assertNotIn(marker, str(rows))
        with self.assertRaises(ValueError):
            await action(self.p, "read", {"id": item["id"]})
        self.assertIsNone(self.p.prepare_delivery(self.other, item["id"]))

    async def test_revoke_applies_to_dashboard_and_cli(self):
        job = self.p.send("task", "original", to="peer")[0]
        self.p.configure(["task"], [], [], peers=[])
        self.assertTrue(self.p.history()[0]["redacted"])
        self.assertTrue(self.p.timeline("task")[0]["redacted"])
        with self.assertRaises(ValueError):
            await action(self.p, "read", {"id": job["id"]})
