"""Owner-only, single-file edit leases backed by isolated Git trees."""

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from . import git_data
from .files import check, read_file
from .governance import own_resources
from .privacy import secret_check

PREFIX = "[teamwork-edit-v1] "
DELIVERIES = ("manual", "local", "iroh")


def git(p, *args, data=b"", index=None):
    """Compatibility entry point for the original one-file queue."""
    return git_data.git(p.root, *args, data=data, index=index)


def current(p):
    check(own_resources(p.doc, p.code), "Эталон задаёт владелец")
    git_data.check_repository(p.root)
    top, _, raw = git(p, "rev-parse", "--show-toplevel", "--verify", "HEAD").rstrip(b"\n").rpartition(b"\n")
    check(top and Path(top.decode()).resolve() == p.root, "Выберите корень Git")
    branch = git(p, "symbolic-ref", "--short", "HEAD").decode().strip()
    check(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./-]*", branch), "Неподдерживаемая ветка")
    return {"base": git_data.oid(raw), "branch": branch}


GITHUB_MODES = ("pr", "branch")
TASK_MODES = ("commit", *GITHUB_MODES)


def initialize(p, *, confirmed=None):
    """Create a local reference in a new project only. Never stage the current directory."""
    from . import git_tasks

    def available():
        check(p.root.resolve(strict=True) == p.root and p.root != p.root.parent and p.root != Path.home()
              and not any(os.path.lexists(folder / ".git") for folder in (p.root, *p.root.parents))
              and not ((p.root / "HEAD").exists() and (p.root / "objects").exists())
              and git_data.run(p.root, "rev-parse", "--git-dir", codes=(0, 128))[1] == 128,
              "Выберите папку вне других репозиториев или откройте корень существующего Git")
        stat = p.root.stat()
        return [stat.st_dev, stat.st_ino]

    with p.transaction():
        git_tasks.owner(p)
        p.ensure_active()
        check(p.get("git", {}).get("mode", "off") == "off" and not git_tasks.active(p)
              and not p.db.execute("SELECT 1 FROM edits WHERE state='pending'").fetchone(),
              "Сначала проверьте действующий эталон Git")
        identity = available()
        when = int(time.time()) if confirmed is None else confirmed.get("created")
        check(type(when) is int and when > 0, git_tasks.STALE)
        # Stage a complete, empty repository separately. Do not initialize over an existing .git.
        with tempfile.TemporaryDirectory(dir=p.root if confirmed is not None else None,
                                         prefix=".teamwork-") as work:
            root = Path(work).resolve(strict=True)
            git_data.git(root, "init", "-q", "--template=", "--object-format=sha1", "-b", "main")
            tree = git_data.write_tree(root, {})
            commit = git_data.oid(git_data.git(root, "commit-tree", tree, "-m", "Start Teamwork project", date=when))
            git_data.git(root, "update-ref", "refs/heads/main", commit, "")
            git_data.git(root, "read-tree", commit)
            cfg = dict(mode="commit", branch="main", base=commit, delivery="local", files=[])
            plan = dict(project=str(p.root), profile=p.code, revision=p.doc["revision"], epoch=p.grant_epoch(),
                        folder=identity, created=when, reference=cfg)
            if confirmed is None:
                return plan
            check(confirmed == plan and available() == identity, git_tasks.STALE)
            (root / ".git").rename(p.root / ".git")
        check(current(p) == {"branch": "main", "base": commit}, git_tasks.STALE)
        p.save("git", cfg)
        return cfg


def remote(p, *, branch=False):
    def destination(*flags):
        urls = (
            git(p, "remote", "get-url", *flags, "--all", "origin").decode().splitlines()
        )
        check(len(urls) == 1, "Нужен один адрес origin для чтения и отправки")
        match = re.fullmatch(
            r"(?:https://github\.com/|git[@]github\.com:)([a-zA-Z0-9_-]+/[a-zA-Z0-9_][a-zA-Z0-9_.-]*?)(?:\.git)?",
            urls[0],
        )
        check(match, "Нужен адрес GitHub без встроенных учётных данных")
        return match[1]

    repo = destination("--push")
    check(destination() == repo, "Разные репозитории для чтения и отправки")
    check(
        git(
            p, "config", "--bool", "--default", "false", "--get", "remote.origin.mirror"
        ).strip()
        == b"false",
        "Отправка зеркала запрещена",
    )
    if not branch:
        check(shutil.which("gh"), "Нужен авторизованный gh")
    return repo


def check_delivery(p, delivery):
    from .agents import DESKTOP_CLIENTS

    check(delivery in DELIVERIES, "Выберите способ передачи задачи Git")
    if delivery == "iroh":
        check(p.provider not in DESKTOP_CLIENTS, "Для обмена нужен локальный профиль связи")


