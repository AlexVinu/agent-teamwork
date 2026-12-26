"""Small, explicitly approved full histories. Verify in independent repositories only."""

import io
import tempfile
from pathlib import Path

from . import git_data as data, git_merge
from .files import check, safe_name
from .privacy import secret_check

REF = "refs/heads/teamwork/share"
MAX_BUNDLE = 8 * 1024 * 1024
MAX_OBJECTS = 4096
MAX_BYTES = 16 * 1024 * 1024
MAX_ITEM = 1024 * 1024
MAX_COMMITS = 128
LIMIT = "История превышает лимит. Используйте ограниченный снимок"


def history_path(name, key):
    # Allow common repository metadata, never Git internals or private dotfiles.
    parts = name.split("/")
    public = {".gitignore", ".gitattributes", ".editorconfig", ".github"}
    safe_name("/".join(part[1:] if part in public else part for part in parts))
    check(not any(part.casefold() == ".git" for part in parts), "Служебный путь Git")
    secret_check(name, key=key)
    return name


def trees(root, commits, key, *, restricted=()):
    names = set()
    remaining = MAX_BYTES
    for commit in commits:
        listing = data.git(root, "ls-tree", "-r", "-z", "--full-tree", commit, limit=remaining)
        remaining -= len(listing)
        seen = set()
        for entry in listing.split(b"\0"):
            if not entry:
                continue
            meta, name = entry.split(b"\t", 1)
            check(meta.startswith((b"100644 blob ", b"100755 blob ")),
                  "История содержит ссылку или подмодуль")
            path = history_path(name.decode(), key)
            check(path.casefold() not in seen and path.casefold() not in restricted,
                  "Конфликт имён или персональный запрет в истории")
            seen.add(path.casefold())
            names.add(path)
            check(len(names) <= MAX_OBJECTS, LIMIT)
    return sorted(names)


def inspect(root, tip, key, *, restricted=(), exact=False):
    """Check all reachable content, including deleted paths and commit metadata."""
    commits = data.git(root, "rev-list", "--max-count=" + str(MAX_COMMITS + 1), tip).decode().split()
    check(0 < len(commits) <= MAX_COMMITS, LIMIT)
    oids = data.git(root, "rev-list", "--objects", "--no-object-names", tip).splitlines()
    check(len(oids) <= MAX_OBJECTS, LIMIT)
    if exact:
        known = data.git(root, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)")
        check(set(known.splitlines()) == set(oids), "Получены объекты вне выбранной истории")
    request = b"\n".join(oids) + b"\n"
    descriptions = data.git(root, "cat-file", "--batch-check", data=request).splitlines()
    check(len(descriptions) == len(oids), "Неполная история")
    total = 0
    read = []
    for expected, line in zip(oids, descriptions):
        oid, kind, size = line.split()
        check(oid == expected and kind in (b"blob", b"tree", b"commit"), "Лишний объект Git")
        total += int(size)
        check(0 <= int(size) <= MAX_ITEM and total <= MAX_BYTES, LIMIT)
        if kind != b"tree":
            read.append((oid, kind, int(size)))
    listing = trees(root, commits, key, restricted=restricted)
    request = b"".join(oid + b"\n" for oid, _, _ in read)
    contents = io.BytesIO(data.git(root, "cat-file", "--batch", data=request, limit=MAX_BYTES + data.MAX_WIRE))
    metadata = {}
    for oid, kind, size in read:
        check(contents.readline().split() == [oid, kind, str(size).encode()], "Содержимое объекта изменилось")
        raw = contents.read(size)
        check(len(raw) == size and b"\0" not in raw and contents.read(1) == b"\n",
              "Обмен с историей поддерживает только текст")
        text = raw.decode("utf-8")
        secret_check(text, key=key)
        if kind == b"commit":
            # Include authors, dates, signatures, all trailers and messages in the local review.
            metadata[oid.decode()] = text
    check(not contents.read(1) and metadata.keys() == set(commits), "Неполное описание истории")
    return {"paths": listing, "commits": metadata, "objects": len(oids), "unpacked": total}


def algorithm(tip):
    check(isinstance(tip, str) and data.OID.fullmatch(tip), "Неверная вершина пакета")
    return "sha1" if len(tip) == 40 else "sha256"


