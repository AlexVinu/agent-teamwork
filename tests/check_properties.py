"""Reproducible, offline development checks. Keep Hypothesis outside the installed runtime."""

import argparse
import asyncio
import json
import os
import sys
import tempfile
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if __name__ != "__main__" or not __debug__:
    raise SystemExit("Run directly with assertions enabled")
parser = argparse.ArgumentParser()
parser.add_argument("--dependencies", required=True, type=Path)
deps = parser.parse_args().dependencies.resolve(strict=True)
sys.path[:0] = [str(ROOT / "plugins/codex-pair/src"), str(ROOT / "tests"), str(deps)]
os.environ["HYPOTHESIS_NO_PLUGINS"] = "1"

from hypothesis import given, settings, strategies as st
from codex_pair import account, jobs, vault
from codex_pair.store import Project
from fake_vault import MemoryVault
from test_team import identity, member


@settings(database=None, derandomize=True, max_examples=200, deadline=None)
@given(st.data(), st.integers(1, 50))
def plans(data, count):
    names = [f"p{i}" for i in range(count)]
    tasks = {}
    for i, name in enumerate(names):
        job = {"id": name, "text": f"  task {i}\n"}
        if i:
            job["after"] = data.draw(st.lists(st.sampled_from(names[:i]), max_size=min(i, 4), unique=True))
            if data.draw(st.booleans()):
                job["review_of"] = data.draw(st.sampled_from(names[:i]))
        tasks[name] = job
    draft = [tasks[name] for name in data.draw(st.permutations(names))]
    raw = json.dumps(draft)
    order, group = jobs.ordered(draft)
    assert raw == json.dumps(draft)
    assert (order, group) == jobs.ordered(jobs.loads(raw))
    assert set(order) == set(names) and len(group) == count
    for i, (name, task) in enumerate(zip(order, group, strict=True)):
        source = tasks[name]
        assert task["text"] == source["text"]
        assert all(1 <= n <= i for n in task.get("after", []))
        assert [order[n - 1] for n in task.get("after", [])] == source.get("after", [])
        if "review_of" in source:
            assert 1 <= task["review_of"] <= i
            assert order[task["review_of"] - 1] == source["review_of"]
    draft[-1]["after"] = [draft[-1]["id"]]
    try:
        jobs.ordered(draft)
    except ValueError:
        pass
    else:
        raise AssertionError("cycle accepted")


async def exercise(folder, steps):
    async def open_profile(name, *, create=False):
        root = folder / name
        root.mkdir(exist_ok=True)
        project = Project(root, folder / (name + "-data"))
        if create:
            await project.create(name if name == "owner" else None)
        else:
            await project.verify()
        return project

    a = await open_profile("owner", create=True)
    b = await open_profile("worker", create=True)
    try:
        a.edit(b.code, member("worker"))
        b.adopt(a.doc, a.code)
        first, next_part = a.distribute([
            {"text": "first", "to": "worker"},
            {"text": "second", "after": [1], "to": "worker"},
        ])
        task = a.read(first["id"])
        for event in steps:
            if event == "restart-owner":
                a.db.close()
                a = await open_profile("owner")
            elif event == "restart-worker":
                b.db.close()
                b = await open_profile("worker")
            else:
                b.receive(a.code, task)
                if event == "ack":
                    a.finish_delivery(b.code, task["id"], accepted=True)
            assert a.prepare_delivery(b.code, next_part["id"]) is None
        b.receive(a.code, task)
        reply, = b.send("answer", "done", parent=task["id"])
        for _ in range(3):
            a.receive(b.code, b.read(reply["id"]))
            a.finish_delivery(b.code, task["id"], accepted=True)
        for p, kind in ((b, "task"), (a, "answer")):
            assert p.db.execute("SELECT COUNT(*) FROM q WHERE kind=? AND side='in'", (kind,)).fetchone() == (1,)
            assert p.db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert [v["status"] for v in a.progress(first["batch"])] == ["answered", "queued"]
        assert a.prepare_delivery(b.code, next_part["id"])
    finally:
        a.db.close()
        b.db.close()


@settings(database=None, derandomize=True, max_examples=70, deadline=None)
@given(st.lists(st.sampled_from(["ack", "lost-ack", "restart-owner", "restart-worker"]), max_size=14))
def replay(steps):
    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.object(vault, "backend", return_value=MemoryVault()),
        patch.object(account, "identity", identity),
    ):
        asyncio.run(exercise(Path(tmp), steps))


with tempfile.TemporaryDirectory() as tmp:
    os.environ.update(HOME=tmp, USERPROFILE=tmp, HYPOTHESIS_STORAGE_DIRECTORY=tmp)
    with chdir(tmp):
        plans()
        replay()
print("Passed offline plan ordering, cycle, retry and restart checks.")