def require_exchange(p, task=None):
    """Recheck the current owner preference as well as a task's original restriction."""
    check(p.get("git", {}).get("delivery", "manual") in ("manual", "iroh")
          and (task is None or task.get("delivery", "manual") in ("manual", "iroh")),
          "Задача разрешена только локально. Используйте «Новая задача Git» или git-start.")


def reference_plan(p, mode, files, repo=None, *, delivery=None):
    from . import git_tasks

    check(own_resources(p.doc,p.code), "Только владелец")
    check(mode == "off" or mode in TASK_MODES, "Режим Git")
    if delivery is None:
        delivery = p.get("git", {}).get("delivery", "manual") if mode != "off" else "manual"
    check_delivery(p, delivery)
    cfg = {"mode": mode, "files": list(dict.fromkeys(files)) if mode != "off" else []}
    if mode != "off":
        if delivery != "manual":
            cfg["delivery"] = delivery
        cfg.update(current(p))
        if mode in GITHUB_MODES:
            cfg["repo"] = remote(p, branch=True) if mode == "branch" else remote(p)
            if mode == "branch":
                cfg["helper"] = git_data.native_helper(p.root)
            check(
                cfg["repo"] == repo,
                "Укажите точное имя владельца и репозитория GitHub из origin",
            )
        # A reference may cover more than one batch of up to 20 files per task.
        for start in range(0, len(cfg["files"]), 20):
            snapshots(p, cfg, cfg["files"][start:start + 20])
    active = git_tasks.active(p)
    previous = p.get("git", {"mode": "off"})
    # A local reply has no checked-out inputs or outbound grant. It may still be reviewed
    # after adding GitHub to the same reference. A publication always needs a new plan.
    keep = [
        task["id"] for task in active
        if task.get("artifact") and task["state"] == "review" and not task.get("publication")
        and not task.get("decision") and task.get("delivery") == "local"
        and task["revision"] == p.doc["revision"] and task["epoch"] == p.grant_epoch()
        and previous.get("branch") == cfg.get("branch") == task["source"]
        and previous.get("base") == cfg.get("base") == task.get("reference_base", task["base"])
    ]
    return {
        "project": str(p.root),
        "profile": p.code,
        "revision": p.doc["revision"],
        "epoch": p.grant_epoch(),
        "previous": previous,
        "next": cfg,
        "keep_results": keep,
        "cancel": [key for key, in p.db.execute(
            "SELECT id FROM edits WHERE state='pending' ORDER BY rowid"
        )] + [task["id"] for task in active if task["id"] not in keep],
    }


def configure(p, mode, files, repo=None, *, delivery=None, confirmed=None):
    from . import git_tasks

    with p.db:
        p.db.execute("BEGIN IMMEDIATE")
        plan = reference_plan(p, mode, files, repo, delivery=delivery)
        if confirmed is not None:
            check(confirmed == plan, "Эталон или задания изменились. Проверьте заново")
        cfg = plan["next"]
        p.db.execute("UPDATE edits SET state='cancelled' WHERE state='pending'")
        git_tasks.close_for_reference(p, keep=plan["keep_results"])
        p.save("git", cfg)
    return cfg


def snapshots(p, cfg, names):
    names = git_data.paths(names)
    policy = p.policy
    check(all(name in cfg["files"] and (name in policy["files"] or policy.get("file_peers", {}).get(name))
              for name in names), "Нет разрешения на изменение файла")
    check(current(p) == {k: cfg[k] for k in ("base", "branch")}, "Эталон устарел")
    files = git_data.blobs(p.root, cfg["base"], names, p.key)
    check(all(git_data.canonical_text(p.root, name, read_file(p.root, name).encode(), raw) == raw
              for name, (_, raw) in files.items())
          and not git(p, "status", "--porcelain", "-z", "--", *names), "Есть локальные изменения")
    return files


def snapshot(p, cfg, name):
    mode, raw = snapshots(p, cfg, [name])[name]
    return raw, mode


def single_reservations(p, *, untracked=False):
    """Expose active assignments only for editable paths in the current project."""
    from . import git_tasks

    if not own_resources(p.doc,p.code):
        return {}
    allowed = set(p.get("git", {}).get("files", []))
    if not allowed:
        return {}
    team = p.team
    return {
        path: {"id": key, "agent": team.get(peer, {}).get("name", "—"), "state": state}
        for path, key, peer, state in p.db.execute(
            "SELECT e.path,e.id,q.peer,e.state FROM edits e LEFT JOIN q ON e.id=q.id "
            "WHERE e.state IN ('pending','committed','published','pr_error')"
        )
        if path in allowed and (not untracked or state == "pending" or not p.get(git_tasks.PREFIX + key))
    }


