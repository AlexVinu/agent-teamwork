"""Codex owns its cache. Only a selected, installed, enabled local source is eligible."""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path, PureWindowsPath
from unittest.mock import patch

from codex_pair import __version__, codex_refresh as refresh, maintenance


class Refresh(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.base = self.home / ".local/share/codex-teamwork"
        self.market = self.base / "market"
        self.folder = self.market / "plugins/codex-pair"
        self.codex = self.home / ".codex"
        self.cache = self.codex / "plugins/cache/codex-pair-local/codex-pair"
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                                     CODEX_HOME=str(self.codex)))
        self.enterContext(patch.object(maintenance, "BASE", self.base))
        self.enterContext(patch.object(refresh, "find_client", return_value=sys.executable))
        self.codex.mkdir()
        self.config = self.codex / "config.toml"
        self.config.write_text(
            '[plugins."codex-pair@codex-pair-local"]\nenabled = true\n'
            '[marketplaces.codex-pair-local]\nsource_type = "local"\nsource = '
            + json.dumps(str(self.market)) + "\n", encoding="utf-8")
        self.registry = self.market / ".agents/plugins/marketplace.json"
        self.registry.parent.mkdir(parents=True)
        self.registry.write_text(json.dumps({
            "name": refresh.MARKET, "plugins": [{"name": "codex-pair",
                "source": {"source": "local", "path": "./plugins/codex-pair"}}],
        }))
        self.manifest = self.folder / ".codex-plugin/plugin.json"
        self.manifest.parent.mkdir(parents=True)
        self.manifest.write_text(json.dumps(dict(name="codex-pair", mcpServers="./.mcp.json",
                                                 skills="./skills/", version=__version__)))
        (self.folder / "main.py").write_text("pass\n")
        server = dict(command=sys.executable,
                      args=["-IB", "-X", "utf8", str(self.folder / "main.py"), "--provider", "codex", "mcp"])
        (self.folder / ".mcp.json").write_text(json.dumps({"mcpServers": {"codex_pair": server}}))
        self.entry = dict(pluginId=refresh.SELECTOR, enabled=True, installed=True, version="0.8.1",
                          source=dict(source="local", path=str(self.folder)),
                          marketplaceSource=dict(sourceType="local", source=str(self.market)))
        shutil.copytree(self.folder, self.cache / "0.8.1")
        self.cli = self.enterContext(patch.object(refresh, "cli", side_effect=self.invoke))

    async def invoke(self, plan, *args):
        if args == ("list", "--marketplace", refresh.MARKET):
            return {"installed": [self.entry]}
        self.assertEqual(args, ("add", refresh.SELECTOR))
        self.entry["version"] = plan.target
        destination = self.cache / plan.target
        shutil.copytree(self.folder, destination, dirs_exist_ok=True)
        return dict(pluginId=refresh.SELECTOR, version=plan.target, installedPath=str(destination))

    def test_exact_windows_verbatim_drive_only(self):
        base = PureWindowsPath(r"C:\Home\market")
        for value in (str(base), base.as_posix(), r"\\?\C:\Home\market"):
            self.assertTrue(refresh.same_local(value, base))
        for value in (None, r"\\?\C:\Other\market", r"\\.\C:\Home\market", r"\\?\UNC\Home\market",
                      r"\\?\C:\Home\..\Home\market", r"\\?\C:\Home\market."):
            self.assertFalse(refresh.same_local(value, base))

    async def test_confirmation_refresh_and_idempotent_verification(self):
        original = self.config.read_bytes()
        prompts = []
        self.assertIn("не изменена", await refresh.refresh(self.base, lambda text: prompts.append(text)))
        self.cli.assert_not_called()
        self.assertIn(str(self.market), prompts[0])
        self.assertIn(refresh.SELECTOR, prompts[0])
        self.assertIn(__version__, prompts[0])
        self.assertIn("обновлена", await refresh.refresh(self.base, lambda _: True))
        self.assertIn("уже совпадает", await refresh.refresh(self.base, lambda _: True))
        self.assertEqual([call.args[1] for call in self.cli.await_args_list], ["list", "add", "list", "list"])
        self.assertEqual(self.config.read_bytes(), original)
        self.assertFalse(maintenance.stopping())

    async def test_missing_or_disabled_plugin_never_calls_client(self):
        self.config.write_text(self.config.read_text().replace("true", "false"))
        self.assertEqual(await refresh.refresh(self.base, self.fail), refresh.DISABLED)
        self.config.unlink()
        self.assertEqual(await refresh.refresh(self.base, self.fail), refresh.DISABLED)
        self.cli.assert_not_called()

    async def test_unknown_downgrade_or_redirected_inventory_is_not_reinstalled(self):
        for field, value in (("pluginId", "other"), ("enabled", False), ("installed", False),
                             ("source", {"source": "git", "path": str(self.folder)}),
                             ("marketplaceSource", {"sourceType": "local", "source": str(self.home)}),
                             ("version", "999.0.0")):
            with self.subTest(field=field), patch.dict(self.entry, {field: value}), self.assertRaises(ValueError):
                await refresh.refresh(self.base, lambda _: True)
        self.assertEqual([call.args[1] for call in self.cli.await_args_list], ["list"] * 6)

    async def test_registration_or_files_changed_after_preview(self):
        for file in (self.config, self.registry, self.folder / "main.py"):
            approved = refresh.plan(self.base)
            old = file.read_bytes()
            file.write_bytes(old + b"\n" if file != self.registry else old.replace(b"local", b"cloud"))
            with self.subTest(file=file.name), self.assertRaises(ValueError):
                await refresh.apply(approved)
            file.write_bytes(old)
        self.cli.assert_not_called()

    async def test_changed_while_checking_host_never_installs(self):
        async def disable(info, *args):
            result = await self.invoke(info, *args)
            self.config.write_text(self.config.read_text().replace("true", "false"))
            return result
        self.cli.side_effect = disable
        with self.assertRaises(ValueError):
            await refresh.refresh(self.base, lambda _: True)
        self.assertEqual(self.cli.await_count, 1)

    async def test_unverified_copy_and_client_error_do_not_leak_details(self):
        async def wrong_copy(info, *args):
            result = await self.invoke(info, *args)
            if args[0] == "add":
                (self.cache / info.target / "main.py").write_text("mismatch")
            return result
        self.cli.side_effect = wrong_copy
        with self.assertRaisesRegex(ValueError, "не подтверждена"):
            await refresh.refresh(self.base, lambda _: True)
        self.cli.side_effect = OSError("private payload")
        with self.assertRaises(ValueError) as error:
            await refresh.refresh(self.base, lambda _: True)
        self.assertNotIn("private", str(error.exception))

    async def test_redirected_cache_and_different_target_never_trigger_add(self):
        destination = self.cache / __version__
        shutil.copytree(self.folder, destination)
        (destination / "main.py").write_text("different")
        with self.assertRaises(ValueError):
            await refresh.refresh(self.base, lambda _: True)
        self.assertEqual(self.cli.await_count, 1)
        if os.name != "nt":
            destination.rename(self.home / "other")
            destination.symlink_to(self.home / "other", target_is_directory=True)
            with self.assertRaises(ValueError):
                await refresh.refresh(self.base, lambda _: True)
            self.assertEqual(self.cli.await_count, 2)

    async def test_unrelated_home_and_invalid_configuration_are_not_trusted(self):
        with patch.dict(os.environ, CODEX_HOME="relative"):
            with self.assertRaises(ValueError):
                await refresh.refresh(self.base, self.fail)
        self.config.write_text("invalid private value!")
        with self.assertRaises(ValueError) as error:
            await refresh.refresh(self.base, self.fail)
        self.assertNotIn("private", str(error.exception))
        self.cli.assert_not_called()

    async def test_reject_other_marketplace_unexpected_files_and_install_in_progress(self):
        info = refresh.plan(self.base)
        (self.base / "pending-install").mkdir()
        with self.assertRaises(ValueError):
            await refresh.apply(info)
        (self.base / "pending-install").rmdir()
        extra = self.folder / "hooks.json"
        extra.write_text("{}")
        with self.assertRaises(ValueError):
            await refresh.refresh(self.base, self.fail)
        extra.unlink()
        self.config.write_text(self.config.read_text().replace('"local"', '"git"'))
        with self.assertRaises(ValueError):
            await refresh.refresh(self.base, self.fail)
        self.cli.assert_not_called()
