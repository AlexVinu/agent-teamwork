"""Two app processes, no open chat. Official CLI executables use only local fixtures."""

import asyncio
import json
import os
import sys
import tempfile
import threading
from contextlib import ExitStack, asynccontextmanager, contextmanager
from http.server import HTTPServer
from pathlib import Path
from unittest.mock import AsyncMock, patch

TESTS = Path(__file__).resolve().parent
sys.path[:0] = [str(TESTS), str(TESTS.parent / "plugins/codex-pair/src")]

import codex_loopback
import provider_loopback
from codex_pair import (
    account,
    agents,
    cli_process,
    codex_profile,
    maintenance,
    model_cli,
    settings,
    vault,
)
from codex_pair.link import Link
from codex_pair.mcp_server import create_server
from codex_pair.store import Project
from fake_vault import MemoryVault
from test_network_processes import address, listening

KINDS = ["message", "task", "answer"]
TASKS = ["Reply only OK for case one", "Reply only OK for case two"]
CANARY = "unrelated-local-instructions-should-not-leak"


@contextmanager
def local_api(provider, root, prompt, reply="OK"):
    if provider == "claude":
        with provider_loopback.local_server(
            provider, prompt, lambda _: reply
        ) as server:
            yield server.server_port
            assert len(server.payloads) == 1
        return
    assert provider == "codex"
    with HTTPServer(("127.0.0.1", 0), codex_loopback.Handler) as server:
        server.payloads = []
        server.reply = reply
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()
        codex_loopback.validate(server, root, CANARY, prompt)


@contextmanager
def offline_client(provider, root, *, fixtures=None):
    """Keep the real worker, CLI launch, protocol, input checks and output parser.

    Swap only the account proofs, credential storage and API endpoint. Refuse
    every unexpected subprocess and check the exact prompt at the local API.
    """
    if fixtures is None:
        fixtures = [({"text": text}, "OK") for text in TASKS]
    child = cli_process.child
    session = model_cli.claude_session
    processes = []
    executable = account.executable(provider)

    async def claude_session(proc):
        init = await session(proc)
        assert not init["account"].get("email")
        return dict(
            init, account={"email": "claude@localhost", "apiProvider": "firstParty"}
        )

    @asynccontextmanager
    async def run(command, *args, cwd, env):
        assert command == executable
        assert not set(env).intersection({"OPENAI_API_KEY", "ANTHROPIC_API_KEY"})
        assert (
            Path(env["HOME"]).resolve() != Path.home().resolve() or provider == "claude"
        )
        args = list(args)
        with ExitStack() as stack:
            if args[:2] == ["features", "list"] or args == ["--version"]:
                assert Path(env["HOME"]).resolve() == Path(cwd).resolve()
                port = 1
                generation = False
            else:
                generation = True
                assert len(processes) < len(fixtures)
                assert all(proc.returncode == 0 for proc in processes)
                example, reply = fixtures[len(processes)]
                prompt = account.prompt_for(example)
                port = stack.enter_context(local_api(provider, root, prompt, reply))
                if provider == "codex":
                    assert Path(env["CODEX_HOME"]).resolve().is_relative_to(root)
                    args = codex_loopback.fixture_args(args, port)
                else:
                    assert provider == "claude" and args == model_cli.claude_args()
                    args.append("--bare")
                    env = dict(
                        env,
                        HOME=cwd,
                        USERPROFILE=cwd,
                        CLAUDE_CONFIG_DIR=cwd,
                        ANTHROPIC_API_KEY="fixture",
                        ANTHROPIC_BASE_URL=f"http://127.0.0.1:{port}",
                    )
            command = provider_loopback.command(provider, port)
            assert command[-1] == executable
            async with child(*command, *args, cwd=cwd, env=env) as proc:
                if generation:
                    processes.append(proc)
                yield proc

    with ExitStack() as stack:
        stack.enter_context(patch.object(cli_process, "child", run))
        if provider == "codex":
            with codex_profile.session(root, create=True):
                (root / "codex-auto" / "login").touch(mode=0o600)
            stack.enter_context(patch.object(codex_profile, "identity", AsyncMock()))
        else:
            assert provider == "claude"
            stack.enter_context(
                patch.object(model_cli, "claude_session", claude_session)
            )
        yield processes


async def project_at(home, provider, owner=False):
    root = home / "work"
    root.mkdir()
    (root / "AGENTS.md").write_text(CANARY)
    (root / "CLAUDE.md").write_text(CANARY)
    agent = await agents.Agent.connect(provider, home / "app")
    p = Project(root, agent=agent)
    await p.create("owner" if owner else None, model="managed" if owner else None)
    return p


