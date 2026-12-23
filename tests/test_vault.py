import hashlib
import json
import os
import secrets
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import iroh
from codex_pair import account, invites, vault
from codex_pair.agents import Agent, binding
from codex_pair.membership import encode, private_file
from codex_pair.store import Project
from fake_vault import use_test_vault


class VaultTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = use_test_vault(self)
        base = self.enterContext(tempfile.TemporaryDirectory())
        self.base = Path(base)
        self.root = self.base / "repo"
        self.root.mkdir()
        self.state = self.base / "state"
        self.enterContext(patch.object(account, "identity", self.identity))

    async def identity(self, key):
        return hashlib.sha256(key).hexdigest()

    def project(self):
        project = Project(self.root, self.state)
        self.addCleanup(lambda: project.db and project.db.close())
        return project

    async def legacy(self):
        raw = iroh.SecretKey.generate().to_bytes()
        self.state.mkdir(mode=0o700)
        private_file(
            self.state / "profile.json",
            encode(
                {
                    "secret": raw.hex(),
                    "account": await self.identity(raw),
                }
            ),
        )
        return raw

    async def test_sqlite_sidecars_are_checked_for_each_database(self):
        project = self.project()
        await project.create("owner")
        project.db.close()
        other = self.root / "unrelated"
        other.write_bytes(b"untouched")
        for suffix in ("-wal", "-journal", "-shm"):
            for name in ("team.sqlite", "agents.sqlite"):
                with self.subTest(name=name, suffix=suffix):
                    link = self.state / (name + suffix)
                    os.link(other, link)
                    with self.assertRaisesRegex(ValueError, "Небезопасный"):
                        if name == "team.sqlite":
                            await self.project().verify()
                        else:
                            vault.device_key(self.state)
                    link.unlink()
                    self.assertEqual(other.read_bytes(), b"untouched")
        await self.project().verify()

    async def test_project_reference_only_and_loss_is_not_reset(self):
        p = self.project()
        await p.create("owner")
        raw = p.key.to_bytes()
        self.assertNotIn("secret", p.profile)
        self.assertEqual(p.profile, json.loads(p.config.read_bytes()))
        self.assertNotIn(raw.hex(), p.config.read_text())
        self.assertEqual(vault.profile_key(p.profile), raw)
        with self.assertRaises(ValueError):
            await self.project().create()
        self.assertEqual(len(self.store.items), 1)
        self.store.items.clear()
        with self.assertRaises(ValueError):
            await self.project().verify()
        self.assertEqual(self.store.items, {})

    async def test_legacy_reopen_and_migration_checks_account(self):
        raw = await self.legacy()
        p = self.project()
        original = p.config.read_bytes()
        with (
            patch.object(account, "identity", AsyncMock(return_value="other")),
            self.assertRaises(ValueError),
        ):
            await p.verify()
        self.assertEqual(original, p.config.read_bytes())
        self.assertFalse(self.store.items)
        await p.verify()
        self.assertEqual(p.key.to_bytes(), raw)
        self.assertNotIn(raw.hex(), p.config.read_text())
        second = self.project()
        await second.verify()
        self.assertEqual(second.code, p.code)
        self.assertEqual(len(self.store.items), 1)

    async def test_locked_or_faulty_backend_preserves_legacy_profile(self):
        raw = await self.legacy()
        p = self.project()
        original = p.config.read_bytes()
        for failure in (
            patch.object(
                self.store, "set_password", side_effect=RuntimeError(raw.hex())
            ),
            patch.object(self.store, "get_password", side_effect=[None, "0" * 64]),
            patch.object(Path, "replace", side_effect=PermissionError()),
        ):
            with failure, self.assertRaises((ValueError, PermissionError)) as caught:
                await p.verify()
            self.assertNotIn(raw.hex(), str(caught.exception))
            self.assertEqual(p.config.read_bytes(), original)
            self.assertFalse(self.store.items)

    async def test_no_plaintext_fallback(self):
        p = self.project()
        with (
            patch.object(vault, "backend", side_effect=ImportError()),
            self.assertRaises(ValueError),
        ):
            await p.create("owner")
        self.assertFalse(p.config.exists())
        self.assertFalse((p.state / "team.sqlite").exists())

    async def test_device_migration_preserves_account_directory(self):
        path = self.base / "agents.sqlite"
        salt = secrets.token_bytes(32)
        db = sqlite3.connect(path)
        with db:
            db.execute("CREATE TABLE device(id INTEGER PRIMARY KEY,salt BLOB)")
            db.execute("INSERT INTO device VALUES(1,?)", (salt,))
        db.close()
        with (
            patch.object(self.store, "set_password", side_effect=RuntimeError()),
            self.assertRaises(ValueError),
        ):
            Agent("codex", "local", self.base)
        first = Agent("codex", "local", self.base)
        self.assertEqual(first.id, binding("codex", "local", salt))
        self.assertEqual(first.id, Agent("codex", "local", self.base).id)
        self.assertNotIn(salt, path.read_bytes())
        self.assertEqual(len(self.store.items), 1)

    async def test_invite_sealed_and_metadata_authenticated(self):
        p = self.project()
        await p.create("owner")
        old = secrets.token_hex(24)
        with p.db:
            p.save(
                invites.ACTIVE,
                {"token": old, "revision": 1, "expires": int(time.time()) + 600},
            )
        reopened = self.project()
        await reopened.verify()
        self.assertIn(old, invites.link(reopened))
        self.assertNotIn(old.encode(), (p.state / "team.sqlite").read_bytes())
        url = invites.issue(p, 5)
        token = url.split("/")[-2]
        self.assertNotIn(token.encode(), (p.state / "team.sqlite").read_bytes())
        self.assertEqual(url, invites.link(reopened))
        data = p.get(invites.ACTIVE)
        with p.db:
            p.save(invites.ACTIVE, dict(data, expires=data["expires"] + 20))
        with self.assertRaises(ValueError):
            invites.link(reopened)


class NativeSelection(unittest.TestCase):
    def test_no_configurable_fallback(self):
        with (
            patch.dict(os.environ, KEYRING_PROPERTY_any="untrusted"),
            self.assertRaises(ValueError),
        ):
            vault.backend()

    def test_native_backend_without_reading_credentials(self):
        import sys

        expected = {"darwin": "macOS", "win32": "Windows", "linux": "SecretService"}
        self.assertEqual(
            type(vault.backend()).__module__,
            "keyring.backends." + expected[sys.platform],
        )


    @unittest.skipUnless(
        os.environ.get("TEAMWORK_CI_KEYRING_TEST") == "1"
        and os.environ.get("GITHUB_ACTIONS") == "true",
        "Disposable native runner only",
    )
    def test_native_roundtrip_in_ci(self):
        value = secrets.token_bytes(32)
        with vault.new_key("project", value) as ref:
            pass
        try:
            self.assertEqual(value, vault.read("project", ref))
        finally:
            vault.access("delete_password", "project", ref)
        self.assertIsNone(vault.access("get_password", "project", ref))