def reservations(p):
    from . import git_tasks

    if not own_resources(p.doc, p.code):
        return {}
    result = single_reservations(p)
    allowed = set(p.get("git", {}).get("files", []))
    for path, holder, new_script in git_tasks.reserved(p):
        if path in allowed or new_script:
            if path in result:
                result[path].setdefault("also", []).append(holder)
            else:
                result[path] = holder
    return result


def assign(p, file, text, to=None, area=None, *, also=None, create_script=False):
    if also is not None or create_script:
        from . import git_edits

        return git_edits.assign(p, file, text, to, area, [] if also is None else also,
                                create_script=create_script)
    with p.transaction():
        cfg = p.get("git", {})
        check(cfg.get("mode") in TASK_MODES, "Сначала включите Git в панели")
        require_exchange(p)
        check(file in cfg["files"], "Нет разрешения на изменение файла")
        check(own_resources(p.doc,p.code), "Только владелец")
        busy = reservations(p).get(file)
        if busy:
            raise ValueError(f"Файл уже занят · {busy['agent']} · задача {busy['id']}")
        [(peer, packet)] = p.prepare_packets("task", PREFIX + text, file=file, to=to, area=area)
        raw, _ = snapshot(p, cfg, file)
        check(len(raw) <= 10000, "Для автоправки нужен файл до 10 000 байт")
        check(git_data.canonical_text(p.root, file, packet["file"]["content"].encode(), raw) == raw,
              "Файл изменился")
        packet["file"]["content"] = raw.decode()
        p.visible(packet)
        p.insert(peer, "out", packet)
        job = {"id": packet["id"], "to": p.team[peer]["name"], "status": "queued"}
        if file.casefold().endswith(".cs"):
            p.save("edit_script/" + job["id"], True)
        p.db.execute(
            "INSERT INTO edits VALUES(?,?,?,'pending','')",
            (job["id"], file, cfg["base"]),
        )
        p.save("edit_epoch/" + job["id"], p.grant_epoch())
        p.save("edit_created/" + job["id"], int(time.time()))
        return job


def edit_result(p, key, path):
    """The task and the returned content must both still be visible to this owner."""
    job = p.visible(p.read(key))
    check(
        job["sender"] == p.code
        and job["kind"] == "task"
        and job["text"].startswith(PREFIX)
        and job.get("file", {}).get("name") == path,
        "Правка не соответствует заданию",
    )
    row = p.db.execute(
        "SELECT id FROM q WHERE parent=? AND side='in' AND kind='answer' AND peer=?",
        (key, job["to"]),
    ).fetchone()
    check(row, "Нет ответа на правку")
    answer = p.visible(p.read(row[0]))
    check(
        "outcome" not in answer
        and "file" not in answer
        and answer.get("parent") == key
        and answer.get("sender") == job["to"]
        and answer.get("to") == p.code,
        "Ответ не соответствует заданию",
    )
    response = json.loads(answer["text"])
    check(
        isinstance(response, dict) and set(response) == {"content"},
        "Ожидается JSON с content",
    )
    content = response["content"]
    check(
        isinstance(content, str)
        and content.strip()
        and "\0" not in content
        and len(content.encode()) <= 64000,
        "Некорректный результат",
    )
    secret_check(content, key=p.key)
    original = job["file"]["content"].encode()
    if p.get("edit_script/" + key):
        content = git_data.script_text(path, original, content.encode()).decode()
    return original, content


def commit(p, key, path, base):
    from . import git_tasks

    require_exchange(p)
    # A reply from a previous grant (including an unversioned legacy lease)
    # must not create a branch automatically after the same rights return.
    check(p.get("edit_epoch/" + key) == p.grant_epoch(),
          "Согласуйте задание заново после изменения прав")
    cfg = p.get("git", {})
    check(cfg.get("base") == base and cfg["mode"] in TASK_MODES, "Эталон изменён")
    original, content = edit_result(p, key, path)
    before, mode = snapshot(p, cfg, path)
    check(before == original, "Изменился исходник")
    check(before != content.encode(), "Нет изменений")
    packet = p.read(key)
    peer = packet["to"]
    git_tasks.rights(p, peer, [path], packet.get("area"))
    check(not p.get(git_tasks.PREFIX + key), "Уже существует задача Git")
    created = p.get("edit_created/" + key, git_data.SNAPSHOT_TIME)
    raw = git_data.file_content(path, content.encode(), p.key, syntax=True)
    git_data.unchanged_identity(path, before, raw)
    tree = git_data.write_tree(p.root, {path: (mode, raw)}, base)
    branch = "teamwork/" + key
    sha = git_data.oid(git_data.git(p.root, "commit-tree", tree, "-p", base,
                                     "-m", "Teamwork " + key, date=created))
    snapshot(p, cfg, path)
    git_tasks.create_branch(p.root, branch, sha, verify={cfg["branch"]: base})
    return {
        "id": key, "project": str(p.root), "profile": p.code, "revision": p.doc["revision"],
        "epoch": p.grant_epoch(), "agent": p.team[peer]["name"], "peer": peer,
        "source": cfg["branch"], "base": base, "branch": branch, "files": [path],
        "state": "review", "scope": "edit", "origin": "queue", "result": sha, "created": created,
        "area": packet.get("area"),
        "original": git_tasks.fingerprints({path: (mode, original)}),
        "changes": git_tasks.fingerprints({path: (mode, raw)}),
    }


