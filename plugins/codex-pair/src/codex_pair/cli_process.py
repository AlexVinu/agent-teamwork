"""Short-lived provider processes with bounded pipes and cancellation."""

import asyncio
import os
import signal
import sys
from contextlib import asynccontextmanager, suppress

from . import submission
from .files import check


def windows_job(pid):
    """Own only our provider's process tree. Never enumerate other processes."""
    import ctypes as c
    from ctypes import wintypes as w

    system = c.WinDLL("kernel32", use_last_error=True)

    def function(name, result, *args):
        method = getattr(system, name)
        method.argtypes = args
        method.restype = result
        return method

    create = function("CreateJobObjectW", w.HANDLE, c.c_void_p, w.LPCWSTR)
    assign = function("AssignProcessToJobObject", w.BOOL, w.HANDLE, w.HANDLE)
    proc = function("OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
    close = function("CloseHandle", w.BOOL, w.HANDLE)
    terminate = function("TerminateJobObject", w.BOOL, w.HANDLE, w.UINT)
    handle = create(None, None)
    if not handle:
        raise c.WinError(c.get_last_error())
    # PROCESS_SET_QUOTA | PROCESS_TERMINATE
    child = proc(0x101, False, pid)
    try:
        if not child or not assign(handle, child):
            error = c.get_last_error()
            close(handle)
            raise c.WinError(error)
    finally:
        if child:
            close(child)

    def finish():
        try:
            terminate(handle, 1)
        finally:
            close(handle)

    return finish


async def signal_group(pid, sig):
    """Retry a transient macOS EPERM during process-group teardown only."""
    for attempt in range(5):
        try:
            os.killpg(pid, sig)
            return
        except PermissionError:
            if sys.platform != "darwin" or attempt == 4:
                raise
            # The last exiting member may not yet have been reaped. A retry
            # must either succeed or report that the group is already gone.
            await asyncio.sleep(0.02 * 2**attempt)


async def finish(proc):
    if proc.returncode is None:
        with suppress(ProcessLookupError):
            proc.kill()
    proc.stdin.close()
    if proc.stdout:
        # Release asyncio's flow control even if the limit was exceeded.
        with suppress(TimeoutError, OSError):
            async with asyncio.timeout(2):
                while await proc.stdout.read(65536):
                    pass
    await asyncio.wait_for(proc.wait(), 4)


@asynccontextmanager
async def child(*args, cwd, env, capture=True, diagnostics=False):
    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=cwd,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE if capture else asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.STDOUT if diagnostics else asyncio.subprocess.DEVNULL,
        start_new_session=os.name != "nt",
        limit=2**20,
    )
    close_job = None
    try:
        if os.name == "nt":
            close_job = windows_job(proc.pid)
        yield proc
    finally:
        try:
            if close_job:
                close_job()
            if os.name != "nt":
                # The CLI can exit before a helper. Its private session still owns
                # that group even when the group leader has already been reaped.
                with suppress(ProcessLookupError):
                    await signal_group(proc.pid, signal.SIGTERM)
                    with suppress(TimeoutError):
                        await asyncio.wait_for(proc.wait(), 0.4)
                    await asyncio.sleep(0.075)
                    await signal_group(proc.pid, signal.SIGKILL)
        finally:
            # A signal error must not leave the direct child and pipes behind.
            await finish(proc)


async def exchange(proc, payload=b"", *, limit=1024**2):
    """Stream concurrently. communicate() alone can buffer arbitrary output."""

    if payload:
        submission.before_send()
        proc.stdin.write(payload)

    async def write():
        try:
            if payload:
                await proc.stdin.drain()
        finally:
            proc.stdin.close()

    writer = asyncio.create_task(write())
    try:
        buffer = bytearray()
        if proc.stdout:
            while chunk := await proc.stdout.read(65536):
                check(
                    len(buffer) + len(chunk) <= limit, "Слишком большой ответ клиента"
                )
                buffer.extend(chunk)
        await writer
        await proc.wait()
        check(proc.returncode == 0, "Проверьте вход и версию клиента")
        return bytes(buffer).decode("utf-8").strip()
    finally:
        writer.cancel()
        await asyncio.gather(writer, return_exceptions=True)
