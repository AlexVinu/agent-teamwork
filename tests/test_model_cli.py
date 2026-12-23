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
from unittest.mock import AsyncMock, patch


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
        home = Path(os.environ["CODEX_HOME"])
        assert home.name == "profile" and home.parent.name == "codex-auto"
        assert 'cli_auth_credentials_store="keyring"' in args
        assert 'forced_login_method="chatgpt"' in args
        assert "skills.include_instructions=false" in args
        assert "skills.bundled.enabled=false" in args
        if args[0] in ("login", "logout"):
            assert "--with-api-key" not in args and not sys.stdin.read()
            if args[0] == "login" and args[-1] == "status":
                if mode == "occupied":
                    print("private-login-details", file=sys.stderr)
                    raise SystemExit(0)
                if mode == "inaccessible":
                    print("unable to open keyring: private-details", file=sys.stderr)
                elif mode == "ambiguous":
                    print("Error: credential\nNot logged in", file=sys.stderr)
                elif mode == "long":
                    print("private" * 10000, file=sys.stderr)
                else:
                    print("Not logged in", file=sys.stderr)
                raise SystemExit(1)
            if mode != "ok":
                trace.write_text("changed")
            return
        if args[0] == "app-server":
            for method in ("initialize", "initialized", "account/read"):
                message = json.loads(sys.stdin.readline())
                assert message["method"] == method and "task contents" not in str(
                    message
                )
                if method == "initialized":
                    continue
                result = {}
                if method == "account/read":
                    assert not message["params"]["refreshToken"]
                    result = {
                        "account": {
                            "type": "api" if mode == "api" else "chatgpt",
                            "email": "other@localhost"
                            if mode == "switch"
                            else "test@localhost",
                        }
                    }
                    if mode == "change":
                        (home / "AGENTS.override.md").write_text("private instruction")
                print(json.dumps({"id": message["id"], "result": result}), flush=True)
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
    if args == ["--version"]:
        print(
            {"old": "2.1.209 (Claude Code)", "unknown": "unknown"}.get(
                mode, "2.1.353 (Claude Code)"
            )
        )
        return
    assert args[args.index("--setting-sources") + 1] == ""
    settings = json.loads(args[args.index("--settings") + 1])
    assert settings["disableBundledSkills"] and settings["disableAllHooks"]
    assert not settings["enabledPlugins"]["cc-plugin-agents-md@builtin"]
    assert "cc-plugin-privacy@builtin" not in settings["enabledPlugins"]
    assert os.environ["DISABLE_TELEMETRY"] == "1"
    assert "Never call tools" in args[args.index("--system-prompt") + 1]
    assert "--restricted" in args and "--strict-mcp-config" in args
    assert "--safe-mode" in args and args[args.index("--tools") + 1] == ""
    assert "--no-session-persistence" in args
    assert "CODEX_HOME" not in os.environ
    for subtype in ("initialize", "mcp_status"):
        control = json.loads(sys.stdin.readline())
        assert control["request"]["subtype"] == subtype
        assert "task contents" not in json.dumps(control)
        print(
            stream(
                {
                    "type": "system",
                    "subtype": "hook_started"
                    if mode == "unexpected"
                    else "ui_invalidate",
                }
            ),
            flush=True,
        )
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
                "current_permission_mode": "ask" if mode == "ask" else "dontAsk",
                "remote_control_auto_enable": mode == "remote_control",
                "analytics_disabled": mode != "analytics",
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

