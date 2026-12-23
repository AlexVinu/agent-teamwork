"""Measure real loopback round trips, concurrent queues and durable exactly-once results."""

import asyncio
import json
import math
import statistics
import sys
import tempfile
import time
import tracemalloc
from contextlib import AsyncExitStack
from pathlib import Path
from unittest.mock import patch

if __name__ == "__main__":
    sys.path[:0] = [
        str(Path(__file__).parent),
        str(Path(__file__).resolve().parents[1] / "plugins/codex-pair/src"),
    ]

from codex_pair import account, maintenance, vault
from codex_pair.membership import sign
from codex_pair.store import Project
from fake_vault import MemoryVault
from test_network_processes import addresses, listening


async def identity(_key):
    return "synthetic"


def resident_peak():
    """OS high water mark for the entire process, including native allocations."""
    if sys.platform not in ("darwin", "linux"):
        return None
    import resource

    size = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(size / 1024) if sys.platform == "darwin" else size


def inspect(p, expected):
    if p.db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise RuntimeError("SQLite integrity check failed")
    counts = p.db.execute(
        "SELECT kind,status,count(*),count(DISTINCT id) FROM q WHERE kind!='roster' "
        "GROUP BY kind,status ORDER BY kind"
    ).fetchall()
    if counts != [
        (
            "answer",
            "delivered" if p.code != p.doc["owner"] else "received",
            expected,
            expected,
        ),
        ("task", "answered", expected, expected),
    ]:
        raise RuntimeError("Lost, extra, or unfinished messages after restart")


async def measure(peers, rounds):
    if not (1 <= peers <= 16 and 1 <= rounds <= 50):
        raise ValueError("Invalid benchmark size")
    latencies = []
    batches = []
    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.object(account, "identity", identity),
        patch.object(vault, "backend", return_value=MemoryVault()),
        patch.object(maintenance, "BASE", Path(tmp) / "app"),
    ):
        projects = []
        tracemalloc.start()
        try:
            async with asyncio.timeout(240), AsyncExitStack() as stack:
                for number in range(peers + 1):
                    root = Path(tmp) / f"peer-{number}"
                    root.mkdir()
                    p = Project(root, root / "state")
                    await p.create(None if number else "owner")
                    stack.callback(p.db.close)
                    projects.append(p)
                owner, *workers = projects
                members = owner.team
                for index, worker in enumerate(workers):
                    members[worker.code] = {
                        "name": f"worker-{index}",
                        "role": "worker",
                        "areas": [],
                        "manager": owner.code,
                    }
                owner.adopt(sign(owner.key, members, 2), owner.code)
                for worker in workers:
                    worker.adopt(owner.doc, owner.code)
                    worker.configure(["task", "answer"], [], [], peers=["owner"])
                routes = addresses(projects)
                host, *links = [
                    await stack.enter_async_context(
                        listening(p, routes[p.code], routes)
                    )
                    for p in projects
                ]

                # Settle the initial control traffic outside measured batches.
                for code, key in owner.db.execute(
                    "SELECT peer,id FROM q WHERE kind='roster'"
                ).fetchall():
                    await host.deliver(code, key)
                attempts = 0

                def observe(deliver):
                    async def recorded(peer, item):
                        nonlocal attempts
                        attempts += 1
                        return await deliver(peer, item)

                    return recorded

                async def respond(index, row, gate, started):
                    link, dest = links[index], workers[index]
                    while not dest.db.execute(
                        "SELECT 1 FROM q WHERE id=?", (row["id"],)
                    ).fetchone():
                        await asyncio.sleep(0.01)
                    data = dest.visible(dest.read(row["id"]))
                    await gate.wait()
                    (answer,) = dest.send(
                        "answer", "ok-" + data["text"], parent=row["id"]
                    )
                    while dest.policy_state()["outbox"]:
                        await asyncio.sleep(0.01)
                    result = await owner.wait(row["id"], 0)
                    if (
                        result.get("id") != answer["id"]
                        or host.last != "direct"
                        or link.last != "direct"
                    ):
                        raise RuntimeError("Expected one direct answer")
                    latencies.append(1000 * (time.perf_counter() - started))

                # Keep the real scheduler, per-peer limits and retry policy.
                started = time.perf_counter()
                async with asyncio.TaskGroup() as services:
                    processes = []
                    for link in (host, *links):
                        link.deliver = observe(link.deliver)
                        processes.append(services.create_task(link.outgoing()))
                    try:
                        for n in range(rounds):
                            requests = [
                                {"to": f"worker-{i}", "text": f"batch-{n}-{i}"}
                                for i in range(peers)
                            ]
                            issued = time.perf_counter()
                            jobs = owner.distribute(requests)
                            gate = asyncio.Barrier(peers)
                            async with asyncio.TaskGroup() as group:
                                for index, job in enumerate(jobs):
                                    group.create_task(respond(index, job, gate, issued))
                            batches.append(
                                (
                                    jobs[0]["batch"],
                                    ["ok-" + r["text"] for r in requests],
                                )
                            )
                    finally:
                        for task in processes:
                            task.cancel()
                duration = time.perf_counter() - started
            for index, old in enumerate(projects):
                reopened = Project(old.root, old.state)
                await reopened.verify()
                try:
                    inspect(reopened, rounds if index else rounds * peers)
                    if not index:
                        for batch, answers in batches:
                            result = await reopened.collect(batch, 0)
                            if (
                                result["status"] != "complete"
                                or [part["text"] for part in result["parts"]] != answers
                            ):
                                raise RuntimeError(
                                    "Reply content or assignment changed on reopen"
                                )
                finally:
                    reopened.db.close()
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
    timings = sorted(latencies)
    return {
        "workers": peers,
        "verified_replies": len(timings),
        "retries": attempts - 2 * len(timings),
        "reopened_databases": peers + 1,
        "roundtrip_median_ms": round(statistics.median(timings), 2),
        "roundtrip_p95_ms": round(timings[math.ceil(0.95 * len(timings)) - 1], 2),
        "roundtrip_max_ms": round(max(timings), 2),
        "replies_per_second": round(len(timings) / duration, 2),
        "python_peak_kib": round(peak / 1024),
        "process_high_water_kib": resident_peak(),
    }


async def main():
    for workers, rounds in ((2, 10), (8, 8), (16, 6)):
        print(json.dumps(await measure(workers, rounds)), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
