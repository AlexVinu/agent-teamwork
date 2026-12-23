"""Profile synthetic task assignment without network, login or provider calls."""

import asyncio
import statistics
import tempfile
import threading
import time
import tracemalloc
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import AsyncMock, patch

import iroh
from codex_pair import account, vault
from codex_pair.membership import sign
from codex_pair.store import Project


async def measure(peers, batches=12):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project = Project(root, root / "state")
        with patch.object(account, "identity", AsyncMock(return_value="synthetic")):
            await project.create("owner")
        try:
            team = project.team
            for index in range(peers):
                key = iroh.SecretKey.generate().public().to_bytes().hex()
                team[key] = {
                    "name": f"dev{index}", "role": "worker", "areas": [], "manager": None
                }
            project.adopt(sign(project.key, team, 2), project.code)
            timings = []
            counts = Counter()
            tracemalloc.start()
            for batch in range(batches):
                parts = [{"text": f"case {batch}-{i}"} for i in range(50)]
                start = time.perf_counter()
                tasks = project.distribute(parts)
                timings.append(1000 * (time.perf_counter() - start))
                counts.update(x["to"] for x in tasks)
                progress = project.progress(tasks[0]["batch"])
                if [x["id"] for x in progress] != [x["id"] for x in tasks]:
                    raise RuntimeError("Unexpected group membership")
            peak = tracemalloc.get_traced_memory()[1]
            queued = project.db.execute(
                "SELECT count(DISTINCT id) FROM q WHERE kind='task' AND status='queued'"
            ).fetchone()[0]
            if (
                queued != batches * 50
                or len(counts) != peers
                or max(counts.values()) - min(counts.values()) > 1
            ):
                raise RuntimeError("Lost tasks or uneven assignment")
            print(
                peers,
                queued,
                round(statistics.median(timings), 1),
                round(max(timings), 1),
                round(peak / 1024),
                flush=True,
            )
        finally:
            tracemalloc.stop()
            project.db.close()


async def concurrent_writes(writers=4, batches=12):
    """Use independent connections to the same queue and check the reopened database."""
    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.object(account, "identity", AsyncMock(return_value="synthetic")),
    ):
        root = Path(tmp)
        owner = Project(root, root / "state")
        await owner.create("owner")
        key = iroh.SecretKey.generate().public().to_bytes().hex()
        owner.edit(
            key, {"name": "worker", "role": "worker", "areas": [], "manager": None}
        )
        owner.db.close()
        ready = threading.Barrier(writers, timeout=15)

        def send(index):
            p = Project(root, root / "state")
            asyncio.run(p.verify())
            try:
                ready.wait()
                groups = []
                for batch in range(batches):
                    jobs = [
                        {"text": f"{index}-{batch}-{n}", "to": "worker"}
                        for n in range(25)
                    ]
                    start = time.monotonic()
                    result = p.distribute(jobs)
                    groups.append(
                        (1000 * (time.monotonic() - start), [x["id"] for x in result])
                    )
                return groups
            finally:
                p.db.close()

        with ThreadPoolExecutor(max_workers=writers) as pool:
            groups = [
                entry for group in pool.map(send, range(writers)) for entry in group
            ]
        project = Project(root, root / "state")
        await project.verify()
        try:
            timings = []
            for duration, ids in groups:
                if [x["id"] for x in project.progress(ids[0])] != ids:
                    raise RuntimeError("Batch changed after reopening")
                timings.append(duration)
            count = project.db.execute(
                "SELECT COUNT(DISTINCT json_extract(CAST(data AS TEXT),'$.text')) "
                "FROM q WHERE kind='task' AND status='queued'"
            ).fetchone()[0]
            if count != writers * batches * 25 or project.db.execute(
                "PRAGMA integrity_check"
            ).fetchone() != ("ok",):
                raise RuntimeError("Queue integrity failure")
            print("writers tasks median_ms max_ms")
            print(
                writers,
                count,
                round(statistics.median(timings), 1),
                round(max(timings), 1),
            )
        finally:
            project.db.close()


if __name__ == "__main__":
    # Do not persist synthetic benchmark credentials in the user's OS vault.
    items = {}
    with patch.object(vault, "backend") as factory:
        factory.return_value.get_password.side_effect = lambda name, user: items.get(name)
        factory.return_value.set_password.side_effect = lambda name, user, value: items.update({name: value})
        print("peers tasks median_ms max_ms peak_KiB")
        for size in (2, 16, 64):
            asyncio.run(measure(size))
        asyncio.run(concurrent_writes())
