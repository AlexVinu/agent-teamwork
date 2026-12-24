"""Owner-only, single-file edit leases backed by isolated Git trees."""

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .account import child_env
from .files import check, read_file
from .governance import own_resources
from .store import secret_check

PREFIX = "[teamwork-edit-v1] "


def git(p, *args, data=None, index=None):
    env = child_env()
    env.pop("CODEX_HOME", None)
    if args[0] in ("push", "ls-remote") and "SSH_AUTH_SOCK" in os.environ:
        env["SSH_AUTH_SOCK"] = os.environ["SSH_AUTH_SOCK"]
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    if index:
        env["GIT_INDEX_FILE"] = str(index)
    proc = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=" + os.devnull, *args],
        cwd=p.root,
        check=False,
        input=data,
        env=env,
        capture_output=True,
        timeout=60,
    )
    check(not proc.returncode, "Ошибка Git: " + args[0])
    return proc.stdout


def current(p):
    check(own_resources(p.doc,p.code), "Эталон задаёт владелец")
    check(
        Path(git(p, "rev-parse", "--show-toplevel").decode().strip()).resolve()
        == p.root,
        "Выберите корень Git",
    )
    branch = git(p, "symbolic-ref", "--short", "HEAD").decode().strip()
    check(
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./-]*", branch), "Неподдерживаемая ветка"
    )
    return {"base": git(p, "rev-parse", "HEAD").decode().strip(), "branch": branch}


def remote(p):
    def destination(*flags):
        urls = (
            git(p, "remote", "get-url", *flags, "--all", "origin").decode().splitlines()
        )
        check(len(urls) == 1, "Нужен один адрес origin для чтения и отправки")
        match = re.fullmatch(
            r"(?:https://github.com/|git[@]github\.com:)([a-zA-Z0-9_-]+/[a-zA-Z0-9_][a-zA-Z0-9_.-]*?)(?:\.git)?",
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
    check(shutil.which("gh"), "Нужен авторизованный gh")
    return repo


def reference_plan(p, mode, files, repo=None):
    from . import git_tasks

    check(own_resources(p.doc,p.code), "Только владелец")
    check(mode in ("off", "commit", "pr"), "Режим Git")
    cfg = {"mode": mode, "files": list(dict.fromkeys(files)) if mode != "off" else []}
    if mode != "off":
        cfg.update(current(p))
        if mode == "pr":
            cfg["repo"] = remote(p)
            check(
                cfg["repo"] == repo,
                "Укажите точное имя владельца и репозитория GitHub из origin",
            )
        for name in files:
            snapshot(p, cfg, name)
    return {
        "project": str(p.root),
        "profile": p.code,
        "revision": p.doc["revision"],
        "epoch": p.grant_epoch(),
        "previous": p.get("git", {"mode": "off"}),
        "next": cfg,
        "cancel": [key for key, in p.db.execute(
            "SELECT id FROM edits WHERE state='pending' ORDER BY rowid"
        )] + [task["id"] for task in git_tasks.active(p)],
    }


def configure(p, mode, files, repo=None, *, confirmed=None):
    from . import git_tasks

    with p.db:
        p.db.execute("BEGIN IMMEDIATE")
        plan = reference_plan(p, mode, files, repo)
        if confirmed is not None:
            check(confirmed == plan, "Эталон или задания изменились. Проверьте заново")
        cfg = plan["next"]
        p.db.execute("UPDATE edits SET state='cancelled' WHERE state='pending'")
        git_tasks.close_for_reference(p)
        p.save("git", cfg)
    return cfg


def snapshot(p, cfg, name, *, read=git):
    check(
        name in cfg["files"]
        and (
            name in p.policy["files"]
            or any(p.policy.get("file_peers", {}).get(name, []))
        ),
        "Нет разрешения на изменение файла",
    )
    check(current(p) == {k: cfg[k] for k in ("base", "branch")}, "Эталон устарел")
    check(re.fullmatch(r"[A-Za-z0-9_][a-zA-Z0-9_./-]*", name), "Неподдерживаемый путь")
    raw = read_file(p.root, name).encode()
    entry = read(p, "ls-tree", "-z", cfg["base"], "--", name)
    check(
        entry.startswith((b"100644 blob ", b"100755 blob "))
        and entry.endswith(b"\t" + name.encode() + b"\0"),
        "Нужен обычный файл из эталона",
    )
    check(
        read(p, "cat-file", "blob", cfg["base"] + ":" + name) == raw
        and not read(p, "status", "--porcelain", "--", name),
        "Есть локальные изменения",
    )
    return raw, entry[:6].decode()


def single_reservations(p):
    """Expose active assignments only for editable paths in the current project."""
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
        if path in allowed
    }


