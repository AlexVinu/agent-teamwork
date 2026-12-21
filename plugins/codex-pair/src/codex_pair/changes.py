"""Owner-only, single-file edit leases backed by isolated Git trees."""

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .files import check, read_file
from .store import secret_check

PREFIX = "[teamwork-edit-v1] "


def git(p, *args, data=None, index=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    if index:
        env["GIT_INDEX_FILE"] = str(index)
    proc = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", *args],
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
    check(p.doc.get("owner") == p.code, "Эталон задаёт владелец")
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


def configure(p, mode, files, repo=None):
    check(p.doc.get("owner") == p.code, "Только владелец")
    check(mode in ("off", "commit", "pr"), "Режим Git")
    cfg = {"mode": mode, "files": files}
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
    with p.db:
        p.db.execute("BEGIN IMMEDIATE")
        p.db.execute("UPDATE edits SET state='cancelled' WHERE state='pending'")
        p.save("git", cfg)
    return cfg


def snapshot(p, cfg, name):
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
    entry = git(p, "ls-tree", "-z", cfg["base"], "--", name)
    check(
        entry.startswith((b"100644 blob ", b"100755 blob "))
        and entry.endswith(b"\t" + name.encode() + b"\0"),
        "Нужен обычный файл из эталона",
    )
    check(
        git(p, "show", cfg["base"] + ":" + name) == raw
        and not git(p, "status", "--porcelain", "--", name),
        "Есть локальные изменения",
    )
    return raw, entry[:6].decode()


def assign(p, file, text, to=None, area=None):
    with p.db:
        p.db.execute("BEGIN IMMEDIATE")
        cfg = p.get("git", {})
        check(cfg.get("mode") in ("commit", "pr"), "Сначала включите Git в панели")
        check(
            not p.db.execute(
                "SELECT 1 FROM edits WHERE path=? AND state IN ('pending','committed','published','pr_error')",
                (file,),
            ).fetchone(),
            "Файл уже занят",
        )
        check(file in cfg["files"], "Нет разрешения на изменение файла")
        job = p.enqueue("task", PREFIX + text, file=file, to=to, area=area)[0]
        # The transaction rolls the job back if verification fails.
        raw, _ = snapshot(p, cfg, file)
        check(len(raw) <= 10000, "Для автоправки нужен файл до 10 000 байт")
        check(p.read(job["id"])["file"]["content"].encode() == raw, "Файл изменился")
        p.db.execute(
            "INSERT INTO edits VALUES(?,?,?,'pending','')",
            (job["id"], file, cfg["base"]),
        )
        return job


def commit(p, key, path, base, answer):
    cfg = p.get("git", {})
    check(cfg.get("base") == base and cfg["mode"] in ("commit", "pr"), "Эталон изменён")
    job = p.read(key)
    p.authorize(p.code, job["to"], job)
    before, mode = snapshot(p, cfg, path)
    check(before == job["file"]["content"].encode(), "Изменился исходник")
    response = json.loads(answer)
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
    secret_check(content)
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
        capture_output=True,
        timeout=60,
    )
    check(pr.returncode == 0, "Проверьте gh и наличие ветки на GitHub")
    return pr.stdout.decode().strip()


def integrate(p):
    with p.db:
        p.db.execute("BEGIN IMMEDIATE")
        row = p.db.execute(
            """SELECT e.id,e.path,e.base,q.data FROM edits e JOIN q ON q.parent=e.id AND q.side='in' WHERE e.state='pending' AND q.peer NOT IN (SELECT peer FROM quarantine) LIMIT 1"""
        ).fetchone()
        if not row:
            return
        key, path, base, data = row
        state, detail = "blocked", "Проверьте ответ и эталон"
        try:
            branch, sha = commit(p, key, path, base, json.loads(data)["text"])
            p.db.execute("INSERT INTO results VALUES(?,?)", (key, sha))
            state, detail = "committed", branch
            cfg = p.get("git")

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
    if state == "committed" and cfg["mode"] == "pr":
        try:
            detail = publish(p, branch, sha, cfg)
            state = "published"
        except (ValueError, OSError, IndexError, subprocess.SubprocessError):
            state = "pr_error"
        with p.db:
            p.db.execute(
                "UPDATE edits SET state=?,detail=? WHERE id=? AND state='committed'",
                (state, detail, key),
            )
    return state


def release(p, key):
    check(p.code == p.doc.get("owner"), "Только владелец")
    with p.db:
        check(
            p.db.execute(
                "UPDATE edits SET state='released' WHERE id=?", (key,)
            ).rowcount,
            "Задание не найдено",
        )
