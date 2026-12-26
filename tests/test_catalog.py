"""Local TUF mirrors and the application update approval boundary."""

import json
import unittest
from unittest.mock import patch

from codex_pair import __version__, catalog, maintenance, update
from test_update import OLD, UpdateFixture
from datetime import datetime, timedelta, timezone

from securesystemslib.signer import CryptoSigner
from tuf.api.metadata import MetaFile, Metadata, Root, Snapshot, TargetFile, Targets, Timestamp


class Repository:
    """Synthetic offline TUF repository. All signing keys are ephemeral."""

    def __init__(self, path):
        self.path = path
        self.metadata = path / "metadata"
        self.targets = path / "targets"
        self.metadata.mkdir(parents=True)
        self.targets.mkdir()
        self.expiry = datetime.now(timezone.utc) + timedelta(days=1)
        self.keys = {role: CryptoSigner.generate_ed25519()
                     for role in ("root", "targets", "snapshot", "timestamp")}
        self.bootstrap = self.root(1)

    def root(self, version, previous=None):
        data = Metadata(Root(version=version, expires=self.expiry))
        for role, key in self.keys.items():
            data.signed.add_key(key.public_key, role)
        data.sign(self.keys["root"])
        if previous is not None:
            data.sign(previous, append=True)
        raw = data.to_bytes()
        (self.metadata / f"{version}.root.json").write_bytes(raw)
        return raw

    def rotate(self, version, *, trusted=True):
        old = self.keys["root"]
        self.keys["root"] = CryptoSigner.generate_ed25519()
        return self.root(version, old if trusted else None)

    def release(self, name, content, version=1, *, expired=None):
        def sign(role, payload):
            data = Metadata(payload)
            if role == expired:
                data.signed.expires = self.expiry - timedelta(days=2)
            data.sign(self.keys[role])
            raw = data.to_bytes()
            filename = "timestamp.json" if role == "timestamp" else f"{version}.{role}.json"
            (self.metadata / filename).write_bytes(raw)
            return MetaFile.from_data(version, raw, ["sha256"])

        info = TargetFile.from_data(name, content, ["sha256"])
        path = self.targets / f"{info.hashes['sha256']}.{name}"
        path.write_bytes(content)
        targets = sign("targets", Targets(version=version, expires=self.expiry, targets={name: info}))
        snapshot = sign("snapshot", Snapshot(version=version, expires=self.expiry,
                                             meta={"targets.json": targets}))
        sign("timestamp", Timestamp(version=version, expires=self.expiry, snapshot_meta=snapshot))
        return path