def verify_queue(p, task):
    """Keep the original message and its access checks bound to this task."""
    key = task["id"]
    path, = task["files"]
    row = p.db.execute(
        "SELECT path,base,sha FROM edits JOIN results USING(id) WHERE id=? "
        "AND state IN ('committed','published','pr_error')", (key,)
    ).fetchone()
    check(row == (path, task["base"], task["result"]) and p.read(key)["to"] == task["peer"]
          and p.get("edit_epoch/" + key) == task.get("original_epoch", task["epoch"]),
          "Изменилось исходное задание")
    before, after = edit_result(p, key, path)
    check(git_data.digest(before) == task["original"][path]["sha256"]
          and git_data.digest(after.encode()) == task["changes"][path]["sha256"],
          "Содержимое ответа изменилось")


def publish(p, plan, guard):
    from . import git_hub

    return git_hub.publish(p, plan, guard)


def integrate(p):
    from . import git_tasks

    with p.db:
        p.db.execute("BEGIN IMMEDIATE")
        if p.paused():
            return
        rows = p.db.execute(
            "SELECT e.id,e.path,e.base,q.peer FROM edits e JOIN q ON q.parent=e.id AND q.side='in' "
            "WHERE e.state='pending' AND q.peer NOT IN (SELECT peer FROM quarantine) ORDER BY e.rowid"
        )
        row = next((r for r in rows if p.confirmed(r[3])), None)
        if not row:
            from . import git_edits

            return git_edits.integrate(p)
        key, path, base, _ = row
        state, detail = "blocked", "Проверьте ответ и эталон"
        try:
            task = commit(p, key, path, base)
        except (
            ValueError,
            OSError,
            IndexError,
            SyntaxError,
            subprocess.SubprocessError,
        ):
            pass
        else:
            p.db.execute("INSERT INTO results VALUES(?,?)", (key, task["result"]))
            git_tasks.save(p, task)
            state, detail = "committed", task["branch"]
        p.db.execute(
            "UPDATE edits SET state=?,detail=? WHERE id=?", (state, detail, key)
        )
    return state


def publication(p, key, confirmed=None):
    from . import git_hub, git_tasks

    legacy = not p.get(git_tasks.PREFIX + key)
    return git_hub.publication(p, key, confirmed, single=legacy, sender=publish)


def release_plan(p, key):
    check(own_resources(p.doc, p.code), "Только владелец")
    row = p.db.execute(
        "SELECT path,state,base FROM edits WHERE id=?", (key,)
    ).fetchone()
    check(row and row[1] not in ("released", "accepted"), "Нет активного резервирования")
    path, state, base = row
    return {
        "project": str(p.root),
        "profile": p.code,
        "revision": p.doc["revision"],
        "epoch": p.grant_epoch(),
        "id": key,
        "path": path,
        "state": state,
        "base": base,
    }


def release(p, key, *, expected=None, confirmed=None):
    from . import git_tasks

    with p.db:
        p.db.execute("BEGIN IMMEDIATE")
        plan = release_plan(p, key)
        if confirmed is not None:
            check(plan == confirmed, "Резервирование изменилось")
        if expected is not None:
            check(p.db.execute("SELECT path,state,base FROM edits WHERE id=?", (key,)).fetchone()
                  == tuple(expected), "Резервирование изменилось")
        if p.get(git_tasks.PREFIX + key):
            check(git_tasks.record(p, key)["scope"] == "edit", "Проверьте резервирование")
            git_tasks.cancel(p, key, confirmed=git_tasks.cancel(p, key))
            return
        check(
            p.db.execute(
                "UPDATE edits SET state='released' WHERE id=?", (key,)
            ).rowcount,
            "Задание не найдено",
        )
