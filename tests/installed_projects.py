"""Disposable upgrade with real Codex CLI, three MCP commands and a private project.

Use only a verified checkout in the release job, with Codex already on PATH.
No client authentication, user configuration or calls to models are needed.
"""

import asyncio
import json
import os
import runpy
import subprocess
import sys
import tempfile
from contextlib import chdir
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]


def install_fixture(home):
    # Reuse the runner's verified interpreter. The native package tests exercise
    # installation of the interpreter itself, launcher recovery and removal.
    installer = runpy.run_path(str(ROOT / "scripts/install.py"), run_name="fixture")
    install = installer["install"]
    assert installer["base"] == home / ".local/share/codex-teamwork"
    assert not installer["base"].exists() and not installer["bundled"]
    (home / ".codex").mkdir(mode=0o700)
    with patch.dict(install.__globals__, python=Path(sys.executable),
                    install_packages=lambda *args, **kwargs: None):
        install(["codex"], progress=lambda *_: None)
        # Generate the real launch descriptors. Do not install or run either client.
        with patch.object(subprocess, "run") as invoke:
            for provider in ("claude", "gemini"):
                installer["register"](provider, str(home / provider))
            assert invoke.call_count == 3
    return installer["base"]


def signed_package(base, current, target):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    sign = runpy.run_path(str(ROOT / "scripts/sign_update.py"))["build"]
    folder = base / "market/plugins/codex-pair"
    files = {f.relative_to(folder).as_posix(): f.read_text(encoding="utf-8")
             for f in folder.rglob("*") if f.is_file() and "__pycache__" not in f.parts
             and f.name not in (".mcp.json", "LICENSE", "THIRD_PARTY_NOTICES.md")}
    for name in (".codex-plugin/plugin.json", "src/codex_pair/__init__.py"):
        assert files[name].count(current) == 1
        files[name] = files[name].replace(current, target)
    key = Ed25519PrivateKey.generate()
    (base / "publisher.pub").write_bytes(key.public_key().public_bytes_raw())
    package = base / "synthetic.update"
    package.write_bytes(sign(files, current, key))
    return package


async def open_server(children, config, version):
    server, = json.loads(config)["mcpServers"].values()
    proc = await asyncio.create_subprocess_exec(
        server["command"], *server["args"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, env=dict(os.environ, **server.get("env", {})),
    )
    children.append(proc)

    async def send(payload):
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", **payload}).encode() + b"\n")
        await proc.stdin.drain()

    async def response(number):
        while line := await proc.stdout.readline():
            reply = json.loads(line)
            if reply.get("id") == number:
                return reply["result"]
        raise AssertionError("MCP connection closed before responding")

    async with asyncio.timeout(60):
        await send({"id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-11-25", "capabilities": {},
            "clientInfo": {"name": "local-test", "version": "1"},
        }})
        assert (await response(1))["serverInfo"]["version"] == version
        await send({"method": "notifications/initialized"})
        await send({"id": 2, "method": "tools/list", "params": {}})
        assert "pair_status" in {tool["name"] for tool in (await response(2))["tools"]}


async def servers(children, base, expected):
    from codex_pair import update

    for provider in ("claude", "gemini"):
        assert json.loads(update.host_manifest(base, provider).read_bytes())["version"] == expected
    descriptors = update.check_clients(base)
    assert set(descriptors) == {"codex", "claude", "gemini"}
    # Start Codex through the command copied by the host, not a reconstructed one.
    cache = Path.home() / ".codex/plugins/cache/codex-pair-local/codex-pair" / expected
    assert (cache / ".mcp.json").read_bytes() == descriptors["codex"][0]
    await asyncio.gather(*(open_server(children, raw, expected) for raw, _ in descriptors.values()))


async def cleanup(children):
    for proc in children:
        if proc.returncode is None:
            proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), 10)
            except TimeoutError:
                proc.kill()
                await proc.wait()
    children.clear()


async def setup_team(root, states):
    from codex_pair import project_join as join, project_roster as roster
    from codex_pair.store import Project

    root.mkdir()
    head, member, held = (Project(root, path) for path in states)
    try:
        await head.create("lead", project_title="Launch", visibility="heads")
        for guest, name in ((member, "tester"), (held, "paused")):
            await guest.create()
            grant = join.configure(head, name)
            join.local_join(head, guest, grant, confirmed=join.local_plan(head, guest, grant))
        head.adopt(roster.manage(head, held.code, "hold"), head.code)
        for guest in (member, held):
            guest.adopt(roster.for_peer(head.doc, guest.code), head.code)
        head.configure(["task", "answer"], [], [], directions={member.code: ["out.task", "in.answer"]})
        member.configure(["task", "answer"], [], [], directions={head.code: ["in.task", "out.answer"]})
        assert head.isolated(held.code) and held.paused() and held.code not in member.team
        return [snapshot(p) for p in (head, member, held)]
    finally:
        for p in (head, member, held):
            if p.db:
                p.db.close()


def snapshot(p):
    return p.code, p.config.read_bytes(), p.policy, p.doc, p.isolated(p.code)


