"""Verify installed client capabilities in a disposable home, without login or input."""

import asyncio
import json
import re
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/codex-pair/src"))
from codex_pair import account, cli_process, model_cli


class Diagnostics:
    """Only log public protocol labels from an unauthenticated CI process."""

    def __init__(self, stream):
        self.stream = stream

    async def readline(self):
        data = await self.stream.readline()
        if not data:
            return data
        event = json.loads(data)
        allowed = {
            "system",
            "init",
            "status",
            "keep_alive",
            "control_request",
            "auth_status",
            "control_response",
            "result",
            "error",
            "success",
            "error_during_execution",
            "rate_limit_event",
            "user",
            "assistant",
            "hook_started",
            "hook_response",
        }
        labels = [event.get("type"), event.get("subtype")]
        if (
            labels[0] == "system"
            and isinstance(labels[1], str)
            and re.fullmatch("[a-z_]{1,40}", labels[1])
        ):
            # Only the SDK's short system event name. Never log the payload.
            allowed.add(labels[1])
        print(
            "Claude startup",
            [name if name in allowed else "other" for name in labels],
            "empty tools",
            event.get("tools") == [],
            "empty MCP",
            event.get("mcp_servers") == [],
            flush=True,
        )
        return data


async def preflight(provider):
    assert provider in ("codex", "claude")
    executable = account.executable(provider)
    with tempfile.TemporaryDirectory(prefix="teamwork-offline-") as tmp:
        env = account.child_env()
        env.update(
            HOME=tmp,
            USERPROFILE=tmp,
            CODEX_HOME=tmp,
            TMPDIR=tmp,
            TEMP=tmp,
            TMP=tmp,
            CLAUDE_CONFIG_DIR=tmp,
            DISABLE_AUTOUPDATER="1",
            CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
            CLAUDE_CODE_DISABLE_AUTO_MEMORY="1",
            DISABLE_TELEMETRY="1",
            CLAUDE_CODE_DISABLE_BUNDLED_SKILLS="1",
        )
        if provider == "codex":
            await model_cli.check_codex(executable, tmp, env)
            for args in (
                model_cli.codex_args()[:-1],
                [*model_cli.login_args(tmp), *model_cli.isolated_options()],
                ["login", *model_cli.isolated_options()],
                [
                    "login",
                    *model_cli.isolated_options(),
                    "--disable",
                    "plugins",
                    "--disable",
                    "hooks",
                    "status",
                ],
                ["logout", *model_cli.isolated_options()],
            ):
                print("Checking Codex", args[0], "flags", flush=True)
                async with cli_process.child(
                    executable, *args, "--help", cwd=tmp, env=env
                ) as proc:
                    text = await cli_process.exchange(proc)
                    assert "Usage:" in text
        else:
            # Satisfy the CLI's non-interactive startup check without signing in.
            # Do not let it use a real API endpoint or a stored credential.
            env.update(
                ANTHROPIC_BASE_URL="http://127.0.0.1:1", ANTHROPIC_API_KEY="fixture"
            )
            async with cli_process.child(
                executable, *model_cli.claude_args(), cwd=tmp, env=env
            ) as proc:
                control = SimpleNamespace(
                    stdin=proc.stdin, stdout=Diagnostics(proc.stdout)
                )
                init = await model_cli.claude_session(control)
                assert isinstance(init.get("account"), dict)
        print(provider, "preflight passed without a cloud task")
        if provider == "codex":
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import codex_loopback

            await codex_loopback.run()


async def main():
    async with asyncio.timeout(45):
        await preflight(sys.argv[1])


if __name__ == "__main__":
    asyncio.run(main())
