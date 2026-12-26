"""Independent app processes on loopback. No login, public discovery or relay."""

import asyncio
import json
import os
import socket
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

if __name__ == "__main__":
    sys.path[:0] = [
        str(Path(__file__).parent),
        str(Path(__file__).resolve().parents[1] / "plugins/codex-pair/src"),
    ]

from codex_pair import account, vault
from codex_pair.link import Link
from codex_pair.store import Project
from fake_vault import MemoryVault, use_test_vault


def address():
    with socket.socket(type=socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return f"127.0.0.1:{sock.getsockname()[1]}"


def addresses(projects):
    # Allocate all three ports before releasing any of them.
    sockets = []
    try:
        routes = {}
        for project in projects:
            sock = socket.socket(type=socket.SOCK_DGRAM)
            sockets.append(sock)
            sock.bind(("127.0.0.1", 0))
            routes[project.code] = f"127.0.0.1:{sock.getsockname()[1]}"
        return routes
    finally:
        for sock in sockets:
            sock.close()


@asynccontextmanager
async def listening(project, here, routes):
    link = Link(project)
    await link.start(listen=here, routes=routes, presence=True)
    job = asyncio.create_task(link.listen())
    try:
        yield link
    finally:
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)
        await link.close()


async def receiver():
    async def read():
        raw = await asyncio.to_thread(sys.stdin.readline)
        if not raw:
            raise EOFError
        return json.loads(raw)

    def report(value):
        print(json.dumps(value), flush=True)

    home = Path.home()
    (home / "work").mkdir()
    project = Project(home / "work", home / "state")
    with (
        patch.object(vault, "backend", return_value=MemoryVault()),
        patch.object(account, "identity", AsyncMock(return_value="synthetic-receiver")),
    ):
        await project.create()
        try:
            report(project.code)
            roster, origin = await read()
            owner = roster["owner"]
            project.adopt(roster, owner)
            project.configure(
                ["task", "answer"],
                [],
                [],
                peers=["owner"],
                accept_from=["owner"],
                daily=3,
            )
            for phase in range(2):
                here = address()
                async with listening(project, here, {owner: origin}) as link:
                    report(here)
                    request = await read()
                    records = project.history()
                    assert len(records) == 1 and records[0]["id"] == request
                    packet = project.visible(project.read(request))
                    assert packet["file"] == {
                        "name": "approved.txt",
                        "content": "2 + 3",
                    }
                    if phase:
                        answer = project.send("answer", "5", parent=request)[0]["id"]
                        await link.deliver(owner, answer)
                        report(
                            {
                                "answers": sum(
                                    r["kind"] == "answer" for r in project.history()
                                ),
                                "tasks": sum(
                                    r["kind"] == "task" for r in project.history()
                                ),
                                "limit": project.policy["daily"],
                                "route": link.last,
                            }
                        )
                    else:
                        report({"status": records[0]["status"]})
                if not phase:
                    project.db.close()
                    project = Project(home / "work", home / "state")
                    await project.verify()
        finally:
            project.db.close()


