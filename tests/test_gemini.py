"""Real subprocess fixture, without any provider account or network request."""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


def fixture(case):
    import tomllib

    home = Path.home()
    assert Path(os.environ["GEMINI_CLI_HOME"]) == home
    assert Path.cwd().resolve() == (home / "empty").resolve()
    assert not set(os.environ).intersection(
        {
            "GEMINI_API_KEY",
            "GOOGLE_API_KEY",
            "CODEX_HOME",
            "GOOGLE_APPLICATION_CREDENTIALS",
        }
    )
    assert os.environ["NO_BROWSER"] == "true"
    assert os.environ["GEMINI_FORCE_ENCRYPTED_FILE_STORAGE"] == "true"
    folder = home / ".gemini"
    config = json.loads((folder / "settings.json").read_bytes())
    assert os.environ["GEMINI_CLI_TRUST_WORKSPACE"] == "true"
    assert Path(os.environ["GEMINI_SYSTEM_MD"]) == folder / "system.md"
    assert "Never call tools" in (folder / "system.md").read_text()
    assert config["context"]["includeDirectoryTree"] is False
    assert config["security"]["auth"]["enforcedType"] == "oauth-personal"
    assert config["hooksConfig"]["enabled"] is False
    assert config["tools"]["core"] == []
    assert config["mcpServers"] == {}
    assert not any(v["enabled"] for v in config["admin"].values())
    assert not (folder / "oauth_creds.json").exists()
    assert not (folder / "google_accounts.json").exists()
    if sys.argv[-1] == "--version":
        print("other" if case == "version" else "0.74.1")
        return
    assert "--admin-policy" in sys.argv and "--prompt" in sys.argv
    assert "private" not in repr(sys.argv)
    rules = Path(sys.argv[sys.argv.index("--admin-policy") + 1])
    assert tomllib.loads(rules.read_text()) == {
        "rule": [{"toolName": "*", "priority": 999, "decision": "deny"}]
    }
    # The only input before fresh identity confirmation must be whitespace.
    assert sys.stdin.buffer.read(1) == b" "
    if case == "missing":
        return
    email = "other@localhost" if case == "account" else "user@localhost"
    if case == "policy":
        rules.write_text("invalid")
    if case == "system":
        (folder / "system.md").write_text("changed")
    if case == "dotenv":
        Path(".env").write_text("changed")
    cache = folder / "google_accounts.json"
    cache.write_text(json.dumps({"active": email}))
    data = sys.stdin.buffer.read().decode()
    assert "private" in data and "@" not in data and r"\u0040" in data
    assert "private-id" not in data
    if case == "switch":
        cache.write_text(json.dumps({"active": "other@localhost"}))
    print(
        json.dumps(
            {
                "response": "answer",
                "stats": {"tools": {"totalCalls": int(case == "tools")}},
            }
        )
    )


if __name__ == "__main__" and sys.argv[1:2] == ["fixture"]:
    fixture(sys.argv[2])
    sys.exit(0)


from codex_pair import account, cli_process, gemini
from codex_pair.agents import Agent
from codex_pair.link import Link
from codex_pair.store import Project
from fake_vault import use_test_vault


class GeminiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        use_test_vault(self)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(Path, "home", return_value=self.root))
        self.system = self.root / "system"
        self.enterContext(
            patch.object(gemini, "system_directory", return_value=self.system)
        )
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "GEMINI_API_KEY": "synthetic",
                    "GOOGLE_API_KEY": "synthetic",
                    "CODEX_HOME": "hidden",
                    "GOOGLE_APPLICATION_CREDENTIALS": "hidden",
                    "GEMINI_CLI_SYSTEM_SETTINGS_PATH": "",
                    "GEMINI_CLI_SYSTEM_DEFAULTS_PATH": "",
                    "GEMINI_CLI_HOME": "",
                    "GEMINI_FORCE_FILE_STORAGE": "",
                },
            )
        )
        self.account = self.root / ".gemini/google_accounts.json"
        self.account.parent.mkdir()
        self.account.write_text('{"active":"User@Localhost"}')
        self.task = {"text": "private @example.txt", "sender": "private-id"}
        self.cli = self.enterContext(patch.object(gemini, "command"))
        self.mode("ok")

    def mode(self, case):
        self.cli.return_value = (
            sys.executable,
            "-IB",
            str(Path(__file__).resolve()),
            "fixture",
            case,
        )

    async def test_only_send_to_authenticated_isolated_client(self):
        agent = await Agent.connect("gemini", self.root / "state")
        await gemini.preflight()
        self.assertEqual(await agent.solve(self.task), "answer")
        for field in ("file", "source", "trail"):
            with self.assertRaises(ValueError):
                await agent.solve(dict(self.task, **{field: "extra"}))
        self.account.write_text('{"active":"other@localhost"}')
        with self.assertRaises(ValueError):
            await agent.solve(self.task)

    async def test_fail_closed_before_disclosure_and_on_changed_identity(self):
        agent = await Agent.connect("gemini", self.root / "state")
        original = cli_process.exchange
        for mode in (
            "version",
            "account",
            "missing",
            "policy",
            "system",
            "dotenv",
            "switch",
            "tools",
        ):
            self.mode(mode)
            with (
                self.subTest(case=mode),
                patch.object(cli_process, "exchange", wraps=original) as send,
            ):
                with self.assertRaises(ValueError):
                    await agent.solve(self.task)
                self.assertEqual(
                    send.await_count, 2 if mode in ("switch", "tools") else 1
                )

    async def test_central_admin_policy_takes_precedence(self):
        self.system.mkdir()
        (self.system / "policies").mkdir()
        with self.assertRaisesRegex(ValueError, "MCP"):
            await gemini.preflight()
        self.cli.assert_not_called()

    async def test_no_google_generation_without_per_launch_consent_and_budget(self):
        agent = await Agent.connect("gemini", self.root / "state")
        work = self.root / "work"
        work.mkdir()
        p = Project(work, agent=agent)
        await p.create("owner")
        self.addCleanup(p.db.close)
        await Link(p, 0).check_generation()
        with self.assertRaisesRegex(ValueError, "Подтвердите"):
            await Link(p, 1).check_generation()
        with self.assertRaisesRegex(ValueError, "лимит"):
            await Link(p, 1, gemini_text=True).check_generation()
        p.configure(["task", "answer"], [], [], daily=2)
        link = Link(p, 1, gemini_text=True)
        await link.check_generation()
        self.assertFalse(link.permitted({"file": {}}))

    def test_strict_json_response(self):
        for invalid in ("[]", "not-json", "{}", '{"response":"ok"}'):
            with self.assertRaises(ValueError):
                gemini.parse_response(invalid)
        for changes in (
            {"stats": {"tools": {"totalCalls": False}}},
            {"response": "sk-" + "a" * 32},
            {"response": "x" * 16001},
            {"error": {"message": "untrusted"}},
            {"warnings": ["unknown"]},
        ):
            content = {"stats": {"tools": {"totalCalls": 0}}, "response": "hello"}
            with self.assertRaises(ValueError):
                gemini.parse_response(json.dumps({**content, **changes}))


class ProviderProcess(unittest.IsolatedAsyncioTestCase):
    async def test_output_bounded(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            self.assertRaisesRegex(ValueError, "большой"),
        ):
            async with cli_process.child(
                sys.executable,
                "-IB",
                "-c",
                "print('x'*5000000)",
                cwd=tmp,
                env=account.child_env(),
            ) as proc:
                await asyncio.wait_for(
                    cli_process.exchange(proc, limit=1024), timeout=10
                )
        self.assertIsNotNone(proc.returncode)

    async def test_cancellation_stops_process(self):
        ready = asyncio.Event()
        child_processes = []

        async def run(tmp):
            async with cli_process.child(
                sys.executable,
                "-IB",
                "-c",
                "import time;print('ready',flush=True);time.sleep(60)",
                cwd=tmp,
                env=account.child_env(),
            ) as proc:
                child_processes.append(proc)
                self.assertEqual((await proc.stdout.readline()).strip(), b"ready")
                ready.set()
                await cli_process.exchange(proc)

        with tempfile.TemporaryDirectory() as tmp:
            job = asyncio.create_task(run(tmp))
            try:
                await asyncio.wait_for(ready.wait(), 10)
            finally:
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)
            self.assertTrue(job.cancelled())
            self.assertIsNotNone(child_processes[0].returncode)
