"""Owner-scoped Unity scripts. New metadata stays local until a branch is reviewed."""

import os
import re
import unicodedata
from pathlib import PurePosixPath

from . import git_data as data, synchronization
from .files import check, read_file

BAD = "Укажите новый скрипт .cs в существующей папке Assets проекта Unity"
EXISTS = "Скрипт или его .meta уже существует, игнорируется или занят"
INVALID = "У задачи создания должен быть один новый скрипт и его .meta"


def paths(name):
    data.paths([name])
    path = PurePosixPath(name)
    check(name.startswith("Assets/") and path.suffix == ".cs" and path.stem.isidentifier(), BAD)
    return data.paths([name, name + ".meta"])


def normalized(name):
    return unicodedata.normalize("NFC", name).casefold()


def available(root, base, name):
    """Require the exact project, tracked parent and two absent, non-ignored paths."""
    names = paths(name)
    parent = PurePosixPath(name).parent.as_posix()
    marker = "ProjectSettings/ProjectVersion.txt"
    info = data.git(root, "ls-tree", "-z", "--full-tree", base, "--", marker, parent, parent + ".meta")
    entries = {}
    for row in info.split(b"\0"):
        if row:
            meta, _, key = row.partition(b"\t")
            entries[key.decode()] = meta.split()[1]
    check(entries.get(marker) == b"blob" and entries.get(parent) in (None, b"tree"), BAD)
    if parent not in entries and parent != "Assets":
        # Git cannot track an empty directory. Unity records it in the parent .meta.
        check(entries.get(parent + ".meta") == b"blob", BAD)
        raw = data.git(root, "cat-file", "blob", base + ":" + parent + ".meta", limit=data.MAX_FILE)
        check(re.search(rb"(?m)^folderAsset: yes\r?$", raw), BAD)
        data.unchanged_identity(parent + ".meta", raw, raw)
    check(read_file(root, marker).startswith("m_EditorVersion:"), BAD)
    folder = root
    for component in parent.split("/"):
        matches = [f for f in folder.iterdir() if normalized(f.name) == normalized(component)]
        check(len(matches) == 1 and matches[0].name == component, BAD)
        folder = matches[0]
        check(not folder.is_symlink() and not getattr(folder, "is_junction", lambda: False)()
              and folder.is_dir(), BAD)
    leaves = {normalized(PurePosixPath(path).name) for path in names}
    check(not any(normalized(path.name) in leaves for path in folder.iterdir()), EXISTS)
    if parent in entries:
        tracked = data.git(root, "ls-tree", "-z", "--name-only", base + ":" + parent)
        check(not any(normalized(os.fsdecode(f)) in leaves for f in tracked.split(b"\0")), EXISTS)
    check(not data.git(root, "ls-files", "-z", "--", *names), EXISTS)
    ignored, _ = data.run(root, "check-ignore", "--no-index", "--", *names, codes=(0, 1))
    check(not ignored, EXISTS)


def metadata(guid):
    check(re.fullmatch("[0-9a-f]{32}", guid), INVALID)
    return f"fileFormatVersion: 2\nguid: {guid}\n".encode()


def reverse(folder, target, accepted, key):
    """Undo the exact recorded pair in a disposable index, even for large binary projects."""
    patch = data.git(folder, *data.DIFF, accepted["target"], accepted["commit"])
    data.validate_patch(patch, key)
    check(data.digest(patch) == accepted["diff_sha256"], INVALID)
    data.git(folder, "read-tree", target)
    data.git(folder, "apply", "--cached", "--reverse", "--whitespace=nowarn", "-", data=patch)
    return data.oid(data.git(folder, "write-tree")), 0, [], "git apply --cached --reverse"


def create(task, text, key):
    """Only the requested C# body comes from the agent. Context is always read-only."""
    answer = synchronization.decode(text.encode())
    name = task["new_script"]
    check(set(answer) == {"files"} and isinstance(answer["files"], dict)
          and set(answer["files"]) == {name}, INVALID)
    body = answer["files"][name]
    check(isinstance(body, str) and body.strip(), INVALID)
    raw = data.file_content(name, data.script_text(name, b"", body.encode()), key)
    data.unchanged_identity(name, b"", raw)
    return {name: ("100644", raw), name + ".meta": ("100644", metadata(task["guid"]))}


def changes(root, base, tree, task, key, *, undo=False):
    """For either direction, require the exact pair and the original script bytes."""
    name = task["new_script"]
    names = paths(name)
    remove = bool(task.get("deletes_script")) != undo
    raw = data.git(root, "diff", "--name-status", "-z", "--no-renames", base, tree)
    op = b"D" if remove else b"A"
    check(raw == b"".join(op + b"\0" + f.encode() + b"\0" for f in names), INVALID)
    files = data.blobs(root, base if remove else tree, names, key)
    check(all(mode == "100644" for mode, _ in files.values())
          and files[name + ".meta"][1] == metadata(task["guid"])
          and data.digest(files[name][1]) == task["script_sha256"], INVALID)
    return dict.fromkeys(names) if remove else files


def check_target(p, task, target, *, undo=False):
    name = task["new_script"]
    if bool(task.get("deletes_script")) != undo:
        files = data.blobs(p.root, target, paths(name), p.key)
        check(all(data.canonical_text(p.root, path, read_file(p.root, path).encode(), raw) == raw
                  for path, (_, raw) in files.items())
              and files[name + ".meta"][1] == metadata(task["guid"])
              and data.digest(files[name][1]) == task["script_sha256"], INVALID)
    else:
        available(p.root, target, name)
