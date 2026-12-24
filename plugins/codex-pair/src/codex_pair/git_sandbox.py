"""Run one explicitly selected unittest suite in a disposable, read-only projection."""

import json
import os
import signal
import subprocess
import sys
import sysconfig
import tempfile
import time
from pathlib import Path

from .files import check
from .git_data import paths

SECONDS = 15
UNAVAILABLE = "Нет проверенной изоляции для тестов. Запуск без защиты запрещён"
MAC = r"""(version 1)
(deny default)
(allow file-read* (literal "/"))
(allow process-exec (literal (param "PY")))
(allow file-map-executable (literal (param "PY")) (subpath (param "DYN"))
       (subpath "/usr/lib") (subpath "/System/Library") (subpath "/Library/Apple"))
(allow file-read-metadata (path-ancestors (param "WORK")) (path-ancestors (param "STDLIB"))
       (path-ancestors (param "PY")))
(allow file-read* (literal (param "PY")) (subpath (param "STDLIB")) (subpath (param "WORK"))
       (subpath "/System/Library") (subpath "/usr/lib") (subpath "/Library/Apple")
       (subpath "/private/var/db/dyld") (subpath "/private/var/db/timezone")
       (literal "/dev/null") (literal "/dev/random") (literal "/dev/urandom"))
(deny file-read* (subpath (param "SITE")))
(allow sysctl-read)
"""

# Imported from the isolated standard library before the projection enters sys.path.
# Do not discover extra test files or load application/site startup hooks.
RUNNER = r"""
import importlib.util, json, os, resource, sys, unittest
from pathlib import Path

for kind, limit in ((resource.RLIMIT_CORE, 0), (resource.RLIMIT_CPU, 8),
                    (resource.RLIMIT_NOFILE, 64), (resource.RLIMIT_FSIZE, 2048),
                    (resource.RLIMIT_NPROC, 0)):
    resource.setrlimit(kind, (limit, limit))
if sys.platform == "linux":
    resource.setrlimit(resource.RLIMIT_DATA, (256 << 20, 256 << 20))
    resource.setrlimit(resource.RLIMIT_AS, (384 << 20, 384 << 20))


def denied(call):
    try:
        call()
    except OSError:
        return
    raise SystemExit(90)


def fork():
    if not os.fork():
        os._exit(91)


denied(lambda: Path(sys.argv[1]).read_bytes())
denied(lambda: Path(".probe").write_bytes(b"x"))
denied(lambda: Path("/etc/hosts").read_bytes())
denied(fork)
if sys.platform == "darwin":
    import socket
    with socket.socket() as sock:
        denied(lambda: sock.bind(("127.0.0.1", 0)))

names = sys.argv[2:]
print("isolated", flush=True)
sys.argv = ["unittest"]
output, sys.stdout = sys.stdout, sys.stderr
sys.path.insert(0, os.getcwd())
suite = unittest.TestSuite()
for index, name in enumerate(names):
    spec = importlib.util.spec_from_file_location("_teamwork_test_" + str(index), name)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    tests = unittest.defaultTestLoader.loadTestsFromModule(module)
    suite.addTests(tests)
    if not tests.countTestCases():
        raise SystemExit(92)
result = unittest.TestResult()
suite.run(result)
print(json.dumps([result.testsRun, len(result.skipped), len(result.failures), len(result.errors),
                  len(result.unexpectedSuccesses)]), file=output, flush=True)
raise SystemExit(0 if result.wasSuccessful() and result.testsRun > len(result.skipped) else 1)
"""


def backend():
    if sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file():
        return "sandbox-exec"
    if sys.platform == "linux" and Path("/usr/bin/bwrap").is_file() and os.geteuid() != 0:
        return "bubblewrap"
    return None


