"""Explicit project tests only, on synthetic files from a reviewed Git tree."""

import contextlib
import io
import os
import runpy
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codex_pair import changes, git_checks as checks, git_hub as hub, git_merge as merge
from codex_pair import git_sandbox as sandbox, git_tasks as tasks, terminal, tools
from test_git_pull import PullFixture
from test_git_tasks import TaskFixture

TEST = "tests/test_values.py"
BODY = b"""import json, runpy, unittest
from pathlib import Path

class Values(unittest.TestCase):
    def test_exact_merge(self):
        self.assertEqual(runpy.run_path("code.py")["n"], 2)
        self.assertEqual(json.loads(Path("lib/settings.json").read_bytes())["value"], 2)
        self.assertFalse(Path(".git").exists())
        self.assertFalse(Path("other.txt").exists())
"""
SUCCESS = {"status": "passed", "total": 1, "failed": 0, "skipped": 0, "errors": 0, "unexpected": 0}


class Checks(TaskFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        (self.root / "tests").mkdir()
        (self.root / TEST).write_bytes(BODY)
        changes.git(self.p, "add", TEST)
        changes.git(self.p, "commit", "-m", "trusted tests")
        self.base = changes.configure(self.p, "commit", self.names)["base"]
        self.task = self.finish(self.edit(self.start()))
        self.key = self.task["id"]
        self.params = self.p, self.key, [TEST]

    def simulate(self, result):
        with patch.object(sandbox, "backend", return_value="fixture"), \
                patch.object(sandbox, "execute", return_value=result) as execute:
            view = checks.run(*self.params)
            outcome = checks.run(*self.params, confirmed=view)
            self.assertEqual(execute.call_count, 1)
            return outcome

    async def test_preview_no_run_and_confirmation_matches_every_input(self):
        self.assertNotIn("git-test", tools.OPERATIONS)
        with patch.object(sandbox, "backend", return_value="fixture"), \
                patch.object(sandbox, "execute") as execute:
            preview = checks.run(*self.params)
            self.assertEqual(preview["contents"][TEST], BODY.decode())
            self.assertEqual(set(preview["files"]), set(self.names) | {TEST})
            self.assertEqual(preview["contents"]["code.py"], "n = 2\n")
            self.assertNotIn("tests", tasks.record(self.p, self.key))
            with self.assertRaises(ValueError):
                checks.run(*self.params, files=["other.txt"], confirmed=preview)
            with self.assertRaises(ValueError):
                checks.run(*self.params, confirmed=dict(preview, tree="0" * 40))
            for bad in (["../test.py"], ["tests/missing.py"], ["lib/settings.json"], [TEST, TEST]):
                with self.assertRaises(ValueError):
                    checks.run(self.p, self.key, bad)
            changes.git(self.p, "commit", "--allow-empty", "-m", "new target")
            with self.assertRaisesRegex(ValueError, "Изменились"):
                checks.run(*self.params, confirmed=preview)
            execute.assert_not_called()
        self.assertNotIn("tests", tasks.record(self.p, self.key))

    async def test_failed_or_interrupted_tests_stop_merge_and_new_target_requires_rerun(self):
        p = self.p
        prior = merge.merge(p, self.key)
        self.simulate({"status": "failed"})
        with self.assertRaises(ValueError):
            merge.merge(p, self.key, confirmed=prior)
        with self.assertRaisesRegex(ValueError, "git-test"):
            merge.merge(p, self.key, confirmed=merge.merge(p, self.key))
        with patch.object(sandbox, "backend", return_value="fixture"), \
                patch.object(sandbox, "execute", side_effect=KeyboardInterrupt):
            preview = checks.run(*self.params)
            with self.assertRaises(KeyboardInterrupt):
                checks.run(*self.params, confirmed=preview)
        with self.assertRaisesRegex(ValueError, "git-test"):
            merge.merge(p, self.key, confirmed=merge.merge(p, self.key))
        receipt = self.simulate(SUCCESS)
        self.assertEqual(receipt["result"], self.task["result"])
        self.assertNotIn("contents", str(receipt))
        self.assertNotIn("runpy", str(tasks.record(p, self.key)))
        changes.git(p, "commit", "--allow-empty", "-m", "still a different target")
        with self.assertRaisesRegex(ValueError, "git-test"):
            merge.merge(p, self.key, confirmed=merge.merge(p, self.key))
        fresh = self.simulate(SUCCESS)
        self.assertNotEqual(fresh["target"], receipt["target"])
        view = merge.merge(p, self.key)
        done = merge.merge(p, self.key, confirmed=view)
        self.assertEqual(fresh, done["accepted"]["checks"]["tests"])
        self.assertEqual(fresh["tree"], done["accepted"]["tree"])

    async def test_revocation_during_run_leaves_no_usable_pass(self):
        p = self.p

        def revoke(engine, files, tests, guard):
            self.assertFalse(p.db.in_transaction)
            p.configure(["task"], [], [])
            return SUCCESS

        with patch.object(sandbox, "backend", return_value="fixture"), \
                patch.object(sandbox, "execute", side_effect=revoke):
            with self.assertRaises(ValueError):
                checks.run(*self.params, confirmed=checks.run(*self.params))
        self.assertNotEqual(tasks.record(p, self.key)["tests"]["status"], "passed")
        with self.assertRaises(ValueError):
            merge.merge(p, self.key)
        self.assertEqual(changes.current(p)["base"], self.base)

    async def test_another_run_after_approval_stops_the_final_fast_forward(self):
        p = self.p
        self.simulate(SUCCESS)
        view = merge.merge(p, self.key)
        complete = merge.complete

        def intervene(*args):
            self.simulate({"status": "timeout"})
            return complete(*args)

        with patch.object(merge, "complete", side_effect=intervene), self.assertRaisesRegex(ValueError, "git-test"):
            merge.merge(p, self.key, confirmed=view)
        self.assertEqual(changes.current(p)["base"], self.base)
        self.assertEqual(tasks.record(p, self.key)["tests"]["status"], "timeout")

    async def test_failed_checks_cannot_be_replaced_with_an_easier_suite(self):
        self.simulate({"status": "failed"})
        with self.assertRaisesRegex(ValueError, "исключать"):
            checks.run(self.p, self.key, ["code.py"])

    async def test_cli_preview_decline_and_missing_backend_never_start_tests(self):
        parse = runpy.run_path(str(Path(__file__).resolve().parents[1] / "plugins/codex-pair/main.py"))["parse"]
        with patch("sys.argv", ["pair", "git-test", self.key, "--test", TEST, "--file", "other.txt"]):
            args = parse()
        self.assertFalse(args["run"])
        with patch.object(sandbox, "execute") as execute, contextlib.redirect_stdout(io.StringIO()) as out:
            await terminal.git_task(self.p, "git-test", args)
            self.assertIn("test_exact_merge", out.getvalue())
            self.assertIn("keep this out", out.getvalue())
            with patch.object(sandbox, "backend", return_value=None):
                with self.assertRaisesRegex(ValueError, "изоляции"):
                    await terminal.git_task(self.p, "git-test", dict(args, run=True))
            with patch.object(sandbox, "backend", return_value="fixture"), \
                    patch.object(terminal, "approve", side_effect=ValueError("declined")):
                with self.assertRaisesRegex(ValueError, "declined"):
                    await terminal.git_task(self.p, "git-test", dict(args, run=True))
            execute.assert_not_called()
        self.assertNotIn("tests", tasks.record(self.p, self.key))

    async def test_run_reads_the_merge_tree_including_another_contributors_lines(self):
        (self.root / "code.py").write_bytes(b"n = 1\n\n# keep me\n")
        changes.git(self.p, "commit", "-am", "base for a second proposal")
        self.cancel(self.key)
        changes.configure(self.p, "commit", self.names)
        task = self.start("next")
        self.expected["code.py"] = b"n = 2\n\n# keep me\n"
        key = self.finish(self.edit(task))["id"]
        (self.root / "code.py").write_bytes(b"n = 1\n\n# preserved unrelated edit\n")
        changes.git(self.p, "commit", "-am", "target advances")
        plan = checks.run(self.p, key, [TEST])
        self.assertEqual(plan["contents"]["code.py"], "n = 2\n\n# preserved unrelated edit\n")
        self.assertEqual((self.root / "code.py").read_bytes(), b"n = 1\n\n# preserved unrelated edit\n")

    @unittest.skipUnless(sys.platform == "darwin", "Native macOS isolation")
    async def test_native_merged_tree_pass_and_exact_receipt(self):
        plan = checks.run(*self.params)
        result = checks.run(*self.params, confirmed=plan)
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["tree"], plan["tree"])
        self.assertEqual((self.root / "code.py").read_bytes(), b"n = 1\n")
        self.assertEqual(changes.current(self.p)["base"], self.base)


