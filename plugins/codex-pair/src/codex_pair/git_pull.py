"""Verify an already merged GitHub PR and fast-forward only to the independently reviewed tree."""

import tempfile
from pathlib import Path

from . import git_data as data, git_hub as hub, git_merge as merge, git_tasks as tasks
from .files import check
from .privacy import secret_check

STALE = "Изменились задача Git, целевая ветка или PR. Повторите проверку"
WINDOW = 16


def request(p, key):
    """Owner-visible GitHub queries. No network I/O or checkout."""
    with p.transaction():
        tasks.owner(p)
        task = tasks.record(p, key)
        info = task.get("publication", {})
        check(info.get("state") in ("published", "pr_error"), "Задача не отправлялась в GitHub")
        check(task["state"] == "review" and not merge.applied(p, task),
              "Проверьте состояние задачи через git-tasks и завершите запись решения через git-merge")
        plan = hub.reference(p)
        tasks.basis(p, task)
        tasks.approved_result(p, task)
        check(info["repository"] == plan["repository"] and info["target"] == plan["target"]
              and info["commit"] == task["result"] and task["source"] == plan["target"], STALE)
        check(merge.clean_target(p, task["source"]) == plan["base"], STALE)
        return dict(plan, id=key, branch=task["branch"], commit=task["result"],
                    parent=task["base"], attempt=info["attempt"], pull=info.get("url"))


def remote(p, plan):
    """Fetch commit headers only. Keep every object and ref from the server disposable."""
    with tempfile.TemporaryDirectory() as work:
        root = Path(work).resolve(strict=True)
        data.git(root, "init", "-q", "--template=", "-b", "unborn")
        row = hub.pull(root, plan, details=True)
        check(row and row["state"] == "MERGED" and row["isDraft"] is False
              and isinstance(row.get("mergeCommit"), dict), "GitHub ещё не подтвердил слияние PR")
        check(plan["pull"] in (None, row["url"]), "Изменился номер PR")
        tip = row["mergeCommit"].get("oid")
        check(isinstance(tip, str) and len(tip) == 40 and data.OID.fullmatch(tip), "Неверный коммит PR")
        check(plan == request(p, plan["id"]), STALE)
        head = hub.fetch(root, plan, depth=WINDOW)
        lineage = data.git(root, "rev-list", "--first-parent", "--max-count=" + str(WINDOW), head)
        check(tip.encode() in lineage.splitlines(), "Слияние не найдено в недавней истории целевой ветки")
        raw = data.git(root, "cat-file", "commit", tip)
        check(data.oid(data.git(root, "hash-object", "-t", "commit", "--stdin", data=raw)) == tip,
              "Коммит PR изменился")
        metadata = raw.decode("utf-8")
        secret_check(metadata, key=p.key)
        headers, divider, _ = metadata.partition("\n\n")
        lines = headers.split("\n")
        parents = [line[7:] for line in lines if line.startswith("parent ")]
        trees = [line[5:] for line in lines if line.startswith("tree ")]
        check(divider and len(trees) == 1 and lines[0] == "tree " + trees[0]
              and parents in ([plan["base"]], [plan["base"], plan["commit"]])
              and lines[1:1 + len(parents)] == ["parent " + sha for sha in parents],
              "Родители PR не соответствуют одобренной базе и результату")
        return {"pull": row["url"], "github_head": head, "commit": tip, "parents": parents,
                "metadata": metadata, "tree": trees[0]}


def inspect(p, plan, *, confirmed=None):
    """Require a fresh read before applying. Never import unrelated remote commits or trees."""
    check(plan == request(p, plan["id"]), STALE)
    proof = remote(p, plan)
    with p.transaction():
        check(plan == request(p, plan["id"]), STALE)
        key = plan["id"]
        task = tasks.record(p, key)
        review, updates = merge.evaluate(p, task, preview_only=True)
        check(review["clean"], "Слияние PR не воспроизводится без конфликтов")
        check(review["tree"] == proof["tree"] and review["target"] == plan["base"],
              "Содержимое PR отличается от проверенного слияния")
        view = dict(review, operation="accept-pr", repository=plan["repository"], **proof)
        if confirmed is None:
            return view
        check(view == confirmed and not review["previous"], STALE)
        merge.check_review(p, task, view)
        tree = data.write_tree(p.root, updates, review["target"])
        check(tree == view["tree"], STALE)
        raw = proof["metadata"].encode("utf-8")
        check(data.oid(data.git(p.root, "hash-object", "-w", "-t", "commit", "--stdin", data=raw))
              == proof["commit"], STALE)
        decision = {k: view[k] for k in ("commit", "target", "tree", "result", "reference",
                                          "changes", "checks", "diff_sha256", "epoch", "revision",
                                          "parents", "pull", "repository")}
        info = dict(task["publication"], state="published", url=proof["pull"])
        tasks.save(p, dict(task, decision=decision, publication=info))
    return merge.complete(p, key, decision)
