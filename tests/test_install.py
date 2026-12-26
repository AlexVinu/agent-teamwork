import json
import os
import runpy
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]


class Install(unittest.TestCase):
    def test_setup_commands_are_native(self):
        app = runpy.run_path(str(ROOT / "scripts/install.py"), run_name="test")
        main = app["main"]
        for mode, bundled in (("wizard", True), ("wizard", False), ("graphical", True)):
            gui = Mock()
            with (
                self.subTest(mode=mode, bundled=bundled),
                patch.dict(
                    main.__globals__,
                    {"preflight": Mock(), "bundled": bundled, "intel": True},
                ),
                patch("sys.argv", ["install", mode]),
                patch("os.umask"),
                patch("runpy.run_path", return_value={"launch": gui}) as load,
                patch("webbrowser.open", side_effect=AssertionError),
                patch("socket.socket.bind", side_effect=AssertionError),
            ):
                main()
            self.assertEqual(Path(load.call_args.args[0]).name, "graphical.py")
            gui.assert_called_once()
            self.assertEqual(
                gui.call_args.kwargs, {"bundled": bundled, "intel": not bundled}
            )
            self.assertTrue(gui.call_args.args[0].keywords["graphical"])
            self.assertIs(gui.call_args.args[3], app["removal_plan"])

    def test_native_source_interpreters_and_shortcut_upgrade(self):
        gui = runpy.run_path(str(ROOT / "scripts/graphical.py"))
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(Path, "home", return_value=Path(tmp)),
        ):
            home = Path(tmp)
            base = home / ".local/share/codex-teamwork"
            (base / "venv").mkdir(parents=True)
            self.assertEqual(
                gui["interpreter"](base, "Windows"), base / "venv/Scripts/pythonw.exe"
            )
            self.assertEqual(
                gui["interpreter"](base, "Linux"), base / "venv/bin/python"
            )
            gui["shortcut"](base, "Darwin")
            launcher = home / "Applications/Agent Teamwork.app/Contents/MacOS/Teamwork"
            self.assertIn("exec ./pair desktop", launcher.read_text())
            (base / "runtime").mkdir()
            gui["shortcut"](base, "Darwin")
            self.assertEqual(
                gui["interpreter"](base, "Windows"), base / "runtime/pythonw.exe"
            )
            with patch("platform.system", return_value="Darwin"):
                gui["remove_shortcuts"](base)
            self.assertFalse(launcher.exists())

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

    def test_claude_desktop_fallback_requires_the_apple_signature(self):
        from codex_pair import discovery

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(discovery, "folders", return_value=[]),
            patch("os.access", return_value=True),
            patch("subprocess.run") as verify,
        ):
            home = Path(tmp).resolve()
            root = home / "Library/Application Support/Claude/claude-code"
            files = {}
            for version in ("999.999.999-rc", "2.1.9", "2.1.209", "2.1.353"):
                binary = root / version / "claude.app/Contents/MacOS/claude"
                binary.parent.mkdir(parents=True)
                binary.touch(mode=0o700)
                files[version] = binary
            verify.side_effect = [Mock(returncode=1), Mock(returncode=0)]
            self.assertEqual(
                discovery.find_client("claude", system="darwin", home=home),
                str(files["2.1.209"]),
            )
            self.assertEqual(
                verify.call_args_list[0].args[0][-1], str(files["2.1.353"])
            )
            command = verify.call_args.args[0]
            self.assertEqual(
                command[:4], ["/usr/bin/codesign", "--verify", "--strict", "-R"]
            )
            self.assertIn("Q6L2SF6YDW", command[4])
            self.assertIn("com.anthropic.claude-code", command[4])
            verify.side_effect = subprocess.TimeoutExpired("codesign", 5)
            self.assertIsNone(
                discovery.find_client("claude", system="darwin", home=home)
            )
            verify.reset_mock()
            self.assertIsNone(
                discovery.find_client("claude", system="linux", home=home)
            )
            verify.assert_not_called()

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

    def test_guest_kit_excludes_installer_documents_and_local_data(self):
        pack = runpy.run_path(str(ROOT / "scripts/bundle.py"))["stage_guest"]
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source"
            required = [
                "plugins/codex-pair/main.py",
                "plugins/codex-pair/src/codex_pair/device_check.py",
                "scripts/Guest.command",
                "LICENSE",
                "THIRD_PARTY_NOTICES.md",
                "requirements.txt",
                "python-runtime.cdx.json",
                "runtime/executable",
            ]
            for name in [
                *required,
                "profile.json",
                "scripts/install.py",
                "ROADMAP.md",
                "plugins/codex-pair/.mcp.json",
                "plugins/codex-pair/src/codex_pair/data.sqlite",
                "plugins/codex-pair/skills/pair/SKILL.md",
            ]:
                path = source / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(name)
            destination = Path(tmp) / "target"
            pack(source, destination)
            self.assertEqual(
                {
                    f.relative_to(destination).as_posix()
                    for f in destination.rglob("*")
                    if f.is_file()
                },
                {name.removeprefix("scripts/") for name in required},
            )
            self.assertEqual(
                (destination / "Guest.command").read_text(), "scripts/Guest.command"
            )
            if os.name != "nt":
                launcher = source / "scripts/Guest.command"
                launcher.unlink()
                launcher.symlink_to(source / "profile.json")
                with self.assertRaises(ValueError):
                    pack(source, Path(tmp) / "second")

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

    def test_windows_recovery_is_a_new_stdlib_only_directory(self):
        from codex_pair.native import recovery_python

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "pending-install").mkdir()
            (base / "maintenance").mkdir()
            source = base / "runtime"
            for name in ("python.exe", "python313.dll", "Lib/test.py", "DLLs/native.pyd",
                         "Lib/site-packages/hook.pth", "Scripts/other.exe", "unrelated"):
                path = source / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"fixture")
            for name in ("../outside", "bootstrap00/extra", "bootstrap", "bootstrap.."):
                with self.assertRaises(ValueError):
                    recovery_python(base, source, name)
            recovery_python(base, source, "bootstrap123")
            stage = base / "maintenance/bootstrap123"
            self.assertEqual({p.relative_to(stage).as_posix() for p in stage.rglob("*") if p.is_file()},
                             {"python.exe", "python313.dll", "Lib/test.py", "DLLs/native.pyd"})
            with self.assertRaises(FileExistsError):
                recovery_python(base, source, "bootstrap123")
            self.assertTrue((stage / "python.exe").is_file())

    def test_full_install_waits_for_catalog_check_before_recovering(self):
        from codex_pair.native import worker_lock

        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, "home", return_value=Path(tmp)):
            app = runpy.run_path(str(ROOT / "scripts/install.py"), run_name="test")
            cache = app["base"] / "catalog-cache"
            cache.mkdir(parents=True)
            pending = app["base"] / "pending-install"
            pending.mkdir()
            with worker_lock(cache), self.assertRaisesRegex(ValueError, "каталога обновлений"):
                app["install"]([])
            self.assertTrue(pending.exists())
            self.assertFalse((app["base"] / "recover.py").exists())

    def test_incomplete_launcher_never_replaces_the_active_one(self):
        replace = runpy.run_path(str(ROOT / "scripts/install.py"), run_name="test")["replace_launcher"]
        with tempfile.TemporaryDirectory() as tmp:
            launcher = Path(tmp) / "pair"
            launcher.write_bytes(b"original")

            def fail(src, dest):
                dest.write_bytes(b"partial")
                raise OSError("no space")

            with patch("shutil.copy2", side_effect=fail), self.assertRaises(OSError):
                replace(ROOT / "pair", launcher)
            self.assertEqual(launcher.read_bytes(), b"original")
            self.assertEqual(list(launcher.parent.iterdir()), [launcher])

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

    def test_linux_wheel_compatibility_before_install(self):
        preflight = runpy.run_path(str(ROOT / "scripts/install.py"), run_name="test")["preflight"]
        with (
            patch.dict(preflight.__globals__, {"windows": False, "intel": False,
                                               "arch": "x86_64", "system": "Linux"}),
            patch("sys.version_info", (3, 13, 0)),
            patch("platform.libc_ver") as libc,
        ):
            for value in (("glibc", "2.33"), ("musl", "2.40"), ("", ""), ("glibc", "2.x")):
                libc.return_value = value
                with self.subTest(value=value), self.assertRaisesRegex(ValueError, "glibc 2.34"):
                    preflight()
            for version in ("2.34", "2.40.1", "3.0"):
                libc.return_value = "glibc", version
                preflight()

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
                patch("platform.libc_ver", return_value=("glibc", "2.34")),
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
