"""Read verified owner edits and combine disjoint snapshots without checking out code."""

import secrets
import tempfile
from pathlib import Path

from .changes import git, snapshot
from .files import MSG_ID, check


def verified(p, key, cfg):
    check(p.code == p.doc.get("owner"), "Только владелец")
    check(isinstance(key, str) and MSG_ID.fullmatch(key), "Неверный ID")
    row = p.db.execute(
        """
        SELECT e.path,e.base,r.sha FROM edits e JOIN results r ON e.id=r.id
        WHERE e.id=? AND e.state IN ('committed','pr_error','published')
    """,
        (key,),
    ).fetchone()
    check(row, "Нет активной проверяемой правки")
    path, base, sha = row
    check(
        cfg.get("mode") in ("commit", "pr") and cfg.get("base") == base,
        "Сменился эталон",
    )
    job = p.read(key)
    p.authorize(p.code, job["to"], job)
    before, mode = snapshot(p, cfg, path)
    check(
        job["file"]["name"] == path and job["file"]["content"].encode() == before,
        "Изменился исходник",
    )
    ref = "refs/heads/teamwork/" + key
    check(
        git(p, "rev-parse", "--verify", ref).decode().strip() == sha,
        "Ветка правки изменилась",
    )
    check(
        git(p, "rev-list", "--parents", "-n", "1", sha).decode().split() == [sha, base],
        "Другой родитель",
    )
    check(
        git(
            p,
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "--name-only",
            "-z",
            base,
            sha,
        )
        == path.encode() + b"\x00",
        "В правке лишние пути",
    )
    blob = git(p, "rev-parse", "--verify", sha + ":" + path).decode().strip()
    return path, mode, blob, sha


def inspect_edit(p, key):
    with p.db:
        p.db.execute("BEGIN")
        cfg = p.get("git", {})
        path, _, _, sha = verified(p, key, cfg)
        diff = git(
            p,
            "diff",
            "--no-color",
            "--no-ext-diff",
            "--no-textconv",
            cfg["base"],
            sha,
            "--",
            path,
        )
        return {"path": path, "base": cfg["base"], "commit": sha, "diff": diff.decode()}


def assemble(p, keys):
    check(
        isinstance(keys, list) and 2 <= len(keys) <= 20 and len(set(keys)) == len(keys),
        "Выберите от 2 до 20 разных правок",
    )
    with p.db, tempfile.TemporaryDirectory() as folder:
        p.db.execute("BEGIN IMMEDIATE")
        cfg = p.get("git", {})
        parts = [verified(p, key, cfg) for key in keys]
        paths = [part[0] for part in parts]
        check(len(set(paths)) == len(paths), "Повторяющийся файл")
        base = cfg["base"]
        index = Path(folder) / "index"
        git(p, "read-tree", base, index=index)
        for path, mode, blob, _ in parts:
            git(p, "update-index", "--cacheinfo", mode, blob, path, index=index)
        git(p, "diff", "--cached", "--check", base, index=index)
        tree = git(p, "write-tree", index=index).decode().strip()
        message = "Teamwork: combine verified edits\n\n" + "\n".join(
            part[3] for part in parts
        )
        sha = git(p, "commit-tree", tree, "-p", base, "-m", message).decode().strip()
        for path in paths:
            snapshot(p, cfg, path)
        branch = "teamwork/bundle-" + secrets.token_hex(8)
        git(p, "update-ref", "refs/heads/" + branch, sha, "")
        return {"branch": branch, "commit": sha, "base": base, "files": paths}
