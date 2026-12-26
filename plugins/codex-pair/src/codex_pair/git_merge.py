"""Checked three-way integration and revert proposals for local owner-reviewed branches."""

import os
import secrets
import tempfile
import time
from pathlib import Path

from . import changes, git_data as data, git_results, git_tasks as tasks, git_unity
from .files import MSG_ID, check, read_file


def isolated(root, folder):
    """Reuse the local object database read-only. All new objects and refs stay in scratch."""
    algorithm = data.git(root, "rev-parse", "--show-object-format").strip()
    check(algorithm in (b"sha1", b"sha256"), "Формат Git не поддерживается")
    data.git(folder, "init", "-q", "--template=", "--object-format=" + algorithm.decode(), "-b", "preview")
    alternate = os.fsencode((root / ".git/objects").as_posix())
    check(not {10, 13}.intersection(alternate), "Проверьте путь проекта")
    (folder / ".git/objects/info/alternates").write_bytes(alternate + b"\n")


def merge_tree(folder, target, result):
    raw, status = data.run(folder, "merge-tree", "--write-tree", "--name-only", "-z",
                           target, result, codes=(0, 1, 129))
    if status == 129:
        return None
    tree, *paths = raw.split(b"\0")
    return data.oid(tree), status, paths[:paths.index(b"")] if b"" in paths else paths


def trial(folder, target, result, undo):
    if not undo:
        preview = merge_tree(folder, target, result)
        if preview is not None:
            return (*preview, "git merge-tree")
    data.git(folder, "checkout", "--detach", "-q", target)
    if undo:
        parents = data.git(folder, "rev-list", "--parents", "-1", result).split()
        mainline = ("-m", "1") if len(parents) == 3 else ()
        cmd = ("revert", "--no-commit", *mainline, result)
    else:
        cmd = ("merge", "--no-commit", "--no-ff", "--no-edit", result)
    _, status = data.run(folder, *cmd, codes=(0, 1))
    if status:
        failed = data.git(folder, "diff", "--name-only", "--diff-filter=U", "-z")
        return None, status, [name for name in failed.split(b"\0") if name], "git " + cmd[0]
    return data.oid(data.git(folder, "write-tree")), 0, [], "git " + cmd[0]


def conflicts(folder, tree, paths, permitted, key):
    """Show only permitted paths and the actual conflict markers produced by Git."""
    result = {}
    size = 0
    for raw in paths:
        name = raw.decode()
        if name not in permitted:
            continue
        try:
            if tree:
                content = data.git(folder, "cat-file", "blob", tree + ":" + name, limit=data.MAX_FILE)
            else:
                content = read_file(folder, name).encode()
            size += len(content)
            check(size <= data.MAX_WIRE, "Размер конфликта")
            result[name] = data.file_content(name, content, key).decode()
        except (ValueError, OSError):
            result[name] = None
    return result


def checked_tree(folder, target, tree, permitted, key, *, task=None, undo=False):
    """Review changed paths and check the actual merged blobs in the disposable repository."""
    paths = data.git(folder, "diff", "--no-renames", "--name-only", "-z", target, tree)
    names = [raw.decode() for raw in paths.split(b"\0") if raw]
    check(names, "Нет новых изменений для принятия")
    check(set(names) <= set(permitted), "Слияние затрагивает посторонние пути")
    data.git(folder, "diff", "--check", target, tree)
    if task and task.get("artifact"):
        result = git_results.changeset(folder, target, tree, task, key, undo=undo)
    elif task and task.get("new_script"):
        result = git_unity.changes(folder, target, tree, task, key, undo=undo)
    else:
        before = data.blobs(folder, target, names, key)
        result = data.blobs(folder, tree, names, key, syntax=True)
        check(all(before[name][0] == result[name][0] for name in names), "Изменился режим файла")
        for name in names:
            data.unchanged_identity(name, before[name][1], result[name][1])
    diff = git_results.diff(folder, target, tree, task, key, undo=undo)
    checks = {"git diff --check": True, "paths": names,
              "syntax": [name for name in names if name.endswith((".py", ".json"))]}
    return result, diff, checks


def clean_target(p, source):
    data.check_repository(p.root)
    head = changes.current(p)
    check(head["branch"] == source, "Вернитесь в целевую ветку")
    git = p.root / ".git"
    check(not any((git / name).exists() for name in (
        "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG", "rebase-apply",
        "rebase-merge", "sequencer", "index.lock")),
        "Сначала завершите текущую операцию Git")
    check(not data.git(p.root, "status", "--porcelain=v1", "--untracked-files=no", "-z"),
          "Сохраните изменения отслеживаемых файлов перед слиянием")
    return head["base"]


