import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from codex_pair import account, agents
from codex_pair.agents import Agent
from codex_pair.files import project_dir
from codex_pair.link import Link
from codex_pair.store import Project
from fake_vault import use_test_vault


class Accounts(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        use_test_vault(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "data"
        self.repo = self.root / "repo"
        self.repo.mkdir()
        fake = patch.object(agents, "login", AsyncMock(return_value="one@localhost"))
        self.login = fake.start()
        self.addCleanup(fake.stop)

    def project(self, agent):
        p = Project(self.repo, agent=agent)
        self.addCleanup(lambda: p.db and p.db.close())
        return p

    async def test_generation_is_serial_per_account_across_projects(self):
        agent = await Agent.connect("codex", self.home)
        other = self.root / "other"
        other.mkdir()
        first = Link(self.project(agent), 1)
        second = Link(Project(other, agent=agent), 1)
        with first.generation_slot(), self.assertRaises(OSError), second.generation_slot():
            self.fail("overlapping generation")
        with second.generation_slot():
            self.assertEqual(second.left, 1)

    async def test_same_folder_independent_accounts(self):
        a, b = [
            self.project(await Agent.connect(k, self.home)) for k in ("codex", "claude")
        ]
        await a.create("alex")
        await b.create()
        self.assertNotEqual(a.state, b.state)
        self.assertNotEqual(a.code, b.code)
        a.edit(
            b.code, {"name": "astra", "role": "worker", "areas": [], "manager": None}
        )
        b.adopt(a.doc, a.code)
        job = a.send("task", "check")[0]
        self.assertFalse(b.history())
        b.receive(a.code, a.read(job["id"]))
        reply = b.send("answer", "done", parent=job["id"])[0]
        a.receive(b.code, b.read(reply["id"]))
        self.assertEqual((await a.wait(job["id"], 0))["text"], "done")
        a.configure(["message"], [], [])
        self.assertIn("task", b.policy["types"])
        self.assertNotIn("one@localhost", a.config.read_text())
        self.assertEqual(a.agent.id, (await Agent.connect("codex", self.home)).id)
        self.login.return_value = "two@localhost"
        with self.assertRaises(ValueError):
            await a.verify()
        c = self.project(await Agent.connect("codex", self.home))
        await c.create()
        self.assertFalse(c.history())
        self.assertNotEqual(a.state, c.state)

    async def test_legacy_and_backup(self):
        state = self.home / "projects" / project_dir(self.repo).name
        old = Project(self.repo, state)
        with patch.object(account, "codex_login", self.login):
            await old.create("alex")
        old.db.close()
        profile = json.loads(old.config.read_bytes())
        del profile["provider"]
        old.config.write_text(json.dumps(profile))
        p = self.project(await Agent.connect("codex", self.home))
        await p.verify()
        self.assertEqual(p.code, old.code)
        password = "demo local profile only"
        archive = p.backup(password)
        with self.assertRaises(ValueError):
            await self.project(await Agent.connect("claude", self.home)).create(
                backup=archive, password=password
            )
        restored = self.project(await Agent.connect("codex", self.root / "another"))
        await restored.create(backup=archive, password=password)
        self.assertEqual(restored.code, p.code)


class Providers(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        use_test_vault(self)

    async def test_claude(self):
        with patch.object(agents, "claude_cli", AsyncMock()) as cli:
            cli.return_value = json.dumps(
                {
                    "loggedIn": True,
                    "authMethod": "claude.ai",
                    "email": "Alex@Localhost",
                }
            )
            self.assertEqual(await agents.login("claude"), "alex@localhost")
            cli.return_value = '{"loggedIn": true, "authMethod":"api_key"}'
            with self.assertRaises(ValueError):
                await agents.login("claude")

            def response(text):
                return "\n".join(
                    json.dumps(item)
                    for item in [
                        {
                            "type": "system",
                            "subtype": "init",
                            "tools": [],
                            "mcp_servers": [],
                        },
                        {
                            "type": "assistant",
                            "message": {"content": [{"type": "text", "text": text}]},
                        },
                        {
                            "type": "result",
                            "subtype": "success",
                            "num_turns": 1,
                            "permission_denials": [],
                            "is_error": False,
                            "result": text,
                        },
                    ]
                )

            cli.return_value = response("ok")
            with tempfile.TemporaryDirectory() as tmp:
                agent = Agent("claude", "test", Path(tmp))
                self.assertEqual(await agent.solve({"text": "test"}), "ok")
            args, prompt = cli.call_args.args
            self.assertEqual(args[args.index("--tools") + 1], "")
            self.assertIn("--strict-mcp-config", args)
            self.assertIn("test", prompt)
            self.assertEqual(cli.call_args.kwargs["expected"], "test")
            cli.return_value = response("sk-" + "a" * 32)
            with self.assertRaisesRegex(ValueError, "секрет"):
                await agent.solve({"text": "test"})

    async def test_codex_login_uses_only_read_account(self):
        import asyncio

        class FakeProcess:
            def __init__(self):
                self.stdout = asyncio.StreamReader()
                self.stdin = self
                self.methods = []

            def write(self, data):
                request = json.loads(data)
                self.methods.append(request["method"])
                if "id" not in request:
                    return
                result = {}
                if request["method"] == "account/read":
                    if request["params"] != {"refreshToken": False}:
                        raise AssertionError("Unexpected token operation")
                    result = {"account": {"type": "chatgpt", "email": "User@Localhost"}}
                self.stdout.feed_data(json.dumps({"id":request["id"], "result":result}).encode() + b"\n")

            async def drain(self):
                pass

        client = FakeProcess()
        self.assertEqual(await account.read_account(client), "user@localhost")
        self.assertEqual(client.methods, ["initialize", "initialized", "account/read"])

    async def test_gemini_metadata(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(Path, "home", return_value=Path(tmp)),
        ):
            path = Path(tmp) / ".gemini/google_accounts.json"
            path.parent.mkdir()
            path.write_text('{"active":"Alex@Localhost"}')
            self.assertEqual(await agents.login("gemini"), "alex@localhost")
            path.write_text('{"active":null}')
            with self.assertRaises(ValueError):
                await agents.login("gemini")
