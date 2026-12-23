"""Short-lived provider processes with bounded pipes and cancellation."""

import asyncio
import os
import signal
from contextlib import asynccontextmanager, suppress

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


@asynccontextmanager
async def child(*args, cwd, env, capture=True):
    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=cwd,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE if capture else asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=os.name != "nt",
        limit=2**20,
    )
    close_job = None
    try:
        if os.name == "nt":
            close_job = windows_job(proc.pid)
        yield proc
    finally:
        if close_job:
            close_job()
        if os.name != "nt":
            # The CLI can exit before a helper. Its private session still owns
            # that group even when the group leader has already been reaped.
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
                with suppress(TimeoutError):
                    await asyncio.wait_for(proc.wait(), .4)
                # On macOS an exiting orphan can briefly report EPERM while
                # being reaped. Give helpers a chance to release their handles.
                await asyncio.sleep(.075)
                os.killpg(proc.pid, signal.SIGKILL)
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


async def exchange(proc, payload=b"", *, limit=1024**2):
    """Stream concurrently. communicate() alone can buffer arbitrary output."""

    async def write():
        try:
            if payload:
                proc.stdin.write(payload)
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