async def worker(home, provider):
    def send(data):
        print(json.dumps(data), flush=True)

    async def read():
        return json.loads(await asyncio.to_thread(sys.stdin.readline))

    p = await project_at(home, provider)
    try:
        send(p.code)
        proposal = await read()
        owner = proposal["owner"]
        send(settings.approve(p, proposal, settings.plan(p, proposal)))
        origin = await read()
        p.configure(
            KINDS,
            [],
            ["owner"],
            peers=["owner"],
            daily=2,
            repeats=1,
            directions={owner: ["in.task", "in.message", "out.answer"]},
        )
        with offline_client(provider, p.agent.base) as processes:
            for phase in (1, 2):
                here = address()
                link = Link(p, auto=phase, report_stops=True)
                await link.start(listen=here, routes={owner: origin})
                assert not p.confirmed(owner)
                try:
                    async with asyncio.TaskGroup() as group:
                        jobs = [
                            group.create_task(fn())
                            for fn in (link.worker, link.listen, link.outgoing)
                        ]
                        send(here)
                        assert await read() == "end"
                        assert p.confirmed(owner)
                        assert len(processes) == p.auto_usage()["used"] == phase
                        assert (
                            sum(r["event"] == "model_allowed" for r in p.audit())
                            == phase
                        )
                        assert all(proc.returncode == 0 for proc in processes)
                        assert len({proc.pid for proc in processes}) == phase
                        assert link.model_error is None
                        for job in jobs:
                            job.cancel()
                finally:
                    await link.close()
                if phase == 1:
                    p.db.close()
                    p = Project(p.root, agent=p.agent)
                    await p.verify()
        assert (
            p.db.execute(
                "SELECT COUNT(*) FROM q WHERE kind='message' AND status='received'"
            ).fetchone()[0]
            == 1
        )
        assert (
            p.db.execute("SELECT COUNT(*) FROM q WHERE kind='answer'").fetchone()[0]
            == 5
        )
        send("done")
    finally:
        p.db.close()


async def queue(p):
    # No client is left running during delivery, generation or the return trip.
    server = create_server(p.root, p.provider, p.agent.id)
    from fastmcp import Client

    values = []
    with patch.object(agents.Agent, "connect", AsyncMock(return_value=p.agent)):
        async with Client(server) as client:
            for op, text in [
                ("pair_send", "Ordinary message, no model call"),
                ("pair_delegate", TASKS[0]),
                ("pair_delegate", "Too many this launch"),
                ("pair_delegate", TASKS[0]),
                ("pair_delegate", TASKS[1]),
                ("pair_delegate", "Too many today"),
            ]:
                result = await client.call_tool(op, {"to": "worker", "text": text})
                [job] = json.loads(result.content[0].text)
                values.append(job["id"])
    return values


async def owner(home, provider):
    p = await project_at(home, "codex", owner=True)
    target = home / "receiver"
    target.mkdir(mode=0o700)
    env = {
        k: os.environ[k]
        for k in ("PATH", "SYSTEMROOT", "TMP", "TEMP", "TMPDIR", "LANG")
        if k in os.environ
    }
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-IB",
        "-X",
        "utf8",
        str(Path(__file__).resolve()),
        provider,
        "worker",
        cwd=target,
        env=dict(env, HOME=str(target), USERPROFILE=str(target)),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )

    async def send(value):
        proc.stdin.write(json.dumps(value).encode() + b"\n")
        await proc.stdin.drain()

    async def read():
        return json.loads(await asyncio.wait_for(proc.stdout.readline(), 30))

    try:
        peer = await read()
        invite = settings.member(
            p,
            peer,
            {
                "name": "worker",
                "role": "Reviewer",
                "manager": p.code,
                "areas": [],
                "skills": [],
                "status": "ready",
                "instructions": "",
                "routing": ["work"],
            },
        )
        await send(settings.approve(p, invite, settings.plan(p, invite)))
        roster = await read()
        settings.approve(p, roster, settings.plan(p, roster))
        p.configure(
            KINDS,
            [],
            [],
            peers=["worker"],
            directions={
                peer: ["out.task", "out.message", "in.answer"],
            },
        )
        message, first, over, dup, second, last = await queue(p)
        here = address()
        async with listening(p, here, {}) as link:
            await send(here)
            for batch in (
                [(message, None), (first, "OK"), (over, "limit")],
                [(dup, "limit"), (second, "OK"), (last, "limit")],
            ):
                link.routes[peer] = await read()
                for key, expected in batch:
                    await link.deliver(peer, key)
                    if expected is None:
                        continue
                    response = await p.wait(key, 35)
                    if expected == "OK":
                        assert (
                            response.get("text") == "OK" and response["parent"] == key
                        )
                    else:
                        assert response == {
                            "status": "rejected",
                            "reason": "limit",
                            "id": key,
                        }
                await send("end")
            assert await read() == "done"
        assert await asyncio.wait_for(proc.wait(), 10) == 0
        assert (
            p.db.execute(
                "SELECT COUNT(*) FROM q WHERE parent=?", (message,)
            ).fetchone()[0]
            == 0
        )
        assert (
            p.db.execute("SELECT COUNT(*) FROM q WHERE kind='answer'").fetchone()[0]
            == 5
        )
        print(
            provider,
            "passed: 2 new CLI processes, no open chat, 1 ignored message, 3 limits, 1 restart, no account",
        )
    finally:
        p.db.close()
        proc.stdin.close()
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def main():
    provider = sys.argv[1]
    if not __debug__ or provider not in ("codex", "claude"):
        raise ValueError(
            "Use an unoptimized Python interpreter and a supported fixture"
        )
    with (
        tempfile.TemporaryDirectory() as raw,
        patch.object(vault, "backend", return_value=MemoryVault()),
        patch.object(
            agents, "login", AsyncMock(side_effect=lambda client: client + "@localhost")
        ),
        patch.object(maintenance, "BASE", Path(raw) / "app"),
    ):
        home = Path(raw).resolve()
        os.environ.update(
            HOME=str(home),
            USERPROFILE=str(home),
            CODEX_HOME=str(home / "user"),
            FASTMCP_ENV_FILE=os.devnull,
            FASTMCP_LOG_ENABLED="false",
            FASTMCP_TELEMETRY_MODE="off",
        )
        async with asyncio.timeout(140):
            if sys.argv[2:] == ["worker"]:
                await worker(home, provider)
            else:
                await owner(home, provider)


if __name__ == "__main__":
    asyncio.run(main())
