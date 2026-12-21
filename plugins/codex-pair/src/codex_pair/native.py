"""OS-specific worker locking and filesystem checks."""

import os
import stat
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


def recover(base):
    """Stable launcher helper. Called under the installation gate, even without main.py."""
    import tempfile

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


if __name__ == "__main__":
    from pathlib import Path

    base = Path(__file__).resolve().parent
    with worker_lock(base / "maintenance"):
        recover(base)
