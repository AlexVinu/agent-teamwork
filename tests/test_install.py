import json
import runpy
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]


class Install(unittest.TestCase):
    def test_wizard(self):
        wizard = runpy.run_path(str(ROOT / "scripts/wizard.py"))
        opened = threading.Event()
        install = Mock()
        with (
            patch(
                "webbrowser.open", side_effect=lambda url: opened.set() or True
            ) as browser,
            patch("subprocess.run") as run,
        ):
            worker = threading.Thread(
                target=wizard["launch"],
                args=(
                    install,
                    lambda: None,
                    lambda: {"codex": True},
                    "python",
                    Path("main.py"),
                    False,
                ),
                daemon=True,
            )
            worker.start()
            self.assertTrue(opened.wait(5))
            origin, token = browser.call_args.args[0].split("/#")

            def post(path, auth=token, site=origin):
                req = urllib.request.Request(
                    origin + path,
                    b'{"clients":["codex"],"shortcut":true}',
                    headers={"Origin": site, "Authorization": auth},
                )
                with urllib.request.urlopen(req, timeout=3) as reply:
                    return json.load(reply)["phase"]

            with urllib.request.urlopen(origin, timeout=3) as response:
                html = response.read()
                self.assertIn(b"Agent Teamwork", html)
                self.assertNotIn(token.encode(), html)
            for args in [
                ("/start", "bad"),
                ("/start", token, "https://example.org"),
                ("/open",),
            ]:
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    post(*args)
                self.assertIn(caught.exception.code, (403, 409))
                caught.exception.close()
            self.assertEqual(post("/scan"), "ready")
            install.assert_not_called()
            post("/start")
            for _ in range(20):
                if post("/status") == "done":
                    break
                time.sleep(0.05)
            self.assertEqual(post("/open"), "opening")
            worker.join(5)
            self.assertFalse(worker.is_alive())
            self.assertEqual(install.call_args.args[0], ["codex"])
            self.assertTrue(install.call_args.kwargs["create_shortcut"])
            self.assertEqual(run.call_args.args[0][-1], "desktop")

    def test_discovery_without_path(self):
        from codex_pair.discovery import find_client

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("os.get_exec_path", return_value=["."]),
            patch.dict("os.environ", {"APPDATA": tmp}),
        ):
            home = Path(tmp)
            for system, name, relative in [
                ("win32", "gemini", "npm/gemini.cmd"),
                ("darwin", "codex", "Applications/Codex.app/Contents/Resources/codex"),
                ("linux", "claude", ".local/bin/claude"),
            ]:
                path = home / relative
                path.parent.mkdir(parents=True)
                path.touch(mode=0o700)
                with (
                    patch("os.access", return_value=True),
                    patch.object(
                        Path,
                        "is_file",
                        autospec=True,
                        side_effect=lambda value, expected=path: value == expected,
                    ),
                ):
                    self.assertEqual(
                        find_client(name, home=home, system=system), str(path)
                    )
            with self.assertRaises(ValueError):
                find_client("../client")

    def test_intel_tools_are_opt_in(self):
        app = runpy.run_path(str(ROOT / "scripts/intel.py"), run_name="test")
        prepare = app["prepare_tools"]
        with (
            patch("subprocess.run", return_value=Mock(returncode=0)) as run,
            patch("shutil.which", return_value="brew"),
            patch.dict("os.environ"),
            patch.dict(prepare.__globals__, {"missing_tools": Mock(
                side_effect=[["rust"], ["rust"], []]
            )}),
        ):
            with self.assertRaises(SystemExit):
                prepare(False)
            self.assertEqual(run.call_count, 1)
            prepare(True)
            run.assert_called_with(["brew", "install", "rust"], check=True)

    def test_intel_uses_checked_build(self):
        app = runpy.run_path(str(ROOT / "scripts/intel.py"), run_name="test")
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / ".teamwork-intel"
            marker.write_text(app["build_signature"]())
            with (
                patch("sys.platform", "darwin"),
                patch("sys.prefix", tmp),
                patch("os.uname", create=True, return_value=Mock(machine="x86_64")),
                patch("subprocess.run", return_value=Mock(returncode=0)) as run,
            ):
                app["build"]()
                run.assert_called_once()

    def test_intel_metadata_matches_locked_sources(self):
        from importlib.metadata import distributions

        app = runpy.run_path(str(ROOT / "scripts/intel.py"), run_name="test")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("LICENSE-MIT", "LICENSE-APACHE"):
                (root / name).write_text("fixture")
            manifest = root / "Cargo.toml"
            manifest.write_text('[package]\nname = "iroh-ffi"\nversion = "1.2.0"\n')
            app["install_iroh_metadata"](root, root)
            dist, = distributions(path=[tmp])
            self.assertEqual((dist.name, dist.version), ("iroh","1.2.0"))
            self.assertEqual(len(dist.metadata.get_all("License-File")),2)
            manifest.write_text('[package]\nname = "iroh-ffi"\nversion = "0.1.0"\n')
            with self.assertRaises(ValueError):
                app["install_iroh_metadata"](root, root)

    def test_offline_macos_requires_self_contained_native_libraries(self):
        check = runpy.run_path(str(ROOT / "scripts/bundle.py"))["check_macos_load_paths"]
        check("app:\n\t@rpath/x.dylib\n\t/System/Library/Frameworks/X\n\t/usr/lib/libx.dylib")
        for path in ("/usr/local/opt/openssl/libcrypto.dylib","/opt/homebrew/lib/x.dylib","/tmp/scratch/libx.dylib"):
            with self.assertRaises(ValueError):
                check("lib:\n\t"+path+" (compatibility version 1.0.0)")

    def test_repair_native_library(self):
        app = runpy.run_path(str(ROOT / "scripts/install.py"), run_name="test")
        populate = app["populate"]
        failure = subprocess.CalledProcessError(1, ["python"])
        with (
            patch.dict(populate.__globals__, {"intel": False}),
            patch("subprocess.run", side_effect=[None, failure, None, None]) as run,
        ):
            populate(Mock())
        repair = run.call_args_list[2].args[0]
        self.assertIn("--require-hashes", repair)
        self.assertIn("--force-reinstall", repair)
        self.assertIn("import iroh", run.call_args_list[-1].args[0][-1])

    def test_runtime_keeps_only_exact_upstream_build_paths(self):
        import hashlib
        import zipfile
        app = runpy.run_path(str(ROOT / "scripts/bundle.py"), run_name="test")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            site = root / "runtime/site"
            site.mkdir(parents=True)
            wheel = root / "example.whl"
            sample = site / "inventory.json"
            sample.write_bytes(b"synthetic build path")
            with zipfile.ZipFile(wheel, "w") as archive:
                archive.write(sample, sample.name)
            pins = "--hash=sha256:" + hashlib.sha256(wheel.read_bytes()).hexdigest()
            with self.assertRaises(ValueError):
                app["pinned_build_paths"](root, "", b"synthetic")
            upstream = app["pinned_build_paths"](root, pins, b"synthetic")
            def verify():
                app["verify_paths"](site.parent, site, upstream, b"synthetic")
            verify()
            sample.write_bytes(b"synthetic build path modified")
            with self.assertRaises(ValueError):
                verify()
            sample.rename(site / "other.json").write_bytes(b"synthetic build path")
            with self.assertRaises(ValueError):
                verify()

    def test_bundle_recovery(self):
        app = runpy.run_path(str(ROOT / "scripts/install.py"), run_name="test")
        restore = app["restore_bundle"]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = root / "installed"
            original = root / "runtime/python"
            installed = base / "runtime/python"
            for path, data in [(original, "new"), (installed, "old")]:
                path.parent.mkdir(parents=True)
                path.write_text(data)
            with patch.dict(restore.__globals__, {"root":root, "base":base, "python":installed}):
                with patch("subprocess.run", side_effect=[None, OSError()]), self.assertRaises(OSError):
                    restore(Mock())
                self.assertEqual(installed.read_text(), "old")
                with patch("subprocess.run"):
                    restore(Mock())
                self.assertEqual(installed.read_text(), "new")

    def test_install_transaction_restores_all_managed_files(self):
        from codex_pair.native import install_transaction

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for runtime in ("runtime", "venv"):
                old = base / runtime / "bin/python"
                old.parent.mkdir(parents=True)
                old.write_bytes(b"working")
                entry = base / "market/plugins/codex-pair/main.py"
                entry.parent.mkdir(parents=True, exist_ok=True)
                entry.write_bytes(b"old")
                data = base / "agents.sqlite"
                data.write_bytes(b"data")
                with self.assertRaises(RuntimeError), install_transaction(base, runtime == "runtime"):
                    old.write_bytes(b"partial")
                    entry.write_bytes(b"new")
                    (base / "gemini").mkdir()
                    data.write_bytes(b"updated outside installation")
                    raise RuntimeError("registration failed")
                self.assertEqual(old.read_bytes(), b"working")
                self.assertEqual(entry.read_bytes(), b"old")
                self.assertEqual(data.read_bytes(), b"updated outside installation")
                self.assertFalse((base / "gemini").exists())
                self.assertFalse((base / "pending-install").exists())

    def test_recover_interrupted_full_install(self):
        from codex_pair.native import recover

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            pending = base / "pending-install"
            (pending / "pair").mkdir(parents=True)
            (pending / "pair/old").write_bytes(b"before")
            (pending / "pair/failed").write_bytes(b"after")
            (pending / "gemini").mkdir()
            (pending / "gemini/absent").touch()
            (base / "gemini").mkdir()
            (base / "agents").mkdir()
            recover(base)
            recover(base)
            self.assertEqual((base / "pair").read_bytes(), b"before")
            self.assertFalse((base / "gemini").exists())
            self.assertTrue((base / "agents").exists())

    def test_rebind_local_launchers(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, "home", return_value=Path(tmp)):
            app = runpy.run_path(str(ROOT / "scripts/install.py"), run_name="test")
            manifest = app["plugin"] / ".mcp.json"
            manifest.parent.mkdir(parents=True)
            fields = {
                "command": str(app["python"]),
                "args": ["-IB", "-X", "utf8", str(app["plugin"] / "main.py"), "--provider", "codex", "mcp"],
            }
            manifest.write_text(json.dumps({"mcpServers": {"codex_pair": fields}}))
            rebind = app["rebind_clients"]
            new = app["base"] / "runtime/bin/python"
            with patch.dict(rebind.__globals__, {"python": new}):
                rebind([])
                self.assertEqual(json.loads(manifest.read_bytes())["mcpServers"]["codex_pair"]["command"], str(new))
                manifest.write_text(manifest.read_text().replace("main.py", "custom.py"))
                with self.assertRaises(ValueError):
                    rebind([])

    def test_clients(self):
        for system, arch in [
            ("Windows", "AMD64"),
            ("Darwin", "x86_64"),
            ("Darwin", "arm64"),
            ("Linux", "x86_64"),
            ("Linux", "aarch64"),
        ]:
            with (
                self.subTest(system=system, arch=arch),
                tempfile.TemporaryDirectory(prefix="Team work ") as tmp,
                patch.object(Path, "home", return_value=Path(tmp)),
                patch("platform.system", return_value=system),
                patch("platform.machine", return_value=arch),
                patch("platform.libc_ver", return_value=("glibc", "2.28")),
                patch("sys.version_info", (3, 13, 0)),
                patch("venv.create"),
                patch("shutil.which", return_value="tool"),
                patch("subprocess.run") as run,
            ):
                app = runpy.run_path(str(ROOT / "scripts/install.py"), run_name="test")
                launch = app["shortcut"]()
                self.assertEqual(app["shortcut"](), launch)
                launch.write_text("custom")
                with self.assertRaises(ValueError):
                    app["shortcut"]()
                self.assertEqual(launch.read_text(), "custom")
                install = app["install"]
                base = app["base"]
                with patch.dict(
                    install.__globals__,
                    {"find_client": lambda key, base=base: str(base / key)},
                ):
                    with self.assertRaises(ValueError):
                        install(["other"])
                    run.assert_not_called()
                    install(["codex", "claude", "gemini"], Mock())
                    commands = [call.args[0] for call in run.call_args_list]
                    self.assertIn("--require-hashes", commands[0])
                    self.assertEqual(
                        commands[-5][1:],
                        ["plugin", "marketplace", "add", str(app["market"])],
                    )
                    self.assertEqual(
                        commands[-4][1:],
                        ["plugin", "add", "codex-pair@codex-pair-local"],
                    )
                    self.assertEqual(
                        any("intel.py" in str(cmd) for cmd in commands), app["intel"]
                    )
                    self.assertEqual(
                        [Path(cmd[0]).name for cmd in commands[-5:]],
                        ["codex", "codex", "claude", "claude", "gemini"],
                    )
                    codex = app["plugin"] / ".mcp.json"
                    before = codex.read_bytes()
                    install(["gemini"], Mock())
                    self.assertEqual(codex.read_bytes(), before)
                    self.assertIn("tool_timeout_sec", codex.read_text())
                    self.assertTrue(
                        (base / ("pair.cmd" if app["windows"] else "pair")).is_file()
                    )
                    self.assertTrue(
                        (
                            base
                            / ("Teamwork.cmd" if app["windows"] else "Teamwork.command")
                        ).is_file()
                    )
                    self.assertTrue(
                        (app["plugin"] / "skills/teamwork-settings/SKILL.md").is_file()
                    )
                    catalog = json.loads(
                        (base / "market/.claude-plugin/marketplace.json").read_bytes()
                    )
                    self.assertEqual(
                        catalog["plugins"][0]["source"], "./plugins/claude"
                    )
                    for provider, path in [
                        ("codex", codex),
                        ("claude", base / "market/plugins/claude/.mcp.json"),
                        ("gemini", base / "gemini/gemini-extension.json"),
                    ]:
                        server = next(
                            iter(json.loads(path.read_bytes())["mcpServers"].values())
                        )
                        self.assertEqual(
                            Path(server["command"]),
                            base
                            / (
                                "venv/Scripts/python.exe"
                                if app["windows"]
                                else "venv/bin/python"
                            ),
                        )
                        self.assertEqual(
                            server["args"][-3:], ["--provider", provider, "mcp"]
                        )
                    run.reset_mock()
                    install([], Mock())
                    self.assertEqual(run.call_count, 3 if app["intel"] else 2)


