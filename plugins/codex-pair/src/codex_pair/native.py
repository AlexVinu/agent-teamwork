"""OS-specific worker locking and filesystem checks."""

import filecmp
import os
import re
import shutil
import stat
import tempfile
import time
from contextlib import contextmanager


def worker_lock(state):
    if os.name == "nt":
        # Revoke renames the state directory while holding the lock.
        import msvcrt

        path = state.with_name(state.name + ".lock")

        def acquire(stream):
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        path = state / "active.lock"

        def acquire(stream):
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)

    stream = path.open("a+b")
    try:
        acquire(stream)
    except BaseException:
        stream.close()
        raise
    return stream


def check_database(path):
    """Inspect SQLite and its transient sidecars without following links."""
    for suffix in ("", "-journal", "-wal", "-shm"):
        try:
            info = path.with_name(path.name + suffix).lstat()
        except FileNotFoundError:
            # A writer can legitimately remove its journal during a commit.
            continue
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError("Небезопасный файл базы данных")


def private(path):
    info = path.lstat()
    if os.name == "nt":
        # CPython 3.13 creates a restricted DACL for directories with mode 0700.
        return not info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
    return not stat.S_ISLNK(info.st_mode) and not info.st_mode & 0o077


@contextmanager
def windows_file(root, parts):
    """Check the actual open handle before reading any bytes."""
    import ctypes as c
    import msvcrt
    from ctypes import wintypes as w

    if not root.drive.endswith(":"):
        raise OSError("Выберите локальный диск")
    path = root
    for part in parts:
        path = path / part
        if path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise OSError("Ссылки и точки повторной обработки запрещены")
    kernel = c.WinDLL("kernel32", use_last_error=True)
    final = kernel.GetFinalPathNameByHandleW
    final.argtypes = [w.HANDLE, w.LPWSTR, w.DWORD, w.DWORD]
    final.restype = w.DWORD
    with path.open("rb") as stream:
        buffer = c.create_unicode_buffer(32768)
        size = final(msvcrt.get_osfhandle(stream.fileno()), buffer, len(buffer), 0)
        if not 0 < size < len(buffer) or buffer.value != "\\\\?\\" + str(path):
            raise OSError("Путь к открытому файлу изменился")
        yield stream.fileno()


def status_io(operation, *args, **kwargs):
    """Retry transient Windows sharing violations during atomic status updates."""
    for attempt in range(6):
        try:
            return operation(*args, **kwargs)
        except PermissionError:
            if os.name != "nt" or attempt == 5:
                raise
            time.sleep(0.005 * (2**attempt))


# Only the installer owns these paths. Never snapshot or roll back user state.
INSTALL_ENTRIES = (
    # Restore a usable interpreter before switching back to older launchers.
    "runtime",
    "venv",
    "market",
    "gemini",
    "pair",
    "pair.cmd",
    "Teamwork.command",
    "Teamwork.cmd",
    "recover.py",
)


def _regular_entry(path):
    if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        raise ValueError("Недопустимая ссылка в установке")
    if path.exists() and not (
        path.is_dir() or path.is_file() and path.stat().st_nlink == 1
    ):
        raise ValueError("Необычный файл установки")


def restore_install(base):
    """Retryable rollback, including a crash between either pair of renames."""
    pending = base / "pending-install"
    _regular_entry(pending)
    if not pending.exists():
        return
    for name in INSTALL_ENTRIES:
        record = pending / name
        _regular_entry(record)
        if not record.is_dir():
            continue
        target = base / name
        old, failed = record / "old", record / "failed"
        for path in (old, failed, target):
            _regular_entry(path)
        # A previous invocation may already have restored this entry.
        if old.exists() or (record / "absent").is_file():
            if target.exists():
                if failed.exists():
                    raise ValueError("Установка изменилась во время восстановления")
                if old.is_file() and target.is_file():
                    # The next invocation must still have a launcher even if
                    # the recovery process itself is interrupted here.
                    if old.stat().st_mode != target.stat().st_mode or not filecmp.cmp(old, target, shallow=False):
                        old.replace(target)
                    continue
                target.rename(failed)
            if old.exists():
                old.rename(target)
    done = base / (".restored-" + os.urandom(8).hex())
    pending.rename(done)
    shutil.rmtree(done, ignore_errors=True)


