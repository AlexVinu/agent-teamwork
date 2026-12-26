"""Manual GitHub checks and draft publication. No token handling, login, config edits or merges."""

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import changes, git_data as data, git_merge, git_process, git_results, git_tasks as tasks
from .account import child_env
from .files import check
from .privacy import secret_check
from .native import private, worker_lock

STALE = "Изменились адрес, права или база GitHub. Проверьте заново"
FIELDS = "number,url,headRefName,headRefOid,baseRefName,isCrossRepository,state,isDraft"


def reference(p):
    tasks.owner(p)
    p.ensure_active()
    cfg = p.get("git", {})
    check(cfg.get("mode") in changes.GITHUB_MODES, "Сначала настройте режим GitHub")
    data.check_repository(p.root)
    extra = {}
    if cfg["mode"] == "branch":
        repo = changes.remote(p, branch=True)
        check(data.native_helper(p.root) == cfg.get("helper"), STALE)
        extra["helper"] = cfg["helper"]
    else:
        repo = changes.remote(p)
    check(len(cfg["base"]) == 40, "Для GitHub нужен репозиторий SHA-1")
    check(repo == cfg["repo"] and changes.current(p) == {k: cfg[k] for k in ("base", "branch")}, STALE)
    return {
        "repository": repo, "url": "https://github.com/" + repo + ".git",
        "target": cfg["branch"], "base": cfg["base"], "project": str(p.root),
        "profile": p.code, "revision": p.doc["revision"], "epoch": p.grant_epoch(),
        **extra,
    }


def gh(root, *args):
    executable = shutil.which("gh")
    check(executable, "Нужен авторизованный GitHub CLI")
    env = child_env()
    env.pop("CODEX_HOME", None)
    env.update(data.github_env())
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_TERMINAL_PROMPT="0", GH_PAGER="cat")
    try:
        with tempfile.TemporaryFile() as output:
            proc = git_process.run([executable, "pr", *args], cwd=root, env=env, stdout=output)
            output.seek(0)
            payload = output.read(data.MAX_WIRE + 1)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("Не удалось проверить GitHub CLI") from exc
    check(not proc.returncode and len(payload) <= data.MAX_WIRE,
          "Проверьте вход в gh и состояние ветки или PR. Повтор требует нового подтверждения")
    return payload


def fetch(root, plan, *, depth=1):
    """Use a disposable ref. Do not write FETCH_HEAD or update the user's remotes."""
    ref = "refs/heads/" + plan["target"]
    target = "refs/heads/teamwork/verified-target"
    data.git(root, "fetch", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head",
             "--no-auto-maintenance", "--depth=" + str(depth), "--filter=tree:0",
             "--", plan["url"], ref + ":" + target,
             github=plan.get("helper", True))
    return data.oid(data.git(root, "rev-parse", "--verify", target + "^{commit}"))


def verify(p, plan):
    """Network I/O follows an exact local preview and explicit approval."""
    with p.transaction():
        check(reference(p) == plan, STALE)
    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        data.git(root, "init", "-q", "--template=", "-b", "unborn")
        check(fetch(root, plan) == plan["base"], "Целевая ветка GitHub изменилась")
    with p.transaction():
        check(reference(p) == plan, STALE)
    return {"repository": plan["repository"], "target": plan["target"], "verified": plan["base"]}


def heads(root, plan):
    target = "refs/heads/" + plan["target"]
    head = "refs/heads/" + plan["branch"]
    check(target != head, "Ветка задачи совпадает с целевой")
    raw = data.git(root, "ls-remote", "--refs", "--heads", "--", plan["url"], target, head,
                   github=plan.get("helper", True))
    refs = {}
    for line in raw.splitlines():
        sha, name = line.split(b"\t")
        key = name.decode()
        check(key in (target, head) and key not in refs, "Проверьте удалённые ссылки")
        refs[key] = data.oid(sha)
    check(refs.get(target) == plan["base"], "Целевая ветка GitHub изменилась")
    check(refs.get(head) in (None, plan["commit"]), "Ветка GitHub занята другим коммитом")
    return refs.get(head)


def pull(root, plan, *, details=False, status=False):
    check("helper" not in plan, "Проверка PR требует режима GitHub CLI")
    fields = FIELDS
    if details:
        fields += ",mergeCommit"
    if status:
        fields += ",reviewDecision,mergeStateStatus,statusCheckRollup"
    value = gh(root, "list", "--repo", "github.com/" + plan["repository"], "--head", plan["branch"],
               "--state", "all", "--limit", "2", "--json", fields)
    try:
        rows = json.loads(value)
    except ValueError:
        raise ValueError("GitHub CLI вернул неверный список PR") from None
    check(isinstance(rows, list) and len(rows) <= 1, "Нужна ручная сверка нескольких PR")
    if not rows:
        return None
    row = rows[0]
    check(isinstance(row, dict) and type(row.get("number")) is int and row["number"] > 0
          and row.get("headRefName") == plan["branch"] and row.get("headRefOid") == plan["commit"]
          and row.get("baseRefName") == plan["target"] and row.get("isCrossRepository") is False
          and row.get("state") in ("OPEN", "CLOSED", "MERGED") and type(row.get("isDraft")) is bool,
          "Существующий PR относится к другой правке")
    url = f'https://github.com/{plan["repository"]}/pull/{row["number"]}'
    check(isinstance(row.get("url"), str) and row["url"].casefold() == url.casefold(), "Чужой адрес PR")
    return dict(row, url=url) if details or status else url


def push(root, plan):
    ref = "refs/heads/" + plan["branch"]
    # An empty expected value is create-only. A ref that appeared after inspection is protected.
    data.git(root, "push", "--no-follow-tags", "--recurse-submodules=no", "--porcelain",
             "--force-with-lease=" + ref + ":", "--", plan["url"],
             plan["commit"] + ":" + ref, github=plan.get("helper", True))


