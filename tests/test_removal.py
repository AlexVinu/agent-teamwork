import json
import runpy
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from codex_pair import account
from codex_pair.native import worker_lock
from codex_pair.store import Project
from fake_vault import use_test_vault

ROOT = Path(__file__).resolve().parents[1]
api = runpy.run_path(str(ROOT / "scripts/removal.py"))


class Removal(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch("platform.system", return_value="Linux"))
        self.base = self.home / ".local/share/codex-teamwork"
        self.plugin = self.base / "market/plugins/codex-pair"
        (self.plugin / ".codex-plugin").mkdir(parents=True)
        (self.plugin / ".codex-plugin/plugin.json").write_text('{"name":"codex-pair"}')
        (self.plugin / "main.py").touch()
        self.repo = self.home / "project"
        self.repo.mkdir()
        (self.repo / "keep").write_text("do not remove")
        self.vault = use_test_vault(self)
        self.project = Project(self.repo, self.base / "projects" / ("a" * 64))
        with patch.object(account, "identity", AsyncMock(return_value="local")):
            await self.project.create("owner")
        self.project.db.close()
        (self.base / "folders.json").write_text(json.dumps([str(self.repo)]))
        (self.base / "private-notes").write_text("keep")
        self.cli = Mock(return_value="codex")

    def remove(self, plan):
        api["remove"](self.base, plan, self.cli, Mock())

    def test_removal_summary_matches_keep_choice_in_both_languages(self):
        preserve = api["plan"](self.base)
        purge = api["plan"](self.base, True)
        self.assertIn("сохранятся",api["describe"](preserve))
        self.assertIn("will be kept",api["describe"](preserve,english=True))
        self.assertIn("удалены",api["describe"](purge))
        self.assertIn("deletes local profiles",api["describe"](purge,english=True))
        self.assertIn("Project source directories",api["describe"](purge,english=True))

    def test_keep_by_default(self):
        self.remove(api["plan"](self.base))
        self.assertTrue(self.project.config.is_file())
        self.assertEqual(len(self.vault.items), 1)
        self.assertFalse(self.plugin.exists())
        self.assertTrue((self.repo / "keep").exists())
        self.cli.assert_not_called()

    def test_active_desktop_chat_prevents_removal_and_revoked_exchange_is_purged(self):
        channel=self.base/"chat-claude-desktop"
        channel.mkdir(mode=0o700)
        (channel/"active").write_text("stale")
        (self.base/"appearance.json").write_text("{}")
        with worker_lock(channel), self.assertRaisesRegex(ValueError, "Закройте панель"):
            self.remove(api["plan"](self.base, True))
        self.assertTrue(self.plugin.is_dir())
        self.remove(api["plan"](self.base,True))
        self.assertFalse(channel.exists())
        self.assertFalse((self.base/"appearance.json").exists())
        self.assertTrue((self.base/"private-notes").is_file())

    def test_purge_only_selected_installation(self):
        cache = self.base / "catalog-cache"
        cache.mkdir(mode=0o700)
        (cache / "timestamp.json").write_text("trusted")
        self.assertNotIn("catalog-cache", api["plan"](self.base)["paths"])
        with worker_lock(cache), self.assertRaises(ValueError):
            self.remove(api["plan"](self.base, True))
        self.assertTrue(cache.exists())
        self.remove(api["plan"](self.base, True))
        self.assertFalse(cache.exists())
        self.assertFalse(self.project.config.exists())
        self.assertFalse(self.vault.items)
        self.assertTrue((self.base / "private-notes").exists())
        self.assertTrue((self.repo / "keep").exists())

    def test_purge_explicitly_signs_out_of_only_the_isolated_session(self):
        folder = self.base / "codex-auto"
        folder.mkdir(mode=0o700)
        (folder / "login").touch()
        keep = api["plan"](self.base)
        self.assertFalse(keep["codex_logout"])
        approved = api["plan"](self.base, True)
        self.assertIn("автоответов", api["describe"](approved))
        with patch("codex_pair.codex_profile.manage", new_callable=AsyncMock) as manage:
            manage.side_effect = ValueError("unavailable")
            with self.assertRaises(ValueError):
                self.remove(approved)
            self.assertTrue(self.plugin.is_dir())
            manage.reset_mock()
            manage.side_effect = None
            self.remove(approved)
            manage.assert_awaited_once_with(self.base, login=False)
        self.assertFalse(folder.exists())

    def test_locked_or_changed_installation(self):
        with worker_lock(self.project.state), self.assertRaises(ValueError):
            self.remove(api["plan"](self.base, True))
        approved = api["plan"](self.base, True)
        (self.plugin / "main.py").write_text("changed")
        with self.assertRaisesRegex(ValueError, "изменилась"):
            self.remove(approved)
        self.assertTrue(self.plugin.is_dir())
        self.assertTrue(self.project.config.is_file())
        self.assertEqual(len(self.vault.items), 1)

    def test_restores_data_if_key_deletion_fails(self):
        approved = api["plan"](self.base, True)
        with (
            patch.object(self.vault, "delete_password", side_effect=RuntimeError()),
            self.assertRaises(ValueError),
        ):
            self.remove(approved)
        self.assertTrue(self.project.config.is_file())
        self.assertTrue(self.plugin.exists())
        self.assertEqual(len(self.vault.items), 1)

    def test_rejects_foreign_root(self):
        with self.assertRaises(ValueError):
            api["plan"](self.repo, True)

    def test_detach_failure_does_not_remove_files(self):
        data = {
            "mcpServers": {
                "codex_pair": {
                    "args": [
                        str(self.plugin / "main.py"),
                        "--provider",
                        "codex",
                        "mcp",
                    ]
                }
            }
        }
        (self.plugin / ".mcp.json").write_text(json.dumps(data))
        with patch(
            "subprocess.run", side_effect=subprocess.CalledProcessError(1, ["codex"])
        ) as run:
            with self.assertRaisesRegex(ValueError, "codex"):
                self.remove(api["plan"](self.base, True))
            self.assertEqual(
                run.call_args.args[0],
                ["codex", "plugin", "remove", "codex-pair@codex-pair-local"],
            )
        self.assertTrue(self.plugin.is_dir())
        self.assertTrue(self.project.config.is_file())

    def test_remove_preserves_modified_shortcut(self):
        gui = runpy.run_path(str(ROOT / "scripts/graphical.py"))
        gui["shortcut"](self.base.as_posix(), "Linux")
        launcher = self.home / ".local/share/applications/agent-teamwork-panel.desktop"
        launcher.write_text("custom")
        self.remove(api["plan"](self.base))
        self.assertEqual(launcher.read_text(), "custom")
