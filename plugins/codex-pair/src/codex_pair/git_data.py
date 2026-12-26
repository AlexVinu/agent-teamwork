"""Local Git primitives for selected text snapshots and reviewed task branches."""

import hashlib
import io
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unicodedata
from pathlib import Path

from . import git_process
from .account import child_env
from .files import MAX_FILE, MAX_WIRE, check, posix_file, read_file, safe_name, windows_file
from .privacy import secret_check

OID = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
DIFF = (
    "diff", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames",
    "--binary", "--full-index", "--src-prefix=a/", "--dst-prefix=b/",
    "--diff-algorithm=myers", "--no-indent-heuristic", "--unified=3",
)
MODES = ("100644", "100755")
SNAPSHOT_TIME = 946684800


def digest(data):
    return hashlib.sha256(data).hexdigest()


def oid(raw):
    value = raw.decode("ascii").strip()
    check(OID.fullmatch(value), "Неверный идентификатор Git")
    return value


def github_env():
    return dict(GH_HOST="github.com", GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1",
                GH_NO_EXTENSION_UPDATE_NOTIFIER="1", GH_PAGER="cat", GH_NO_TTY="1")


NATIVE_HELPERS = ("osxkeychain", "manager", "libsecret")


def native_helper(root):
    """Choose only a known Git credential helper. Never run a project-defined helper or askpass."""
    directory = Path(os.fsdecode(git(root, "--exec-path").strip()))
    check(directory.is_absolute(), "Не найдены системные команды Git")
    names = ("osxkeychain",) if sys.platform == "darwin" else (
        ("manager",) if os.name == "nt" else ("libsecret", "manager")
    )
    for name in names:
        executable = "git-credential-" + name
        if shutil.which(executable, path=str(directory)) or shutil.which(executable):
            return name
    raise ValueError("Для отправки ветки через Git нужен системный помощник входа в GitHub")


def github_transport(args, backend=True):
    """Only explicit GitHub commands in disposable repositories may contact the service."""
    check(args[0] in ("fetch", "ls-remote", "push") and args.count("--") == 1, "Команда GitHub")
    destination = args.index("--") + 1
    check(destination < len(args)
          and re.fullmatch(r"https://github\.com/[A-Za-z0-9_-]+/[A-Za-z0-9_][A-Za-z0-9_.-]*\.git",
                           args[destination])
          and all("://" not in arg for i, arg in enumerate(args) if i != destination),
          "Проверьте адрес GitHub")
    if backend is True:
        helper = shutil.which("gh")
        check(helper, "Нужен авторизованный GitHub CLI")
        # Git appends get/store/erase itself. No project values enter this helper command.
        command = "!" + shlex.quote(Path(helper).absolute().as_posix()) + " auth git-credential"
    else:
        check(backend in NATIVE_HELPERS, "Проверьте системный помощник входа в GitHub")
        command = backend
    return [
        "-c", "credential.helper=", "-c", "credential.helper=" + command,
        "-c", "http.followRedirects=false", "-c", "fetch.fsckObjects=true",
        "-c", "fetch.negotiationAlgorithm=noop",
    ]


def run(root, *args, data=b"", index=None, date=None, codes=(0,), limit=MAX_WIRE,
        local_fetch=False, github=False):
    """No network by default. Local bundle imports and GitHub use separate transports."""
    executable = shutil.which("git")
    check(executable, "Установите Git для работы с кодом. Обмен текстом остаётся доступен.")
    env = child_env()
    env.pop("CODEX_HOME", None)
    env.update(
        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1",
        GIT_LITERAL_PATHSPECS="1", GIT_OPTIONAL_LOCKS="0", GIT_ALLOW_PROTOCOL="file" if local_fetch else "",
        GIT_AUTHOR_NAME="Agent Teamwork", GIT_AUTHOR_EMAIL="teamwork@localhost",
        GIT_COMMITTER_NAME="Agent Teamwork", GIT_COMMITTER_EMAIL="teamwork@localhost",
        LC_ALL="C",
    )
    if args[0] == "check-ignore":
        # This command only accepts literal filenames and rejects pathspec magic.
        env.pop("GIT_LITERAL_PATHSPECS")
    if date is not None:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = f"@{int(date)} +0000"
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    transport = []
    if github:
        check(not local_fetch, "Нельзя совмещать локальную передачу и GitHub")
        transport = github_transport(args, github)
        env.update(github_env(), GIT_ALLOW_PROTOCOL="https", GCM_INTERACTIVE="never")
    command = [
        executable, "--no-pager", "-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false",
        "-c", "core.attributesFile=" + os.devnull, "-c", "core.whitespace=cr-at-eol", "-c", "core.quotePath=false",
        "-c", "submodule.recurse=false", "-c", "gc.auto=0", "-c", "maintenance.auto=false",
        "-c", "commit.gpgSign=false", "-c", "protocol.allow=never", *transport, *args,
    ]
    with tempfile.TemporaryFile() as buffer:
        try:
            proc = git_process.run(command, input=data, stdout=buffer, cwd=root, env=env)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError("Не удалось выполнить Git") from exc
        check(proc.returncode in codes, "Ошибка Git · " + args[0])
        check(os.fstat(buffer.fileno()).st_size <= limit, "Результат Git превышает лимит")
        buffer.seek(0)
        return buffer.read(), proc.returncode


