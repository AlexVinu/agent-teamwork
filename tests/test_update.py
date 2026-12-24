import json
import runpy
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from codex_pair import __version__, maintenance, update
from codex_pair.native import worker_lock
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]
BUILD = runpy.run_path(str(ROOT / "scripts/sign_update.py"))["build"]
OLD = "0.8.1"


class Update(unittest.TestCase):
    def test_signed_lock_covers_native_modules_on_intel_as_well_as_wheels(self):
        pins = BUILD.__globals__["runtime_pins"]((ROOT / "requirements.txt").read_text())
        for package in ("iroh", "caio", "cryptography"):
            self.assertIn(package+"=="+update.metadata.version(package), pins)
            with self.assertRaisesRegex(ValueError, "обязательные"):
                update.check_runtime([pin for pin in pins if not pin.startswith(package+"==")])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.plugin = self.base / "market/plugins/codex-pair"
        (self.plugin / ".codex-plugin").mkdir(parents=True)
        self.manifest = self.plugin / ".codex-plugin/plugin.json"
        self.manifest.write_text(json.dumps({"version": OLD}))
        self.config = json.dumps(
            {
                "mcpServers": {
                    "codex_pair": {
                        "command": sys.executable,
                        "args": [
                            str(self.plugin / "main.py"),
                            "--provider",
                            "codex",
                            "mcp",
                        ],
                    }
                }
            }
        )
        (self.plugin / ".mcp.json").write_text(self.config, encoding="utf-8")
        self.key = Ed25519PrivateKey.generate()
        self.public = self.key.public_key().public_bytes_raw()
        (self.base / "publisher.pub").write_bytes(self.public)
        self.package = self.base / "app.update"
        source = ROOT / "plugins/codex-pair"
        self.files = {
            p.relative_to(source).as_posix(): p.read_text(encoding="utf-8")
            for p in source.rglob("*")
            if p.is_file()
            and p.suffix in (".py", ".md", ".html", ".js", ".css", ".svg", ".json")
            and p.name != ".mcp.json"
        }
        self.package.write_bytes(BUILD(self.files, OLD, self.key))

    def test_windowed_launcher_uses_only_sibling_console_interpreter(self):
        exe = self.base / "python.exe"
        gui = self.base / "pythonw.exe"
        self.assertEqual(update.console_python(gui, windows=True), exe)
        self.assertEqual(update.console_python(gui, windows=False), gui)
        self.assertEqual(update.console_python(exe, windows=True), exe)

    def test_preflight(self):
        with self.assertRaises(ValueError):
            update.verify(self.package, self.public, __version__)
        with self.assertRaises(ValueError):
            update.stage(self.base, {"../escape": "x"})
        self.package.write_bytes(self.package.read_bytes() + b"x")
        with self.assertRaisesRegex(ValueError, "подпись"):
            update.install(self.base, self.package, OLD, self.fail)
        self.assertFalse((self.base / "maintenance").exists())

    def test_notices_must_be_signed_complete_and_limited_to_two_files(self):
        for notices in (
            {},
            {"LICENSE": "MIT", "THIRD_PARTY_NOTICES.md": " "},
            {"LICENSE": "MIT", "THIRD_PARTY_NOTICES.md": "text", "../extra": "x"},
        ):
            with self.subTest(notices=notices):
                self.package.write_bytes(BUILD(self.files, OLD, self.key, notices=notices))
                with self.assertRaisesRegex(ValueError, "уведомления"):
                    update.verify(self.package, self.public, OLD)
        with self.assertRaises(ValueError):
            update.stage(self.base, {"THIRD_PARTY_NOTICES.md.txt": "x"})
        self.package.write_bytes(BUILD(dict(self.files, LICENSE="second"), OLD, self.key))
        with self.assertRaisesRegex(ValueError, "уведомления"):
            update.verify(self.package, self.public, OLD)

    def test_dependency_mismatch_before_shutdown(self):
        changed = (ROOT / "requirements.txt").read_text(encoding="utf-8")
        changed = changed.replace("fastmcp==" + update.metadata.version("fastmcp"), "fastmcp==0.0.1")
        self.package.write_bytes(BUILD(self.files, OLD, self.key, lock=changed))
        with (
            patch.object(maintenance, "shutdown") as stop,
            self.assertRaisesRegex(ValueError, "fastmcp"),
        ):
            update.install(self.base, self.package, OLD, self.fail)
        stop.assert_not_called()

    def test_tampering_after_preview_never_stops_workers(self):
        for kind in ("key", "descriptor", "candidate"):

            def confirm(kind=kind):
                if kind == "key":
                    (self.base / "publisher.pub").write_bytes(bytes(32))
                elif kind == "descriptor":
                    (self.plugin / ".mcp.json").write_text(self.config + " ")
                else:
                    next(self.base.glob("*/candidate/main.py")).write_text("changed")
                return True

            (self.base / "publisher.pub").write_bytes(self.public)
            (self.plugin / ".mcp.json").write_text(self.config)
            with (
                self.subTest(kind=kind),
                patch.object(update, "probe"),
                patch.object(maintenance, "shutdown") as stop,
                self.assertRaises(ValueError),
            ):
                update.install(self.base, self.package, OLD, confirm)
            stop.assert_not_called()
            self.assertEqual(json.loads(self.manifest.read_bytes())["version"], OLD)

    def test_client_command_options_checked(self):
        for key in ("env", "args"):
            config = json.loads(self.config)
            server = config["mcpServers"]["codex_pair"]
            if key == "args":
                server[key].insert(0, "-c")
            else:
                server[key] = {"PYTHONPATH": "untrusted"}
            (self.plugin / ".mcp.json").write_text(json.dumps(config))
            with self.assertRaisesRegex(ValueError, "codex"):
                update.check_clients(self.base)

    def test_upgrade(self):
        data = self.base / "agents.sqlite"
        data.write_bytes(b"untouched")
        preview = []
        self.assertFalse(
            update.install(
                self.base,
                self.package,
                OLD,
                lambda: False,
                preview=lambda *args: preview.append(args),
            )
        )
        self.assertEqual(preview, [(OLD, __version__, [], [])])
        self.assertEqual(json.loads(self.manifest.read_bytes())["version"], OLD)
        self.assertTrue(update.install(self.base, self.package, OLD, lambda: True))
        self.assertEqual(json.loads(self.manifest.read_bytes())["version"], __version__)
        for name in ("LICENSE", "THIRD_PARTY_NOTICES.md"):
            self.assertEqual((self.plugin / name).read_text(encoding="utf-8"),
                             (ROOT / name).read_text(encoding="utf-8"))
        self.assertEqual(
            (self.plugin / ".mcp.json").read_text(encoding="utf-8"), self.config
        )
        self.assertEqual(data.read_bytes(), b"untouched")
        self.assertFalse((self.base / "maintenance/stop").exists())

    def test_wrong_registration(self):
        (self.plugin / ".mcp.json").write_text(
            self.config.replace("main.py", "wrong.py")
        )
        with self.assertRaisesRegex(ValueError, "codex"):
            update.check_clients(self.base)

    def test_rollback(self):
        (self.plugin / "LICENSE").write_text("previous")
        (self.plugin / "THIRD_PARTY_NOTICES.md").write_text("previous notices")
        with (
            patch.object(update, "probe", side_effect=[None, RuntimeError]),
            self.assertRaises(RuntimeError),
        ):
            update.install(self.base, self.package, OLD, lambda: True)
        self.assertEqual(json.loads(self.manifest.read_bytes())["version"], OLD)
        self.assertEqual((self.plugin / "LICENSE").read_text(), "previous")
        self.assertEqual((self.plugin / "THIRD_PARTY_NOTICES.md").read_text(), "previous notices")
        self.assertEqual(
            (self.plugin / ".mcp.json").read_text(encoding="utf-8"), self.config
        )
        self.assertFalse((self.base / "maintenance/stop").exists())

    def test_shutdown_timeout_and_reconnect(self):
        folder = self.base / "maintenance/run-123"
        folder.mkdir(parents=True)
        with (
            maintenance.gate(self.base),
            worker_lock(folder),
            self.assertRaises(TimeoutError),
            maintenance.shutdown(self.base, 0),
        ):
            self.fail()
        with (
            maintenance.gate(self.base),
            maintenance.shutdown(self.base),
            self.assertRaises(ValueError),
            maintenance.gate(self.base),
        ):
            self.fail()
        self.assertFalse((self.base / "maintenance/stop").exists())

    def test_cooperative_stop(self):
        update.install(self.base, self.package, OLD, lambda: True)
        script = """
import asyncio, sys
from pathlib import Path
base = Path(sys.argv[1])
plugin = base / "market/plugins/codex-pair"
sys.path.insert(0, str(plugin / "src"))
from codex_pair import maintenance
maintenance.BASE = base
maintenance.PLUGIN = plugin
with maintenance.session("run"):
    import os
    (base / "child.pid").write_text(str(os.getpid()))
    try:
        asyncio.run(maintenance.watch())
    except maintenance.StopRequested:
        assert maintenance.stopping()
"""
        with subprocess.Popen([sys.executable, "-IB", "-c", script, self.base]) as proc:
            try:
                # The Windows venv launcher spawns a separate interpreter.
                pid_file = self.base / "child.pid"
                for _ in range(200):
                    if pid_file.exists() and pid_file.read_text().isdigit():
                        break
                    time.sleep(0.05)
                child = int(pid_file.read_text())
                with maintenance.gate(self.base):
                    self.assertEqual(
                        maintenance.sessions(self.base), [f"run-{child}"]
                    )
                    with maintenance.shutdown(self.base, 5):
                        self.assertEqual(proc.wait(timeout=3), 0)
            finally:
                if proc.poll() is None:
                    proc.kill()

    def test_interruption_between_renames(self):
        from codex_pair.native import recover

        (self.plugin / "main.py").write_text("previous")
        with maintenance.gate(self.base):
            marker = self.base / "maintenance/stop"
            for partial in (False, True):
                marker.touch()
                self.plugin.rename(self.base / "pending-plugin")
                if partial:
                    self.plugin.mkdir()
                    (self.plugin / "main.py").write_text("unverified")
                recover(self.base)
                self.assertFalse(marker.exists())
                self.assertEqual((self.plugin / "main.py").read_text(), "previous")
                recover(self.base)