def commit(root, tree, plan):
    args = ["commit-tree", tree, "-p", plan["target"]]
    if plan["operation"] == "merge":
        args += ["-p", plan["result"], "-m", "Merge Teamwork " + plan["id"]]
    else:
        args += ["-m", "Revert Teamwork " + plan["id"]]
    return data.oid(data.git(root, *args, date=plan["date"]))


def verify_receipt(root, task):
    """Local merges have two parents. An approved GitHub squash can have just one."""
    accepted = task["accepted"]
    tip, target = accepted["commit"], accepted["target"]
    parents = data.git(root, "rev-list", "--parents", "-1", tip).decode().split()
    expected = [target, task["result"]]
    if (accepted.get("pull") or accepted.get("branch_verified")) and accepted.get("parents") == [target]:
        expected = [target]
    check(parents == [tip, *expected] and accepted["result"] == task["result"]
          and data.oid(data.git(root, "rev-parse", tip + "^{tree}")) == accepted["tree"],
          "Изменился принятый коммит")


def evaluate(p, task, *, undo=False, confirmed=None, preview_only=False):
    """Always recompute against HEAD, including when a previous review was clean."""
    data.check_repository(p.root)
    source = task["source"]
    accepted = task.get("accepted")
    if undo:
        check(task["state"] == "accepted" and accepted and not task.get("undone_by"),
              "Нет принятой задачи для отмены")
        tasks.owner_revert(p, task)
        result = accepted["commit"]
        verify_receipt(p.root, task)
    else:
        check(task["state"] == "review", "Нужна задача на ревью")
        tasks.basis(p, task)
        tasks.approved_result(p, task)
        result = task["result"]
    target = clean_target(p, source)
    if task.get("artifact"):
        git_results.check_target(p, task, target, undo=undo)
    if task.get("new_script"):
        git_unity.check_target(p, task, target, undo=undo)
    data.git(p.root, "merge-base", "--is-ancestor", result if undo else task["base"], target)
    plan = {
        "operation": "revert" if undo else "merge", "project": str(p.root), "profile": p.code,
        "revision": p.doc["revision"], "epoch": p.grant_epoch(), "source": source, "target": target,
        "id": task["id"], "agent": task["agent"], "peer": task["peer"], "branch": task["branch"],
        "base": task["base"], "result": result,
        "reference": p.get("git")["base"], "previous": changes.single_reservations(p, untracked=True),
    }
    permitted = accepted["changes"] if undo else task["changes"]
    with tempfile.TemporaryDirectory() as work:
        # Windows TEMP can use an 8.3 alias. Compare open handles to the canonical path.
        folder = Path(work).resolve(strict=True)
        isolated(p.root, folder)
        if undo and task.get("artifact"):
            tree, status, paths, method = git_results.reverse(folder, target, task, p.key)
        elif undo and task.get("new_script"):
            tree, status, paths, method = git_unity.reverse(folder, target, accepted, p.key)
        else:
            tree, status, paths, method = trial(folder, target, result, undo)
        plan.update(method=method, clean=not status)
        if status:
            plan.update(conflicts=conflicts(folder, tree, paths, permitted, p.key), diff="")
            return plan, {}
        updates, diff, checks = checked_tree(folder, target, tree, permitted, p.key,
                                             task=task, undo=undo)
        plan.update(tree=tree, changes=tasks.fingerprints(updates), checks=checks, diff=diff.decode(),
                    diff_sha256=data.digest(diff))
        if not undo and task.get("peer_review"):
            from . import git_review
            checks["peer_review"] = git_review.summary(task)
        if not undo and task.get("tests"):
            checks["tests"] = task["tests"]
        if preview_only:
            return plan, updates
        when = int(time.time()) if confirmed is None else confirmed.get("date")
        check(type(when) is int and when > 0, "Проверьте время предложения")
        plan["date"] = when
        plan["commit"] = commit(folder, tree, plan)
    return plan, updates


def check_review(p, task, view):
    from . import git_checks, git_review
    git_checks.approved(task, view)
    expected = view["checks"].get("peer_review")
    check(git_review.approved(p, task, view) == expected, git_review.REQUIRED)


def materialize(p, plan, updates):
    tree = data.write_tree(p.root, updates, plan["target"])
    check(tree == plan["tree"] and commit(p.root, tree, plan) == plan["commit"],
          "Результат изменился после проверки")


def accept(p, task, decision):
    task.update(state="accepted", accepted=decision)
    task.pop("decision", None)
    tasks.save(p, task)
    if task.get("undo_of"):
        previous = tasks.record(p, task["undo_of"])
        tasks.save(p, dict(previous, undone_by=task["id"]))
    cfg = p.get("git", {})
    if cfg.get("branch") == task["source"] and cfg.get("base") == decision["reference"]:
        p.save("git", dict(cfg, base=decision["commit"]))
        # An authorized advance keeps other local tasks pinned to their original blobs.
        for other in tasks.active(p):
            if other["source"] == task["source"]:
                tasks.save(p, dict(other, reference_base=decision["commit"]))
    return task