def git(root, *args, **kwargs):
    return run(root, *args, **kwargs)[0]


def check_repository(root):
    """Require a local reference repository. Do not execute custom checkout or merge drivers."""
    marker = root / ".git"
    check(marker.is_dir() and not marker.is_symlink() and not getattr(marker, "is_junction", lambda: False)(),
          "Выберите основной локальный репозиторий")
    names = git(root, "config", "--local", "--no-includes", "--null", "--name-only", "--list")
    forbidden = (b"include.", b"includeif.", b"filter.", b"merge.", b"diff.", b"submodule.",
                 b"core.worktree", b"extensions.worktreeconfig", b"core.sparsecheckout",
                 b"extensions.partialclone", b"core.alternaterefscommand")
    check(not any(name.lower().startswith(forbidden) or name.lower().endswith(b".mergeoptions")
                  for name in names.split(b"\0")),
          "Проверьте локальные фильтры, внешние программы и настройки репозитория")
    for path in ("objects/info/alternates", "info/grafts", "shallow"):
        check(not (marker / path).exists(), "Нужна полная самостоятельная история Git")


def paths(values):
    check(isinstance(values, list) and 1 <= len(values) <= 20, "Выберите от 1 до 20 файлов")
    for name in values:
        safe_name(name)
        check(re.fullmatch(r"[\w][\w ./()\-]*", name) and all(not part.startswith(" ") for part in name.split("/")),
              "Неподдерживаемый путь Git")
    check(len({unicodedata.normalize("NFC", name).casefold() for name in values}) == len(values),
          "Пути повторяются")
    return sorted(values)


def file_content(name, data, key, *, syntax=False):
    """Text only. Parse supported formats without executing project code."""
    check(len(data) <= MAX_FILE and b"\0" not in data, "Нужен текстовый файл до 64 КиБ")
    try:
        text = data.decode("utf-8")
    except UnicodeError:
        raise ValueError("Нужен текст в UTF-8") from None
    secret_check(name, key=key)
    secret_check(text, key=key)
    if syntax:
        try:
            if name.endswith(".py"):
                compile(text, name, "exec", dont_inherit=True)
            elif name.endswith(".json"):
                json.loads(text)
        except (SyntaxError, ValueError, RecursionError):
            raise ValueError("Ошибка синтаксиса изменения") from None
    return data


def unchanged_identity(name, before, after):
    """Keep Unity references and LFS assets out of text-only substitutions."""
    for contents in (before, after):
        check(not contents.startswith(b"version https://git-lfs.github.com/spec/"),
              "Объект Git LFS нельзя изменять как обычный текст")
    if name.startswith(("Assets/", "Packages/")) and name.casefold().endswith(".meta"):
        def guid(raw):
            ids = re.findall(rb"(?m)^guid:[ \t]*([a-fA-F0-9]{32})[ \t]*\r?$", raw)
            check(len(ids) == 1 and len(re.findall(rb"(?m)^guid[ \t]*:", raw)) == 1,
                  "Проверьте GUID файла Unity .meta")
            return ids[0]

        check(guid(before) == guid(after), "Нельзя менять GUID существующего ресурса Unity")


