"""Turn an authorized file reply into an ordinary, owner-reviewed Git topic branch."""

import os
import tempfile
import time
from pathlib import Path, PurePosixPath

from . import blender_assets, blender_git, changes, git_data as data, git_tasks as tasks, git_unity
from .files import MAX_FILE, MSG_ID, check, safe_name
from .membership import encode
from .privacy import secret_check

BAD = "Нужен ответ с файлами на ваше задание"
INVALID = "Изменились файлы результата или их назначение. Проверьте заново"
DESTINATION = "Укажите новое имя без расширения в существующей папке репозитория"
OCCUPIED = "Путь уже существует, игнорируется или занят другой задачей"
ATTRIBUTES = "Git преобразует эти файлы. Выберите папку без фильтров и Git LFS"
SUFFIXES = {"model": (".blend", ".glb"), "text": (".txt",)}


def kind(packet):
    """Chat text, prompts, messages and control notifications never become project files."""
    if packet.get("kind") == "answer" and "outcome" not in packet:
        if blender_assets.result(packet):
            return "model"
        if set(packet.get("file", {})) == {"name", "content"}:
            return "text"
    return None


def paths(artifact):
    stem = safe_name(artifact["stem"])
    check(artifact["kind"] in SUFFIXES and "." not in PurePosixPath(stem).name, DESTINATION)
    return data.paths([stem + suffix for suffix in SUFFIXES[artifact["kind"]]])


def receipt(p, key):
    check(isinstance(key, str) and MSG_ID.fullmatch(key), BAD)
    row = p.db.execute(
        "SELECT id,peer,parent FROM q WHERE side='in' AND kind='answer' AND (id=? OR parent=?)",
        (key, key)).fetchone()
    check(row, BAD)
    answer, peer, parent = row
    packet = p.visible(p.read(answer))
    request = p.visible(p.read(parent))
    check(kind(packet) and packet["sender"] == peer and packet["to"] == p.code
          and packet["id"] == answer and packet["parent"] == parent and request["id"] == parent
          and request["sender"] == p.code and request["to"] == peer and request["kind"] == "task"
          and ("blender" in request) == ("blender" in packet)
          and not p.db.execute("SELECT 1 FROM edits WHERE id=?", (parent,)).fetchone(), BAD)
    return packet, request


def validate(p, task):
    """Retain only a receipt. Authorized queue cleanup cannot erase a reviewed Git result."""
    packet, request = receipt(p, task["id"])
    artifact = task["artifact"]
    check(packet["sender"] == task["peer"] and request.get("area") == task.get("area")
          and packet["id"] == artifact["answer"] and kind(packet) == artifact["kind"]
          and artifact["digest"] == data.digest(encode(packet))
          and task["request_digest"] == data.digest(encode(request)), INVALID)


def attributes(root, names, binary):
    fields = ("filter", "working-tree-encoding", "ident", "text", "crlf", "eol", "diff", "merge")
    for option in ((), ("--cached",)):
        result = data.git(root, "check-attr", *option, "-z", *fields, "--", *names).split(b"\0")
        check(len(result) == len(fields) * len(names) * 3 + 1 and not result[-1], ATTRIBUTES)
        for field, value in zip(result[1::3], result[2::3], strict=True):
            if field == b"text" and value == b"auto":
                continue
            if field == b"diff" and not binary:
                check(value == b"unspecified", ATTRIBUTES)
            else:
                check(value in (b"unspecified", b"unset"), ATTRIBUTES)


