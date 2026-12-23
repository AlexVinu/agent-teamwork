"""Synthetic provider processes. No client credentials, network or model calls."""

import asyncio
import itertools
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch


def stream(*items):
    return "\n".join(json.dumps(item) for item in items)


def codex_events():
    return [
        {"type": "thread.started", "thread_id": "test"},
        {"type": "turn.started"},
        {
            "type": "item.completed",
            "item": {"type": "reasoning", "text": "do not share"},
        },
        {
            "type": "item.completed",
            "item": {
                "type": "agent_message",
                "phase": "commentary",
                "text": "intermediate",
            },
        },
        {
            "type": "item.completed",
            "item": {"type": "agent_message", "phase": "final_answer", "text": "done"},
        },
        {"type": "turn.completed"},
    ]


def claude_events():
    return [
        {"type": "system", "subtype": "init", "tools": [], "mcp_servers": []},
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "thinking", "thinking": "private"},
                    {"type": "text", "text": "ok"},
                ]
            },
        },
        {
            "type": "result",
            "subtype": "success",
            "num_turns": 1,
            "permission_denials": [],
            "is_error": False,
            "result": "ok",
        },
    ]


def provider(name, mode, trace, args):
    assert "API_KEY" not in os.environ and "GITHUB_TOKEN" not in os.environ
    assert "task contents" not in " ".join(args)
    if name == "codex":
        assert Path.cwd().resolve() == Path.home().resolve()
        if args[:2] == ["features", "list"]:
            for key, feature in itertools.pairwise(args):
                if key in ("--enable", "--disable"):
                    enabled = (
                        key == "--enable"
                        or mode == "unsafe"
                        and feature == "view_image"
                    )
                    print(feature, "stable", str(enabled).lower())
            return
        assert args[0] == "exec" and args[-1] == "-"
        assert "--ignore-user-config" in args and "--ignore-rules" in args
        assert "--no-subagents" in args and "memories.use_memories=false" in args
        assert "memories.generate_memories=false" in args
        assert 'web_search="disabled"' in args
        assert 'forced_login_method="chatgpt"' in args
        assert "--ephemeral" in args and "--json" in args
        assert "--output-last-message" not in args
        assert 'default_permissions="teamwork-text"' in args
        assert "permissions.teamwork-text.network.enabled=false" in args
        assert (
            'permissions.teamwork-text.filesystem={":minimal"="read",":workspace_roots"="read"}'
            in args
        )
        assert "task contents" in sys.stdin.read()
        trace.touch()
        print(stream(*codex_events()))
        return
    assert name == "claude"
    assert "--restricted" in args and "--strict-mcp-config" in args
    assert "--safe-mode" in args and args[args.index("--tools") + 1] == ""
    assert "--no-session-persistence" in args
    assert "CODEX_HOME" not in os.environ
    for subtype in ("initialize", "mcp_status"):
        control = json.loads(sys.stdin.readline())
        assert control["request"]["subtype"] == subtype
        assert "task contents" not in json.dumps(control)
        if subtype == "initialize":
            data = {
                "account": {
                    "email": "second@localhost"
                    if mode == "switch"
                    else "test@localhost",
                    "apiProvider": "other" if mode == "remote" else "firstParty",
                    "apiKeySource": "env" if mode == "billing" else "none",
                },
                "hooks_applied": mode == "hook",
            }
        else:
            data = {"mcpServers": [{"name": "untrusted"}] if mode == "mcp" else []}
        print(
            json.dumps(
                {
                    "type": "control_response",
                    "response": {
                        "subtype": "success",
                        "response": data,
                        "request_id": "mismatch"
                        if mode == "wrong"
                        else control["request_id"],
                    },
                }
            ),
            flush=True,
        )
    data = sys.stdin.read()
    if data:
        trace.touch()
    assert "task contents" in json.loads(data)["message"]["content"]
    print(stream(*claude_events()))


if __name__ == "__main__" and sys.argv[1:2] == ["fixture"]:
    provider(sys.argv[2], sys.argv[3], Path(sys.argv[4]), sys.argv[5:])
    sys.exit(0)

from codex_pair import account, cli_process, model_cli
from codex_pair.agents import Agent
from fake_vault import use_test_vault


