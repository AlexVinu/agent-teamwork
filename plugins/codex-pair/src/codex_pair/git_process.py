"""Launch Git tools without forking an initialized Tcl runtime on macOS."""

import os
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager
from functools import cache


@cache
def _system():
    """Only libSystem can combine chdir, a closed descriptor set and spawn on our macOS Pythons."""
    import ctypes as c

    libc = c.CDLL("/usr/lib/libSystem.B.dylib")
    handle = c.POINTER(c.c_void_p)
    vector = c.POINTER(c.c_char_p)

    def bind(name, *args):
        fn = getattr(libc, "posix_spawn" + name)
        fn.argtypes = args
        fn.restype = c.c_int
        return fn

    chdir = "_file_actions_addchdir"
    if not hasattr(libc, "posix_spawn" + chdir):
        chdir += "_np"  # macOS 10.15 through 15
    return dict(
        init=bind("_file_actions_init", handle),
        destroy=bind("_file_actions_destroy", handle),
        directory=bind(chdir, handle, c.c_char_p),
        copy=bind("_file_actions_adddup2", handle, c.c_int, c.c_int),
        attributes=bind("attr_init", handle),
        release=bind("attr_destroy", handle),
        flags=bind("attr_setflags", handle, c.c_short),
        defaults=bind("attr_setsigdefault", handle, c.POINTER(c.c_uint32)),
        spawn=bind("", c.POINTER(c.c_int), c.c_char_p, handle, handle, vector, vector),
    )


def _spawn(command, cwd, env, source, output):
    import ctypes as c
    import fcntl

    def encoded(value):
        raw = os.fsencode(value)
        if b"\0" in raw:
            raise ValueError("embedded null byte")
        return raw

    def vector(items):
        return (c.c_char_p * (len(items) + 1))(*items, None)

    if not command or not os.path.isabs(command[0]) or any(b"=" in encoded(k) or not k for k in env):
        raise ValueError("Invalid process parameters")
    argv = vector([encoded(arg) for arg in command])
    envp = vector([encoded(k) + b"=" + encoded(v) for k, v in env.items()])
    api = _system()

    def apply(name, *params):
        code = api[name](*params)
        if code:
            raise OSError(code, os.strerror(code))

    with ExitStack() as cleanup:
        actions, attrs, pid = c.c_void_p(), c.c_void_p(), c.c_int()
        apply("init", c.byref(actions))
        cleanup.callback(api["destroy"], c.byref(actions))
        apply("attributes", c.byref(attrs))
        cleanup.callback(api["release"], c.byref(attrs))
        # Darwin <sys/spawn.h>. Reset Python's ignored SIGPIPE / SIGXFSZ.
        cloexec_default, setsid, setsigdef = 0x4000, 0x0400, 0x0004
        defaults = c.c_uint32(sum(1 << (n - 1) for n in (signal.SIGPIPE, signal.SIGXFSZ)))
        apply("defaults", c.byref(attrs), c.byref(defaults))
        apply("flags", c.byref(attrs), cloexec_default | setsid | setsigdef)
        apply("directory", c.byref(actions), encoded(cwd))
        null = cleanup.enter_context(open(os.devnull, "r+b", buffering=0))
        for target, stream in enumerate((source or null, output, null)):
            fd = stream.fileno()
            if fd < 3:  # Parent was launched with closed standard streams.
                fd = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 3)
                cleanup.callback(os.close, fd)
            apply("copy", c.byref(actions), fd, target)
        apply("spawn", c.byref(pid), argv[0], c.byref(actions), c.byref(attrs), argv, envp)
        return pid.value


class _Child:
    """Own and reap exactly one spawned process. Never wait for unrelated children."""
    def __init__(self, pid):
        self.pid = pid
        self.returncode = None

    def poll(self):
        if self.returncode is None:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                self.returncode = os.waitstatus_to_exitcode(status)
        return self.returncode

    def wait(self, timeout=None):
        if timeout is None:
            if self.returncode is None:
                self.returncode = os.waitstatus_to_exitcode(os.waitpid(self.pid, 0)[1])
            return self.returncode
        until = time.monotonic() + timeout
        delay = 0.0005
        while self.poll() is None:
            left = until - time.monotonic()
            if left <= 0:
                raise subprocess.TimeoutExpired("Git", timeout)
            time.sleep(min(left, delay))
            delay = min(0.02, delay * 2)
        return self.returncode


@contextmanager
def process(command, *, cwd, env, stdout, source=None):
    """Own timeout and cancellation cleanup for the entire private POSIX session."""
    with ExitStack() as stack:
        if sys.platform == "darwin":
            proc = _Child(_spawn(command, cwd, env, source, stdout))
        else:
            proc = stack.enter_context(subprocess.Popen(
                command, cwd=cwd, env=env, stdin=source or subprocess.DEVNULL,
                stdout=stdout, stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True))
        try:
            yield proc
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except PermissionError:
                    # Darwin may reject signals while a child exits. Only a
                    # confirmed exit can turn this into successful cleanup.
                    if proc.poll() is None:
                        raise
                proc.wait()


def run(command, *, cwd, env, stdout, input=b"", timeout=60):
    if sys.platform != "darwin":
        return subprocess.run(command, input=input, stdout=stdout, stderr=subprocess.DEVNULL,
                              cwd=cwd, env=env, timeout=timeout, check=False)
    with ExitStack() as stack:
        source = None
        if input:
            source = stack.enter_context(tempfile.TemporaryFile())
            source.write(input)
            source.seek(0)
        with process(command, cwd=cwd, env=env, stdout=stdout, source=source) as proc:
            return subprocess.CompletedProcess(command, proc.wait(timeout))
