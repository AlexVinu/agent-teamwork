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
    common = plan.get("common")
    raw = base.encode() if base == common else bundle.create(p.root, base, base=common)
    # Check the package itself for unexpected reachable or unreachable objects.
    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        if common:
            verified = bundle.fetch(root, bundle.create(p.root, common), common, p.key, restricted=blocked)
        if common != base:
            verified = bundle.fetch(root, raw, base, p.key, base=common, restricted=blocked)
        check(verified == report, "История пакета отличается от эталона")
    plan["history"] = report
    return raw, base


def checkout(isolated, folder, base, branch):
    data.git(isolated, "branch", branch, base)
    data.git(isolated, "symbolic-ref", "HEAD", "refs/heads/" + branch)
    data.git(isolated, "read-tree", base)
    folder.mkdir(mode=0o700)
    shutil.copytree(isolated / ".git", folder / ".git")
    data.git(folder, "checkout-index", "--all")


def attribute_source(isolated, base):
    """Materialize only the verified attribute files for Git's clean conversion."""
    paths = data.git(isolated, "ls-tree", "-r", "-z", "--name-only", base, limit=bundle.MAX_BYTES)
    rules = [name for name in paths.split(b"\0") if name.rsplit(b"/", 1)[-1] == b".gitattributes"]
    if not rules:
        return None
    data.git(isolated, "read-tree", base)
    data.git(isolated, "checkout-index", "-z", "--stdin", data=b"\0".join(rules) + b"\0")
    return isolated


def install(p, plan, header, raw, folder):
    """Populate only a new local copy from the independently verified repository."""
    base = header["snapshot"]
    blocked = restricted(p, plan["peer"])
    common = plan.get("common")
    with tempfile.TemporaryDirectory() as work:
        isolated = Path(work)
        if common:
            from . import git_sync

            bundle.fetch(isolated, git_sync.previous_bytes(p, plan), common, p.key, restricted=blocked)
        if base == common:
            check(raw == base.encode(), "Неверная общая база")
        else:
            bundle.fetch(isolated, raw, base, p.key, base=common, restricted=blocked)
        canonical = bundle.create(isolated, base) if common else raw
        original = data.blobs(isolated, base, plan["files"], p.key)
        checkout(isolated, folder, base, "teamwork/work-" + plan["id"])
        attributes = attribute_source(isolated, base)
        check(data.copy_files(folder, original, trusted=True, key=p.key, attributes=attributes) == original,
              "При выгрузке изменились файлы")
        return canonical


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
        edited = data.copy_files(tasks.checkout(p, task), original, trusted=True, key=p.key,
                                 attributes=attribute_source(isolated, base))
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
