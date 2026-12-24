"""Shared actions, isolated approvals, and native read models without a GUI."""

import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import check_translations
from codex_pair import account, changes, consent, language, screens, tools
from codex_pair.agents import Agent
from codex_pair.store import Project
from fake_vault import use_test_vault
from test_team import identity, member


class Inputs(unittest.IsolatedAsyncioTestCase):
    async def test_validation_precedes_account_and_authority_checks(self):
        marker = "private argument"
        entry = Path(__file__).resolve().parents[1] / "plugins/codex-pair/main.py"
        with patch.object(sys, "path", sys.path.copy()):
            api = runpy.run_path(str(entry))
        with patch.object(Agent, "connect", AsyncMock()) as connect:
            for argv in (
                ["send", "--to", marker, "msg"],
                ["read", marker],
                ["collect", "a" * 32, "--seconds", "91"],
                ["delegate", "msg", "--source", "a" * 32, "--file", "x"],
                ["answer", "b" * 32, " "],
                ["edit", "../x", marker],
            ):
                with self.subTest(op=argv[0]), patch.object(sys, "argv", ["pair", *argv]):
                    with self.assertRaises(ValueError) as failure:
                        await api["execute"](api["parse"]())
                    self.assertNotIn(marker, str(failure.exception))
            connect.assert_not_awaited()
        for op, args in (
            ("delegate", {"to": "*", "text": marker}),
            ("send", {"to": "peer", "text": marker, "confirmed": {}}),
            ("send", {"to": "peer", "text": marker, "parent": "f" * 32}),
            ("answer", {"id": "a" * 32, "text": marker, "to": "peer"}),
            ("edit", {"file": "a", "source": "a" * 32, "text": marker}),
            ("distribute", {"jobs": [{"text": marker, "after": [1]}]}),
            ("send", {"to": "peer", "text": "a", marker: "b"}),
            ("approve_request", {}), ("publish", {}), ("reference", {}),
        ):
            with self.subTest(operation=op):
                for call in (tools.action, consent.submit, consent.dispatch):
                    with self.assertRaises(ValueError) as failure:
                        await call(None, op, args)
                    self.assertNotIn(marker, str(failure.exception))

    def test_strict_defaults_and_verbatim_content(self):
        data = {"text": "  e\u0301\n\r 界  ", "to": "*"}
        self.assertEqual(tools.arguments("send", data), data)
        self.assertEqual(tools.arguments("status", {}), {})
        self.assertEqual(tools.arguments("wait", {"id": "a" * 32}), {"id": "a" * 32})
        for invalid in ("0", 0.0, False, [], None, 91):
            with self.assertRaises(ValueError):
                tools.arguments("wait", {"id": "a" * 32, "seconds": invalid})
        with self.assertRaises(ValueError):
            tools.arguments("delegate", {"text": "x" * 16001})


class Decisions(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        use_test_vault(self)
        self.enterContext(patch.object(account, "identity", identity))
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        work = root / "work"
        work.mkdir()
        self.p = Project(work, root / "state")
        await self.p.create("alpha")
        self.addCleanup(self.p.db.close)
        for name in ("beta", "gamma"):
            other = Project(work, root / name)
            await other.create()
            self.addCleanup(other.db.close)
            self.p.edit(other.code, member(name))

    async def test_preserve_exact_recipient_and_rollback_nested_failure(self):
        p = self.p
        p.configure(["task"], [], [], fallback=["beta", "gamma"])
        args = {"text": "please check"}
        view = await consent.dispatch(p, "delegate", args)
        self.assertFalse(p.policy_state()["outbox"])
        with p.transaction():
            with self.assertRaises(ValueError):
                await consent.dispatch(p, "delegate", args, dict(view, operation="send"))
        self.assertFalse(p.policy_state()["outbox"])
        item, = await consent.dispatch(p, "delegate", args, view)
        self.assertEqual(item["to"], view["deliveries"][0]["recipient"])
        self.assertFalse(p.db.execute("SELECT 1 FROM fallback WHERE active=1").fetchone())
        self.assertEqual(p.reroute(p.resolve(item["to"]), set(p.team)), 0)
        self.assertEqual(p.policy_state()["outbox"], [item["id"]])

    async def test_same_text_cannot_turn_delegation_into_edit(self):
        p = self.p
        (p.root / "a.txt").write_bytes(b"approved file\n")
        p.configure(["task"], ["a.txt"], [])
        for args in [
            ("init", "-b", "main"), ("config", "core.autocrlf", "false"),
            ("config", "user.name", "Test"), ("config", "user.email", "test@localhost"),
            ("add", "a.txt"), ("commit", "-m", "base"),
        ]:
            changes.git(p, *args)
        changes.configure(p, "commit", ["a.txt"])
        edit = {"to": "beta", "text": "work", "file": "a.txt"}
        task = dict(edit, text=changes.PREFIX + edit["text"])
        proposal = await consent.dispatch(p, "delegate", task)
        intended = await consent.dispatch(p, "edit", edit)
        self.assertEqual(proposal["deliveries"], intended["deliveries"])
        with self.assertRaises(ValueError):
            await consent.dispatch(p, "edit", edit, proposal)
        with self.assertRaises(ValueError):
            await consent.dispatch(p, "delegate", task, intended)
        self.assertFalse(changes.reservations(p))
        self.assertFalse(p.policy_state()["outbox"])
        item = await consent.dispatch(p, "edit", edit, intended)
        self.assertEqual(changes.reservations(p)["a.txt"]["id"], item["id"])
        with self.assertRaises(ValueError):
            await consent.dispatch(p, "edit", edit)

    def test_screen_data_keeps_untrusted_strings_and_separates_capabilities(self):
        self.addCleanup(language.select, "ru")
        self.assertFalse(screens.overview(None).can_start)
        self.assertFalse(list(screens.agents(None)))
        state = dict(screens.snapshot(self.p), running=False)
        self.assertTrue(screens.overview(state).owner)
        self.assertTrue(screens.overview(state).can_start)
        peer = self.p.resolve("beta")
        state["team"][peer].update(role="Владелец", routing=[], status="Ответ")
        state["current_tasks"][peer] = "Агенты"
        language.select("en")
        values = next(v for _, key, _, v in screens.agents(state) if key == peer)
        self.assertEqual((values[1], values[2], values[-1]), ("Ответ", "Владелец", "Агенты"))
        state.update(public_id=peer, worker={"mode": "local"}, chat_until=42)
        view = screens.overview(state)
        self.assertFalse(view.owner)
        self.assertFalse(view.head)
        self.assertFalse(view.can_start)
        self.assertTrue(view.can_stop)
        state["edits"] = [dict(id="abc", path="Владелец", state="committed", sha=None)]
        key, row = next(screens.rows(state, "edits"))
        self.assertEqual((key, row[0]), ("abc", "Владелец"))
        self.assertNotEqual(row[1], "Локальный коммит")

    def test_dashboard_dictionary_is_complete_without_external_tools(self):
        labels = check_translations.dictionary()
        self.assertIn("Осталось попыток · {n}", labels)
        for key, translation in labels.items():
            self.assertTrue(translation.strip())
            self.assertEqual(check_translations.fields(key), check_translations.fields(translation))