def blobs(root, version, names, key, *, syntax=False):
    """Ask Git for all selected modes and sizes before reading any blob."""
    names = paths(names)
    check(isinstance(version, str) and OID.fullmatch(version), "Неверная версия Git")
    invalid = "Изменился тип или путь файла"
    listing = git(root, "ls-tree", "-lz", "--full-tree", version, "--", *names)
    entries = {}
    for row in listing.split(b"\0"):
        if not row:
            continue
        meta, _, raw_name = row.partition(b"\t")
        name = raw_name.decode()
        fields = meta.split()
        check(name in names and name not in entries and len(fields) == 4, invalid)
        mode, kind, object_id, size = fields
        check(mode.decode() in MODES and kind == b"blob" and len(oid(object_id)) == len(version), invalid)
        check(size.isdigit() and int(size) <= MAX_FILE, "Нужен текстовый файл до 64 КиБ")
        entries[name] = (mode.decode(), object_id, int(size))
    check(entries.keys() == set(names), invalid)
    request = b"".join(entries[name][1] + b"\n" for name in names)
    limit = sum(size + 100 for _, _, size in entries.values())
    batch = io.BytesIO(git(root, "cat-file", "--batch", data=request, limit=limit))
    result = {}
    for name in names:
        mode, expected, size = entries[name]
        check(batch.readline().split() == [expected, b"blob", str(size).encode()], invalid)
        raw = batch.read(size)
        check(len(raw) == size and batch.read(1) == b"\n", invalid)
        result[name] = (mode, file_content(name, raw, key, syntax=syntax))
    check(not batch.read(1), invalid)
    return result


def write_tree(root, files, parent=None):
    """Build a tree without modifying the checkout or its index."""
    with tempfile.TemporaryDirectory() as work:
        index = Path(work) / "index"
        if parent:
            git(root, "read-tree", parent, index=index)
        else:
            git(root, "read-tree", "--empty", index=index)
        entries = bytearray()
        for name in sorted(files):
            if files[name] is None:
                check(parent and OID.fullmatch(parent), "Для удаления нужна база Git")
                entries.extend(f"0 {'0' * len(parent)}\t{safe_name(name)}\0".encode())
                continue
            mode, raw = files[name]
            check(mode in MODES, "Неверный режим файла")
            blob = oid(git(root, "hash-object", "-w", "--stdin", data=raw))
            if parent and b"\r\n" in raw:
                # Never silently change an approved patch or leave the checkout dirty.
                stored = git(root, "hash-object", "--path=" + safe_name(name), "--stdin", data=raw)
                check(oid(stored) == blob, "Окончания строк не совпадают с правилами Git")
            entries.extend(f"{mode} {blob}\t{name}\0".encode())
        git(root, "update-index", "-z", "--index-info", data=entries, index=index)
        if parent:
            git(root, "diff", "--cached", "--check", "--no-ext-diff", "--no-textconv", parent, index=index)
        return oid(git(root, "write-tree", index=index))


def seed(root, files, *, checkout=False, message="Approved snapshot"):
    """Start an independent history with no original parents, authors, paths or remotes."""
    paths(list(files))
    check(not any(Path(root).iterdir()), "Нужен пустой каталог снимка")
    git(root, "init", "-q", "--template=", "--object-format=sha1", "-b", "snapshot")
    tree = write_tree(root, files)
    commit = oid(git(root, "commit-tree", tree, "-m", message, date=SNAPSHOT_TIME))
    git(root, "update-ref", "refs/heads/snapshot", commit, "")
    git(root, "read-tree", commit)
    if checkout:
        git(root, "checkout-index", "--all")
    return commit


def canonical_text(root, name, raw, original):
    """Only accept CRLF conversion if Git would actually store these exact LF bytes."""
    if raw == original or b"\r\n" not in raw or b"\r" in original:
        return raw
    normalized = raw.replace(b"\r\n", b"\n")
    if b"\r" in normalized or raw.count(b"\n") != raw.count(b"\r\n"):
        return raw
    converted = git(root, "hash-object", "--path=" + safe_name(name), "--stdin", data=raw)
    if converted == git(root, "hash-object", "--no-filters", "--stdin", data=normalized):
        return normalized
    return raw


def script_text(name, before, raw):
    """Preserve UTF-8 markers and consistent line endings for full C# text answers."""
    if not name.casefold().endswith(".cs"):
        return raw
    bom = b"\xef\xbb\xbf"
    if before.startswith(bom) and not raw.startswith(bom):
        raw = bom + raw
    if b"\r" not in before:
        return raw.replace(b"\r\n", b"\n")
    if b"\r\n" in before and b"\n" not in before.replace(b"\r\n", b""):
        return raw.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    return raw


