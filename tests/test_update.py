import asyncio
import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from codex_pair import __version__, maintenance, update
from codex_pair.native import worker_lock
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]
BUILD = runpy.run_path(str(ROOT / "scripts/sign_update.py"))["build"]
OLD = "0.8.1"


class UpdateFixture:
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.base = self.home / ".local/share/codex-teamwork"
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


class Update(UpdateFixture, unittest.TestCase):
    def test_signed_lock_covers_native_modules_on_intel_as_well_as_wheels(self):
        pins = BUILD.__globals__["runtime_pins"]((ROOT / "requirements.txt").read_text())
        for package in ("iroh", "caio", "cryptography", "tuf", "securesystemslib", "urllib3"):
            self.assertIn(package+"=="+update.metadata.version(package), pins)
            with self.assertRaisesRegex(ValueError, "обязательные"):
                update.check_runtime([pin for pin in pins if not pin.startswith(package+"==")])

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
        for kind in ("key", "descriptor", "candidate", "package"):

            def confirm(kind=kind):
                if kind == "key":
                    (self.base / "publisher.pub").write_bytes(bytes(32))
                elif kind == "descriptor":
                    (self.plugin / ".mcp.json").write_text(self.config + " ")
                elif kind == "package":
                    self.package.write_bytes(self.package.read_bytes() + b"x")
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

    def install_fixture(self):
        copies = dict(self.files)
        del copies[".codex-plugin/plugin.json"]
        copies["src/codex_pair/__init__.py"] = f'__version__ = "{OLD}"\n'
        update.stage(self.plugin, copies)
        self.assertIn(OLD, subprocess.check_output(
            [sys.executable, "-IB", self.plugin / "main.py", "--version"], text=True
        ))

    def hosts(self):
        for provider in ("claude", "gemini"):
            path = update.host_manifest(self.base, provider)
            path.parent.mkdir(parents=True, exist_ok=True)
            meta = {"name": "agent-teamwork", "version": OLD, "description": "local"}
            server = json.loads(self.config)["mcpServers"]["codex_pair"]
            server["args"] = ["-IB", "-X", "utf8", str(self.plugin / "main.py"), "--provider", provider, "mcp"]
            config = {"mcpServers": {"agent_teamwork": server}}
            if provider == "claude":
                (path.parents[1] / ".mcp.json").write_text(json.dumps(config))
            else:
                meta.update(config)
            path.write_text(json.dumps(meta))

    def exercise_host_commands(self, version):
        # Use the actual installed descriptors, including their provider flags.
        with patch.dict(os.environ, FASTMCP_ENV_FILE=os.devnull, FASTMCP_TELEMETRY_MODE="off"):
            from fastmcp import Client
            from fastmcp.client.transports import StdioTransport

        async def open_host(provider, raw):
            server, = json.loads(raw)["mcpServers"].values()
            transport = StdioTransport(
                command=server["command"], args=server["args"], cwd=str(self.home),
                env={"HOME": str(self.home), "USERPROFILE": str(self.home)},
                keep_alive=False,
            )
            async with asyncio.timeout(45), Client(transport) as client:
                self.assertEqual(client.server_info.version, version)
                self.assertIn("pair_status", {tool.name for tool in await client.list_tools()})
                # Schema rejection must happen before any provider login.
                result = await client.call_tool(
                    "pair_status", {"unrecognized": True}, raise_on_error=False
                )
                self.assertTrue(result.is_error, provider)

        async def run():
            configs = update.check_clients(self.base)
            self.assertEqual(set(configs), {"codex", "claude", "gemini"})
            await asyncio.gather(*(open_host(k, v[0]) for k, v in configs.items()))

        asyncio.run(run())

    def test_idle_mcp_and_desktop_servers_close_while_pipes_stay_open(self):
        self.install_fixture()
        env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home))
        children = []
        readers = ThreadPoolExecutor(max_workers=2)
        try:
            for args in (["--provider", "codex", "mcp"], ["desktop-mcp", "gemini-desktop"]):
                children.append(subprocess.Popen(
                    [sys.executable, "-IB", self.plugin / "main.py", *args],
                    cwd=self.home, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                ))
            for p in children:
                # Wait until the SDK is actually inside the transport. An
                # early signal during import would miss a blocked stdin reader.
                request = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                    "protocolVersion": "2025-11-25", "capabilities": {},
                    "clientInfo": {"name": "local-test", "version": "1"},
                }}
                p.stdin.write(json.dumps(request).encode() + b"\n")
                p.stdin.flush()
                response = json.loads(readers.submit(p.stdout.readline).result(timeout=40))
                self.assertEqual(response["result"]["serverInfo"]["version"], OLD)
            self.assertEqual(len(maintenance.sessions(self.base)), 2)
            with maintenance.gate(self.base), maintenance.shutdown(self.base, timeout=8):
                self.assertEqual([p.wait(timeout=5) for p in children], [0, 0])
        finally:
            for p in children:
                p.stdin.close()
                if p.poll() is None:
                    p.terminate()
                p.wait(timeout=5)
                p.stdout.close()
            readers.shutdown()

    def test_rollback_restores_both_host_versions_and_descriptors(self):
        self.install_fixture()
        self.hosts()
        original = update.check_clients(self.base)
        def verify(folder, target, providers):
            if folder == self.plugin:
                for provider in ("claude", "gemini"):
                    data = json.loads(update.host_manifest(self.base, provider).read_bytes())
                    self.assertEqual(data["version"], target)
                self.assertTrue((self.base / "maintenance/stop").exists())
                with self.assertRaises(ValueError):
                    maintenance.gate(self.base)
                raise RuntimeError("failed after placement")
        with patch.object(update, "probe", verify), self.assertRaisesRegex(RuntimeError, "placement"):
            update.install(self.base, self.package, OLD, lambda: True)
        self.assertEqual(original, update.check_clients(self.base))
        self.assertEqual(json.loads(self.manifest.read_bytes())["version"], OLD)
        self.assertFalse((self.base / "pending-install").exists())
        self.exercise_host_commands(OLD)

    def test_changed_process_or_running_task_requires_another_preview(self):
        for records, error in (
            ({"sessions": [[], ["run-100"]]}, "процессов"),
            ({"sessions": [["run-123"], []]}, "процессов"),
            ({"connections": [[("projects/a", "direct", [])], [("projects/a", "direct", ["job"])]]},
             "задач"),
        ):
            name, values = next(iter(records.items()))
            with (
                self.subTest(records=records),
                patch.object(update, "probe"),
                patch.object(maintenance, name, side_effect=values),
                patch.object(maintenance, "shutdown") as stop,
                self.assertRaisesRegex(ValueError, error),
            ):
                update.install(self.base, self.package, OLD, lambda: True)
            stop.assert_not_called()
            self.assertEqual(json.loads(self.manifest.read_bytes())["version"], OLD)

    def test_changes_to_companion_manifest_abort_before_shutdown(self):
        self.hosts()

        def alter():
            update.host_manifest(self.base, "claude").write_text("{}")
            return True

        with (
            patch.object(update, "probe"),
            patch.object(maintenance, "shutdown") as stop,
            self.assertRaisesRegex(ValueError, "Регистрация"),
        ):
            update.install(self.base, self.package, OLD, alter)
        stop.assert_not_called()

    def test_registration_retries_contention_but_not_maintenance(self):
        busy = BlockingIOError()
        with (
            patch.object(maintenance, "BASE", self.base),
            patch.object(maintenance, "worker_lock", side_effect=[busy, "acquired"]) as lock,
            patch.object(maintenance.time, "sleep") as pause,
        ):
            self.assertEqual(maintenance.gate(self.base, starting=True), "acquired")
            pause.assert_called_once()
            (self.base / "maintenance/stop").touch()
            with self.assertRaisesRegex(ValueError, "Обновление"):
                maintenance.gate(self.base, starting=True)
            self.assertEqual(lock.call_count, 2)

    def test_graphical_decline_and_confirmation_use_the_same_gate(self):
        with (
            patch.object(maintenance, "BASE", self.base),
            patch.object(maintenance, "PLUGIN", self.plugin),
            patch.object(update, "__version__", OLD),
            patch.object(update, "__file__", str(self.plugin / "src/codex_pair/update.py")),
            patch.object(update, "probe"),
            patch("tkinter.Tk"),
            patch("tkinter.filedialog.askopenfilename", return_value=str(self.package)),
            patch("tkinter.messagebox.askyesno", side_effect=[False, True]) as confirm,
            patch("tkinter.messagebox.showerror") as error,
            patch("tkinter.messagebox.showinfo") as success,
        ):
            asyncio.run(update.window())
            self.assertEqual(json.loads(self.manifest.read_bytes())["version"], OLD)
            self.assertFalse((self.base / "maintenance/stop").exists())
            success.assert_not_called()
            asyncio.run(update.window())
            error.assert_not_called()
            success.assert_called_once()
            self.assertEqual(json.loads(self.manifest.read_bytes())["version"], __version__)
            for call in confirm.call_args_list:
                self.assertEqual(call.kwargs["default"], "no")
                self.assertIn(f"{OLD} → {__version__}", call.args[1])

    def test_interrupted_replacement_recovers_via_installed_launcher(self):
        self.install_fixture()
        self.hosts()
        original = update.check_clients(self.base)
        (self.base / "maintenance").mkdir()
        launcher = self.base / ("pair.cmd" if os.name == "nt" else "pair")
        shutil.copy2(ROOT / launcher.name, launcher)
        shutil.copy2(self.plugin / "src/codex_pair/native.py", self.base / "recover.py")
        env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home), PIP_NO_INDEX="1")
        subprocess.run([sys.executable, "-IB", "-m", "venv", "--without-pip",
                        self.base / "venv"], check=True, env=env, timeout=45)
        # A fresh venv cannot see the invoking venv's wheels. Make just that
        # test interpreter use the already installed dependency directory.
        site = next((self.base / "venv").glob("**/site-packages"))
        import packaging
        (site / "test.pth").write_text(str(Path(packaging.__file__).parents[1]) + "\n", encoding="utf-8")
        for partial in (False, True):
            (self.base / "maintenance/stop").touch()
            pending = self.base / "pending-install"
            for name in ("market", "gemini"):
                shutil.copytree(self.base / name, pending / name / "old")
            self.plugin.rename(pending / "replaced-plugin")
            if partial:
                self.plugin.mkdir()
                (self.plugin / "main.py").write_text("raise RuntimeError('unverified')")
                update.host_manifest(self.base, "gemini").write_text("{}")
            run = subprocess.run([str(launcher), "--version"], env=env, cwd=self.home, timeout=35,
                                 stdout=subprocess.PIPE)
            self.assertIn(OLD.encode(), run.stdout)
            self.assertEqual(run.returncode, 0)
            self.assertEqual(original, update.check_clients(self.base))
            self.assertFalse(pending.exists())
            self.assertFalse((self.base / "maintenance/stop").exists())
        # A full repair may be interrupted after moving the previous venv
        # away or after writing only a fraction of the new one.
        for partial in (False, True):
            backup = pending / "venv/old"
            backup.parent.mkdir(parents=True)
            previous = pending / launcher.name / "old"
            previous.parent.mkdir()
            shutil.copy2(launcher, previous)
            original_launcher = previous.read_bytes()
            with launcher.open("ab") as stream:
                stream.write(b"\nexit 1\n")
            (self.base / "venv").rename(backup)
            if partial:
                exe = self.base / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
                exe.parent.mkdir(parents=True)
                exe.write_bytes(b"incomplete")
                exe.chmod(0o700)
            output = subprocess.check_output([str(launcher), "--version"], env=env, cwd=self.home, timeout=60)
            self.assertIn(OLD.encode(), output)
            self.assertEqual(launcher.read_bytes(), original_launcher)
            self.assertFalse(pending.exists())
            self.assertFalse(list((self.base / "maintenance").glob("bootstrap*")))
            self.assertEqual(original, update.check_clients(self.base))

        # A failed command must return its actual status before and after recovery.
        for recover in ("clean", "stop", "launcher"):
            for arguments, expected in [(["status", "--invalid-command"], 2), (["--provider", "local", "status"], 1)]:
                with self.subTest(recover=recover, expected=expected):
                    if recover == "stop":
                        (self.base / "maintenance/stop").touch()
                    if recover == "launcher":
                        previous = pending / launcher.name / "old"
                        previous.parent.mkdir(parents=True)
                        shutil.copy2(launcher, previous)
                        with launcher.open("ab") as stream:
                            stream.write(b"\nexit 99\n")
                    result = subprocess.run(
                        [str(launcher), *arguments], env=dict(env, ERRORLEVEL="87"), cwd=self.home,
                        timeout=30, capture_output=True,
                    )
                    self.assertIn(b"--invalid-command" if expected == 2 else b"Agent Teamwork", result.stderr)
                    self.assertEqual(result.returncode, expected)
                    self.assertFalse((self.base / "maintenance/stop").exists())
                    self.assertFalse(pending.exists())
                    self.assertEqual(launcher.read_bytes(), original_launcher)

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
        self.install_fixture()
        self.hosts()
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
        for provider in ("claude", "gemini"):
            host = json.loads(update.host_manifest(self.base, provider).read_bytes())
            self.assertEqual(host["version"], __version__)
            self.assertEqual(host["description"], "local")
        self.exercise_host_commands(__version__)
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