def command(engine, folder, canary, tests):
    # The source installer copies the venv launcher. It would need pyvenv.cfg
    # outside the sandbox to locate its stdlib. Use the same base runtime directly.
    python = Path(getattr(sys, "_base_executable", None) or sys.executable).resolve(strict=True)
    lib = Path(sysconfig.get_path("stdlib")).resolve(strict=True)
    check(folder.is_absolute() and not folder.is_relative_to(lib), UNAVAILABLE)
    if engine == "sandbox-exec":
        args = ["/usr/bin/sandbox-exec"]
        for key, path in dict(PY=python, WORK=folder, STDLIB=lib, SITE=lib / "site-packages",
                              DYN=lib / "lib-dynload").items():
            args.extend(["-D", f"{key}={path}"])
        args.extend(["-p", MAC])
    elif engine == "bubblewrap":
        args = ["/usr/bin/bwrap", "--unshare-all", "--unshare-user", "--disable-userns",
                "--unshare-net", "--die-with-parent", "--new-session", "--cap-drop", "ALL"]
        for path in ("/lib", "/lib64", "/usr/lib", "/usr/lib64"):
            if Path(path).is_dir():
                args.extend(["--ro-bind", path, path])
        for path in (python, lib, *sorted(lib.parent.glob("libpython*.so*")), folder):
            args.extend(["--ro-bind", str(path), str(path)])
        if (lib / "site-packages").is_dir():
            args.extend(["--ro-bind", str(folder.parent / "empty"), str(lib / "site-packages")])
        args.extend(["--remount-ro", "/", "--chdir", str(folder), "--"])
    else:
        raise ValueError(UNAVAILABLE)
    return [*args, str(python), "-IBS", "-X", "utf8", "-c", RUNNER, str(canary), *tests]


def mac_memory(pid):
    """Sample only the child. macOS does not implement a hard RLIMIT_AS."""
    import ctypes as c

    class Usage(c.Structure):
        # libproc, RUSAGE_INFO_V0, fields preceding and following ri_phys_footprint.
        _fields_ = [("uuid", c.c_uint8 * 16), ("counters", c.c_uint64 * 7),
                    ("physical", c.c_uint64), ("times", c.c_uint64 * 2)]

    query = c.CDLL("/usr/lib/libproc.dylib").proc_pid_rusage
    query.argtypes = [c.c_int, c.c_int, c.POINTER(Usage)]
    query.restype = c.c_int
    usage = Usage()
    return usage.physical if query(pid, 0, c.byref(usage)) == 0 else None


def execute(engine, files, tests, guard):
    """No shell, project checkout, credentials, inherited input or raw test output."""
    check(engine and engine == backend(), UNAVAILABLE)
    check(paths(tests) == tests and set(tests) <= set(paths(list(files))), "Проверьте пути")
    with tempfile.TemporaryDirectory() as work, tempfile.TemporaryFile() as output:
        root = Path(work).resolve(strict=True)
        canary, folder = root / "outside", root / "selected"
        canary.write_bytes(b"outside")
        (root / "empty").mkdir(mode=0o700)
        folder.mkdir(mode=0o700)
        for name, content in files.items():
            dest = folder / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("xb") as item:
                item.write(content)
        args = command(engine, folder, canary, tests)
        env = dict(PATH="/usr/bin:/bin", HOME=str(folder), TMPDIR=str(folder), LANG="C")
        guard()
        with subprocess.Popen(args, cwd=folder, env=env, stdin=subprocess.DEVNULL,
                              stdout=output, stderr=subprocess.DEVNULL,
                              close_fds=True, start_new_session=True) as proc:
            end = time.monotonic() + SECONDS
            try:
                while proc.poll() is None:
                    if time.monotonic() >= end:
                        return {"status": "timeout"}
                    if engine == "sandbox-exec":
                        used = mac_memory(proc.pid)
                        if used is None and proc.poll() is None:
                            return {"status": "blocked"}
                        if used is not None and used > 384 << 20:
                            return {"status": "memory"}
                    guard()
                    try:
                        proc.wait(timeout=0.05)
                    except subprocess.TimeoutExpired:
                        pass
            finally:
                if proc.poll() is None:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
        output.seek(0)
        raw = output.read(512)
        if not raw.startswith(b"isolated\n"):
            return {"status": "blocked"}
        if proc.returncode not in (0, 1) or len(raw) >= 512:
            return {"status": "error"}
        try:
            counts = json.loads(raw.split(b"\n", 1)[1])
        except (ValueError, RecursionError):
            return {"status": "error"}
        if not (isinstance(counts, list) and len(counts) == 5
                and all(type(n) is int and 0 <= n < 1000000 for n in counts)):
            return {"status": "error"}
        total, skipped, failed, errors, unexpected = counts
        passed = proc.returncode == 0 and total > skipped and not (failed or errors or unexpected)
        return dict(status="passed" if passed else "failed", total=total, skipped=skipped,
                    failed=failed, errors=errors, unexpected=unexpected)