@contextmanager
def install_transaction(base, bundled, *, application_only=False):
    """Keep the plugin and host manifests in a single recoverable transaction."""
    pending = base / "pending-install"
    _regular_entry(pending)
    if pending.exists():
        raise ValueError("Восстановите предыдущую установку")
    with tempfile.TemporaryDirectory(dir=base) as scratch:
        from pathlib import Path

        backup = Path(scratch) / "backup"
        backup.mkdir()
        # The stable launcher already knows how to restore a subset of these
        # entries. An app update must never copy the interpreter or user state.
        entries = ("market", "gemini") if application_only else INSTALL_ENTRIES
        for name in entries:
            if name == ("venv" if bundled else "runtime"):
                continue
            target = base / name
            _regular_entry(target)
            record = backup / name
            record.mkdir()
            if target.is_dir():
                if name in ("market", "gemini"):
                    for path in target.rglob("*"):
                        _regular_entry(path)
                shutil.copytree(target, record / "old", symlinks=True)
            elif target.exists():
                shutil.copy2(target, record / "old")
            else:
                (record / "absent").touch()
        saved = base / ("previous-" + os.urandom(8).hex())
        backup.rename(pending)
        try:
            yield saved / "codex-pair"
            # Preserve the original plugin outside the active Python path.
            old_plugin = pending / "replaced-plugin"
            if old_plugin.is_dir():
                saved.mkdir(mode=0o700)
                old_plugin.rename(saved / "codex-pair")
            # A single rename commits the installation after all probes.
            pending.rename(backup)
        except BaseException:
            restore_install(base)
            raise


def recover(base):
    """Stable launcher helper. Called under the installation gate, even without main.py."""
    restore_install(base)
    marker = base / "maintenance/stop"
    pending = base / "pending-plugin"
    plugin = base / "market/plugins/codex-pair"
    if not marker.exists() and not pending.exists():
        return
    if pending.exists():
        if pending.is_symlink() or not (pending / "main.py").is_file():
            raise ValueError("Повреждена резервная копия плагина")
        if plugin.exists():
            failed = tempfile.mkdtemp(prefix="unverified-", dir=base)
            plugin.rename(os.path.join(failed, "codex-pair"))
        pending.rename(plugin)
    if not (plugin / "main.py").is_file():
        raise ValueError("Восстановите установку из полного комплекта")
    marker.unlink(missing_ok=True)


def recovery_python(base, source, name):
    """Stage only the Windows interpreter and stdlib, outside the two trees being swapped."""
    if not re.fullmatch(r"bootstrap[0-9]{2,10}", name) or not (base / "pending-install").is_dir():
        raise ValueError("Неизвестный каталог восстановления")
    maintenance = base / "maintenance"
    _regular_entry(maintenance)
    dest = maintenance / name
    dest.mkdir(mode=0o700)
    try:
        for path in source.iterdir():
            if re.fullmatch(r"python(?:3[0-9]*)?\.(?:exe|dll|zip)|LICENSE\.txt", path.name, re.I):
                shutil.copy2(path, dest / path.name)
            elif path.name.lower() in ("lib", "dlls"):
                shutil.copytree(path, dest / path.name, symlinks=True,
                                ignore=shutil.ignore_patterns("site-packages", "__pycache__"))
        if not (dest / "python.exe").is_file():
            raise ValueError("Отсутствует исполняемый файл Python")
    except BaseException:
        shutil.rmtree(dest)
        raise


if __name__ == "__main__":
    import sys
    from pathlib import Path

    base = Path(__file__).resolve().parent
    with worker_lock(base / "maintenance"):
        if os.name == "nt" and len(sys.argv) == 3 and sys.argv[1] == "--bootstrap":
            recovery_python(base, Path(sys.base_prefix), sys.argv[2])
        elif len(sys.argv) == 1:
            recover(base)
        else:
            raise SystemExit(1)