def check_target(p, task, target, *, undo=False):
    """Check current paths, including untracked files, case aliases and changes since review."""
    artifact = task["artifact"]
    names = paths(artifact)
    check(task["files"] == names and set(names) == artifact["files"].keys(), INVALID)
    remove = bool(task.get("deletes_result")) != undo
    # Require the exact tracked directory. Do not follow a link, junction or nested repository.
    folder = p.root
    tree = target
    for part in PurePosixPath(names[0]).parent.parts:
        matches = [f for f in folder.iterdir() if git_unity.normalized(f.name) == git_unity.normalized(part)]
        check(len(matches) == 1 and matches[0].name == part, DESTINATION)
        folder = matches[0]
        check(not folder.is_symlink() and not getattr(folder, "is_junction", lambda: False)()
              and folder.is_dir() and not (folder / ".git").exists(), DESTINATION)
        entries = data.git(p.root, "ls-tree", "-z", tree).split(b"\0")
        match = [row for row in entries if row and git_unity.normalized(os.fsdecode(row.partition(b"\t")[2]))
                 == git_unity.normalized(part)]
        check(len(match) == 1 and match[0].partition(b"\t")[2] == part.encode()
              and match[0].startswith(b"040000 tree "), DESTINATION)
        tree = data.oid(match[0].split(b"\t", 1)[0].split()[-1])
    leaves = {PurePosixPath(path).name for path in names}
    folded = {git_unity.normalized(name) for name in leaves}
    current = {f.name for f in folder.iterdir() if git_unity.normalized(f.name) in folded}
    tracked = data.git(p.root, "ls-tree", "-z", "--name-only", tree)
    existing = {os.fsdecode(f) for f in tracked.split(b"\0") if git_unity.normalized(os.fsdecode(f)) in folded}
    check(current == existing == (leaves if remove else set()), INVALID if remove else OCCUPIED)
    attributes(p.root, names, artifact["kind"] == "model")
    if remove:
        for name, info in artifact["files"].items():
            # A checkout can expand every LF to CRLF. Only accept the conversion
            # when Git itself would restore the approved text blob exactly.
            if artifact["kind"] == "text":
                original = blobs(p.root, target, artifact, p.key)[name][1]
                raw = data.read_binary(p.root, name, 2 * len(original))
                raw = data.canonical_text(p.root, name, raw, original)
            else:
                raw = data.read_binary(p.root, name, info["bytes"])
            check(data.digest(raw) == info["sha256"], INVALID)
    else:
        check(not data.git(p.root, "ls-files", "-z", "--", *names), OCCUPIED)
        ignored, _ = data.run(p.root, "check-ignore", "--no-index", "--", *names, codes=(0, 1))
        check(not ignored, OCCUPIED)


def blobs(root, tree, artifact, key):
    """Read exactly the approved regular files. Never apply binary data as a text patch."""
    names = paths(artifact)
    rows = data.git(root, "ls-tree", "-z", "--full-tree", tree, "--", *names).split(b"\0")
    check(len(rows) == len(names) + 1 and not rows[-1], INVALID)
    result = {}
    for name, row in zip(names, rows[:-1], strict=True):
        header, _, path = row.partition(b"\t")
        check(path == name.encode() and header.startswith(b"100644 blob "), INVALID)
        size = artifact["files"][name]["bytes"]
        raw = data.git(root, "cat-file", "blob", data.oid(header.split()[-1]), limit=size)
        result[name] = ("100644", raw)
    check(tasks.fingerprints(result) == artifact["files"], INVALID)
    if artifact["kind"] == "model":
        blender_git.validate_files(*(result[name][1] for name in names))
    else:
        data.file_content(names[0], result[names[0]][1], key)
    return result


def changeset(root, base, tree, task, key, *, undo=False):
    artifact = task["artifact"]
    names = paths(artifact)
    remove = bool(task.get("deletes_result")) != undo
    raw = data.git(root, "diff", "--name-status", "-z", "--no-renames", base, tree)
    op = b"D" if remove else b"A"
    check(task["files"] == names and raw == b"".join(op + b"\0" + f.encode() + b"\0" for f in names), INVALID)
    files = blobs(root, base if remove else tree, artifact, key)
    return dict.fromkeys(names) if remove else files


def diff(root, base, tree, task, key, *, undo=False):
    """Use a bounded byte manifest for verified binary pairs. Preserve normal text validation."""
    artifact = (task or {}).get("artifact")
    if artifact and artifact["kind"] == "model":
        op = "D" if bool(task.get("deletes_result")) != undo else "A"
        lines = [f'{op}  {name}  {info["bytes"]} B  SHA-256 {info["sha256"]}\n'
                 for name, info in sorted(artifact["files"].items())]
        return "".join(lines).encode()
    patch = data.git(root, *data.DIFF, base, tree)
    data.validate_patch(patch, key)
    return patch