from codex_pair import account, cli_process, codex_profile, model_cli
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

    async def solve(self, name, mode, action="solve"):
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
            patch.object(agent, "identity", AsyncMock(return_value="test")),
        ):
            if action != "solve":
                return await codex_profile.manage(
                    agent.base, login=action == "login", agent=agent
                )
            return await agent.solve({"text": "task contents"})

    async def test_store_errors_and_existing_sessions_block_browser_before_login(self):
        for mode in ("occupied", "inaccessible", "ambiguous", "long", "unsafe"):
            with self.assertRaises(ValueError) as error:
                await self.solve("codex", mode, "login")
            self.assertNotIn("private", str(error.exception))
            self.assertFalse(codex_profile.enabled(self.root / "private"))
            self.assertFalse(self.trace.exists())

    async def test_logout_must_be_verified_before_marker_removal(self):
        await self.solve("codex", "ok", "login")
        with self.assertRaisesRegex(ValueError, "не подтверждён"):
            await self.solve("codex", "occupied", "logout")
        self.assertTrue(codex_profile.enabled(self.root / "private"))
        await self.solve("codex", "ok", "logout")
        self.assertFalse(codex_profile.enabled(self.root / "private"))

    async def test_codex_preflight_precedes_input(self):
        with self.assertRaisesRegex(ValueError, "codex-login"):
            await self.solve("codex", "ok")
        await self.solve("codex", "ok", "login")
        with self.assertRaisesRegex(ValueError, "отключить"):
            await self.solve("codex", "unsafe")
        for mode in ("api", "switch"):
            with self.assertRaisesRegex(ValueError, "codex-login"):
                await self.solve("codex", mode)
        self.assertFalse(self.trace.exists())
        self.assertEqual(await self.solve("codex", "ok"), "done")
        self.assertTrue(self.trace.exists())
        await self.solve("codex", "ok", "logout")
        self.assertFalse(codex_profile.enabled(self.root / "private"))

    async def test_codex_global_context_and_plaintext_login_are_rejected(self):
        await self.solve("codex", "ok", "login")
        profile = self.root / "private/codex-auto/profile"
        for name in (
            "AGENTS.md",
            "AGENTS.override.md",
            ".env",
            "auth.json",
            "config.toml",
            "hooks.json",
        ):
            file = profile / name
            file.write_text("fixture only")
            with self.subTest(name), self.assertRaisesRegex(ValueError, "Посторонние"):
                await self.solve("codex", "ok")
            file.unlink()
        with self.assertRaisesRegex(ValueError, "Посторонние"):
            await self.solve("codex", "change")
        self.assertFalse(self.trace.exists())

    async def test_claude_control_channel_precedes_input(self):
        for mode in ("old", "unknown"):
            with self.subTest(mode), self.assertRaisesRegex(ValueError, "2.1.248"):
                await self.solve("claude", mode)
            self.assertFalse(self.trace.exists())
        for mode in (
            "switch",
            "mcp",
            "wrong",
            "billing",
            "analytics",
            "remote_control",
            "ask",
            "remote",
            "hook",
            "unexpected",
        ):
            with self.subTest(mode), self.assertRaises(ValueError):
                await self.solve("claude", mode)
            self.assertFalse(self.trace.exists())
        self.assertEqual(await self.solve("claude", "ok"), "ok")
        self.assertTrue(self.trace.exists())

    def test_codex_can_only_return_final_text(self):
        warning = {
            "type": "item.completed",
            "item": {
                "type": "error",
                "severity": "warning",
                "message": "Model metadata for `fixture` not found. Defaulting to fallback metadata; this can degrade performance and cause issues.",
            },
        }
        events = codex_events()
        events.insert(1, warning)
        self.assertEqual(model_cli.codex_result(stream(*events)), "done")
        warning["item"]["message"] = "Could not enforce the required permissions"
        with self.assertRaises(ValueError):
            model_cli.codex_result(stream(*events))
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
        idle = {"type": "system", "subtype": "ui_invalidate", "text": "not output"}
        self.assertEqual(
            model_cli.claude_result(stream(idle, *claude_events(), idle)), "ok"
        )
        with self.assertRaises(ValueError):
            model_cli.claude_result(stream(idle))
        builtins = [
            {"name": name, "path": "builtin", "source": name + "@builtin"}
            for name in model_cli.CLAUDE_BUILTINS
        ]
        events = claude_events()
        events[0]["plugins"] = builtins
        self.assertEqual(model_cli.claude_result(stream(*events)), "ok")
        for plugin in (
            dict(builtins[0], path="user"),
            dict(builtins[0], source="unverified"),
            dict(builtins[0], hooks=[]),
            {
                "name": "cc-plugin-agents-md",
                "path": "builtin",
                "source": "cc-plugin-agents-md@builtin",
            },
        ):
            self.assertFalse(model_cli.trusted_builtins([plugin]))
        self.assertFalse(model_cli.trusted_builtins([builtins[0]] * 2))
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

    async def test_macos_retries_reaping_race_but_reports_persistent_denials(self):
        with (
            patch.object(sys, "platform", "darwin"),
            patch.object(os, "killpg", create=True) as send,
            patch.object(asyncio, "sleep", AsyncMock()),
        ):
            send.side_effect = [PermissionError(), ProcessLookupError()]
            with self.assertRaises(ProcessLookupError):
                await cli_process.signal_group(123, 15)
            self.assertEqual(send.call_count, 2)
            send.reset_mock()
            send.side_effect = PermissionError()
            with self.assertRaises(PermissionError):
                await cli_process.signal_group(123, 15)
            self.assertEqual(send.call_count, 5)
            self.assertTrue(all(call.args == (123, 15) for call in send.call_args_list))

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
