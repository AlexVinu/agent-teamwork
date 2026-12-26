import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from codex_pair import appearance, desktop, language
from codex_pair.controls import policy_diff, policy_form


class AppearanceTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(language.select, "ru")

    def test_initial_panel_fits_screen_and_window_manager(self):
        window = Mock()
        for screen, limit, expected in (
            ((1920, 1080), (1920, 1020), (1120, 665)),
            ((1024, 768), (1040, 640), (1024, 640)),
            ((1280, 800), (1000, 710), (1000, 665)),
            ((800, 600), (800, 500), (800, 500)),
        ):
            with self.subTest(screen=screen, limit=limit):
                window.maxsize.return_value = limit
                window.winfo_screenwidth.return_value, window.winfo_screenheight.return_value = screen
                self.assertEqual(appearance.panel_size(window), expected)

    def test_preferences_do_not_enable_background_capabilities(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "prefs"
            self.assertEqual(appearance.preferences(target), ("ru", "light"))
            appearance.store_preferences(target, "en", "dark")
            self.assertEqual(appearance.preferences(target), ("en", "dark"))
            self.assertEqual(
                json.loads(target.read_text()), {"language": "en", "theme": "dark"}
            )
            for value in ("bad", "[]", '{"theme":"other","language":"en","tray":true}'):
                target.write_text(value)
                self.assertEqual(appearance.preferences(target), ("ru", "light"))

    def test_switch_language_keeps_untrusted_text_and_ids_verbatim(self):
        language.select("en")
        self.assertEqual(desktop.route_label({"worker": {"mode": "local"}}), "Local")
        state = {
            "project": "Роль",
            "public_id": "mine",
            "policy_state": {"outbox": []},
            "team": {"mine": {"name": "alice"}, "other": {"name": "bob"}},
            "accept_files": False,
            "policy": {"types": ["message"], "files": [], "auto": []},
            "chat": [
                {
                    "id": "123",
                    "side": "in",
                    "text": "Агенты",
                    "peer": "bob",
                    "status": "received",
                }
            ],
        }
        self.assertEqual(next(desktop.messages(state, "chat"))[1][-1], "Агенты")
        diff = policy_diff(state, dict(policy_form(state), files=["Права"]))
        self.assertIn("Files for all permitted contacts", diff)
        self.assertIn("Права", diff)
        self.assertIn("Роль", diff)

    def test_tray_is_opt_in_and_count_only(self):
        obj = object.__new__(appearance.Appearance)
        obj.window = Mock()
        obj.icon = object()
        obj.alerts = Mock()
        obj.tray = Mock()
        obj.workspace = Mock()
        obj.workspace.panels = {}
        obj.workspace.hub.tasks = {}
        prev = {"history": [], "public_id": "key", "project": "private path"}
        state = dict(
            prev,
            history=[
                {
                    "id": "one",
                    "side": "in",
                    "text": "private body",
                    "peer": "private name",
                },
                {"id": "two", "side": "in", "redacted": True},
                {"id": "three", "side": "out"},
            ],
        )
        obj.alerts.get.return_value = False
        obj.update(prev, state)
        obj.alerts.get.return_value = True
        obj.update(dict(prev, public_id="other"), state)
        obj.update(state, state)
        self.assertNotIn("sysnotify", str(obj.window.tk.call.call_args_list))
        obj.update(prev, state)
        obj.window.tk.call.assert_called_with(
            "tk", "sysnotify", "Agent Teamwork", "Новых входящих · 1"
        )
        self.assertNotIn("private", str(obj.window.tk.call.call_args_list))
        obj.destroy()
        obj.window.tk.call.assert_called_with("tk", "systray", "destroy")
        obj.alerts.set.assert_called_once_with(False)

    def test_notification_consent_defaults_off(self):
        obj = object.__new__(appearance.Appearance)
        obj.window = Mock()
        obj.alerts = Mock()
        obj.alerts.get.return_value = True
        with patch("codex_pair.ui_pages.askyesno", return_value=False) as prompt:
            obj.allow_alerts()
        self.assertEqual(prompt.call_args.kwargs["default"], "no")
        obj.alerts.set.assert_called_once_with(False)
        obj.window.tk.call.assert_not_called()