def applied(p, task):
    """Detect an interrupted SQLite receipt without updating Git."""
    decision = task.get("decision")
    if not decision:
        return False
    data.check_repository(p.root)
    tip = tasks.ref_tip(p.root, task["source"])
    check(tip, "Целевая ветка отсутствует")
    _, absent = data.run(p.root, "merge-base", "--is-ancestor", decision["commit"], tip, codes=(0, 1))
    return not absent


def merge(p, key, *, confirmed=None):
    """Record the exact decision before invoking git merge."""
    with p.transaction():
        tasks.owner(p)
        task = tasks.record(p, key)
        if task["state"] == "accepted":
            return task
        if applied(p, task):
            return accept(p, task, task["decision"])
        plan, updates = evaluate(p, task, confirmed=confirmed)
        if confirmed is None:
            return plan
        check(plan["clean"] and plan == confirmed, "Изменились ветки или есть конфликт. Проверьте заново")
        # A legacy edit has no three-way merge path. Never silently invalidate it.
        check(not plan["previous"], "Сначала завершите однофайловые задания из списка")
        check_review(p, task, plan)
        materialize(p, plan, updates)
        decision = {k: plan[k] for k in ("commit", "target", "tree", "result", "reference",
                                         "changes", "checks", "diff_sha256", "epoch", "revision")}
        tasks.save(p, dict(task, decision=decision))
    return complete(p, key, decision)


def complete(p, key, decision):
    """Advance the local branch only after the durable approval and the last rights check."""
    with p.transaction():
        task = tasks.record(p, key)
        check(task.get("decision") == decision and task["state"] == "review",
              "Решение изменилось или задача уже закрыта")
        tasks.basis(p, task)
        tasks.approved_result(p, task)
        check_review(p, task, decision)
        check(not changes.single_reservations(p, untracked=True)
              and clean_target(p, task["source"]) == decision["target"],
              "Изменились целевая ветка или резерв")
        if task.get("new_script"):
            git_unity.check_target(p, task, decision["target"])
        if task.get("artifact"):
            git_results.check_target(p, task, decision["target"])
        data.git(p.root, "merge", "--ff-only", "--no-edit", "--no-stat", "--no-autostash",
                 "--no-overwrite-ignore", decision["commit"])
        check(changes.current(p) == {"branch": task["source"], "base": decision["commit"]},
              "Проверьте вершину ветки после слияния")
        return accept(p, task, decision)


def revert(p, key, *, confirmed=None):
    """Propose an ordinary review branch. Applying the reversal requires its own merge approval."""
    with p.transaction():
        tasks.owner(p)
        task = tasks.record(p, key)
        check(not any(item.get("undo_of") == key for item in tasks.active(p)),
              "Предложение отмены уже открыто")
        new = secrets.token_hex(16) if confirmed is None else confirmed.get("new_id")
        check(isinstance(new, str) and MSG_ID.fullmatch(new) and not p.get(tasks.PREFIX + new),
              "Проверьте ID отмены")
        plan, updates = evaluate(p, task, undo=True, confirmed=confirmed)
        branch = "teamwork/revert-" + new
        plan.update(new_id=new, new_branch=branch)
        if confirmed is None:
            return plan
        check(plan["clean"] and plan == confirmed, "Проверьте отмену на новой базе")
        materialize(p, plan, updates)
        names = sorted(updates)
        restoring = task.get("deletes_script", False) or task.get("deletes_result", False)
        if task.get("artifact"):
            original = {} if restoring else task["artifact"]["files"]
        else:
            original = {} if restoring else tasks.fingerprints(data.blobs(p.root, plan["target"], names, p.key))
        record = {
            "id": new, "agent": p.team[p.code]["name"], "peer": p.code, "scope": "revert",
            "source": task["source"], "branch": branch, "profile": p.code, "project": str(p.root),
            "epoch": plan["epoch"], "revision": plan["revision"], "created": plan["date"],
            "base": plan["target"], "reference_base": plan["reference"], "files": names,
            "original": original, "state": "review", "undo_of": key,
            "result": plan["commit"], "changes": plan["changes"], "patch_sha256": plan["diff_sha256"],
            "text": "Revert Teamwork " + key,
        }
        if task.get("new_script"):
            record.update(new_script=task["new_script"], guid=task["guid"],
                          script_sha256=task["script_sha256"], deletes_script=not restoring)
        if task.get("artifact"):
            record.update(artifact=task["artifact"], deletes_result=not restoring, delivery="local")
        check(clean_target(p, task["source"]) == plan["target"], "Целевая ветка изменилась")
        tasks.create_branch(p.root, branch, plan["commit"], verify={task["source"]: plan["target"]})
        tasks.save(p, record)
        return record