class Processes(unittest.IsolatedAsyncioTestCase):
    async def test_hosted_scenario_locally_without_public_discovery(self):
        await self.hosted(git=False)

    async def test_two_git_processes_recover_interruption_and_accept_same_commit(self):
        await self.hosted(git=True)

    async def test_project_links_and_offline_directory_across_processes(self):
        await self.hosted(git=False, named=True)

    async def hosted(self, *, git, named=False):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        env = {
            k: os.environ[k]
            for k in ("PATH", "SYSTEMROOT", "SystemRoot", "TEMP", "TMP", "TMPDIR")
            if k in os.environ
        }
        procs = []
        try:
            for role in ("owner", "worker"):
                home = root / role
                home.mkdir()
                proc = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-IB",
                    "-X",
                    "utf8",
                    str(Path(__file__).resolve().with_name("network_acceptance.py")),
                    role,
                    str(root),
                    *(["--git"] if git else []),
                    *(["--project"] if named else []),
                    cwd=home,
                    env=dict(env, HOME=str(home), USERPROFILE=str(home)),
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                )
                procs.append(proc)
            outputs = await asyncio.wait_for(
                asyncio.gather(*(proc.communicate() for proc in procs)), 380 if git else 85
            )
            for proc, (out, _) in zip(procs, outputs, strict=True):
                self.assertEqual(proc.returncode, 0)
                result = json.loads(out)
                self.assertTrue(result["ok"])
                self.assertEqual(result["paths"], ["direct"])
                self.assertEqual(result["duplicates"], 0)
                self.assertEqual(result["diagnostics"]["scope"], "synthetic")
                if git:
                    report = result["git"]
                    self.assertGreater(report["full_task"]["bytes"], 512 * 1024)
                    self.assertEqual(report["interrupted_bytes"], report["full_task"]["bytes"] // 2)
                    for phase in ("full_task_repeat", "selected_task_repeat", "full_accepted_repeat"):
                        self.assertEqual(report[phase]["bytes"], 0)
                    self.assertEqual(report["next_task"]["bytes"], len(result["tip"]))
                    self.assertNotIn("127.0.0.1", str(report))
                    continue
                self.assertTrue(result["sessions"])
                for session in result["sessions"]:
                    self.assertEqual((session["first"], session["last"]), ("direct", "direct"))
                for private in ("input.txt", "blocked.txt", "checkpoint", "127.0.0.1", str(home)):
                    self.assertNotIn(private, str(result["diagnostics"]))
            if git:
                owner, worker = (json.loads(row[0]) for row in outputs)
                self.assertEqual(owner["tip"], worker["tip"])
                self.assertEqual(owner["git"]["conflicts_blocked"], 1)
                self.assertEqual(owner["git"]["rollback_checked"], 1)
                for phase, info in owner["git"].items():
                    if isinstance(info, dict):
                        self.assertEqual(info["bytes"], worker["git"][phase]["bytes"])
                return
            if named:
                for role, count in (("owner", 2), ("worker", 1)):
                    record = json.loads((root / (role + ".json")).read_bytes())
                    expected = {"key", "listen", "control"} | ({"project"} if role == "owner" else set())
                    self.assertEqual(set(record), expected)
                    output = (root / (role + ".result")).read_bytes()
                    self.assertNotIn(b"teamwork://", output)
                    self.assertNotIn(record["key"].encode(), output)
                    self.assertEqual(json.loads(output)["project"], {
                        "manual": 1, "automatic": 1, "revision": 3,
                        "visibility": "listed", "contacts": count,
                    })
            owner, worker = (json.loads(row[0])["diagnostics"] for row in outputs)
            self.assertEqual(owner["queue"]["out"]["task"], {"answered": 2})
            self.assertEqual(worker["queue"]["out"]["answer"], {"delivered": 2})
            self.assertEqual(worker["audit"]["received_with_attachment"], 1)
            self.assertEqual(owner["audit"]["distinct_received"], 3)
            self.assertEqual(json.loads(outputs[0][0])["denied_files"], 1)
            self.assertEqual(json.loads(outputs[1][0])["restarts"], 2)
            self.assertGreaterEqual(json.loads(outputs[1][0])["recovery_ms"], 0)
        finally:
            for proc in procs:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()

    async def test_lost_ack_rebind_and_duplicate_across_processes(self):
        use_test_vault(self)
        self.enterContext(
            patch.object(account, "identity", AsyncMock(return_value="synthetic-owner"))
        )
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        target = root / "peer"
        target.mkdir()
        # Exclude provider and credential environment variables from the child.
        env = {
            k: os.environ[k]
            for k in ("PATH", "SYSTEMROOT", "SystemRoot", "TEMP", "TMP", "TMPDIR")
            if k in os.environ
        }
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-IB",
            "-X",
            "utf8",
            str(Path(__file__).resolve()),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            cwd=target,
            env=dict(env, HOME=str(target), USERPROFILE=str(target)),
        )
        self.assertNotEqual(os.getpid(), proc.pid)

        async def receive():
            data = await asyncio.wait_for(proc.stdout.readline(), 20)
            self.assertTrue(data, "Receiver stopped before finishing")
            return json.loads(data)

        async def send(value):
            proc.stdin.write(json.dumps(value).encode() + b"\n")
            await proc.stdin.drain()

        try:
            (root / "work").mkdir()
            p = Project(root / "work", root / "state")
            await p.create("owner")
            self.addCleanup(p.db.close)
            peer = await receive()
            p.edit(
                peer,
                {"name": "reviewer", "role": "worker", "manager": None, "areas": []},
            )
            for name in ("approved.txt", "blocked.txt"):
                (p.root / name).write_bytes(b"2 + 3")
            p.configure(
                ["task", "answer"], [], [], shares=[("approved.txt", "reviewer")]
            )
            with self.assertRaises(ValueError):
                p.distribute(
                    [{"file": "blocked.txt", "text": "read", "to": "reviewer"}]
                )
            job = p.distribute(
                [{"file": "approved.txt", "text": "sum", "to": "reviewer"}]
            )[0]
            here = address()
            async with listening(p, here, {}) as link:
                await send([p.doc, here])
                link.routes[peer] = await receive()
                # Suppress the local ACK commit after the peer persisted the task.
                with patch.object(p, "finish_delivery", return_value=0) as ack:
                    await asyncio.wait_for(link.deliver(peer, job["id"]), 15)
                ack.assert_called_once_with(peer, job["id"], accepted=True)
                await send(job["id"])
                self.assertEqual(await receive(), {"status": "received"})
                self.assertEqual(p.history()[0]["status"], "queued")
                link.routes[peer] = await receive()
                await asyncio.wait_for(link.deliver(peer, job["id"]), 15)
                await send(job["id"])
                self.assertEqual(
                    await receive(),
                    {"tasks": 1, "answers": 1, "limit": 3, "route": "direct"},
                )
                done = await p.collect(job["batch"], 0)
                self.assertEqual(done["status"], "complete")
                self.assertEqual([part["text"] for part in done["parts"]], ["5"])
                self.assertEqual(await asyncio.wait_for(proc.wait(), 10), 0)
        finally:
            proc.stdin.close()
            if proc.returncode is None:
                proc.kill()
                await proc.wait()


if __name__ == "__main__":
    asyncio.run(receiver())