class Publication(PullFixture, unittest.IsolatedAsyncioTestCase):
    async def test_gate_is_rechecked_for_publication_and_acceptance_of_a_merged_pr(self):
        p = self.p
        (self.root / "test_values.py").write_bytes(BODY)
        changes.git(p, "add", "test_values.py")
        changes.git(p, "commit", "-m", "approved tests")
        self.base = changes.configure(p, "pr", self.names, "demo/repo")["base"]
        self.seed(self.base, "main")
        task = self.ready()
        key = task["id"]
        params = p, key, ["test_values.py"]
        with patch.object(sandbox, "backend", return_value="fixture"), \
                patch.object(sandbox, "execute", return_value={"status": "failed"}) as execute:
            checks.run(*params, confirmed=checks.run(*params))
            with self.assertRaisesRegex(ValueError, "git-test"):
                hub.publication(p, key)
            self.assertNotIn("push", self.network)
            execute.return_value = SUCCESS
            checks.run(*params, confirmed=checks.run(*params))
            request = self.publish(task)
            self.merged(request)
            execute.return_value = {"status": "timeout"}
            checks.run(*params, confirmed=checks.run(*params))
            with self.assertRaisesRegex(ValueError, "git-test"):
                self.apply(request)
            self.assertEqual(changes.current(p)["base"], self.base)
            execute.return_value = SUCCESS
            receipt = checks.run(*params, confirmed=checks.run(*params))
            done = self.apply(request)
        self.assertEqual(done["accepted"]["checks"]["tests"], receipt)
        self.assertEqual(self.network.count("create"), 1)


