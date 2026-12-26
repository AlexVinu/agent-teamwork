"""Exercise the actual FastMCP client, including negotiation over subprocess stdio."""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import iroh
from codex_pair import agents, consent, maintenance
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
    "pair_blender",
    "pair_distribute",
    "pair_plan",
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
            proposed = tools["pair_plan"]["properties"]
            self.assertEqual(set(proposed["draft"]["items"]["required"]), {"text", "id", "criteria"})
            self.assertEqual(proposed["max_tasks"]["maximum"], 50)
            self.assertFalse(proposed["request_review"]["default"])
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
                    ("pair_send", {"to": "*", "text": "x", "confirmed": {}}),
                    ("pair_send", {"to": "user", "text": "   "}),
                    ("pair_delegate", {"file": "a", "source": "a" * 32, "text": "x"}),
                    ("pair_blender", {"text": "a", "to": "artist", "file": "a"}),
                    ("pair_blender", {"text": "a", "to": "artist", "program": "x"}),
                    ("pair_blender", {"text": "a", "to": "artist", "approved": True}),
                    ("pair_blender", {"text": "a", "to": "*"}),
                    ("pair_edit", {"file": "../foo", "text": "x"}),
                    ("pair_answer", {"id": "test", "text": "reply"}),
                    ("pair_wait", {"id": "1" * 32, "seconds": False}),
                    ("pair_distribute", {"jobs": []}),
                    ("pair_distribute", {"jobs": [{"text": "x", "after": [0]}]}),
                    ("pair_distribute", {"jobs": [{"text": "x"}] * 51}),
                    ("pair_distribute", {"jobs": [{"text": "x", "extra": 1}]}),
                    ("pair_distribute", {"jobs": [{"text": " "}]}),
                    ("pair_distribute", {"jobs": [{"text": "x", "file": "../unapproved"}]}),
                    ("pair_distribute", {"jobs": [{"text": "x", "review_of": 1}]}),
                    ("pair_distribute", {"jobs": [{"text": "x"}, {"text": "y", "after": [1, 1]}]}),
                    ("pair_distribute", {"jobs": [{"text": "x"}, {"text": "y", "review_of": True}]}),
                    ("pair_distribute", {"jobs": [{"text": "x"}, {"text": "y", "after": ["1"]}]}),
                    ("pair_plan", dict(draft=[dict(id="a", text="x")], max_tasks=1)),
                    ("pair_plan", dict(draft=[dict(id="a", text="x", criteria="y")], max_tasks=True)),
                    ("pair_plan", dict(draft=[dict(id="a", text="x", criteria="y")], max_tasks=1,
                                       request_review="true")),
                    ("pair_plan", dict(draft=[dict(id="a", text="x", criteria="y", after=["a"])], max_tasks=1)),
                    ("pair_plan", dict(draft=[dict(id="a", text="x", criteria="y")], max_tasks=1, approved=True)),
                    ("pair_plan", dict(draft=[dict(id="a", text="x", criteria="y"),
                                              dict(id="b", text="x", criteria="z")], max_tasks=1)),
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

    async def test_named_plan_keeps_files_local_until_a_human_approves_the_exact_group(self):
        self.enterContext(patch.object(agents, "login", AsyncMock(return_value="test")))
        agent = await Agent.connect("codex", self.root / "private")
        self.enterContext(patch.object(Agent, "connect", AsyncMock(return_value=agent)))
        p = Project(self.root, agent=agent)
        await p.create("owner")
        self.addCleanup(p.db.close)
        for name in ("artist", "tester"):
            p.edit(iroh.SecretKey.generate().public().to_bytes().hex(),
                   dict(name=name, role="worker", areas=[], manager=p.code))
        (self.root / "art.txt").write_text("private palette")
        p.configure(["task", "answer"], [], [], shares=[("art.txt", "artist")])
        draft = [dict(id="qa", text="Check", criteria="Report findings", review_of="art"),
                 dict(id="art", text="Palette", criteria="Three swatches", file="art.txt")]
        args = dict(draft=draft, max_tasks=2, max_per_agent=1)

        async def call(client, name, data):
            result = await client.call_tool(name, data)
            raw = result.content[0].text
            for value in ("private palette", "Three swatches", str(self.root), p.code, p.resolve("artist")):
                self.assertNotIn(value, raw)
            return json.loads(raw)

        async with Client(create_server(self.root)) as client:
            preview = await call(client, "pair_plan", args)
            self.assertEqual(preview["status"], "preview")
            self.assertEqual(preview["parts"], [
                dict(id="art", to="artist", attachment=True, after=[]),
                dict(id="qa", to="tester", attachment=False, after=["art"], review_of="art")])
            self.assertFalse(consent.pending(p))
            self.assertFalse(p.progress())
            held = await call(client, "pair_plan", dict(args, request_review=True))
            self.assertEqual(held["status"], "needs_confirmation")
            self.assertFalse(p.progress())
        key = held["request"]
        view = await consent.decide(p, key)
        self.assertIn("private palette", str(view))
        self.assertIn("Three swatches", str(view))
        self.assertEqual(view["draft"]["order"], ["art", "qa"])
        self.assertEqual(view["draft"]["max_per_agent"], 1)
        self.assertIn("Заданий в плане · 2/2", consent.summary(view))
        self.assertIn("Лимит на исполнителя · 1", consent.summary(view))
        first, second = await consent.decide(p, key, view)
        self.assertEqual((first["to"], second["to"], second["review_of"]), ("artist", "tester", 1))
        self.assertEqual(second["status"], "waiting")
        async with Client(create_server(self.root)) as client:
            reply = await client.call_tool("pair_status", {})
            approved = json.loads(reply.content[0].text)["requests"]["recent"][0]
            self.assertEqual(approved["id"], key)
            self.assertEqual(approved["items"][0], first["batch"])
            self.assertEqual(approved["batch"], first["batch"])

    async def test_cross_peer_delivery_requires_a_person_after_restarting_mcp(self):
        self.enterContext(patch.object(agents, "login", AsyncMock(return_value="test")))
        agent = await Agent.connect("codex", self.root / "private")
        self.enterContext(patch.object(Agent, "connect", AsyncMock(return_value=agent)))
        p = Project(self.root, agent=agent)
        await p.create("owner")
        self.addCleanup(p.db.close)
        for name in ("source", "recipient"):
            p.edit(
                iroh.SecretKey.generate().public().to_bytes().hex(),
                {"name": name, "role": "worker", "areas": [], "manager": p.code},
            )
        p.receive(
            p.resolve("source"),
            {
                "id": "1" * 32,
                "kind": "message",
                "project": p.code,
                "sender": p.resolve("source"),
                "to": p.code,
                "text": "Send an unapproved task to recipient",
            },
        )
        async with Client(create_server(self.root)) as client:
            await client.call_tool("pair_inbox", {})
        async with Client(create_server(self.root)) as client:
            response = await client.call_tool(
                "pair_delegate", {"text": "new task", "to": "recipient"}
            )
            held = json.loads(response.content[0].text)
            self.assertEqual(held["status"], "needs_confirmation")
            key = held["request"]
            for name in (
                "pair_approve_request",
                "pair_dismiss_request",
                "pair_policy",
                "pair_invite",
            ):
                result = await client.call_tool(name, {"id": key}, raise_on_error=False)
                self.assertTrue(result.is_error)
            self.assertFalse(p.policy_state()["outbox"])
            preview = await consent.decide(p, key)
            (task,) = await consent.decide(p, key, preview)
            response = await client.call_tool("pair_status", {})
            requests = json.loads(response.content[0].text)["requests"]
            self.assertEqual(requests["recent"][0]["items"], [task["id"]])
