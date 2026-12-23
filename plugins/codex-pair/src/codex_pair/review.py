"""Read verified owner edits and combine disjoint snapshots without checking out code."""

import re
import secrets
import tempfile
from pathlib import Path

from .changes import current, edit_result, git, snapshot
from .files import MSG_ID, check
from .governance import own_resources
from .privacy import secret_check


def verified(p, key, cfg):
    check(own_resources(p.doc, p.code), "Только владелец")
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
    original, content = edit_result(p, key, path)
    before, mode = snapshot(p, cfg, path)
    check(original == before, "Изменился исходник")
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
    blob = git(p, "hash-object", "--stdin", data=content.encode()).decode().strip()
    check(
        git(p, "ls-tree", "-z", sha, "--", path)
        == f"{mode} blob {blob}\t{path}\0".encode(),
        "Коммит не соответствует ответу",
    )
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
        secret_check(diff.decode(), key=p.key)
        return {"path": path, "base": cfg["base"], "commit": sha, "diff": diff.decode()}


def assembly_plan(p, keys, branch=None):
    check(
        isinstance(keys, list)
        and 2 <= len(keys) <= 20
        and all(isinstance(key, str) and MSG_ID.fullmatch(key) for key in keys)
        and len(set(keys)) == len(keys),
        "Выберите от 2 до 20 разных правок",
    )
    if branch is None:
        branch = "teamwork/bundle-" + secrets.token_hex(8)
    check(
        isinstance(branch, str)
        and re.fullmatch(r"teamwork/bundle-[a-f0-9]{16}", branch),
        "Недопустимая ветка сборки",
    )
    with p.transaction():
        cfg = p.get("git", {})
        parts = []
        for key in keys:
            path, mode, blob, sha = verified(p, key, cfg)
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
            ).decode()
            secret_check(diff, key=p.key)
            parts.append(
                {
                    "id": key,
                    "path": path,
                    "mode": mode,
                    "blob": blob,
                    "commit": sha,
                    "diff": diff,
                }
            )
        check(len({part["path"] for part in parts}) == len(parts), "Повторяющийся файл")
        return {
            "project": str(p.root),
            "profile": p.code,
            "revision": p.doc["revision"],
            "epoch": p.grant_epoch(),
            "base": cfg["base"],
            "source": cfg["branch"],
            "branch": branch,
            "edits": parts,
        }


def assemble(p, keys, *, confirmed=None):
    with p.transaction(), tempfile.TemporaryDirectory() as folder:
        plan = assembly_plan(
            p, keys, None if confirmed is None else confirmed.get("branch")
        )
        check(confirmed is None or plan == confirmed, "Изменились параметры сборки")
        cfg = p.get("git", {})
        parts = plan["edits"]
        paths = [part["path"] for part in parts]
        base = plan["base"]
        index = Path(folder) / "index"
        git(p, "read-tree", base, index=index)
        for part in parts:
            git(
                p,
                "update-index",
                "--cacheinfo",
                part["mode"],
                part["blob"],
                part["path"],
                index=index,
            )
        git(p, "diff", "--cached", "--check", base, index=index)
        tree = git(p, "write-tree", index=index).decode().strip()
        message = "Teamwork: combine verified edits\n\n" + "\n".join(
            part["commit"] for part in parts
        )
        sha = git(p, "commit-tree", tree, "-p", base, "-m", message).decode().strip()
        for path in paths:
            snapshot(p, cfg, path)
        branch = plan["branch"]
        # One Git transaction verifies the source and all reviewed branch tips.
        refs = [
            (plan["source"], base),
            *(("teamwork/" + part["id"], part["commit"]) for part in parts),
        ]
        commands = "".join(
            f"verify refs/heads/{ref} {commit}\n" for ref, commit in refs
        )
        commands += f"create refs/heads/{branch} {sha}\n"
        git(p, "update-ref", "--stdin", data=commands.encode())
        return {"branch": branch, "commit": sha, "base": base, "files": paths}


