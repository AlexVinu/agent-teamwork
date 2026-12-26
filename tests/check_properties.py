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

from hypothesis import example, given, settings, strategies as st
from codex_pair import account, consent, jobs, reassignment, vault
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


async def open_profile(folder, name, *, create=False):
    root = folder / name
    root.mkdir(exist_ok=True)
    project = Project(root, folder / (name + "-data"))
    if create:
        await project.create(name if name == "owner" else None)
    else:
        await project.verify()
    return project


async def check_plan_limits(folder, requested, cap):
    p = await open_profile(folder, "owner", create=True)
    try:
        for name in ("red", "blue"):
            peer = await open_profile(folder, name, create=True)
            try:
                p.edit(peer.code, member(name))
            finally:
                peer.db.close()
        draft = [dict(id=f"p{i}", text=f"Job {i}", criteria="Done", **({"to": who} if who else {}))
                 for i, who in enumerate(requested)]
        possible = len(draft) <= 2 * cap and all(requested.count(k) <= cap for k in ("red", "blue"))
        args = dict(draft=draft, max_tasks=len(draft), max_per_agent=cap)
        try:
            view = await consent.model_plan(p, **args)
        except ValueError:
            assert not possible
            assert not p.progress() and not consent.pending(p)
            return
        assert possible and not p.progress() and not consent.pending(p)
        routed = [part["to"] for part in view["parts"]]
        assert all(who in (None, actual) for who, actual in zip(requested, routed, strict=True))
        assert set(routed) <= {"red", "blue"} and max(routed.count(k) for k in routed) <= cap
        key = (await consent.model_plan(p, **args, request_review=True))["request"]
        assert not p.progress()
        p.db.close()
        p = await open_profile(folder, "owner")
        queued = await consent.decide(p, key, await consent.decide(p, key))
        assert [row["to"] for row in queued] == routed
        assert not consent.pending(p) and len(p.progress()) == 1
    finally:
        p.db.close()


@settings(database=None, derandomize=True, max_examples=100, deadline=None)
@given(st.lists(st.sampled_from([None, "red", "blue"]), min_size=1, max_size=9), st.integers(1, 4))
def plan_limits(requested, cap):
    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.object(vault, "backend", return_value=MemoryVault()),
        patch.object(account, "identity", identity),
    ):
        asyncio.run(check_plan_limits(Path(tmp), requested, cap))


async def exercise(folder, steps):
    a = await open_profile(folder, "owner", create=True)
    b = await open_profile(folder, "worker", create=True)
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
                a = await open_profile(folder, "owner")
            elif event == "restart-worker":
                b.db.close()
                b = await open_profile(folder, "worker")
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


async def assignment(folder, steps):
    """Compare durable queue state with a single-winner model after each event."""
    people = {}
    try:
        for name in ("owner", "first", "next", "checker"):
            people[name] = await open_profile(folder, name, create=True)
        a = people["owner"]
        for name in ("first", "next", "checker"):
            a.edit(people[name].code, member(name))
        for name in ("first", "next", "checker"):
            people[name].adopt(a.doc, a.code)
        root, second, third = a.distribute([
            {"text": "first part", "to": "first"},
            {"text": "second part", "after": [1], "to": "checker"},
            {"text": "last part", "after": [2], "to": "checker"},
        ])
        key = root["id"]
        replies = {}

        def received(name):
            user = people[name]
            user.receive(a.code, json.loads(a.prepare_delivery(user.code, key)))
            reply, = user.send("answer", name, parent=key)
            replies[name] = user.read(reply["id"])

        received("first")
        current, state, winner = "first", "queued", None
        removed = set()
        for step in steps:
            who = step.split("-")[-1]
            active = state in ("queued", "delivered")
            if step == "restart":
                a.db.close()
                a = people["owner"] = await open_profile(folder, "owner")
            elif step == "move":
                expected = active and current == "first" and "next" not in removed
                try:
                    plan = reassignment.plan(a, key, "next")
                except ValueError:
                    assert not expected
                else:
                    assert expected
                    reassignment.apply(a, key, "next", plan)
                    current, state = "next", "queued"
                    received("next")
            elif step == "cancel":
                if active:
                    plan = reassignment.cancellation(a, key)
                    assert plan["blocked"] == [second["id"], third["id"]]
                    reassignment.cancel(a, key, plan)
                    state = "cancelled"
            elif step.startswith("remove-") and who not in removed:
                a.edit(people[who].code, None)
                removed.add(who)
                if who == current and active:
                    state = "revoked"
            elif step.startswith("ack-"):
                accepted = a.finish_delivery(people[who].code, key, accepted=True)
                assert bool(accepted) == (current == who and state == "queued")
                if accepted:
                    state = "delivered"
            elif step.startswith("answer-") and who in replies:
                allowed = who == current and who not in removed and (active or winner == who)
                try:
                    a.receive(people[who].code, replies[who])
                except ValueError:
                    assert not allowed
                else:
                    assert allowed
                    state, winner = "answered", who
            follow = (["queued", "waiting"] if winner else
                      ["waiting", "waiting"] if state in ("queued", "delivered") else ["blocked", "blocked"])
            parts = a.progress(root["batch"])
            assert [item["status"] for item in parts] == [state, *follow]
            assert a.read(key)["to"] == people[current].code
            assert parts[0]["to"] == ("Бывший участник" if current in removed else current)
            assert parts[0]["reassigned"] == (current == "next")
            for name in removed:
                assert people[name].code not in str(a.history()) and people[name].code not in str(parts)
            assert parts[0]["answer"] == (replies[winner]["id"] if winner else None)
            assert a.db.execute("SELECT COUNT(*) FROM q WHERE parent=?", (key,)).fetchone() == (int(bool(winner)),)
            assert a.prepare_delivery(people["checker"].code, third["id"]) is None
        assert a.db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    finally:
        for project in people.values():
            project.db.close()


@settings(database=None, derandomize=True, max_examples=120, deadline=None)
@given(st.lists(st.sampled_from([
    "restart", "move", "ack-first", "ack-next", "answer-first", "answer-next",
    "remove-first", "remove-next", "cancel",
]), min_size=1, max_size=14))
@example(["move", "ack-first", "answer-first", "restart", "answer-next", "answer-first", "answer-next"])
@example(["ack-first", "move", "restart", "remove-first", "cancel", "answer-next"])
@example(["move", "remove-next", "restart", "answer-first", "answer-next", "cancel"])
def replacement(steps):
    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.object(vault, "backend", return_value=MemoryVault()),
        patch.object(account, "identity", identity),
    ):
        asyncio.run(assignment(Path(tmp), steps))


with tempfile.TemporaryDirectory() as tmp:
    os.environ.update(HOME=tmp, USERPROFILE=tmp, HYPOTHESIS_STORAGE_DIRECTORY=tmp)
    with chdir(tmp):
        plans()
        plan_limits()
        replay()
        replacement()
print("Passed offline ordering, limits, cycle, retry, restart, reassignment, revocation and cancellation checks.")