class ProviderSafety(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        use_test_vault(self)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.trace = self.root / "submitted"
        self.enterContext(
            patch.dict(os.environ, {"API_KEY": "sentinel", "GITHUB_TOKEN": "sentinel"})
        )

    async def solve(self, name, mode):
        agent = Agent(name, "test@localhost", self.root / "private")
        child = cli_process.child

        def fixture(command, *args, **kwargs):
            self.assertEqual(command, name)
            return child(
                sys.executable,
                "-IB",
                str(Path(__file__).resolve()),
                "fixture",
                command,
                mode,
                str(self.trace),
                *args,
                **kwargs,
            )

        with (
            patch.object(account, "executable", return_value=name),
            patch.object(cli_process, "child", fixture),
        ):
            return await agent.solve({"text": "task contents"})

    async def test_codex_preflight_precedes_input(self):
        with self.assertRaisesRegex(ValueError, "отключить"):
            await self.solve("codex", "unsafe")
        self.assertFalse(self.trace.exists())
        self.assertEqual(await self.solve("codex", "ok"), "done")
        self.assertTrue(self.trace.exists())

    async def test_claude_control_channel_precedes_input(self):
        for mode in ("switch", "mcp", "wrong", "billing", "remote", "hook"):
            with self.subTest(mode), self.assertRaises(ValueError):
                await self.solve("claude", mode)
            self.assertFalse(self.trace.exists())
        self.assertEqual(await self.solve("claude", "ok"), "ok")
        self.assertTrue(self.trace.exists())

    def test_codex_can_only_return_final_text(self):
        for kind in (
            "command_execution",
            "file_change",
            "web_search",
            "tool_call",
            "mcp_tool_call",
            "hook_prompt",
        ):
            events = codex_events()
            events.insert(2, {"type": "item.started", "item": {"type": kind}})
            with self.assertRaises(ValueError):
                model_cli.codex_result(stream(*events))
        for events in (
            codex_events()[:-1],
            codex_events()[1:],
            codex_events() * 2,
            [{"type": "turn.failed"}],
        ):
            with self.assertRaises(ValueError):
                model_cli.codex_result(stream(*events))
        events = codex_events()
        events[-2]["item"]["text"] = "sk-" + ("Z" * 36)
        with self.assertRaises(ValueError):
            model_cli.codex_result(stream(*events))

    def test_claude_rejects_tools_hooks_or_an_unrelated_final_result(self):
        for index, changes in (
            (0, {"tools": ["Read"]}),
            (0, {"mcp_servers": ["other"]}),
            (0, {"subtype": "hook_response"}),
            (0, {"plugins": ["x"]}),
            (1, {"message": {"content": [{"type": "tool_use", "name": "read"}]}}),
            (2, {"permission_denials": ["x"]}),
            (2, {"result": "private"}),
            (2, {"usage": {"server_tool_use": {"web_search_requests": 1}}}),
        ):
            events = claude_events()
            events[index].update(changes)
            with self.assertRaises(ValueError):
                model_cli.claude_result(stream(*events))

    @unittest.skipIf(os.name == "nt", "Windows uses a Job object")
    async def test_exited_provider_cannot_leave_running_helpers(self):
        import fcntl

        lock = self.root / "lock"
        helper = (
            "import time,fcntl,sys; f=open(sys.argv[1],'w');"
            "fcntl.flock(f,fcntl.LOCK_EX); print('ready',flush=True);time.sleep(12)"
        )
        parent = (
            "import sys,subprocess;"
            "proc=subprocess.Popen([sys.executable,'-IB','-c',sys.argv[1],sys.argv[2]],"
            "stdin=subprocess.DEVNULL,stderr=subprocess.DEVNULL,stdout=subprocess.PIPE);"
            "assert proc.stdout.readline().strip()==b'ready';print('finished')"
        )
        async with cli_process.child(
            sys.executable,
            "-IB",
            "-c",
            parent,
            helper,
            str(lock),
            cwd=self.root,
            env=account.child_env(),
        ) as proc:
            self.assertEqual(
                await asyncio.wait_for(cli_process.exchange(proc), 6), "finished"
            )
            with lock.open() as file, self.assertRaises(BlockingIOError):
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        deadline = time.monotonic() + 2
        with lock.open() as file:
            while True:
                try:
                    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > deadline:
                        self.fail("helper still running after parent exited")
                    await asyncio.sleep(0.02)
