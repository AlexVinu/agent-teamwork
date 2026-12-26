"""Synthetic fixtures, including a real Tcl notifier and no access to a user's Git config."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codex_pair import git_hub as hub, git_process as runner


class Commands(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.cwd = self.home / "Проверка Git"
        self.cwd.mkdir()
        self.env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "SYSTEMROOT", "WINDIR") if k in os.environ}
        self.env.update(HOME=str(self.home), USERPROFILE=str(self.home), TMPDIR=str(self.home),
                        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, LANG="C")

    def invoke(self, script, *args, data=b"", timeout=15):
        with tempfile.TemporaryFile() as output:
            result = runner.run([sys.executable, "-IB", "-X", "utf8", "-c", script, *args],
                                input=data, stdout=output, env=self.env, cwd=self.cwd, timeout=timeout)
            output.seek(0)
            return result.returncode, output.read()

    def test_explicit_cwd_arguments_binary_input_and_closed_descriptors(self):
        script = """
import os, sys
assert os.path.samefile(sys.argv[1], os.getcwd())
assert sys.argv[2] == 'a b " c ; <> $()'
assert "TEAMWORK_PARENT_ONLY" not in os.environ
try:
    info = os.fstat(int(sys.argv[3]))
except OSError:
    pass
else:
    assert str(info.st_ino) != sys.argv[4]
sys.stderr.write('discard this')
sys.stdout.buffer.write(sys.stdin.buffer.read())
raise SystemExit(17)
"""
        raw = bytes(range(256)) * 1024
        with tempfile.TemporaryFile() as canary, patch.dict(os.environ, TEAMWORK_PARENT_ONLY="fixture"):
            fd = canary.fileno()
            os.set_inheritable(fd, True)
            args = [str(self.cwd), 'a b " c ; <> $()', str(fd), str(os.fstat(fd).st_ino)]
            self.assertEqual(self.invoke(script, *args, data=raw), (17, raw))
            self.assertTrue(os.get_inheritable(fd))

    def test_invalid_args_and_process_failure_do_not_fall_back_to_a_shell(self):
        with self.assertRaises((OSError, ValueError)):
            self.invoke("pass", "bad\0argument")
        with tempfile.TemporaryFile() as output, self.assertRaises(OSError):
            runner.run([str(self.cwd / "missing")], cwd=self.cwd, env=self.env, stdout=output)
        with self.assertRaises(subprocess.TimeoutExpired):
            self.invoke("import time; time.sleep(20)", timeout=0.1)
        self.assertEqual(self.invoke("print('done')")[1].strip(), b"done")

    def test_github_reads_only_bounded_stdout_after_success(self):
        def fake(args, *, cwd, stdout, env):
            self.assertEqual(cwd, self.cwd)
            self.assertEqual(args[1:], ["pr", "view", "1"])
            self.assertNotIn("GH_TOKEN", env)
            stdout.write(payload)
            return subprocess.CompletedProcess(args, status)

        with (patch.dict(os.environ, GH_TOKEN="fixture"), patch.object(hub.shutil, "which", return_value="/gh"),
              patch.object(hub.git_process, "run", side_effect=fake), patch.object(hub.data, "MAX_WIRE", 16)):
            status, payload = 0, b"[]"
            self.assertEqual(hub.gh(self.cwd, "view", "1"), payload)
            for status, payload in ((0, b"x" * 17), (1, b"[]")):
                with self.assertRaises(ValueError):
                    hub.gh(self.cwd, "view", "1")

    @unittest.skipUnless(sys.platform == "darwin", "Darwin system spawn")
    def test_private_session_is_reaped_on_timeout_and_cancellation(self):
        cmd = [sys.executable, "-IBS", "-c", "import time; time.sleep(20)"]
        with tempfile.TemporaryFile() as output:
            with self.assertRaisesRegex(ValueError, "cancel"):
                with runner.process(cmd, cwd=self.cwd, stdout=output, env=self.env) as proc:
                    self.assertEqual(os.getsid(proc.pid), proc.pid)
                    with self.assertRaises(subprocess.TimeoutExpired):
                        proc.wait(0.01)
                    raise ValueError("cancel")
            self.assertLess(proc.returncode, 0)
            with self.assertRaises(ChildProcessError):
                os.waitpid(proc.pid, os.WNOHANG)
            with self.assertRaises(OSError):
                runner.run(cmd, cwd=self.cwd / "absent", env=self.env, stdout=output)

    @unittest.skipUnless(sys.platform == "darwin", "Darwin system spawn")
    def test_denied_termination_requires_a_confirmed_exit(self):
        with (patch.object(runner, "_spawn", return_value=123),
              patch.object(os, "killpg", side_effect=PermissionError) as signal_group,
              patch.object(os, "waitpid", side_effect=[(0, 0), (123, 0), (0, 0), (0, 0)]) as wait):
            with runner.process([], cwd=self.cwd, env=self.env, stdout=None) as exited:
                pass
            self.assertEqual(exited.returncode, 0)
            with self.assertRaises(PermissionError):
                with runner.process([], cwd=self.cwd, env=self.env, stdout=None):
                    pass
        self.assertEqual(signal_group.call_count, 2)
        self.assertEqual(wait.call_count, 4)

    @unittest.skipUnless(sys.platform == "darwin", "Darwin system spawn")
    def test_overlapping_git_commands_with_tcl_notifier(self):
        # A separate, bounded process keeps Tcl out of later headless tests.
        script = """
import sys, tkinter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
from codex_pair import git_data
tcl = tkinter.Tcl()
def exercise(i):
    payload = (str(i) + 'hello').encode()
    return git_data.git(Path.cwd(), 'hash-object', '--stdin', data=payload)
with patch('subprocess.Popen', side_effect=AssertionError('unexpected fork')), ThreadPoolExecutor(4) as pool:
    values = list(pool.map(exercise, range(80)))
assert len(set(values)) == 80
assert int(tcl.eval('expr 2+3')) == 5
print('ok')
"""
        code, result = self.invoke(script, str(Path(runner.__file__).resolve().parents[1]), timeout=45)
        self.assertEqual((code, result.strip()), (0, b"ok"))
