"""Independent, bounded Git archives. Never extract a peer's tar to the filesystem."""

import io
import tarfile
import tempfile
from pathlib import Path

from . import git_data as data
from .files import MAX_FILE, check

MAX_ARCHIVE = 2 * 1024 * 1024


def make(files, snapshot):
    with tempfile.TemporaryDirectory() as work:
        check(data.seed(work, files) == snapshot, "База снимка изменилась")
        return data.git(work, "archive", "--format=tar", snapshot, limit=MAX_ARCHIVE)


def read(raw, names, snapshot, key):
    names = data.paths(names)
    check(isinstance(raw, bytes) and 0 < len(raw) <= MAX_ARCHIVE, "Размер снимка")
    folders = {parent.as_posix() for name in names for parent in Path(name).parents}
    result = {}
    seen = set()
    try:
        # The git archive format is deliberately uncompressed. Never follow links,
        # resolve names against the host or call extract/extractall.
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
            check(archive.pax_headers == {"comment": snapshot}, "Другая база архива")
            for item in archive:
                name = item.name
                check(name not in seen and item.pax_headers.keys() <= {"comment", "path"}
                      and not item.linkname and item.sparse is None, "Неверная запись снимка")
                seen.add(name)
                if item.isdir():
                    check(name in folders and item.size == 0, "Лишняя папка в архиве")
                    continue
                check(item.type == tarfile.REGTYPE and name in names
                      and 0 <= item.size <= MAX_FILE, "Лишний или недопустимый файл в архиве")
                with archive.extractfile(item) as stream:
                    content = stream.read(MAX_FILE + 1)
                check(len(content) == item.size, "Неполный файл")
                mode = "100755" if item.mode & 0o100 else "100644"
                result[name] = (mode, data.file_content(name, content, key))
    except (tarfile.TarError, OverflowError, RecursionError, OSError):
        raise ValueError("Повреждён архив Git") from None
    check(sorted(result) == names and make(result, snapshot) == raw,
          "Отличаются пути, содержимое или формат снимка")
    return result