def create(root, tip, *, base=None):
    """Present exactly one approved ref, without changing any local ref or remote."""
    algorithm(tip)
    if base:
        check(algorithm(base) == algorithm(tip) and base != tip, "Проверьте общую базу")
        data.git(root, "merge-base", "--is-ancestor", base, tip)
    with tempfile.TemporaryDirectory() as work:
        scratch = Path(work)
        git_merge.isolated(root, scratch)
        data.git(scratch, "update-ref", REF, tip, "")
        revisions = [REF, "^" + base] if base else [REF]
        return data.git(scratch, "-c", "pack.threads=1", "-c", "pack.window=0", "-c",
                        "pack.useBitmaps=false", "bundle", "create", "-q", "--version=3", "-",
                        *revisions, limit=MAX_BUNDLE)


def validate_header(raw, tip, base, key, *, objects=None):
    """Allow the negotiated object format and ref only. Git validates the pack itself."""
    check(isinstance(raw, bytes) and 0 < len(raw) <= MAX_BUNDLE, LIMIT)
    header, separator, pack = raw.partition(b"\n\n")
    check(separator and len(header) <= 64 * 1024 and len(pack) > 12 and pack[:4] == b"PACK"
          and 0 < int.from_bytes(pack[8:12], "big") <= MAX_OBJECTS, "Неверная упаковка Git")
    check(objects is None or int.from_bytes(pack[8:12], "big") == objects, "Лишний объект Git")
    first = ["# v3 git bundle", "@object-format=" + algorithm(tip)]
    lines = header.decode("utf-8").split("\n")
    check(len(lines) >= 3 and lines[:2] == first and lines[-1] == f"{tip} {REF}",
          "Нужна единственная согласованная ветка пакета")
    prerequisites = lines[2:-1]
    check(bool(prerequisites) == bool(base) and len(prerequisites) <= MAX_COMMITS,
          "Пакет требует другую общую базу")
    for line in prerequisites:
        oid = line.split(" ", 1)[0]
        check(oid.startswith("-") and algorithm(oid[1:]) == algorithm(base),
              "Недопустимое условие пакета")
        secret_check(line, key=key)


def import_objects(root, raw, tip, key, *, base=None, objects=None):
    """Fetch into scratch only. Callers must still validate their exact content policy."""
    validate_header(raw, tip, base, key, objects=objects)
    if base is None:
        check(not any(root.iterdir()), "Нужен новый пустой каталог")
        data.git(root, "init", "-q", "--template=", "--object-format=" + algorithm(tip), "-b", "unborn")
    else:
        check(algorithm(base) == algorithm(tip), "Другой формат репозитория")
        data.git(root, "cat-file", "-e", base + "^{commit}")
    with tempfile.TemporaryDirectory() as work:
        path = Path(work) / "in.bundle"
        path.write_bytes(raw)
        heads = data.git(root, "bundle", "list-heads", str(path))
        check(heads == f"{tip} {REF}\n".encode(), "Состав пакета изменился")
        data.git(root, "bundle", "verify", str(path))
        # Never pass a peer-provided path, URL, refspec or option to fetch.
        data.git(root, "-c", "fetch.fsckObjects=true", "-c", "fetch.unpackLimit=1",
                 "-c", "pack.threads=1", "-c", "core.deltaBaseCacheLimit=8m",
                 "fetch", "--no-tags", "--no-write-fetch-head", "--no-auto-maintenance",
                 "--no-recurse-submodules", "--", str(path), REF + ":" + REF, local_fetch=True)
    check(data.oid(data.git(root, "rev-parse", "--verify", REF + "^{commit}")) == tip,
          "Получена другая ветка")
    if base:
        data.git(root, "merge-base", "--is-ancestor", base, tip)
    data.git(root, "fsck", "--strict", "--no-progress", "--no-dangling", "--no-reflogs")


def fetch(root, raw, tip, key, *, base=None, restricted=()):
    """The root is a private disposable repository, never the owner's object store."""
    import_objects(root, raw, tip, key, base=base)
    return inspect(root, tip, key, restricted=restricted, exact=True)