async def exercise(home, base, memory):
    from codex_pair import __version__, codex_refresh, maintenance, update
    from codex_pair.local import LocalHub, LocalLink
    from codex_pair.store import Project

    assert maintenance.BASE == base and Path(update.__file__).resolve().is_relative_to(maintenance.PLUGIN)
    current = __version__
    major, minor, *_ = update.version(current)
    future = f"{major}.{minor + 1}.0-beta.1"
    package = signed_package(base, current, future)
    root = home / "my workspace"
    states = [base / "projects/alpha", base / "agents/two/projects/beta", base / "agents/three/projects/gamma"]
    expected = await setup_team(root, states)
    keys = dict(memory.items)
    original = update.check_clients(base)
    config = (home / ".codex/config.toml").read_bytes()

    async def reopen(index):
        p = Project(root, states[index])
        await p.verify()
        assert snapshot(p) == expected[index] and keys == memory.items
        return p

    children = []
    try:
        await servers(children, base, current)
        for rollback in (True, False):
            p = await reopen(0)
            task = p.send("task", "check after restart", to="tester")[0]["id"]
            link = LocalLink(p, 0, LocalHub())
            await link.start()
            worker = asyncio.create_task(link.serve())

            def confirm():
                assert len(maintenance.sessions(base)) == 3
                assert len(maintenance.connections(base)) == 1
                return True

            probe = update.probe

            def check_replacement(folder, target, providers):
                if folder == maintenance.PLUGIN:
                    assert maintenance.stopping() and not maintenance.connections(base)
                    assert not maintenance.sessions(base)
                    if rollback:
                        raise RuntimeError("fixture after replacement")
                probe(folder, target, providers)

            try:
                with patch.object(update, "probe", check_replacement):
                    try:
                        assert await asyncio.to_thread(update.install, base, package, current, confirm)
                    except RuntimeError as exc:
                        assert rollback and str(exc) == "fixture after replacement"
                    else:
                        assert not rollback
                await asyncio.wait_for(worker, 10)
                async with asyncio.timeout(15):
                    assert all(code == 0 for code in await asyncio.gather(*(c.wait() for c in children)))
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
            await cleanup(children)
            assert not maintenance.stopping() and not maintenance.connections(base)
            if rollback:
                assert update.check_clients(base) == original
            info = codex_refresh.plan(base)
            assert info and info.target == (current if rollback else future)
            assert await codex_refresh.apply(info) == (not rollback)
            assert (home / ".codex/config.toml").read_bytes() == config
            await servers(children, base, info.target)

            # Reconnect only by explicit action and verify the durable queue exactly once.
            head, member, held = [await reopen(i) for i in range(3)]
            hub = LocalHub()
            sending, receiving = LocalLink(head, 0, hub), LocalLink(member, 0, hub)
            try:
                assert held.paused() and head.isolated(held.code) and held.code not in member.team
                assert head.db.execute("SELECT status FROM q WHERE id=?", (task,)).fetchone() == ("queued",)
                await sending.start()
                await receiving.start()
                await sending.deliver(member.code, task)
                member.receive(head.code, head.read(task))
                assert member.db.execute("SELECT count(*) FROM q WHERE id=?", (task,)).fetchone() == (1,)
                answer = member.send("answer", "done", parent=task)[0]["id"]
                await receiving.deliver(head.code, answer)
                assert head.db.execute("SELECT status FROM q WHERE id=?", (task,)).fetchone() == ("answered",)
            finally:
                for link in (sending, receiving):
                    if hasattr(link, "lock"):
                        link.lock.close()
                for p in (head, member, held):
                    p.db.close()
            print("Rollback" if rollback else "Update", "verified with 3 MCP servers, Codex CLI and private queue",
                  flush=True)
    finally:
        await cleanup(children)


def main():
    if not __debug__ or sys.argv[1:] != ["--codex"]:
        raise SystemExit("Use --codex on a disposable test machine, with assertions enabled")
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp).resolve()
        env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "SYSTEMROOT", "WINDIR", "LANG",
               "PATHEXT", "COMSPEC", "LD_LIBRARY_PATH") if k in os.environ}
        env.update({k: str(home) for k in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP",
                   "TMP", "TMPDIR", "XDG_DATA_HOME", "XDG_CONFIG_HOME")})
        env.update(PIP_NO_INDEX="1", FASTMCP_TELEMETRY_MODE="off", CODEX_HOME=str(home / ".codex"),
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        with chdir(home), patch.dict(os.environ, env, clear=True):
            base = install_fixture(home)
            sys.path[:0] = [str(base / "market/plugins/codex-pair/src"), str(ROOT / "tests")]
            from codex_pair import account, vault
            from fake_vault import MemoryVault
            memory = MemoryVault()
            with (patch.object(vault, "backend", return_value=memory),
                  patch.object(account, "identity", AsyncMock(return_value="local-fixture"))):
                asyncio.run(exercise(home, base, memory))


if __name__ == "__main__":
    main()
