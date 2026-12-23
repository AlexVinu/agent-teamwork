"""Verify installed client capabilities in a disposable home, without login or input."""

import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/codex-pair/src"))
from codex_pair import account, cli_process, model_cli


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
        )
        if provider == "codex":
            await model_cli.check_codex(executable, tmp, env)
            for args in (
                model_cli.codex_args()[:-1],
                [
                    "app-server",
                    "--stdio",
                    "--forced-login-method",
                    "chatgpt",
                    "--log-dir",
                    tmp,
                ],
            ):
                async with cli_process.child(
                    executable, *args, "--help", cwd=tmp, env=env
                ) as proc:
                    text = await cli_process.exchange(proc)
                    assert "Usage:" in text
        else:
            async with cli_process.child(
                executable, *model_cli.claude_args(), cwd=tmp, env=env
            ) as proc:
                init = await model_cli.claude_session(proc)
                assert isinstance(init.get("account"), dict)
        print(provider, "preflight passed without a task")


async def main():
    async with asyncio.timeout(45):
        await preflight(sys.argv[1])


if __name__ == "__main__":
    asyncio.run(main())
