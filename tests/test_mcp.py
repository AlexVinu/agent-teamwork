"""Exercise the actual FastMCP client, including negotiation over subprocess stdio."""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from codex_pair import agents, maintenance
from codex_pair.agents import Agent
from codex_pair.mcp_server import create_server
from codex_pair.store import Project
from fake_vault import use_test_vault

with patch.dict(os.environ, FASTMCP_ENV_FILE=os.devnull, FASTMCP_TELEMETRY_MODE="off"):
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport

CLI = Path(__file__).resolve().parents[1] / "plugins/codex-pair/main.py"
PUBLIC = {
    "pair_status",
    "pair_send",
    "pair_delegate",
    "pair_distribute",
    "pair_progress",
    "pair_collect",
    "pair_review",
    "pair_answer",
    "pair_inbox",
    "pair_read",
    "pair_wait",
    "pair_edit",
}


class MCP(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        use_test_vault(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.dict(os.environ))

    async def test_stdio_no_login_and_no_dotenv(self):
        (self.root / ".env").write_text("FASTMCP_LOG_LEVEL=not-a-valid-level\n")
        log = self.root / "stderr.txt"
        transport = StdioTransport(
            command=sys.executable,
            args=["-IB", str(CLI), "--provider", "gemini", "mcp"],
            cwd=str(self.root),
            env={"HOME": str(self.root), "USERPROFILE": str(self.root)},
            log_file=log,
            keep_alive=False,
        )
        marker = "sk-" + "x" * 36
        async with asyncio.timeout(35), Client(transport) as client:
            tools = {t.name: t.input_schema for t in await client.list_tools()}
            self.assertEqual(set(tools), PUBLIC)
            self.assertTrue(all(not t["additionalProperties"] for t in tools.values()))
            self.assertEqual(tools["pair_wait"]["properties"]["seconds"]["maximum"], 90)
            item = tools["pair_distribute"]["properties"]["jobs"]["items"]
            self.assertFalse(item["additionalProperties"])
            self.assertTrue(item["properties"]["after"]["uniqueItems"])
            for name, args in (
                ("pair_status", {}),
                ("pair_status", {"project": marker}),
                ("pair_policy", {"types": ["task"]}),
                ("pair_distribute", {"jobs": [{"text": marker, "role": "owner"}]}),
                ("pair_wait", {"id": marker, "seconds": "5"}),
            ):
                reply = await client.call_tool(name, args, raise_on_error=False)
                self.assertTrue(reply.is_error, name)
                self.assertNotIn(marker, str(reply.content))
        self.assertNotIn(marker, log.read_text(encoding="utf-8"))

    async def test_strict_before_any_login(self):
        server = create_server(self.root)
        with patch.object(Agent, "connect", AsyncMock()) as connect:
            async with Client(server) as client:
                for name, args in (
                    ("pair_wait", {"seconds": -1, "id": "test"}),
                    ("pair_collect", {"seconds": 91, "batch": "test"}),
                    ("pair_wait", {"seconds": False, "id": "test"}),
                    ("pair_send", {"to": "user", "text": "msg", "parent": "fake"}),
                    ("pair_send", {"to": "user"}),
                    ("pair_distribute", {"jobs": []}),
                    ("pair_distribute", {"jobs": [{"text": "x", "after": [0]}]}),
                    ("pair_distribute", {"jobs": [{"text": "x"}] * 51}),
                    ("pair_distribute", {"jobs": [{"text": "x", "extra": 1}]}),
                ):
                    reply = await client.call_tool(name, args, raise_on_error=False)
                    self.assertTrue(reply.is_error, (name, args))
            connect.assert_not_awaited()

    async def test_verified_project_and_concurrent_wait(self):
        login = self.enterContext(
            patch.object(agents, "login", AsyncMock(return_value="test"))
        )
        agent = await Agent.connect("codex", self.root / "private")
        project = Project(self.root, agent=agent)
        await project.create("owner")
        self.addCleanup(project.db.close)
        other = Project(self.root / "private", agent=agent)
        await other.create()
        self.addCleanup(other.db.close)
        project.edit(
            other.code,
            {"name": "dev", "role": "worker", "areas": [], "manager": project.code},
        )
        server = create_server(self.root)
        self.enterContext(patch.object(Agent, "connect", AsyncMock(return_value=agent)))
        async with Client(server) as client:

            async def invoke(name, **args):
                result = await client.call_tool("pair_" + name, args)
                return json.loads(result.content[0].text)

            self.assertEqual((await invoke("status"))["public_id"], project.code)
            (job,) = await invoke("delegate", text="test", to="dev")
            wait = asyncio.create_task(invoke("wait", id=job["id"], seconds=1))
            self.assertEqual((await invoke("read", id=job["id"]))["text"], "test")
            self.assertEqual((await wait)["status"], "pending")
            with patch.object(maintenance, "session", side_effect=ValueError("stop")):
                blocked = await client.call_tool(
                    "pair_status", {}, raise_on_error=False
                )
                self.assertTrue(blocked.is_error)
            login.return_value = "different"
            blocked = await client.call_tool("pair_status", {}, raise_on_error=False)
            self.assertTrue(blocked.is_error)
            self.assertNotIn(project.code, str(blocked.content))
