"""Two disposable processes. Public discovery is opt-in in the hosted CI job only."""

import argparse
import asyncio
import json
import os
import socket
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path[:0] = [
    str(Path(__file__).parent),
    str(Path(__file__).resolve().parents[1] / "plugins/codex-pair/src"),
]

from codex_pair import account, diagnostics, vault
from codex_pair.files import CODE, check
from codex_pair.link import Link, address
from codex_pair.membership import validate
from codex_pair.store import Project
from fake_vault import MemoryVault


def publish(path, value):
    scratch = path.with_suffix(".tmp")
    scratch.write_text(json.dumps(value), encoding="ascii")
    scratch.replace(path)


def loopback():
    with socket.socket(type=socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return f"127.0.0.1:{sock.getsockname()[1]}"


class Run:
    def __init__(self, role, exchange, folder, internet, *, git=False, named=False):
        self.git = git
        self.named = named
        self.role = role
        self.exchange = exchange
        self.folder = folder
        self.internet = internet
        self.here = None if internet else loopback()
        self.routes = {}
        self.pause = 60 if internet else 4
        self.stage = "init"
        self.started = time.monotonic()
        self.paths = set()
        self.sessions = []
        self.project = None

    async def open(self, create=False):
        work = self.folder / "work"
        work.mkdir(exist_ok=True)
        self.project = Project(work, self.folder / "state")
        if create:
            owner = self.role == "owner"
            options = {"project_title": "Team Trial", "visibility": "listed"} if self.named and owner else {}
            await self.project.create("alpha" if owner else None, **options)
        else:
            await self.project.verify()
        return self.project

    async def wait(self, stage, condition):
        self.stage = stage
        while not condition():
            await asyncio.sleep(0.2)

    def offer(self):
        p = self.project
        # These are the only fields the workflow is allowed to upload.
        public = {"key": p.code}
        if self.role == "owner":
            validate(p.doc, p.code)
            check(len(p.team) == 2, "Wrong roster")
            public["roster"] = p.doc
        if not self.internet:
            public["loopback"] = self.here
        publish(self.exchange / (self.role + ".json"), public)

    async def accept(self, peer):
        path = self.exchange / (peer + ".json")
        await self.wait("rendezvous", path.exists)
        check(
            path.is_file() and not path.is_symlink() and path.stat().st_size <= 2048,
            "Invalid public record",
        )
        public = json.loads(path.read_bytes())
        key = public["key"]
        check(CODE.fullmatch(key) and self.project.code != key, "Invalid peer")
        if not self.internet:
            route = public.pop("loopback")
            check(address(route).startswith("127.0.0.1:"), "Local routes only")
            self.routes[key] = route
        if peer == "owner":
            roster = public.pop("roster")
            check(
                set(validate(roster, key)) == {key, self.project.code},
                "Unexpected roster",
            )
            self.project.adopt(roster, key)
        check(set(public) == {"key"}, "Unexpected public field")
        return key

    @asynccontextmanager
    async def online(self):
        link = Link(self.project, 0)
        self.stage = "bind"
        await link.start(
            internet=self.internet, listen=self.here, routes=self.routes, presence=True
        )
        try:
            async with asyncio.TaskGroup() as group:
                tasks = [
                    group.create_task(fn())
                    for fn in (link.listen, link.outgoing, link.health, link.monitor)
                ]
                try:
                    yield link
                finally:
                    self.paths.update(c["path"] for c in link.contacts.values())
                    self.paths.add(link.last)
                    self.sessions.append(diagnostics.routes(link.delivery_status()))
                    for task in tasks:
                        task.cancel()
        finally:
            await link.close()

    def status(self, key):
        return self.project.db.execute(
            "SELECT status FROM q WHERE id=?", (key,)
        ).fetchone()[0]

    def count(self, side, kind):
        return self.project.db.execute(
            "SELECT count(*) FROM q WHERE side=? AND kind=?", (side, kind)
        ).fetchone()[0]

    async def owner(self):
        p = self.project
        if self.named:
            peer = p.resolve("beta")
        else:
            peer = await self.accept("worker")
            p.edit(
                peer, {"name": "beta", "role": "worker", "manager": p.code, "areas": ["qa"]}
            )
        (p.root / "input.txt").write_text("2 + 3")
        (p.root / "blocked.txt").write_text("test-only")
        p.configure(
            ["task", "answer", "message"],
            [],
            [],
            peers=["beta"],
            shares=[("input.txt", "beta")],
            directions={peer: ["out.task", "out.file", "in.answer", "out.message", "in.message"]}
            if self.named else None,
        )
        self.stage = "check_file"
        try:
            p.send("message", "denied", to="beta", file="blocked.txt")
        except ValueError:
            pass
        else:
            raise AssertionError("Disallowed file was queued")
        check(not self.count("out", "message"), "Unexpected outbox")
        if not self.named:
            self.offer()
        part, other = p.distribute(
            [
                {"area": "qa", "text": "calculate", "file": "input.txt"},
                {"area": "qa", "text": "name the operation"},
            ]
        )
        batch = part["batch"]
        async with self.online():
            await self.wait(
                "first_answer", lambda: self.status(part["id"]) == "answered"
            )
            report = await p.collect(batch, 0)
            check(
                report["pending"] == report["answered"] == 1,
                "Expected a partial result",
            )
            await asyncio.sleep(6 if self.internet else 1)
            key = p.send("message", "checkpoint", to="beta")[0]["id"]
            await asyncio.sleep(1 if self.internet else 0.4)
            check(self.status(key) == "queued", "Peer has not disconnected")
            await self.wait(
                "resumed",
                lambda: (
                    self.status(other["id"]) == "answered"
                    and self.status(key) == "delivered"
                ),
            )
            await self.wait("receipt", lambda: self.count("in", "message") == 1)
            report = await p.collect(batch, 0)
            check(
                report["status"] == "complete"
                and [r["text"] for r in report["parts"]] == ["5", "addition"],
                "Unexpected answers",
            )
            check(
                self.count("in", "answer") == 2 and self.count("out", "task") == 2,
                "Incorrect totals",
            )
            check(p.timeline("task")[0]["status"] == "answered", "Missing final status")
            check(
                any(x["text"] == "resumed" and x["side"] == "in" for x in p.history()),
                "Missing receipt",
            )
            await asyncio.sleep(4 if self.internet else 0.6)
        return {
            "tasks": 2,
            "answers": 2,
            "denied_files": 1,
            "queued_while_offline": 1,
            "duplicates": 0,
        }

    async def worker(self):
        p = self.project
        if not self.named:
            self.offer()
            await self.accept("owner")
        p.configure(
            ["task", "answer", "message"],
            [],
            [],
            peers=["alpha"],
            accept_from=["alpha"],
            daily=3,
            directions={p.resolve("alpha"): ["in.task", "in.file", "out.answer", "out.message", "in.message"]}
            if self.named else None,
        )
        async with self.online():
            await self.wait("tasks", lambda: self.count("in", "task") == 2)
            records = {
                v["text"]: p.visible(p.read(v["id"])) for v in p.timeline("task")
            }
            a = records["calculate"]
            b = records["name the operation"]
            check(
                a["file"] == {"name": "input.txt", "content": "2 + 3"}
                and "file" not in b,
                "Wrong attachments",
            )
            first = p.send("answer", "5", parent=a["id"])[0]["id"]
            await self.wait("delivery", lambda: self.status(first) == "delivered")
        self.stage = "offline"
        second = p.send("answer", "addition", parent=b["id"])[0]["id"]
        check(self.status(second) == "queued", "Expected offline answer")
        p.db.close()
        await asyncio.sleep(self.pause)
        p = await self.open()
        check(
            self.status(second) == "queued" and p.policy["daily"] == 3,
            "Queue or policy changed",
        )
        resumed = time.monotonic()
        async with self.online():
            await self.wait(
                "checkpoint",
                lambda: (
                    self.count("in", "message") == 1
                    and self.status(second) == "delivered"
                ),
            )
            recovery_ms = round(1000 * (time.monotonic() - resumed))
            check(
                any(
                    x["text"] == "checkpoint" and x["side"] == "in" for x in p.history()
                ),
                "Missing checkpoint",
            )
            receipt = p.send("message", "resumed", to="alpha")[0]["id"]
            await self.wait("receipt_ack", lambda: self.status(receipt) == "delivered")
        p.db.close()
        await self.open()
        check(
            self.count("in", "task") == 2
            and self.count("out", "answer") == 2
            and self.count("in", "message") == 1,
            "Replay",
        )
        return {
            "restarts": 2,
            "offline_seconds": self.pause,
            "recovery_ms": recovery_ms,
            "received_files": 1,
            "duplicates": 0,
        }

    async def run(self):
        with (
            patch.object(vault, "backend", return_value=MemoryVault()),
            patch.object(
                account, "identity", AsyncMock(return_value="synthetic-" + self.role)
            ),
        ):
            try:
                async with asyncio.timeout(690 if self.internet else (360 if self.git else 70)):
                    await self.open(create=True)
                    if self.named:
                        from project_network import Trial as ProjectTrial
                        admission = ProjectTrial(self)
                        await admission.connect(publish, loopback)
                    if self.git:
                        from git_network import Trial
                        report = await Trial(self).exercise()
                    else:
                        report = await (
                            self.owner() if self.role == "owner" else self.worker()
                        )
                    if self.named:
                        report["project"] = admission.verify()
                    paths = sorted(self.paths.intersection({"direct", "relay"}))
                    check(paths, "Route not established")
                    check(
                        self.project.db.execute("PRAGMA integrity_check").fetchone()
                        == ("ok",),
                        "Queue integrity",
                    )
                    summary = diagnostics.report(self.project, scope="synthetic")
                    return dict(
                        ok=True,
                        role=self.role,
                        paths=paths,
                        runtime=summary["python"],
                        app=summary["app"],
                        iroh=summary["iroh"],
                        os=summary["os"],
                        arch=summary["arch"],
                        diagnostics=summary,
                        sessions=self.sessions,
                        elapsed=round(time.monotonic() - self.started, 1),
                        **report,
                    )
            finally:
                if self.project and self.project.db:
                    self.project.db.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("role", choices=("owner", "worker"))
    parser.add_argument("exchange", type=Path)
    parser.add_argument("--internet", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--git", action="store_true")
    mode.add_argument("--project", action="store_true")
    args = parser.parse_args()
    if args.internet:
        check(
            sys.platform == "linux"
            and os.environ.get("TEAMWORK_HOSTED_TEST") == "one-run"
            and os.environ.get("GITHUB_ACTIONS") == "true",
            "Internet verification requires the authorized hosted job",
        )
    with tempfile.TemporaryDirectory() as tmp:
        scenario = Run(args.role, args.exchange, Path(tmp), args.internet, git=args.git, named=args.project)
        try:
            result = asyncio.run(scenario.run())
        except Exception as exc:
            result = {"ok": False, "stage": scenario.stage, "error": type(exc).__name__}
            if not args.internet:
                raise
        publish(args.exchange / (args.role + ".result"), result)
        print(json.dumps(result), flush=True)
        if not result["ok"]:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
