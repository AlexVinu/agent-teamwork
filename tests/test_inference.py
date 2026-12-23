import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from codex_pair.agents import Agent
from codex_pair.inference import Model
from codex_pair.store import Project
from fake_vault import use_test_vault


class Inference(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        use_test_vault(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.posts = []
        self.pending = asyncio.Event()
        self.closed = asyncio.Event()
        self.message = {"content": "5"}
        self.status = 200
        server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        self.settings = {
            "model": "qwen-test",
            "port": server.sockets[0].getsockname()[1],
        }

    async def handle(self, reader, writer):
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode()
            if head.startswith("GET /v1/models "):
                data = {"data": [{"id": "qwen-test"}, {"id": "other"}]}
            elif head.startswith("POST /v1/chat/completions "):
                length = int(head.split("Content-Length: ")[1].split()[0])
                self.posts.append(json.loads(await reader.readexactly(length)))
                if not self.message:
                    self.pending.set()
                    await reader.read()
                    self.closed.set()
                    return
                data = {"choices": [{"message": self.message}]}
            else:
                return
            raw = json.dumps(data).encode()
            writer.write(
                f"HTTP/1.1 {self.status} Test\r\nContent-Length: {len(raw)}\r\nLocation: /other\r\n\r\n".encode()
                + raw
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_local_identity_and_response(self):
        agent = await Agent.connect("local", self.base, settings=self.settings)
        project = Project(self.base, agent=agent)
        await project.create("worker")
        self.addCleanup(project.db.close)
        await project.verify()
        self.assertEqual(
            await agent.solve({"text": "2+3", "sender": "private-id"}), "5"
        )
        self.assertNotIn("private-id", json.dumps(self.posts))
        self.assertNotIn("tools", self.posts[0])
        self.assertEqual(self.posts[0]["model"], "qwen-test")
        with self.assertRaises(ValueError):
            await agent.solve({"text": "x", "file": {"content": "private"}})
        self.assertEqual(len(self.posts), 1)

    async def test_fail_closed(self):
        model = Model(**self.settings)
        with self.assertRaises(ValueError):
            await Model("missing", model.port).probe()
        with self.assertRaises(ValueError):
            await model.solve({"text": "x" * 20000}, self.base)
        self.message = {"content": "x", "tool_calls": [{}]}
        with self.assertRaises(ValueError):
            await model.solve({"text": "x"}, self.base)
        self.status = 302
        with self.assertRaisesRegex(ValueError, "302"):
            await model.probe()
        with self.assertRaises(ValueError):
            Model("x", True)

    async def test_busy_and_cancel(self):
        model = Model(**self.settings)
        self.message = None
        job = asyncio.create_task(model.solve({"text": "x"}, self.base))
        try:
            await asyncio.wait_for(self.pending.wait(), 3)
            with self.assertRaises(OSError):
                await model.solve({"text": "y"}, self.base)
        finally:
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)
        await asyncio.wait_for(self.closed.wait(), 3)
        self.assertEqual(len(self.posts), 1)

    async def test_two_local_profiles_delegate_without_cloud(self):
        from codex_pair.dashboard import Workspace

        workspace = Workspace(self.base / "state")
        self.addCleanup(workspace.close)

        async def call(op, agent=None, **data):
            return await workspace.call(
                dict(op=op, root=str(self.base.resolve()), agent=agent, **data)
            )

        owner = (await call("connect", provider="local", settings=self.settings))["id"]
        team = await call("open", owner, mode="owner", name="first")
        worker = (
            await call(
                "connect",
                provider="local",
                settings={**self.settings, "model": "other"},
            )
        )["id"]
        self.assertNotEqual(owner, worker)
        await call("open", worker, mode="member")
        await call(
            "local_join",
            owner,
            neighbor=worker,
            consent_owner=team["public_id"],
            revision=team["revision"],
            name="second",
            role="worker",
            manager=None,
            areas=[],
        )
        for profile, peer in ((owner, "second"), (worker, "first")):
            await call(
                "policy",
                profile,
                types=["task", "answer"],
                peers=[peer],
                auto=[peer] if profile == worker else [],
                daily=1,
                files=[],
                accept=False,
            )
            await call(
                "start",
                profile,
                network="local",
                presence="yes",
                count=int(profile == worker),
            )
        group = (await call("distribute", owner, args={"jobs": [{"text": "2+3"}]}))[
            "result"
        ][0]["batch"]
        async with asyncio.timeout(10):
            while True:
                result = (await call("collect", owner, batch=group))["result"]
                if result["status"] == "complete":
                    break
                await asyncio.sleep(0.2)
        self.assertEqual(result["parts"][0]["text"], "5")
        self.assertEqual(self.posts[0]["model"], "other")
        self.assertEqual((await call("status", worker))["auto_usage"]["used"], 1)
        await call("stop_all")