def draft(root, plan):
    gh(root, "create", "--draft", "--repo", "github.com/" + plan["repository"],
       "--base", plan["target"], "--head", plan["branch"],
       "--title", plan["title"], "--body", plan["body"])
    url = pull(root, plan)
    check(url, "Проверьте результат создания PR перед повтором")
    return url


def publish(p, plan, guard):
    """No blind retry after a push, a lost PR acknowledgement, or an intervening ref update."""
    guard()
    with p.transaction():
        expected = reference(p)
        check(all(plan[k] == v for k, v in expected.items()), STALE)
    verify(p, expected)
    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        git_merge.isolated(p.root, root)
        guard()
        current = heads(root, plan)
        found = None if "helper" in plan else pull(root, plan)
        if found:
            return found
        if not current:
            guard()
            push(root, plan)
        guard()
        check(heads(root, plan) == plan["commit"], "Не подтверждена публикация ветки")
        if "helper" in plan:
            return plan["compare"]
        found = pull(root, plan)
        if found:
            return found
        guard()
        return draft(root, plan)


def proposal(p, key, *, single):
    """Rebuild the approved tree, ref, destination and public metadata on each attempt."""
    plan = reference(p)
    cfg = p.get("git")
    branch = "teamwork/" + key
    parent = plan["base"]
    if single:
        from .review import verified

        check(not p.get(tasks.PREFIX + key), "Используйте проверку задачи Git")
        path, _, _, commit = verified(p, key, cfg)
        check(p.get("edit_epoch/" + key) == p.grant_epoch(), STALE)
        state, = p.db.execute("SELECT state FROM edits WHERE id=?", (key,)).fetchone()
        info = p.get("edit_pr/" + key, {})
        plan["path"] = path
    else:
        task = tasks.record(p, key)
        check(task["state"] == "review", STALE)
        tasks.basis(p, task)
        tasks.approved_result(p, task)
        if (task.get("peer_review") or task.get("tests") or task.get("parallel") or task.get("new_script")
                or task.get("artifact") or task["base"] != plan["base"]):
            review, _ = git_merge.evaluate(p, task, preview_only=True)
            check(review["clean"], "Сначала разрешите конфликт")
            git_merge.check_review(p, task, review)
            for name in ("peer_review", "tests"):
                if name in review["checks"]:
                    plan[name] = review["checks"][name]
        parent = task["base"]
        branch = task["branch"]
        data.git(p.root, "merge-base", "--is-ancestor", parent, plan["base"])
        commit = task["result"]
        info = task.get("publication", {})
        state = info.get("state", "committed")
        plan.update(files=sorted(task["changes"]), agent=task["agent"], peer=task["peer"])
    check(state in ("committed", "pr_error"), "Ветка уже опубликована")
    diff = git_results.diff(p.root, parent, commit, None if single else task, p.key)
    metadata = data.git(p.root, "cat-file", "commit", commit).decode()
    secret_check(metadata, key=p.key)
    if "helper" in plan:
        check(not single, "В режиме веток нужна проверенная задача Git")
        check(branch in ("teamwork/" + key, "teamwork/revert-" + key), STALE)
        plan["compare"] = f'https://github.com/{plan["repository"]}/compare/{plan["target"]}...{branch}'
        return dict(plan, id=key, commit=commit, parent=parent, branch=branch, diff=diff.decode(),
                    metadata=metadata, state=state, attempt=info.get("attempt", 0))
    title = "Teamwork " + ("revert-" if branch == "teamwork/revert-" + key else "") + key
    return dict(plan, id=key, commit=commit, parent=parent, branch=branch, diff=diff.decode(),
                metadata=metadata, state=state, attempt=info.get("attempt", 0),
                title=title, body="Review the changes for Teamwork task " + key + ".")


def store(p, plan, *, single, url=None):
    key = plan["id"]
    info = {"state": "published" if url else "pr_error", "attempt": plan["attempt"] + 1,
            "commit": plan["commit"], "repository": plan["repository"], "target": plan["target"]}
    if url:
        info["compare" if "helper" in plan else "url"] = url
    if single or tasks.record(p, key)["scope"] == "edit":
        p.save("edit_pr/" + key, info)
        p.db.execute("UPDATE edits SET state=?,detail=coalesce(?,detail) WHERE id=?",
                     (info["state"], url, key))
    if not single:
        tasks.save(p, dict(tasks.record(p, key), publication=info))


def publication(p, key, confirmed=None, *, single=False, sender=None):
    """Bind the approval to one attempt. Reconcile a lost acknowledgement on a fresh approval."""
    with p.transaction():
        plan = proposal(p, key, single=single)
        if confirmed is None:
            return plan
        check(plan == confirmed, "Изменились параметры публикации")
    folder = p.identity_folder(p.code, create=True) / "publication"
    folder.mkdir(mode=0o700, exist_ok=True)
    check(folder.is_dir() and private(folder), "Проверьте папку блокировки")
    try:
        lock = worker_lock(folder)
    except OSError as exc:
        raise ValueError("Уже идёт публикация GitHub") from exc
    with lock:
        with p.transaction():
            check(proposal(p, key, single=single) == plan, STALE)
            store(p, plan, single=single)
        pending = dict(plan, state="pr_error", attempt=plan["attempt"] + 1)

        def guard():
            with p.transaction():
                check(proposal(p, key, single=single) == pending, STALE)

        url = (sender or publish)(p, plan, guard)
        with p.transaction():
            guard()
            store(p, plan, single=single, url=url)
        return url
