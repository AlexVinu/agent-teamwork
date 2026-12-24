"""Explicit one-task sharing of a bounded branch history and a single canonical result."""

import shutil
import tempfile
from pathlib import Path

from . import git_bundle as bundle, git_data as data, git_tasks as tasks
from .files import check
from .privacy import secret_check


def restricted(p, peer):
    """A full-history review cannot override an existing personal file exclusion."""
    return {name.casefold() for name, peers in p.policy.get("file_peers", {}).items() if peer not in peers}


def start(p, task, plan):
    tasks.inputs(p, task)
    secret_check(task["text"], key=p.key)
    base = task["base"]
    blocked = restricted(p, task["peer"])
    report = bundle.inspect(p.root, base, p.key, restricted=blocked)
    raw = bundle.create(p.root, base)
    # Check the package itself for unexpected reachable or unreachable objects.
    with tempfile.TemporaryDirectory() as work:
        check(bundle.fetch(Path(work), raw, base, p.key, restricted=blocked) == report,
              "История пакета отличается от эталона")
    plan["history"] = report
    return raw, base


def install(p, plan, header, raw, folder, *, existing=False):
    """Populate only a new local copy from the independently verified repository."""
    base = header["snapshot"]
    with tempfile.TemporaryDirectory() as work:
        isolated = Path(work)
        bundle.fetch(isolated, raw, base, p.key, restricted=restricted(p, plan["peer"]))
        original = data.blobs(isolated, base, plan["files"], p.key)
        if existing:
            return
        data.git(isolated, "branch", "teamwork/work-" + plan["id"], base)
        data.git(isolated, "symbolic-ref", "HEAD", "refs/heads/teamwork/work-" + plan["id"])
        data.git(isolated, "read-tree", base)
        folder.mkdir(mode=0o700)
        shutil.copytree(isolated / ".git", folder / ".git")
        data.git(folder, "checkout-index", "--all")
        check(data.copy_files(folder, original, trusted=True, key=p.key) == original,
              "При выгрузке изменились файлы")


def result_commit(root, task, updates):
    tree = data.write_tree(root, updates, task["snapshot"])
    return data.oid(data.git(root, "commit-tree", tree, "-p", task["snapshot"],
                              "-m", "Teamwork " + task["id"], date=task["created"]))


def reply(p, plan, task, raw):
    """Only proposed file contents enter the return commit. Never invoke Git in the peer's copy."""
    base = task["snapshot"]
    with tempfile.TemporaryDirectory() as work:
        isolated = Path(work)
        bundle.fetch(isolated, raw, base, p.key, restricted=restricted(p, task["peer"]))
        original = data.blobs(isolated, base, task["files"], p.key)
        edited = data.copy_files(tasks.checkout(p, task), original, trusted=True, key=p.key)
        patch = data.patch_for(original, edited, p.key)
        updates = data.apply_patch(original, patch, p.key)
        tip = result_commit(isolated, task, updates)
        result = bundle.create(isolated, tip, base=base)
        plan["diff"] = patch.decode()
        bundle.validate_header(result, tip, base, p.key)
        return result, tip


def receive_result(p, task, header, raw):
    """Never fetch a worker pack into the owner's object store, even after verification."""
    original = tasks.inputs(p, task)
    base, tip = task["base"], header["tip"]
    blocked = restricted(p, task["peer"])
    with tempfile.TemporaryDirectory() as work:
        isolated = Path(work)
        bundle.fetch(isolated, bundle.create(p.root, base), base, p.key, restricted=blocked)
        bundle.fetch(isolated, raw, tip, p.key, base=base, restricted=blocked)
        check(data.git(isolated, "rev-list", "--parents", "-1", tip).decode().split() == [tip, base],
              "Нужен один коммит от базы задания")
        changed = data.git(isolated, "diff", "--no-renames", "--name-only", "-z", base, tip)
        check({name.decode() for name in changed.split(b"\0") if name} <= set(task["files"]),
              "Посторонние изменения в пакете")
        edited = data.blobs(isolated, tip, task["files"], p.key)
        patch = data.patch_for(original, edited, p.key)
        updates = data.apply_patch(original, patch, p.key)
        check(result_commit(isolated, dict(task, snapshot=base), updates) == tip,
              "Коммит или метаданные не соответствуют задаче")
        return patch