class Sandbox(unittest.TestCase):
    def sample(self, body):
        return sandbox.execute(sandbox.backend(), {"test_it.py": body}, ["test_it.py"], lambda: None)

    @unittest.skipUnless(sys.platform == "darwin", "Native macOS isolation")
    def test_sandbox_bootstrap_on_the_installed_runtime(self):
        # Only the built-in synthetic canary can report diagnostics. A project test never can.
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve(strict=True)
            folder = root / "selected"
            folder.mkdir()
            canary = root / "outside"
            canary.write_bytes(b"fixture")
            (folder / "test_empty.py").write_bytes(b"pass")
            args = sandbox.command("sandbox-exec", folder, canary, ["test_empty.py"])
            env = dict(PATH="/usr/bin:/bin", HOME=str(folder), TMPDIR=str(folder), LANG="C")
            result = subprocess.run(args, cwd=folder, env=env, stdin=subprocess.DEVNULL,
                                    capture_output=True, timeout=15, check=False)
            # Empty suites stop only after the canary, before accepting any result.
            self.assertEqual((result.returncode, result.stdout), (92, b"isolated\n"),
                             result.stderr[:512].decode("utf-8", "replace"))

    def test_no_unsafe_fallback(self):
        with patch.object(sandbox, "backend", return_value=None), patch("subprocess.Popen") as start:
            with self.assertRaises(ValueError):
                self.sample(b"pass")
            start.assert_not_called()

    @unittest.skipIf(os.name == "nt", "POSIX process groups")
    def test_timeout_has_one_owner_for_termination_and_reaps_the_child(self):
        # Keep a Darwin child in the window between sending a signal and
        # observing its exit. A second killpg here can fail with EPERM.
        with contextlib.ExitStack() as stack:
            if sys.platform == "darwin":
                stack.enter_context(patch.object(sandbox.git_process._Child, "poll", return_value=None))
            stack.enter_context(patch.object(sandbox, "backend", return_value="fixture"))
            stack.enter_context(patch.object(sandbox, "command", return_value=[
                sys.executable, "-IBS", "-c", "import time; time.sleep(10)"
            ]))
            stack.enter_context(patch.object(sandbox, "SECONDS", 0))
            kill = stack.enter_context(patch.object(os, "killpg", wraps=os.killpg))
            self.assertEqual(self.sample(b"pass"), {"status": "timeout"})
        kill.assert_called_once()
        pid, sig = kill.call_args.args
        self.assertEqual(sig, signal.SIGKILL)
        with self.assertRaises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)

    def test_copied_venv_launcher_is_not_needed_inside_sandbox(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work).resolve()
            copied = folder / "copied-python"
            copied.touch()
            base = str(Path(sys.executable).resolve())
            with patch.object(sys, "executable", str(copied)), \
                    patch.object(sys, "_base_executable", base, create=True):
                for engine in ("sandbox-exec", "bubblewrap"):
                    cmd = sandbox.command(engine, folder, folder / "outside", ["test_it.py"])
                    self.assertEqual(cmd[cmd.index("-IBS") - 1], base)
                    self.assertNotIn(str(copied), cmd)
                    self.assertNotIn("pyvenv.cfg", " ".join(cmd))

    def test_unsupported_systems_are_explicit(self):
        with patch.object(sys, "platform", "win32"):
            self.assertIsNone(sandbox.backend())
        with patch.object(sys, "platform", "linux"), patch.object(Path, "is_file", return_value=False):
            self.assertIsNone(sandbox.backend())

    @unittest.skipIf(os.name == "nt", "POSIX runner only")
    def test_missing_isolation_stops_before_an_untrusted_file_is_loaded(self):
        # A plain interpreter can read the deliberately placed canary and must exit first.
        def plain(engine, folder, canary, tests):
            return [sys.executable, "-IBS", "-X", "utf8", "-c", sandbox.RUNNER, str(canary), *tests]

        with patch.object(sandbox, "backend", return_value="fixture"), \
                patch.object(sandbox, "command", side_effect=plain):
            self.assertEqual(self.sample(b"pass"), {"status": "blocked"})

    def test_linux_command_mounts_only_a_disposable_projection_and_runtime(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work).resolve()
            call = sandbox.command("bubblewrap", folder, folder / "canary", ["test_it.py"])
            self.assertIn("--unshare-net", call)
            self.assertIn("--disable-userns", call)
            self.assertIn("--die-with-parent", call)
            self.assertNotIn("--bind", call)
            self.assertNotIn("--share-net", call)
            self.assertNotIn(str(Path.home()), call)
            self.assertEqual(call[call.index("--chdir") + 1], str(folder))

    @unittest.skipUnless(sandbox.backend(), "OS sandbox unavailable")
    def test_no_project_secrets_writes_network_processes_or_false_success(self):
        probe = b"""import os, pathlib, unittest
class Verification(unittest.TestCase):
    def test_boundaries(self):
        self.assertNotIn("TEAMWORK_EXAMPLE", os.environ)
        self.assertFalse(pathlib.Path(".git").exists())
        with self.assertRaises(OSError): pathlib.Path("attempt").write_bytes(b"x")
        with self.assertRaises(OSError): pathlib.Path("../outside").read_bytes()
        with self.assertRaises(OSError): pathlib.Path("/etc/hosts").read_bytes()
        with self.assertRaises(OSError): list(pathlib.Path("..").iterdir())
        with self.assertRaises(OSError): os.fork()
        print("private test output")
"""
        with patch.dict(os.environ, {"TEAMWORK_EXAMPLE": "parent-only"}):
            result = self.sample(probe)
        if sys.platform == "linux" and result["status"] == "blocked":
            self.skipTest("bubblewrap could not open an isolated namespace on this host")
        self.assertEqual(result, SUCCESS)
        failure = self.sample(probe.replace(b"self.assertNotIn", b"self.assertIn"))
        self.assertEqual(failure["status"], "failed")
        for empty in (b"pass", b"import os; os._exit(0)", b"raise ValueError('untrusted')"):
            self.assertNotEqual(self.sample(empty)["status"], "passed")
        with patch.object(sandbox, "SECONDS", 0.3):
            self.assertEqual(self.sample(b"import time; time.sleep(3)")["status"], "timeout")