def reverse(root, target, task, key):
    """Reverse only the verified additions or deletions, with no checkout in scratch."""
    accepted = task["accepted"]
    before, after = accepted["target"], accepted["commit"]
    changeset(root, before, after, task, key)
    check(data.digest(diff(root, before, after, task, key)) == accepted["diff_sha256"], INVALID)
    updates = (blobs(root, before, task["artifact"], key) if task.get("deletes_result")
               else dict.fromkeys(task["files"]))
    return data.write_tree(root, updates, target), 0, [], "git write-tree"


def propose(p, key, stem, *, confirmed=None):
    """No checkout, external history or network. Rebuild the proposal on every approval."""
    from . import git_merge

    with p.transaction():
        tasks.owner(p)
        p.ensure_active()
        packet, request = receipt(p, key)
        peer, parent = packet["sender"], packet["parent"]
        cfg = tasks.rights(p, peer, [], request.get("area"))
        check(not p.get(tasks.PREFIX + parent), "Откройте уже созданную задачу Git")
        base = cfg["base"]
        branch = "teamwork/" + parent
        check(git_merge.clean_target(p, cfg["branch"]) == base, tasks.STALE)
        artifact = dict(kind=kind(packet), stem=stem, answer=packet["id"], digest=data.digest(encode(packet)))
        names = paths(artifact)
        secret_check(stem, key=p.key)
        busy = {git_unity.normalized(path) for path in changes.reservations(p)}
        check(not busy.intersection(map(git_unity.normalized, names)), OCCUPIED)
        if artifact["kind"] == "model":
            info = packet["blender"]
            artifact["commit"] = info["commit"]
            with tempfile.TemporaryDirectory() as work:
                bodies = blender_git.unpack(Path(work), parent, info, blender_assets.contents(p, packet))
        else:
            body = data.file_content(names[0], packet["file"]["content"].encode(), p.key)
            check(body and len(body) <= MAX_FILE, BAD)
            bodies = (body,)
        files = {path: ("100644", raw) for path, raw in zip(names, bodies, strict=True)}
        artifact["files"] = tasks.fingerprints(files)
        when = int(time.time()) if confirmed is None else confirmed.get("created")
        check(type(when) is int and when > 0, INVALID)
        task = dict(id=parent, project=str(p.root), profile=p.code, revision=p.doc["revision"],
                    epoch=p.grant_epoch(), agent=p.team[peer]["name"], peer=peer, area=request.get("area"),
                    source=cfg["branch"], branch=branch, base=base, files=names, created=when,
                    scope="result", delivery="local", state="review", artifact=artifact,
                    request_digest=data.digest(encode(request)), original={}, changes=artifact["files"])
        check_target(p, task, base)

        def build(root):
            tree = data.write_tree(root, files, base)
            tip = data.oid(data.git(root, "commit-tree", tree, "-p", base, "-m", "Teamwork " + parent, date=when))
            return tree, tip

        with tempfile.TemporaryDirectory() as work:
            folder = Path(work).resolve(strict=True)
            git_merge.isolated(p.root, folder)
            tree, tip = build(folder)
            changeset(folder, base, tree, task, p.key)
            view = diff(folder, base, tree, task, p.key)
        task.update(result=tip, patch_sha256=data.digest(view))
        check(tasks.ref_tip(p.root, branch) in (None, tip), OCCUPIED)
        plan = dict(task, diff=view.decode(), tree=tree, mode=cfg["mode"], repository=cfg.get("repo"))
        if confirmed is None:
            return plan
        check(confirmed == plan, INVALID)
        tasks.basis(p, task)
        check_target(p, task, base)
        check(build(p.root) == (tree, tip), INVALID)
        tasks.create_branch(p.root, branch, tip, verify={cfg["branch"]: base})
        tasks.save(p, task)
        return task
