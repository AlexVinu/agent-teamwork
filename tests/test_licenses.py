"""Regressions for distribution terms. All fixtures are local and synthetic."""

import hashlib
import io
import os
import re
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
AUDIT = runpy.run_path(str(ROOT / "scripts/license_audit.py"))
BUNDLE = runpy.run_path(str(ROOT / "scripts/bundle.py"))
with patch.object(sys, "path", sys.path.copy()):
    PACKAGE = runpy.run_path(str(ROOT / "scripts/package.py"))


class Licenses(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name).resolve()
        self.lock = (ROOT / "requirements.txt").read_text(encoding="utf-8")
        self.notes = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
        self.mit = (ROOT / "LICENSE").read_text(encoding="utf-8")

    def test_pins_and_notice_changes_must_be_reviewed_together(self):
        self.assertEqual(AUDIT["check_review"](ROOT), self.lock)
        for args in (
            (self.lock + "unknown==1\n", self.notes, self.mit),
            (self.lock, self.notes + "unexpected", self.mit),
            (self.lock, self.notes, "changed"),
            (self.lock + self.lock, self.notes, self.mit),
        ):
            with self.assertRaises(ValueError):
                AUDIT["verify_review"](*args)
        names = re.findall(r"^([\w.-]+)==([^\s]+)", self.lock, re.M)
        for name, version in names:
            self.assertIn(f"{name} {version}", self.notes)
        for target in set(AUDIT["TARGETS"].values()):
            AUDIT["pinned"](self.lock, "python-layout-" + target)
            AUDIT["pinned"](self.lock, "python-notices-" + target)
        for name in PACKAGE["SOURCES"]:
            AUDIT["pinned"](self.lock, name)
        self.assertIn("fuse-3.15.0.tar.xz", PACKAGE["SOURCES"])
        self.assertIn("type2-runtime-20251108.tar.gz", PACKAGE["SOURCES"])

    def test_notice_only_changes_inside_transitive_package_fail_closed(self):
        path = self.folder / "transitive" / "_vendor" / "NOTICE.md"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"BSD-3-Clause")
        digest = AUDIT["layout_digest"](AUDIT["notice_entries"](self.folder))
        lock = f"# python-notices-test --hash=sha256:{digest}\n"
        AUDIT["check_runtime_notices"](self.folder, "test", lock)
        for text in (b"Unknown", b"Non-commercial use only", b""):
            path.write_bytes(text)
            with self.assertRaisesRegex(ValueError, "unreviewed"):
                AUDIT["check_runtime_notices"](self.folder, "test", lock)
        path.unlink()
        with self.assertRaisesRegex(ValueError, "Missing"):
            AUDIT["check_runtime_notices"](self.folder, "test", lock)

    def test_deny_unreviewed_runtime_files_and_preserve_build_input(self):
        for target in set(AUDIT["TARGETS"].values()):
            with self.subTest(target=target):
                source = self.folder / target
                source.mkdir()
                (source / "keep").write_bytes(b"file")
                removed = AUDIT["excluded"](target)
                for name in removed:
                    entry = source / name
                    entry.parent.mkdir(exist_ok=True, parents=True)
                    entry.write_bytes(b"must remain in original")
                digest = AUDIT["layout_digest"]([("keep", hashlib.sha256(b"file").digest())])
                lock = f"# python-layout-{target} --hash=sha256:{digest}\n"
                dest = source.with_suffix(".bundle")
                BUNDLE["copy_runtime"](source, dest, target, lock)
                self.assertEqual([p.name for p in dest.rglob("*") if p.is_file()], ["keep"])
                for name in removed:
                    self.assertTrue((source / name).is_file())
                AUDIT["check_exclusions"](dest, target)
                if removed:
                    with self.assertRaises(ValueError):
                        AUDIT["check_exclusions"](source, target)
                (dest / "unlisted.dll").write_bytes(b"unexpected")
                with self.assertRaisesRegex(ValueError, "Unreviewed"):
                    AUDIT["check_runtime"](dest, target, lock)

    def test_duplicate_and_missing_distributions_are_rejected(self):
        def dist(folder, name, version):
            path = self.folder / (folder + ".dist-info")
            path.mkdir()
            (path / "METADATA").write_text(f"Name: {name}\nVersion: {version}\n")
            return path

        def check():
            return AUDIT["check_packages"](self.folder, "aarch64-apple-darwin", "a-b==1\n")

        (dist("pip", "pip", "26.3.1") / "LICENSE").write_text("MIT")
        with self.assertRaisesRegex(ValueError, "Unreviewed"):
            check()
        entry = dist("a_b", "a.b", "1")
        with self.assertRaisesRegex(ValueError, "Missing license"):
            check()
        (entry / "LICENCE.md").write_text("Apache")
        self.assertEqual(check()["a-b"], "1")
        (dist("duplicate", "A-B", "1") / "LICENSE").write_text("MIT")
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            check()

    def test_development_packages_without_metadata_stay_out_of_each_runtime(self):
        for name in ("hypothesis", "_hypothesis_globals.py", "SortedContainers", "hypothesis-6.dist-info"):
            stray = self.folder / name
            stray.mkdir()
            for target in set(AUDIT["TARGETS"].values()):
                with self.subTest(target=target, name=name), self.assertRaisesRegex(ValueError, "Development-only"):
                    AUDIT["check_packages"](self.folder, target, "")
            stray.rmdir()

    def test_packaging_refuses_substituted_or_missing_sources(self):
        name = "test-archive"
        dest = self.folder / name
        lock = f"# {name} --hash=sha256:{hashlib.sha256(b'expected').hexdigest()}\n"
        url = "https://example.invalid/test"
        response = io.BytesIO(b"substitution")
        response.geturl = lambda: url
        with patch("urllib.request.urlopen", return_value=response):
            with self.assertRaisesRegex(ValueError, "Checksum mismatch"):
                PACKAGE["fetch_pinned"](lock, name, url, dest)
        self.assertFalse(dest.exists())
        with self.assertRaisesRegex(ValueError, "Missing"):
            PACKAGE["check_sources"](self.folder, self.lock)

    def test_installed_text_must_be_identical(self):
        (self.folder / "LICENSE").write_bytes((ROOT / "LICENSE").read_bytes())
        with self.assertRaises(ValueError):
            AUDIT["check_installed"](ROOT, self.folder)
        target = self.folder / "THIRD_PARTY_NOTICES.md"
        target.write_bytes((ROOT / target.name).read_bytes())
        AUDIT["check_installed"](ROOT, self.folder)
        target.write_text("changed")
        with self.assertRaises(ValueError):
            AUDIT["check_installed"](ROOT, self.folder)

    def test_windows_checkout_matches_signed_notices_byte_for_byte(self):
        names = ("LICENSE", "THIRD_PARTY_NOTICES.md")
        for name in (*names, ".gitattributes"):
            (self.folder / name).write_bytes((ROOT / name).read_bytes())
        (self.folder / "control.txt").write_bytes(b"fixture\n")

        def git(*args):
            subprocess.run(
                ["git", "-c", "core.autocrlf=true", "-c", "core.hooksPath=" + os.devnull, *args],
                cwd=self.folder, check=True, stderr=subprocess.PIPE, timeout=15,
                env=dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                         GIT_ATTR_NOSYSTEM="1"),
            )

        git("init", "--quiet", "--template=")
        git("add", "--all")
        git("checkout-index", "--all", "--prefix=checkout/")
        checkout = self.folder / "checkout"
        self.assertEqual((checkout / "control.txt").read_bytes(), b"fixture\r\n")
        installed = self.folder / "installed"
        installed.mkdir()
        for name in names:
            (installed / name).write_bytes((checkout / name).read_text(encoding="utf-8").encode())
        AUDIT["check_installed"](checkout, installed)
        changed = installed / "LICENSE"
        changed.write_bytes(changed.read_bytes().replace(b"\n", b"\r\n"))
        with self.assertRaisesRegex(ValueError, "altered notice"):
            AUDIT["check_installed"](checkout, installed)

    def test_bad_installer_input_stops_before_changing_profile(self):
        install = runpy.run_path(str(ROOT / "scripts/install.py"), run_name="test")["install"]
        base = self.folder / "profile"
        (self.folder / "scripts").mkdir()
        for name in ("scripts/license_audit.py", "LICENSE", "THIRD_PARTY_NOTICES.md", "requirements.txt"):
            (self.folder / name).write_bytes((ROOT / name).read_bytes())
        settings = {"base": base, "root": self.folder, "bundled": True,
                    "preflight": lambda: None, "system": "Darwin", "arch": "arm64"}
        with patch.dict(install.__globals__, settings), patch("subprocess.run") as invoke:
            with self.assertRaisesRegex(ValueError, "third-party notices"):
                install([])
            self.assertFalse(base.exists())
            invoke.assert_not_called()