class Catalog(UpdateFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        # Windows creates its local wakeup socket when unittest builds the loop.
        # Block every connect made by the catalog, including loopback, after that.
        self.offline = self.enterContext(patch("socket.socket.connect", side_effect=AssertionError))
        self.probe = self.enterContext(patch.object(update, "probe"))
        self.repo = Repository(self.home / "mirror")
        self.trust = self.base / catalog.ROOT
        self.trust.write_bytes(self.repo.bootstrap)
        self.name = f"from-{OLD}.update"
        self.data = self.package.read_bytes()
        self.target = self.repo.release(self.name, self.data)

    def tearDown(self):
        self.offline.assert_not_called()
        self.assertFalse((self.base / "maintenance/stop").exists())
        self.assertFalse((self.base / "pending-install").exists())

    def apply(self, confirm=lambda: False, **kwargs):
        return catalog.install(self.base, self.repo.path, OLD, confirm, **kwargs)

    def reject(self, match=None):
        with patch.object(maintenance, "shutdown") as stop, self.assertRaisesRegex(ValueError, match or "."):
            self.apply(lambda: self.fail("Invalid catalog reached confirmation"))
        stop.assert_not_called()
        self.assertEqual(json.loads(self.manifest.read_bytes())["version"], OLD)

    def test_preview_cancel_retry_and_apply_using_separate_publisher(self):
        seen = []
        self.assertFalse(self.apply(preview=lambda *args: seen.append(args)))
        self.assertEqual(seen, [(OLD, __version__, [], [])])
        self.assertEqual(json.loads(self.manifest.read_bytes())["version"], OLD)
        self.assertTrue(self.apply(lambda: True))
        self.assertEqual(json.loads(self.manifest.read_bytes())["version"], __version__)
        self.assertTrue((self.plugin / "src/codex_pair/catalog.py").is_file())
        self.assertEqual(len(list(self.base.glob("previous-*/codex-pair"))), 1)

    def test_mirror_must_never_bootstrap_trust_or_bypass_package_signature(self):
        self.trust.unlink()
        self.reject("catalog-root")
        self.trust.write_bytes(self.repo.bootstrap)
        self.repo.release(self.name, b"X" * 64 + self.data[64:], 2)
        self.reject("подпись издателя")
        self.probe.assert_not_called()

    def test_expired_or_replayed_metadata(self):
        for version, role in enumerate(("timestamp", "snapshot", "targets"), 2):
            with self.subTest(role=role):
                self.repo.release(self.name, self.data, version, expired=role)
                self.reject("метаданные")
        self.repo.release(self.name, self.data, 5)
        self.assertFalse(self.apply())
        self.repo.release(self.name, self.data, 4)
        self.reject("метаданные")

    def test_trusted_rotation_survives_restart_untrusted_rotation_fails(self):
        self.assertFalse(self.apply())
        self.repo.rotate(2)
        self.assertFalse(self.apply())
        (self.repo.metadata / "2.root.json").unlink()
        self.assertFalse(self.apply())
        self.repo.rotate(3, trusted=False)
        self.reject("метаданные")

    def test_wrong_version_size_and_corrupted_target(self):
        # A fixed byte can already be the first byte of this generated fixture.
        self.target.write_bytes(bytes([self.data[0] ^ 1]) + self.data[1:])
        self.reject("повреждён")
        self.target.write_bytes(self.data[:-8])
        self.reject("повреждён")
        self.repo.release("from-0.1.0.update", self.data, 2)
        self.reject("нет обновления")
        self.repo.release(self.name, self.data, 3)
        with patch.object(update, "LIMIT", len(self.data) - 1):
            self.reject("размер")
        self.probe.assert_not_called()

    def test_failed_transfer_is_discarded_and_retry_works(self):
        original = catalog.LocalMirror._fetch
        def fail(mirror, url):
            if "/targets/" not in url:
                return original(mirror, url)
            def interrupted():
                yield self.data[:500]
                raise catalog.exceptions.DownloadError("test")
            return interrupted()
        with patch.object(catalog.LocalMirror, "_fetch", fail):
            self.reject("не полностью")
        self.assertEqual(list(self.base.rglob("app.update")), [self.package])
        self.assertFalse(self.apply())

    def test_revalidate_trust_and_selection_before_stopping(self):
        def replace_trust():
            self.trust.write_bytes(b"{}")
            return True

        def replace_catalog():
            self.repo.release(self.name, self.data + b"changed", 2)
            return True

        with patch.object(maintenance, "shutdown") as stop:
            with self.assertRaisesRegex(ValueError, "Корень доверия"):
                self.apply(replace_trust)
            self.trust.write_bytes(self.repo.bootstrap)
            with self.assertRaisesRegex(ValueError, "Каталог изменился"):
                self.apply(replace_catalog)
            stop.assert_not_called()

    def test_only_local_regular_files_in_known_folders(self):
        mirror = catalog.LocalMirror(self.repo.path, self.name)
        for bad in ("https://example.invalid/metadata/timestamp.json", catalog.ORIGIN + "metadata/../x",
                    catalog.ORIGIN + "targets/%2e%2e/test", catalog.ORIGIN + "metadata/untrusted.json"):
            with self.subTest(url=bad), self.assertRaises(catalog.exceptions.DownloadError):
                list(mirror.fetch(bad))
        self.target.unlink()
        self.target.hardlink_to(self.package)
        self.reject("повреждён")
        self.probe.assert_not_called()

    def test_metadata_cache_serializes_refresh_until_confirmation(self):
        def reenter():
            with self.assertRaisesRegex(ValueError, "уже проверяется"):
                self.apply()
            return False

        self.assertFalse(self.apply(reenter))
        self.assertFalse(self.apply())

    async def test_graphical_catalog_does_not_open_file_or_install_without_approval(self):
        with (
            patch.object(maintenance, "BASE", self.base),
            patch.object(maintenance, "PLUGIN", self.plugin),
            patch.object(update, "__version__", OLD),
            patch.object(update, "__file__", str(self.plugin / "src/codex_pair/update.py")),
            patch("tkinter.Tk"),
            patch("tkinter.filedialog.askdirectory", return_value=str(self.repo.path)) as folder,
            patch("tkinter.filedialog.askopenfilename", side_effect=AssertionError),
            patch("tkinter.messagebox.askyesnocancel", side_effect=[None, True]),
            patch("tkinter.messagebox.askyesno", return_value=False) as confirm,
            patch("tkinter.messagebox.showerror") as error,
        ):
            await update.window()
            folder.assert_not_called()
            await update.window()
            error.assert_not_called()
            confirm.assert_called_once()
            self.assertEqual(json.loads(self.manifest.read_bytes())["version"], OLD)
