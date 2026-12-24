"""Two disposable Git clients on the same pair of authenticated foreground endpoints."""

import random
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch

import iroh

from codex_pair import changes, git_data as git, git_exchange as ex, git_merge as merge
from codex_pair import git_stream as stream, git_sync as sync, git_tasks as tasks
from codex_pair.files import check

EDIT = {"engine.py": b"value = 7\n", "options.json": b'{"value":7}\n'}
CONFLICT = {"engine.py": b"value = 9\n"}
INDEPENDENT = b"independent change\n"
DRAFT = b"local_draft = 5\n"


class Trial:
    def __init__(self, run):
        self.run = run
        self.owner = run.role == "owner"
        self.p = run.project
        self.metrics = {}
        self.root = run.folder.resolve()

    def assign(self, part):
        full = part != "selected"
        files = sorted(EDIT if full else CONFLICT)
        args = self.p, "beta", None, files, "Synthetic " + part
        # Both endpoints derive these disposable task IDs from the public roster.
        # The production consent, revision, Git and network checks are unchanged.
        options = dict(full_history=full, parallel=not full)
        with patch.object(tasks, "secrets", SimpleNamespace(token_hex=lambda n: self.key(part))):
            plan = tasks.start(*args, **options)
        task = tasks.start(*args, **options, confirmed=plan)
        check(task["directory"] is None and not task.get("sent"), "Unexpected checkout or network")
        return task

    def key(self, part):
        return git.digest((self.p.doc["owner"] + "-" + part).encode())[:32]

    async def setup(self):
        p = self.p
        if self.owner:
            self.peer = await self.run.accept("worker")
            p.edit(self.peer, {"name": "beta", "role": "worker", "manager": None, "areas": []})
            self.run.stage = "history"
            payload = random.Random(26).randbytes(480000).hex().encode()
            files = {"engine.py": b"value = 0\n", "options.json": b'{"value":0}\n',
                     "owner.txt": b"original\n", "retired.txt": b"historical only\n", "data.txt": payload}
            git.seed(p.root, {k: ("100644", v) for k, v in files.items()}, checkout=True)
            git.git(p.root, "rm", "-q", "--", "retired.txt")
            git.git(p.root, "commit", "-qm", "Remove retired fixture")
            p.configure(["task", "answer"], sorted(EDIT), [], peers=["beta"], accept_from=["beta"])
            changes.configure(p, "commit", sorted(EDIT), delivery="iroh")
            self.run.stage = "parallel"
            base = self.assign("full")["base"]
            check(self.assign("selected")["base"] == base, "Different task bases")
            self.run.offer()
        else:
            self.run.offer()
            self.peer = await self.run.accept("owner")
            p.configure(["task", "answer"], [], [], peers=["alpha"], accept_from=["alpha"])

    def options(self, part, phase):
        receiving = self.owner == (phase == "return")
        args = dict(id=self.key(part), full_history=part != "selected",
                    internet=self.run.internet, listen=self.run.here)
        if not receiving and not self.run.internet:
            args["route"] = self.run.routes[self.peer]
        if phase == "accepted":
            if receiving:
                args["destination"] = self.root / "accepted"
            return sync, sync.OPS[int(receiving)], args
        if phase == "return":
            return ex, "git-collect" if receiving else "git-return", args
        if part == "next":
            args["since"] = self.key("full")
        else:
            args["overlap"] = sorted(CONFLICT)
        if receiving:
            args.update(sender="alpha", destination=self.root / part,
                        files=sorted(CONFLICT if part == "selected" else EDIT))
        return ex, "git-receive" if receiving else "git-send", args

    async def interrupt(self, plan, raw):
        """End a real stream halfway. No ACK or partial checkout may survive."""
        self.run.stage = "interruption"
        p, intent = self.p, ex.intent(self.p, plan)
        started = False

        def guard():
            ex.guard(p, plan)

        def header(h):
            nonlocal started
            check(not ex.validate(p, plan, h), "Unexpected replay")
            started = True
            self.metrics["interrupted_bytes"] = h["size"] // 2
            return False

        async def unexpected(*args):
            raise AssertionError("Truncated transfer committed")

        async def partial(conn):
            nonlocal started
            if self.owner:
                size = len(raw) // 2
                self.metrics["interrupted_bytes"] = size
                started = True
                return await stream.send(conn, intent, plan["header"], raw[:size], guard,
                                         on_ready=lambda: ex.note(p, plan, False))
            return await stream.receive(conn, intent, header, unexpected, guard)

        try:
            await stream.exchange(p, self.peer, plan["network"], partial, guard, via=self.channel)
        except (ValueError, iroh.IrohError, ConnectionError):
            check(started, "Transfer not started")
            if self.owner:
                check(not tasks.record(p, self.key("full"))["sent"]["delivered"], "False receipt")
            else:
                check(not (self.root / "full").exists() and not ex.remote_task(p, self.key("full"), False),
                      "Partial copy")
        else:
            raise AssertionError("Unexpected ACK")

    async def step(self, part, phase="task", repeat=False):
        stage = part + "_" + phase + ("_repeat" if repeat else "")
        self.run.stage = stage
        module, op, args = self.options(part, phase)
        begin = time.monotonic()
        approved = await module.transfer(self.p, op, args)
        result = await module.transfer(self.p, op, args, confirmed=approved, via=self.channel)
        elapsed = round(1000 * (time.monotonic() - begin))
        self.run.paths.add(result["route"])
        check(result["replayed"] == repeat and result["transferred"] == (0 if repeat else result["bytes"]),
              "Duplicate payload")
        self.metrics[stage] = {"ms": elapsed, "bytes": result["transferred"], "route": result["route"]}
        return result

    def change(self, part):
        folder = self.root / part
        if part == "selected":
            objects = git.git(folder, "rev-list", "--objects", "--all")
            check(all(item not in objects for item in (b"owner.txt", b"retired.txt", b"data.txt", b"options.json")),
                  "History leaked into selected copy")
            check(not git.git(folder, "remote"), "Unexpected remote")
        for path, body in (EDIT if part == "full" else CONFLICT).items():
            (folder / path).write_bytes(body)

    def finish(self, part):
        key = self.key(part)
        preview = tasks.finish(self.p, key)
        check(preview["origin"] == "iroh", "Unverified patch")
        check(set(preview["changes"]) == set(EDIT if part == "full" else CONFLICT), "Unexpected files")
        tasks.finish(self.p, key, confirmed=preview)

    def integrate(self):
        p, key, other = self.p, self.key("full"), self.key("selected")
        self.run.stage = "independent"
        (p.root / "owner.txt").write_bytes(INDEPENDENT)
        git.git(p.root, "commit", "-qam", "Independent local change")
        preview = merge.merge(p, key)
        check(preview["clean"], "Unexpected conflict")
        accepted = merge.merge(p, key, confirmed=preview)
        tip = accepted["accepted"]["commit"]
        self.run.stage = "conflict"
        conflict = merge.merge(p, other)
        check(not conflict["clean"] and conflict["conflicts"], "Conflict expected")
        try:
            merge.merge(p, other, confirmed=conflict)
        except ValueError:
            pass
        else:
            raise AssertionError("Applied conflict")
        tasks.cancel(p, other, confirmed=tasks.cancel(p, other))
        self.run.stage = "revert"
        undo = merge.revert(p, key, confirmed=merge.revert(p, key))
        check(git.git(p.root, "show", undo["result"] + ":owner.txt") == INDEPENDENT
              and git.git(p.root, "show", undo["result"] + ":engine.py") == b"value = 0\n",
              "Unsafe rollback")
        tasks.cancel(p, undo["id"], confirmed=tasks.cancel(p, undo["id"]))
        check(changes.current(p)["base"] == tip, "Target moved unexpectedly")
        self.metrics.update(conflicts_blocked=1, rollback_checked=1)
        return tip

    async def exercise(self):
        await self.setup()
        _, op, args = self.options("full", "task")
        plan, raw = ex.prepare(self.p, op, args)

        def guard():
            ex.guard(self.p, plan)

        self.run.stage = "binding"
        async with stream.session(self.p, self.peer, plan["network"], guard) as channel:
            self.channel = channel
            await self.interrupt(plan, raw)
            for part in ("full", "selected"):
                await self.step(part)
                if not self.owner:
                    self.change(part)
                await self.step(part, repeat=True)
                await self.step(part, "return")
                if self.owner:
                    self.finish(part)
            if self.owner:
                tip = self.integrate()
            else:
                (self.root / "full" / "engine.py").write_bytes(DRAFT)
            received = await self.step("full", "accepted")
            await self.step("full", "accepted", repeat=True)
            if self.owner:
                check(tip == received["tip"], "Different receipt")
                self.assign("next")
            else:
                final = self.root / "accepted"
                tip = git.oid(git.git(final, "rev-parse", "HEAD"))
                check(tip == received["tip"] and (self.root / "full" / "engine.py").read_bytes() == DRAFT,
                      "Unfinished copy overwritten")
                for name, value in (EDIT | {"owner.txt": INDEPENDENT}).items():
                    check((final / name).read_bytes() == value, "Incorrect final version")
            delta = await self.step("next")
            check(delta["transferred"] == len(tip), "Expected common object")
            if self.owner:
                key = self.key("next")
                tasks.cancel(self.p, key, confirmed=tasks.cancel(self.p, key))
            else:
                check(git.oid(git.git(self.root / "next", "rev-parse", "HEAD")) == tip, "Different final tip")
        if sys.platform in ("darwin", "linux"):
            import resource
            unit = 1024 if sys.platform == "darwin" else 1
            self.metrics["peak_rss_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // unit
        return dict(git=self.metrics, tip=tip, duplicates=0)
