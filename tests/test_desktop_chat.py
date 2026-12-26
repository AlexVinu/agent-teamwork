"""Manual desktop channels never assume an authenticated provider account."""

import asyncio
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

from codex_pair import agents, consent, desktop_export, maintenance
from codex_pair import desktop_chat as chat
from codex_pair.agents import Agent
from codex_pair.dashboard import Workspace
from codex_pair.link import Link
from codex_pair.local import LocalHub, LocalLink
from codex_pair.mcp_server import create_server
from codex_pair.store import Project
from fake_vault import use_test_vault

with patch.dict(os.environ, FASTMCP_ENV_FILE=os.devnull, FASTMCP_TELEMETRY_MODE="off"):
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport

CLIENT = "claude-desktop"
GEMINI = "gemini-desktop"
ROOT = Path(__file__).resolve().parents[1]
TOOLS = {"pair_inbox", "pair_send", "pair_answer"}


class ManualTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.vault = use_test_vault(self)
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.base = self.temp / "profiles"
        self.root = self.temp / "secret-project-name"
        self.root.mkdir()
        self.enterContext(patch.object(maintenance, "BASE", self.base))
        self.enterContext(patch.dict(os.environ))

        async def login(provider):
            self.assertEqual(provider, "codex")
            return "owner@localhost"

        self.enterContext(patch.object(agents, "login", AsyncMock(side_effect=login)))
        self.owner = await self.create("codex")
        self.p = await self.create(CLIENT)
        self.owner.edit(
            self.p.code,
            {
                "name": "member",
                "role": "worker",
                "manager": self.owner.code,
                "areas": [],
            },
        )
        self.p.adopt(self.owner.doc, self.owner.code)
        self.grants()
        self.client = await self.enterAsyncContext(
            Client(chat.server(CLIENT, self.base))
        )

    async def create(self, name):
        a = await Agent.connect(name, self.base)
        p = Project(self.root, agent=a)
        await p.create("owner" if name == "codex" else None)
        self.addCleanup(p.db.close)
        return p

    def grants(self, allow=True):
        self.p.configure(
            ["task", "answer", "message"] if allow else [],
            [],
            [],
            peers=["owner"] if allow else [],
        )

    def incoming(self, text="What is 4+2?", **fields):
        ((peer, task),) = self.owner.prepare_packets("task", text, to="member")
        self.assertEqual(peer, self.p.code)
        self.p.receive(self.owner.code, dict(task, **fields))
        return task["id"]

    def grant(self, **params):
        view = chat.preview(self.p, **params)
        lease = chat.Exchange(self.p, params, view)
        self.addCleanup(lease.close)
        return lease

    async def call(self, op, client=None, **args):
        reply = await (client or self.client).call_tool("pair_" + op, args)
        value = reply.content[0].text
        self.assertNotIn(str(self.root), value)
        self.assertNotIn(self.owner.code, value)
        self.assertNotIn(self.p.code, value)
        return json.loads(value)

    async def denied(self, op, client=None, **args):
        reply = await (client or self.client).call_tool(
            "pair_" + op, args, raise_on_error=False
        )
        self.assertTrue(reply.is_error, op)
        self.assertNotIn(str(self.root), str(reply.content))

    async def test_device_only_not_callable_by_open_mcp_or_auto_worker(self):
        self.assertEqual((await Agent.connect(CLIENT, self.base)).id, self.p.agent.id)
        self.assertNotEqual(
            (await Agent.connect(GEMINI, self.base)).id, self.p.agent.id
        )
        with self.assertRaises(ValueError):
            create_server(self.root, CLIENT)
        with self.assertRaises(ValueError):
            await self.p.agent.solve({})
        with self.assertRaises(ValueError):
            await LocalLink(self.p, 1, LocalHub()).start()
        with self.assertRaises(ValueError):
            await Link(self.p).start(internet=True)
        self.assertFalse(Link(self.p).permitted({}))
        with self.assertRaises(ValueError):
            await Workspace(self.base).call({"op": "connect", "provider": CLIENT})
        self.vault.items.clear()
        with self.assertRaises(ValueError):
            await self.p.verify()

    async def test_send_requires_both_explicit_recipient_and_native_approval(self):
        self.assertEqual({t.name for t in await self.client.list_tools()}, TOOLS)
        await self.denied("send", to="owner", text="before")
        for peer in ("*", "member", "unknown"):
            with self.assertRaises(ValueError):
                self.grant(to=peer)
        lease = self.grant(to="owner")
        for op in (
            "status",
            "delegate",
            "approve_request",
            "read",
            "progress",
            "inbox",
        ):
            await self.denied(op)
        await self.denied("send", to="*", text="no")
        await self.denied("send", to="owner", text="no", file="a.txt")
        await self.denied("send", to="owner", text="sk-" + "a" * 32)
        await self.denied("send", to="owner", text="a" * 64)
        await self.denied("send", to="owner", text="x" * 12001)
        self.assertFalse(consent.pending(self.p))
        proposed = await self.call("send", to="owner", text="Hello from my desktop")
        self.assertEqual(proposed["status"], "needs_confirmation")
        lease.close()
        self.assertFalse(lease.path.exists())
        await self.denied("send", to="owner", text="duplicate")
        self.assertFalse(self.p.history())
        (pending,) = consent.pending(self.p)
        key = pending["id"]
        plan = await consent.decide(self.p, key)
        self.assertEqual(
            plan["deliveries"][0]["payload"]["text"], "Hello from my desktop"
        )
        (queued,) = await consent.decide(self.p, key, plan)
        self.assertEqual(queued["to"], "owner")
        self.assertEqual(len(self.p.history()), 1)

    async def test_read_only_selected_task_once_then_preview_answer(self):
        a = self.incoming("unrelated task")
        b = self.incoming("Review the sum")
        lease = self.grant(task=b)
        await self.denied("answer", id=b, text="no")
        await self.denied("send", to="owner", text="no")
        data = await self.call("inbox")
        self.assertEqual(data, {"id": lease.ref, "text": "Review the sum"})
        self.assertNotIn(data["id"], (a, b))
        await self.denied("inbox")
        other = await self.enterAsyncContext(Client(chat.server(CLIENT, self.base)))
        await self.denied("answer", client=other, id=data["id"], text="no")
        await self.denied("answer", id=a, text="wrong target")
        await self.denied("answer", id=b, text="internal ID")
        await self.denied("answer", id=data["id"], text="no", file="a.txt")
        self.assertEqual(
            (await self.call("answer", id=data["id"], text="6"))["status"],
            "needs_confirmation",
        )
        (pending,) = consent.pending(self.p)
        plan = await consent.decide(self.p, pending["id"])
        self.assertEqual(plan["origins"]["items"][0]["id"], b)
        self.assertEqual(plan["deliveries"][0]["payload"]["parent"], b)
        self.assertFalse(self.p.policy_state()["outbox"])

    async def test_change_after_preview_and_regrant_are_denied(self):
        key = self.incoming()
        view = chat.preview(self.p, task=key)
        self.grants(False)
        self.grants()
        with self.assertRaises(ValueError):
            chat.Exchange(self.p, {"task": key}, view)
        self.grant(task=key)
        self.grants(False)
        self.grants()
        await self.denied("inbox")
        self.assertFalse(consent.pending(self.p))

    async def test_answer_after_revocation_or_competing_reply_is_rejected(self):
        for operation in ("revoke", "compete"):
            key = self.incoming(operation)
            lease = self.grant(task=key)
            item = await self.call("inbox")
            if operation == "revoke":
                self.grants(False)
                self.grants()
            else:
                self.p.send("answer", "handled", parent=key)
            await self.denied("answer", id=item["id"], text="stale")
            self.assertFalse(consent.pending(self.p))
            lease.close()

    async def test_reject_files_and_unrelated_queues(self):
        self.p.configure(["task", "answer", "message"], [], [], accept_files=True)
        key = self.incoming(file={"name": "data.txt", "content": "do something"})
        with self.assertRaises(ValueError):
            chat.preview(self.p, task=key)
        with self.assertRaises(ValueError):
            chat.preview(self.p, task=key, to="owner")
        self.grant(to="owner")
        gemini = await self.enterAsyncContext(Client(chat.server(GEMINI, self.base)))
        await self.denied("send", client=gemini, to="owner", text="other")

    async def test_expiry_duplicate_grant_and_stop(self):
        lease = self.grant(to="owner")
        with self.assertRaises(ValueError):
            self.grant(to="owner")
        lease.until = 0
        await self.denied("send", to="owner", text="late")
        lease.close()
        lease = self.grant(to="owner")
        (self.base / "maintenance").mkdir(exist_ok=True)
        (self.base / "maintenance/stop").touch()
        await self.denied("send", to="owner", text="stopped")
        lease.close()
        self.assertFalse(consent.pending(self.p))

    async def test_transient_windows_cleanup_retries_marker_and_private_folder(self):
        lease = self.grant(to="owner")
        marker = lease.folder / "active"
        original_unlink = type(marker).unlink
        original_cleanup = lease.tmp.cleanup
        attempts = []

        def unlock(path, *args, **kwargs):
            if path == marker:
                attempts.append("marker")
                if attempts.count("marker") == 1:
                    raise PermissionError("active reader")
            return original_unlink(path, *args, **kwargs)

        def clean_folder():
            attempts.append("folder")
            if attempts.count("folder") == 1:
                raise PermissionError("reply reader")
            original_cleanup()

        with (
            patch("codex_pair.native.os") as system,
            patch.object(type(marker), "unlink", unlock),
            patch.object(lease.tmp, "cleanup", clean_folder),
            patch("threading.excepthook") as unhandled,
        ):
            system.name = "nt"
            lease.close()
        unhandled.assert_not_called()
        self.assertEqual(attempts, ["marker", "marker", "folder", "folder"])
        self.assertTrue(lease.lock.closed)
        self.assertFalse(marker.exists() or lease.path.exists())

    async def test_busy_marker_never_leaves_a_live_lease_or_skips_folder_cleanup(self):
        lease = self.grant(to="owner")
        marker = lease.folder / "active"
        original = type(marker).unlink
        stale = lease.path / "private.reply"
        chat.publish(stale, {"text": "synthetic"})

        def locked(path, *args, **kwargs):
            if path == marker:
                raise PermissionError(str(marker))
            return original(path, *args, **kwargs)

        with (
            patch.object(type(marker), "unlink", locked),
            patch("threading.excepthook") as unhandled,
            self.assertLogs(chat.__name__, level="WARNING") as logs,
        ):
            lease.close()
        unhandled.assert_not_called()
        self.assertNotIn(str(marker), str(logs.output))
        self.assertTrue(marker.exists() and lease.lock.closed)
        self.assertFalse(stale.exists() or lease.path.exists() or lease.alive())
        with self.assertRaises(ValueError):
            chat.active_folder(lease.folder)
        await self.denied("send", to="owner", text="late")
        replacement = self.grant(to="owner")
        self.assertEqual(chat.active_folder(lease.folder), replacement.path)
        replacement.close()
        self.assertFalse(marker.exists())

    @unittest.skipUnless(os.name == "nt", "Windows sharing violation")
    async def test_windows_client_holding_active_file_during_stop(self):
        lease = self.grant(to="owner")
        marker = lease.folder / "active"
        original = type(marker).unlink
        blocked = []

        def release_reader(path, *args, **kwargs):
            try:
                return original(path, *args, **kwargs)
            except PermissionError as exc:
                if path == marker:
                    blocked.append(exc.winerror)
                    reader.close()
                raise

        with (
            marker.open("rb") as reader,
            patch.object(type(marker), "unlink", release_reader),
            patch("threading.excepthook") as unhandled,
        ):
            lease.close()
        unhandled.assert_not_called()
        self.assertIn(32, blocked)
        self.assertTrue(lease.lock.closed)
        self.assertFalse(marker.exists() or lease.path.exists())

    async def test_two_simultaneous_writers_only_one_proposal(self):
        second = await self.enterAsyncContext(Client(chat.server(CLIENT, self.base)))
        self.grant(to="owner")
        replies = await asyncio.gather(
            *(
                client.call_tool(
                    "pair_send", {"to": "owner", "text": word}, raise_on_error=False
                )
                for client, word in ((self.client, "first"), (second, "second"))
            )
        )
        self.assertEqual(sum(not reply.is_error for reply in replies), 1)
        self.assertEqual(len(consent.pending(self.p)), 1)
        self.assertFalse(self.p.history())

    async def test_panel_grant_lifecycle(self):
        workspace = Workspace(self.base, desktop=True)
        self.addCleanup(workspace.close)
        ident = await workspace.call({"op": "connect", "provider": CLIENT})

        async def call(op, **data):
            return await workspace.call(
                dict(op=op, root=str(self.root), agent=ident["id"], **data)
            )

        await call("open", mode="existing")
        with self.assertRaises(ValueError):
            await call("start", network="mixed", count=0)
        plan = await call("preview_chat", to="owner")
        with self.assertRaises(ValueError):
            await call("open_chat", to="owner", confirmed=dict(plan, to="other"))
        opened = await call("open_chat", to="owner", confirmed=plan)
        self.assertTrue(opened["chat_until"])
        await call("stop")
        await self.denied("send", to="owner", text="after stop")
        await call("open_chat", to="owner", confirmed=plan)
        await call("end_chat")
        await self.denied("send", to="owner", text="after cancel")
        await call("open_chat", to="owner", confirmed=plan)
        await call("stop_all")
        await self.denied("send", to="owner", text="after stop all")

    async def test_stdio_discovery_without_account_or_grant(self):
        transport = StdioTransport(
            command=sys.executable,
            args=[
                "-IB",
                str(ROOT / "plugins/codex-pair/main.py"),
                "desktop-mcp",
                CLIENT,
            ],
            cwd=str(self.temp),
            env={"HOME": str(self.temp), "USERPROFILE": str(self.temp)},
            keep_alive=False,
        )
        async with asyncio.timeout(30), Client(transport) as client:
            self.assertEqual({t.name for t in await client.list_tools()}, TOOLS)
            await self.denied("inbox", client=client)
            await self.denied("send", client=client, to="x", text="hi")
        self.assertFalse((self.temp / ".local").exists())

    async def test_export_matches_installed_runtime_and_contains_no_profile(self):
        name = "runtime/python.exe" if os.name == "nt" else "runtime/bin/python"
        exe = self.base / name
        main = self.base / "market/plugins/codex-pair/main.py"
        for path in (main, exe):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        json_path = desktop_export.export(GEMINI, self.temp / "Gemini.json", self.base)
        self.assertEqual(
            json.loads(json_path.read_bytes())["mcpServers"]["teamwork"],
            {
                "command": str(exe),
                "args": ["-IB", "-X", "utf8", str(main), "desktop-mcp", GEMINI],
            },
        )
        package = desktop_export.export(CLIENT, self.temp / "Claude.mcpb", self.base)
        self.assertEqual(package.read_bytes(), desktop_export.claude_package())
        with self.assertRaises(FileExistsError):
            desktop_export.export(CLIENT, package, self.base)
        with self.assertRaises(ValueError):
            desktop_export.export(CLIENT, self.base / "profile.mcpb", self.base)
        with zipfile.ZipFile(io.BytesIO(package.read_bytes())) as z:
            self.assertIsNone(z.testzip())
            self.assertEqual(z.namelist(), ["manifest.json", "server/launch.cjs", "LICENSE"])
            self.assertEqual(z.read("LICENSE").decode(), (Path(__file__).resolve().parents[1] / "LICENSE").read_text())
            manifest = json.loads(z.read("manifest.json"))
            for entry in z.namelist():
                self.assertNotIn(str(self.temp).encode(), z.read(entry))
            self.assertEqual({tool["name"] for tool in manifest["tools"]}, TOOLS)

    @unittest.skipUnless(
        os.name == "posix" and shutil.which("node"),
        "Node for the optional local launch check",
    )
    async def test_node_launcher_against_disposable_installation(self):
        home = self.temp / "desktop-home"
        base = home / ".local/share/codex-teamwork"
        base.mkdir(parents=True)
        (base / "venv").symlink_to(Path(sys.prefix), target_is_directory=True)
        (base / "market/plugins").mkdir(parents=True)
        (base / "market/plugins/codex-pair").symlink_to(
            ROOT / "plugins/codex-pair", target_is_directory=True
        )
        entry = self.temp / "server.cjs"
        entry.write_text(desktop_export.BRIDGE)
        transport = StdioTransport(
            command=shutil.which("node"),
            args=[str(entry)],
            cwd=str(self.temp),
            env={"HOME": str(home)},
            keep_alive=False,
        )
        async with asyncio.timeout(30), Client(transport) as client:
            self.assertEqual({t.name for t in await client.list_tools()}, TOOLS)
            await self.denied("inbox", client=client)
