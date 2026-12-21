"""Profile synthetic task assignment without network, login or provider calls."""

import asyncio
import statistics
import tempfile
import time
import tracemalloc
from collections import Counter
from pathlib import Path
from unittest.mock import AsyncMock, patch

import iroh

from codex_pair import account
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
                team[key] = dict(name=f"dev{index}", role="worker", areas=[], manager=None)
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
            if (queued != batches * 50 or len(counts) != peers
                    or max(counts.values()) - min(counts.values()) > 1):
                raise RuntimeError("Lost tasks or uneven assignment")
            print(peers, queued, round(statistics.median(timings), 1),
                  round(max(timings), 1), round(peak / 1024), flush=True)
        finally:
            tracemalloc.stop()
            project.db.close()


if __name__ == "__main__":
    print("peers tasks median_ms max_ms peak_KiB")
    for size in (2, 16, 64):
        asyncio.run(measure(size))