class GraphicalTests(unittest.TestCase):
    def test_shortcuts(self):
        gui = runpy.run_path(str(ROOT / "scripts/graphical.py"))
        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, "home", return_value=Path(tmp)):
            home = Path(tmp)
            for system in ("Darwin", "Linux"):
                # Exercise POSIX formats even when the host uses Windows paths.
                base = home.as_posix()
                gui["shortcut"](base, system)
                gui["shortcut"](base, system)
            mac = home / "Applications/Agent Teamwork.app/Contents/MacOS/Teamwork"
            self.assertIn("main.py desktop", mac.read_text())
            self.assertIn("Terminal=false", next(home.rglob("*.desktop")).read_text())
            mac.write_text("custom")
            with self.assertRaises(ValueError):
                gui["shortcut"](home, "Darwin")
            self.assertEqual(mac.read_text(), "custom")

    def test_setup_entry(self):
        gui = runpy.run_path(str(ROOT / "scripts/graphical.py"))
        with tempfile.TemporaryDirectory() as tmp:
            payload = gui["mac_app"](Path(tmp), setup=True)
            command = payload.parents[1] / "MacOS/Teamwork"
            self.assertIn("install.py graphical", command.read_text())

    def test_windows_shortcut_uses_gui_interpreter(self):
        gui = runpy.run_path(str(ROOT / "scripts/graphical.py"))
        with (
            tempfile.TemporaryDirectory(prefix="Team work ") as tmp,
            patch.dict("os.environ", {"SystemRoot": tmp}),
            patch("subprocess.CREATE_NO_WINDOW", 0x08000000, create=True),
            patch("subprocess.run") as run,
        ):
            base = Path(tmp)
            gui["shortcut"](base, "Windows")
            options = run.call_args.kwargs
            self.assertEqual(options["creationflags"], 0x08000000)
            self.assertEqual(options["env"]["PAIR_GUI"], str(base / "runtime/pythonw.exe"))
            self.assertIn('"' + str(base / "market/plugins/codex-pair/main.py") + '"',
                          options["env"]["PAIR_ARGS"])
            self.assertTrue(options["env"]["PAIR_ARGS"].endswith(" desktop"))
