"""Accept only a reviewed GitHub tree. PR details require a separate verified PR lookup."""

import tempfile
from pathlib import Path

from . import git_data as data, git_hub as hub, git_merge as merge, git_tasks as tasks
from .files import check
from .privacy import secret_check

STALE = "Изменились задача Git, целевая ветка или PR. Повторите проверку"
WINDOW = 16


def request(p, key, *, status=False, branch=False):
    """Owner-visible GitHub queries. No network I/O or checkout."""
    with p.transaction():
        tasks.owner(p)
        task = tasks.record(p, key)
        info = task.get("publication", {})
        check(info.get("state") in ("published", "pr_error"), "Задача не отправлялась в GitHub")
        check(task["state"] == "review" and not merge.applied(p, task),
              "Проверьте состояние задачи через git-tasks и завершите запись решения через git-merge")
        plan = hub.reference(p)
        check(("helper" in plan) == branch and not (branch and status),
              "Выберите команду для настроенного режима GitHub")
        tasks.basis(p, task)
        tasks.approved_result(p, task)
        check(info["repository"] == plan["repository"] and info["target"] == plan["target"]
              and info["commit"] == task["result"] and task["source"] == plan["target"], STALE)
        if not status:
            check(merge.clean_target(p, task["source"]) == plan["base"], STALE)
        if branch:
            check(info["state"] == "published" and info.get("compare"), "Сначала отправьте ветку")
            return dict(plan, id=key, branch=task["branch"], commit=task["result"],
                        parent=task["base"], attempt=info["attempt"], compare=info["compare"],
                        operation="accept-branch")
        return dict(plan, id=key, branch=task["branch"], commit=task["result"],
                    parent=task["base"], attempt=info["attempt"], pull=info.get("url"),
                    operation="pr-status" if status else "accept-pr")


def recheck(p, plan):
    check(plan == request(p, plan["id"], branch=plan.get("operation") == "accept-branch"), STALE)


def check_counts(rows):
    """Only totals leave this function. Ignore links, names, descriptions and job output."""
    counts = dict(passed=0, failed=0, pending=0, skipped=0, unknown=0)
    if rows is None:
        return None
    check(isinstance(rows, list) and all(isinstance(item, dict) for item in rows), STALE)
    for row in rows:
        state = row.get("state") or row.get("conclusion") or row.get("status")
        if state == "SUCCESS":
            counts["passed"] += 1
        elif state in ("ACTION_REQUIRED", "CANCELLED", "ERROR", "FAILURE", "STARTUP_FAILURE", "STALE", "TIMED_OUT"):
            counts["failed"] += 1
        elif state in ("EXPECTED", "IN_PROGRESS", "PENDING", "QUEUED", "REQUESTED", "WAITING"):
            counts["pending"] += 1
        elif state in ("NEUTRAL", "SKIPPED"):
            counts["skipped"] += 1
        else:
            counts["unknown"] += 1
    return counts


def status(p, plan):
    """An explicit read of one known proposal, with neither fetch nor local updates."""
    check(plan == request(p, plan["id"], status=True), STALE)
    with tempfile.TemporaryDirectory() as work:
        row = hub.pull(Path(work), plan, status=True)
    check(plan == request(p, plan["id"], status=True), STALE)
    check(row and plan["pull"] in (None, row["url"]), "Не найден ожидаемый PR")
    review, state = row.get("reviewDecision"), row.get("mergeStateStatus")
    result = {key: plan[key] for key in ("id", "repository", "branch", "target", "commit")}
    return dict(result, pull=row["url"], state=row["state"], draft=row["isDraft"],
                review=review if review in ("APPROVED", "CHANGES_REQUESTED", "REVIEW_REQUIRED") else None,
                merge_status=state if state in ("BEHIND", "BLOCKED", "CLEAN", "DIRTY", "DRAFT",
                                                "HAS_HOOKS", "UNSTABLE") else "UNKNOWN",
                checks=check_counts(row.get("statusCheckRollup")))


def remote(p, plan):
    """Fetch commit headers only. Keep every object and ref from the server disposable."""
    with tempfile.TemporaryDirectory() as work:
        root = Path(work).resolve(strict=True)
        data.git(root, "init", "-q", "--template=", "-b", "unborn")
        if plan.get("operation") == "accept-branch":
            # Pure Git can prove the content and parents of the published target,
            # but cannot vouch for a PR number, state or reviewer.
            recheck(p, plan)
            tip = head = hub.fetch(root, plan)
            check(tip != plan["base"], "Целевая ветка GitHub пока не изменилась")
            outcome = {"branch_verified": True}
        else:
            row = hub.pull(root, plan, details=True)
            check(row and row["state"] == "MERGED" and row["isDraft"] is False
                  and isinstance(row.get("mergeCommit"), dict), "GitHub ещё не подтвердил слияние PR")
            check(plan["pull"] in (None, row["url"]), "Изменился номер PR")
            tip = row["mergeCommit"].get("oid")
            check(isinstance(tip, str) and len(tip) == 40 and data.OID.fullmatch(tip), "Неверный коммит PR")
            recheck(p, plan)
            head = hub.fetch(root, plan, depth=WINDOW)
            lineage = data.git(root, "rev-list", "--first-parent", "--max-count=" + str(WINDOW), head)
            check(tip.encode() in lineage.splitlines(), "Слияние не найдено в недавней истории целевой ветки")
            outcome = {"pull": row["url"]}
        raw = data.git(root, "cat-file", "commit", tip)
        check(data.oid(data.git(root, "hash-object", "-t", "commit", "--stdin", data=raw)) == tip,
              "Коммит GitHub изменился")
        metadata = raw.decode("utf-8")
        secret_check(metadata, key=p.key)
        headers, divider, _ = metadata.partition("\n\n")
        lines = headers.split("\n")
        parents = [line[7:] for line in lines if line.startswith("parent ")]
        trees = [line[5:] for line in lines if line.startswith("tree ")]
        check(divider and len(trees) == 1 and lines[0] == "tree " + trees[0]
              and parents in ([plan["base"]], [plan["base"], plan["commit"]])
              and lines[1:1 + len(parents)] == ["parent " + sha for sha in parents],
              "Родители коммита не соответствуют одобренной базе и результату")
        return {**outcome, "github_head": head, "commit": tip, "parents": parents,
                "metadata": metadata, "tree": trees[0]}


def inspect(p, plan, *, confirmed=None):
    """Require a fresh read before applying. Never import unrelated remote commits or trees."""
    recheck(p, plan)
    proof = remote(p, plan)
    with p.transaction():
        recheck(p, plan)
        key = plan["id"]
        task = tasks.record(p, key)
        review, updates = merge.evaluate(p, task, preview_only=True)
        check(review["clean"], "Слияние не воспроизводится без конфликтов")
        check(review["tree"] == proof["tree"] and review["target"] == plan["base"],
              "Содержимое коммита GitHub отличается от проверенного слияния")
        view = dict(review, operation=plan["operation"], repository=plan["repository"], **proof)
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
                                          "parents", "repository")}
        info = dict(task["publication"], state="published")
        if "pull" in proof:
            info["url"] = decision["pull"] = proof["pull"]
        else:
            decision["branch_verified"] = True
        tasks.save(p, dict(task, decision=decision, publication=info))
    return merge.complete(p, key, decision)
