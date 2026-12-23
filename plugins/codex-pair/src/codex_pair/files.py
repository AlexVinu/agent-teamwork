import hashlib
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path

from .native import windows_file

MAX_FILE = 64 * 1024
MAX_WIRE = 512 * 1024
CODE = re.compile("[a-f0-9]{64}")
MSG_ID = re.compile("[a-f0-9]{32}")


def check(condition, message):
    if not condition:
        raise ValueError(message)


def project_dir(root):
    key = hashlib.sha256(
        os.fsencode(os.path.normcase(root.resolve(strict=True)))
    ).hexdigest()
    return Path.home() / ".local/share/codex-teamwork/projects" / key


def safe_name(name):
    check(isinstance(name, str) and 0 < len(name) <= 240, "Неверное имя.")
    parts = name.split("/")
    for part in parts:
        check(
            part
            and not part.startswith(".")
            and "\\" not in part
            and part.isprintable()
            and not part.endswith((" ", "."))
            and not re.search(r'[<>:"|?*]', part)
            and not re.fullmatch(
                r"(?i)(con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[0-9¹²³])",
                part.split(".")[0].rstrip(),
            ),
            "Скрытый или небезопасный путь.",
        )
        check(
            not re.search(
                r"(?i)(^id_(rsa|ed25519|ecdsa|dsa)|secret|credential|token|password|api[_-]?key|\.(pem|key|p12|pfx|kdbx|jks)$|^(auth|profile)\.json$)",
                part,
            ),
            "Имя похоже на секрет.",
        )
    return name


@contextmanager
def posix_file(root, parts):
    """Walk relative to the project, no symlinks, device files or hard links."""
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for i, part in enumerate(parts):
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            if i + 1 < len(parts):
                flags |= os.O_DIRECTORY
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def read_file(root, name):
    parts = safe_name(name).split("/")
    opener = windows_file if os.name == "nt" else posix_file
    with opener(root, parts) as fd:
        info = os.fstat(fd)
        check(
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and info.st_size <= MAX_FILE,
            "Нужен обычный текстовый файл до 64 КиБ.",
        )
        with os.fdopen(fd, "rb", closefd=False) as src:
            data = src.read(MAX_FILE + 1)
        check(len(data) <= MAX_FILE and b"\0" not in data, "Некорректный файл.")
        return data.decode("utf-8")