def reservations(p):
    from . import git_tasks

    if not own_resources(p.doc, p.code):
        return {}
    result = single_reservations(p)
    allowed = set(p.get("git", {}).get("files", []))
    for path, holder in git_tasks.reserved(p):
        if path in allowed:
            if path in result:
                result[path].setdefault("also", []).append(holder)
            else:
                result[path] = holder
    return result


def assign(p, file, text, to=None, area=None):
    with p.transaction():
        cfg = p.get("git", {})
        check(cfg.get("mode") in ("commit", "pr"), "Сначала включите Git в панели")
        check(file in cfg["files"], "Нет разрешения на изменение файла")
        check(own_resources(p.doc,p.code), "Только владелец")
        busy = reservations(p).get(file)
        if busy:
            raise ValueError(f"Файл уже занят · {busy['agent']} · задача {busy['id']}")
        job = p.enqueue("task", PREFIX + text, file=file, to=to, area=area)[0]
        # The transaction rolls the job back if verification fails.
        raw, _ = snapshot(p, cfg, file)
        check(len(raw) <= 10000, "Для автоправки нужен файл до 10 000 байт")
        check(p.read(job["id"])["file"]["content"].encode() == raw, "Файл изменился")
        p.db.execute(
            "INSERT INTO edits VALUES(?,?,?,'pending','')",
            (job["id"], file, cfg["base"]),
        )
        p.save("edit_epoch/" + job["id"], p.grant_epoch())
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
    return job["file"]["content"].encode(), content


def commit(p, key, path, base):
    # A reply from a previous grant (including an unversioned legacy lease)
    # must not create a branch automatically after the same rights return.
    check(p.get("edit_epoch/" + key) == p.grant_epoch(),
          "Согласуйте задание заново после изменения прав")
    cfg = p.get("git", {})
    check(cfg.get("base") == base and cfg["mode"] in ("commit", "pr"), "Эталон изменён")
    original, content = edit_result(p, key, path)
    before, mode = snapshot(p, cfg, path)
    check(before == original, "Изменился исходник")
    check(before != content.encode(), "Нет изменений")
    if path.endswith(".py"):
        compile(content, path, "exec")
    if path.endswith(".json"):
        json.loads(content)
    branch = "teamwork/" + key
    with tempfile.TemporaryDirectory() as folder:
        index = Path(folder) / "index"
        git(p, "read-tree", base, index=index)
        blob = (
            git(p, "hash-object", "-w", "--stdin", data=content.encode())
            .decode()
            .strip()
        )
        git(p, "update-index", "--cacheinfo", mode, blob, path, index=index)
        git(p, "diff", "--cached", "--check", base, index=index)
        tree = git(p, "write-tree", index=index).decode().strip()
        sha = (
            git(p, "commit-tree", tree, "-p", base, "-m", "Teamwork: update " + path)
            .decode()
            .strip()
        )
        snapshot(p, cfg, path)
        git(p, "update-ref", "refs/heads/" + branch, sha, "")
    return branch, sha


