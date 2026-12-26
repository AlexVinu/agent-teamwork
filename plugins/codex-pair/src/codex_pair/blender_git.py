"""A self-contained Git commit per requested model. No user checkout, remotes or history."""

import json
import re
import struct
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import blender_process, blender_spec, git_bundle, git_data as data
from .files import CODE, MSG_ID, check

INVALID = "Повреждённая или неожиданная модель Blender"
NAMES = ("model.blend", "model.glb")


@dataclass(frozen=True)
class Bundle:
    task: str
    commit: str
    blend: int
    glb: int
    raw: bytes

    def metadata(self):
        return dict(commit=self.commit, blend=self.blend, glb=self.glb,
                    size=len(self.raw), sha256=data.digest(self.raw))


def sizes(blend, glb):
    check(type(blend) is int and blend > 16 and type(glb) is int and glb >= 32
          and blend + glb <= blender_process.LIMIT, INVALID)


def envelope(value):
    check(isinstance(value, dict) and set(value) == {"blend", "glb", "commit", "size", "sha256"}
          and isinstance(value["commit"], str) and git_bundle.algorithm(value["commit"]) == "sha1"
          and type(value["size"]) is int and 0 < value["size"] <= git_bundle.MAX_BUNDLE
          and isinstance(value["sha256"], str) and CODE.fullmatch(value["sha256"]), INVALID)
    sizes(value["blend"], value["glb"])
    return {"size": value["size"], "sha256": value["sha256"]}


def validate_files(blend, glb):
    """Check framing and reject external GLB resources. Files remain untrusted."""
    check(isinstance(blend, bytes) and isinstance(glb, bytes), INVALID)
    sizes(len(blend), len(glb))
    check(re.match(rb"BLENDER(?:[-_]v[0-9]{3}|17-01v[0-9]{4})", blend), INVALID)
    magic, version, size, length, kind = struct.unpack_from("<4sIIII", glb)
    check(magic == b"glTF" and version == 2 and size == len(glb)
          and kind == 0x4E4F534A and 0 < length <= 512 * 1024
          and length % 4 == 0 and length + 28 <= size, INVALID)
    binary, chunk = struct.unpack_from("<I4s", glb, length + 20)
    check(chunk == b"BIN\0" and binary > 0 and binary % 4 == 0 and binary + length + 28 == size, INVALID)

    def fields(pairs):
        record = blender_spec.unique(pairs)
        check("uri" not in record, INVALID)
        return record

    try:
        doc = json.loads(glb[20:20+length].decode("utf-8"), object_pairs_hook=fields)
        buffer, = doc["buffers"]
        check(doc["asset"]["version"] == "2.0" and not doc.get("images") and not doc.get("animations")
              and isinstance(doc["meshes"], list) and 1 <= len(doc["meshes"]) <= blender_spec.MAX_PARTS
              and type(buffer["byteLength"]) is int and 0 <= binary - buffer["byteLength"] < 4, INVALID)
    except (ValueError, KeyError, TypeError, RecursionError):
        raise ValueError(INVALID) from None
    return blend, glb


def subject(task):
    check(isinstance(task, str) and MSG_ID.fullmatch(task), INVALID)
    return "Teamwork Blender " + task


def create(task, files):
    message = subject(task)
    check(isinstance(files, tuple) and len(files) == 2, INVALID)
    blend, glb = validate_files(*files)
    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        tree = {name: ("100644", body) for name, body in zip(NAMES, files)}
        tip = data.seed(root, tree, message=message)
        raw = git_bundle.create(root, tip)
    return Bundle(task, tip, len(blend), len(glb), raw)


def unpack(root, task, info, raw):
    """Only four objects, two regular paths and a task-specific root commit with a fixed author."""
    message = subject(task)
    header = envelope(info)
    check(isinstance(raw, bytes) and len(raw) == header["size"]
          and data.digest(raw) == header["sha256"], INVALID)
    tip = info["commit"]
    git_bundle.import_objects(root, raw, tip, None, objects=4)
    objects = data.git(root, "cat-file", "--batch-all-objects", "--batch-check", limit=512).splitlines()
    check(len(objects) == 4, INVALID)
    # Recreate the agreed commit from its tree to check its parents, author, timestamps and message.
    tree = data.oid(data.git(root, "rev-parse", tip + "^{tree}"))
    expected = data.oid(data.git(root, "commit-tree", tree, "-m", message, date=data.SNAPSHOT_TIME))
    check(expected == tip, INVALID)
    entries = data.git(root, "ls-tree", "-z", tip, limit=512).split(b"\0")
    check(len(entries) == 3 and not entries[-1], INVALID)
    files = []
    for name, entry in zip(NAMES, entries):
        meta, path = entry.split(b"\t", 1)
        mode, kind, oid = meta.split()
        length = info[name.split(".")[1]]
        check(path == name.encode() and mode == b"100644" and kind == b"blob"
              and oid + b" blob " + str(length).encode() in objects, INVALID)
        files.append(data.git(root, "cat-file", "blob", data.oid(oid), limit=length))
    return validate_files(*files)


def inspect(root, task, info, raw):
    unpack(root, task, info, raw)
    return Bundle(task, info["commit"], info["blend"], info["glb"], raw)


def verify(task, info, raw):
    with tempfile.TemporaryDirectory() as work:
        return inspect(Path(work), task, info, raw)


def checkout(folder, task, info, raw, *, repository):
    """Materialize only the verified tree. Plain exports have no nested Git metadata."""
    folder.mkdir(mode=0o700)
    if repository:
        inspect(folder, task, info, raw)
        data.git(folder, "symbolic-ref", "HEAD", git_bundle.REF)
        (folder / ".git/info").mkdir(exist_ok=True)
        (folder / ".git/info/attributes").write_text("*.blend -text\n*.glb -text\n", encoding="ascii")
        data.git(folder, "read-tree", info["commit"])
        data.git(folder, "checkout-index", "--all")
    else:
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            inspect(root, task, info, raw)
            data.git(root, "read-tree", info["commit"])
            data.git(root, "checkout-index", "--all", "--prefix=" + folder.as_posix() + "/")
