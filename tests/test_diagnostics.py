"""Synthetic profiles only. Positive selection also applies to mutable on-disk fields."""

import io
import json
import runpy
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import AsyncMock, patch

from codex_pair import __version__, agents, diagnostics, tools
from codex_pair.agents import Agent
from codex_pair.link import Link
from codex_pair.store import Project
from fake_vault import use_test_vault


class Diagnostics(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        use_test_vault(self)
        self.login = self.enterContext(patch.object(agents, "login", AsyncMock(return_value="private-account")))
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.agent = await Agent.connect("codex", folder / "data")
        work = folder / "private-work"
        work.mkdir()
        self.p = Project(work, agent=self.agent)
        await self.p.create("private-name")
        self.addCleanup(self.p.db.close)

    def test_select_known_fields_without_committing_the_callers_changes(self):
        p = self.p
        p.db.execute("BEGIN")
        p.insert("private-peer", "out", dict(id="private-id", kind="private-kind", text="private-text"))
        p.db.execute("UPDATE q SET status='private-state'")
        p.db.execute("INSERT INTO audit VALUES(12000,0,'private','private',NULL,NULL,0)")
        status = {
            "timestamp": time.time(), "mode": "private-mode", "contacts": {"private-peer": {}},
            "retry": "private-error", "delivery": {
                "first": "direct", "last": "private-host", "before": ["private-address"],
                "after": "local", "recovery_ms": "private-value", "disconnects": True,
                "private-key": "private-key",
            },
        }
        (p.state / "status.json").write_text(json.dumps(status))
        self.assertNotIn("delivery", tools.status(p)["worker"])
        with patch.object(diagnostics, "version", return_value="1.0.0+private"):
            result = diagnostics.report(p)
        self.assertTrue(p.db.in_transaction)
        p.db.rollback()
        self.assertTrue(result["audit"]["truncated"])
        self.assertEqual(result["queue"]["out"]["other"], {"other": 1})
        self.assertEqual(result["connection"], {
            "first": "direct", "last": None, "mode": None, "before": None, "after": "local",
            "disconnects": None, "recovery_ms": None,
        })
        self.assertNotIn("private", json.dumps(result))
        self.assertNotIn(p.code, json.dumps(result))
        self.assertEqual(diagnostics.report(p)["queue"], {"in": {}, "out": {}})
        self.assertFalse(p.db.in_transaction)

    def test_no_current_connection_does_not_invent_routes(self):
        p = self.p
        for data in ("{", "null", '{"timestamp":0}', '{"timestamp":"bad"}'):
            (p.state / "status.json").write_text(data)
            self.assertIsNone(diagnostics.report(p)["connection"])
        with self.assertRaises(ValueError):
            diagnostics.report(p, link=Link(Project(p.root)))

    def test_mixed_local_delivery_does_not_confirm_network_recovery(self):
        link = Link(self.p)
        link.mixed = True
        routes = link.delivery
        with patch.object(diagnostics.time, "monotonic", side_effect=[100, 103.5]):
            routes.delivered("relay")
            routes.delivered("local")
            routes.disconnected()
            routes.delivered("local")
            self.assertIsNone(routes.snapshot()["recovery_ms"])
            routes.disconnected()
            routes.delivered("direct")
        self.assertEqual(diagnostics.report(self.p, link=link)["connection"], {
            "mode": "mixed", "first": "relay", "last": "direct", "before": "relay",
            "after": "direct", "recovery_ms": 3500, "disconnects": 2,
        })

    async def test_report_requires_the_same_account_and_is_absent_from_model_tools(self):
        entry = Path(__file__).resolve().parents[1] / "plugins/codex-pair/main.py"
        with (
            patch.object(sys, "path", sys.path.copy()),
            patch.object(sys, "argv", ["pair", "--project", str(self.p.root), "report"]),
            patch.object(Agent, "connect", AsyncMock(return_value=self.agent)),
            redirect_stdout(io.StringIO()) as output,
        ):
            cli = runpy.run_path(str(entry))
            await cli["main"]()
            result = json.loads(output.getvalue())
            self.assertEqual(result["app"], __version__)
            self.assertEqual(result["scope"], "project")
            self.assertRegex(result["source"], "^[0-9a-f]{12}$")
            self.assertNotIn("private", output.getvalue())
            output.truncate(0)
            output.seek(0)
            self.login.return_value = "other"
            with self.assertRaisesRegex(ValueError, "Сменился аккаунт"):
                await cli["main"]()
            self.assertEqual(output.getvalue(), "")
        with self.assertRaises(ValueError):
            await tools.action(self.p, "report", {})