def publish(p, branch, sha, cfg):
    check(remote(p) == cfg["repo"], "Изменён origin")
    check(
        git(p, "ls-remote", "--heads", "origin", "refs/heads/" + cfg["branch"])
        .split()[0]
        .decode()
        == cfg["base"],
        "Удалённый эталон изменился",
    )
    check(
        remote(p) == cfg["repo"]
        and p.get("git") == cfg
        and current(p) == {"base": cfg["base"], "branch": cfg["branch"]},
        "Изменён эталон или режим публикации",
    )
    git(
        p,
        "push",
        "--no-follow-tags",
        "--recurse-submodules=no",
        "origin",
        sha + ":refs/heads/" + branch,
    )
    pr = subprocess.run(
        [
            "gh",
            "pr",
            "create",
            "--draft",
            "--repo",
            "github.com/" + cfg["repo"],
            "--base",
            cfg["branch"],
            "--head",
            branch,
            "--title",
            "Teamwork " + branch,
            "--body",
            "Generated change. Review the diff before merging.",
        ],
        cwd=p.root,
        check=False,
        env={k: v for k, v in child_env().items() if k != "CODEX_HOME"},
        capture_output=True,
        timeout=60,
    )
    check(pr.returncode == 0, "Проверьте gh и наличие ветки на GitHub")
    return pr.stdout.decode().strip()


def integrate(p):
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
            return
        key, path, base, _ = row
        state, detail = "blocked", "Проверьте ответ и эталон"
        try:
            branch, sha = commit(p, key, path, base)
            p.db.execute("INSERT INTO results VALUES(?,?)", (key, sha))
            state, detail = "committed", branch

        except (
            ValueError,
            OSError,
            IndexError,
            SyntaxError,
            subprocess.SubprocessError,
        ):
            pass
        p.db.execute(
            "UPDATE edits SET state=?,detail=? WHERE id=?", (state, detail, key)
        )
    return state


def publication(p, key, confirmed=None):
    """Prepare a preview, or publish exactly the preview approved at the terminal."""
    from .review import verified

    with p.db:
        p.db.execute("BEGIN IMMEDIATE")
        cfg = p.get("git", {})
        check(cfg.get("mode") == "pr", "Включите режим PR")
        path, _, _, sha = verified(p, key, cfg)
        check(p.db.execute("SELECT state FROM edits WHERE id=?", (key,)).fetchone()
              == ("committed",), "Повторная публикация запрещена")
        check(remote(p) == cfg["repo"], "Изменён origin")
        diff = git(p, "diff", "--no-color", "--no-ext-diff", "--no-textconv",
                   cfg["base"], sha, "--", path).decode()
        secret_check(diff, key=p.key)
        branch = "teamwork/" + key
        preview = {"repository":cfg["repo"],"target":cfg["branch"],"base":cfg["base"],
                   "branch":branch,"commit":sha,"path":path,"revision":p.doc["revision"],
                   "diff":diff,"epoch":p.grant_epoch()}
        if confirmed is None:
            return preview
        check(preview == confirmed, "Изменились параметры публикации")
        # Reserve before network I/O. Never automatically retry a partial push.
        p.db.execute("UPDATE edits SET state='pr_error' WHERE id=?", (key,))
    url = publish(p, branch, sha, cfg)
    with p.db:
        p.db.execute("UPDATE edits SET state='published',detail=? WHERE id=? AND state='pr_error'",
                     (url,key))
    return url


def release_plan(p, key):
    check(own_resources(p.doc, p.code), "Только владелец")
    row = p.db.execute(
        "SELECT path,state,base FROM edits WHERE id=?", (key,)
    ).fetchone()
    check(row and row[1] != "released", "Нет активного резервирования")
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
    with p.db:
        p.db.execute("BEGIN IMMEDIATE")
        plan = release_plan(p, key)
        if confirmed is not None:
            check(plan == confirmed, "Резервирование изменилось")
        if expected is not None:
            check(p.db.execute("SELECT path,state,base FROM edits WHERE id=?", (key,)).fetchone()
                  == tuple(expected), "Резервирование изменилось")
        check(
            p.db.execute(
                "UPDATE edits SET state='released' WHERE id=?", (key,)
            ).rowcount,
            "Задание не найдено",
        )