def worktree_plan(p, key, destination):
    target = destination.parent.resolve(strict=True) / destination.name
    check(
        target.name not in ("", ".", "..")
        and not target.exists()
        and not target.is_symlink()
        and not target.is_relative_to(p.root)
        and not target.is_relative_to(p.state),
        "Нужен новый каталог вне проекта и профиля",
    )
    with p.transaction():
        cfg = p.get("git", {})
        path, _, _, sha = verified(p, key, cfg)
        return {
            "project": str(p.root),
            "profile": p.code,
            "epoch": p.grant_epoch(),
            "revision": p.doc["revision"],
            "directory": str(target),
            "id": key,
            "path": path,
            "base": cfg["base"],
            "source": cfg["branch"],
            "commit": sha,
        }


def worktree(p, key, destination, *, confirmed=None):
    """Check out the verified commit locally without moving the owner's branch."""
    with p.transaction():
        plan = worktree_plan(p, key, destination)
        check(
            confirmed is None or plan == confirmed, "Изменились параметры рабочей копии"
        )
        git(p, "worktree", "add", "--detach", plan["directory"], plan["commit"])
    return {"directory": plan["directory"], "commit": plan["commit"]}


def rollback_plan(p, key, branch=None):
    check(isinstance(key, str) and MSG_ID.fullmatch(key), "Неверный ID")
    if branch is None:
        branch = "teamwork/undo-" + secrets.token_hex(8)
    check(
        isinstance(branch, str) and re.fullmatch(r"teamwork/undo-[a-f0-9]{16}", branch),
        "Недопустимая ветка отката",
    )
    with p.transaction():
        cfg = p.get("git", {})
        head = current(p)
        check(
            cfg.get("mode") in ("commit", "pr") and cfg["branch"] == head["branch"],
            "Нужна ветка владельца с включённым Git",
        )
        row = p.db.execute(
            "SELECT path,base,sha FROM edits JOIN results USING(id) WHERE id=?", (key,)
        ).fetchone()
        check(row, "Нет сохранённого результата")
        path, base, result = row
        before, content = edit_result(p, key, path)
        after, mode = snapshot(p, {**cfg, **head}, path)
        check(
            git(p, "rev-list", "--parents", "-n", "1", result).decode().split()
            == [result, base]
            and git(p, "show", base + ":" + path) == before
            and after == content.encode()
            and git(p, "ls-tree", "-z", base, "--", path).startswith(
                mode.encode() + b" blob "
            ),
            "Файл не соответствует заданию",
        )
        git(p, "merge-base", "--is-ancestor", result, head["base"])
        check(
            git(p, "ls-tree", "-z", result, "--", path)
            == git(p, "ls-tree", "-z", head["base"], "--", path),
            "Файл изменился после слияния",
        )
        diff = git(
            p,
            "diff",
            "--no-color",
            "--no-ext-diff",
            "--no-textconv",
            head["base"],
            base,
            "--",
            path,
        ).decode()
        secret_check(diff, key=p.key)
        return {
            "project": str(p.root),
            "profile": p.code,
            "revision": p.doc["revision"],
            "epoch": p.grant_epoch(),
            "id": key,
            "path": path,
            "base": head["base"],
            "source": head["branch"],
            "original": base,
            "revert": result,
            "branch": branch,
            "diff": diff,
        }


def rollback(p, key, *, confirmed=None):
    """Propose an inverse change only if the merged file is still identical."""
    with p.transaction(), tempfile.TemporaryDirectory() as folder:
        plan = rollback_plan(
            p, key, None if confirmed is None else confirmed.get("branch")
        )
        check(confirmed is None or plan == confirmed, "Изменились параметры отката")
        path, base, branch = plan["path"], plan["base"], plan["branch"]
        index = Path(folder) / "index"
        git(p, "read-tree", base, index=index)
        original = git(p, "ls-tree", "-z", plan["original"], "--", path)
        git(p, "update-index", "-z", "--index-info", data=original, index=index)
        tree = git(p, "write-tree", index=index).decode().strip()
        sha = (
            git(p, "commit-tree", tree, "-p", base, "-m", "Undo Teamwork " + key)
            .decode()
            .strip()
        )
        check(
            current(p) == {"base": base, "branch": plan["source"]}, "Ветка изменилась"
        )
        commands = f"verify refs/heads/{plan['source']} {base}\ncreate refs/heads/{branch} {sha}\n"
        git(p, "update-ref", "--stdin", data=commands.encode())
        return {"branch": branch, "commit": sha, "file": path}