def copy_files(folder, original, *, trusted, key, attributes=None):
    """Read selected files only. A worker-controlled .git is never consulted."""
    if not trusted:
        permitted = {str(parent.as_posix()) for name in original for parent in Path(name).parents}
        for current, dirs, names in os.walk(folder, onerror=_unreadable):
            here = Path(current)
            if here == folder and ".git" in dirs:
                dirs.remove(".git")
            for part in dirs:
                path = here / part
                check(not path.is_symlink() and not getattr(path, "is_junction", lambda: False)()
                      and path.relative_to(folder).as_posix() in permitted, "Лишний каталог в снимке")
            for name in names:
                check((here / name).relative_to(folder).as_posix() in original,
                      "Лишний файл в снимке")
    result = {}
    for name, (mode, before) in original.items():
        raw = read_file(folder, name).encode()
        if attributes is not None:
            raw = canonical_text(attributes, name, raw, before)
        if os.name != "nt":
            executable = bool((folder / name).stat().st_mode & 0o100)
            check(executable == (mode == "100755"), "Изменение режима файла запрещено")
        result[name] = (mode, file_content(name, raw, key))
    return result


def _unreadable(_error):
    raise ValueError("Не удалось проверить рабочую копию")


def patch_for(original, result, key):
    check(result.keys() == original.keys(), "Изменился список файлов")
    with tempfile.TemporaryDirectory() as work:
        base = seed(work, original)
        tree = write_tree(work, result, base)
        patch = git(work, *DIFF, base, tree)
    validate_patch(patch, key)
    return patch


def validate_patch(patch, key):
    check(isinstance(patch, bytes) and patch.startswith(b"diff --git ")
          and len(patch) <= MAX_WIRE and b"\0" not in patch
          and b"\nGIT binary patch\n" not in patch, "Нужен непустой текстовый патч Git до 512 КиБ")
    secret_check(patch.decode("utf-8"), key=key)


def read_patch(path):
    return read_packet(path, MAX_WIRE)


def read_binary(root, name, limit):
    """Keep the entire relative path under the same no-links guard as text files."""
    opener = windows_file if os.name == "nt" else posix_file
    with opener(root, safe_name(name).split("/")) as fd:
        info = os.fstat(fd)
        check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= limit,
              "Нужен обычный файл допустимого размера")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            patch = stream.read(limit + 1)
        check(len(patch) == info.st_size, "Размер файла изменился")
        return patch


def read_packet(path, limit):
    path = Path(path).expanduser()
    return read_binary(path.parent.resolve(strict=True), path.name, limit)


def verify_diff_paths(folder, patch, names):
    """Check all declared file headers against Git's own parser, including spaces in paths."""
    summary = git(folder, "apply", "--numstat", "-z", data=patch)
    parsed = [entry.split(b"\t", 2)[-1].decode() for entry in summary.split(b"\0") if entry]
    expected = [f"diff --git a/{name} b/{name}".encode() for name in names]
    check(sorted(parsed) == sorted(names) and sorted(line for line in patch.split(b"\n")
                                                     if line.startswith(b"diff --git ")) == sorted(expected),
          "Пути в diff не совпадают с заявленными файлами")


def apply_patch(original, patch, key):
    return checked_patch(original, patch, key)[0]


def checked_patch(original, patch, key, *, agent=False):
    """Give git apply an isolated index containing only the approved snapshot."""
    validate_patch(patch, key)
    with tempfile.TemporaryDirectory() as work:
        base = seed(work, original)
        git(work, "apply", "--cached", "--check", "--whitespace=nowarn", "-", data=patch)
        git(work, "apply", "--cached", "--whitespace=nowarn", "-", data=patch)
        tree = oid(git(work, "write-tree"))
        names = git(work, "diff", "--no-renames", "--name-only", "-z", base, tree)
        changed = [path.decode("utf-8") for path in names.split(b"\0") if path]
        check(changed and set(changed) <= original.keys(), "Патч затрагивает посторонние пути")
        # A text answer may have no index or function headers. Never relax the
        # canonical representation of a patch arriving via Git file transfer.
        canonical = git(work, *DIFF, base, tree)
        if agent:
            verify_diff_paths(work, patch, changed)
            validate_patch(canonical, key)
        else:
            check(canonical == patch, "Проверьте точный патч от исходного снимка")
        git(work, "diff", "--check", base, tree)
        result = blobs(work, tree, changed, key, syntax=True)
        check(all(value[0] == original[name][0] for name, value in result.items()),
              "Удаление или смена режима запрещены")
        for name, (_, body) in result.items():
            unchanged_identity(name, original[name][1], body)
        return result, canonical
