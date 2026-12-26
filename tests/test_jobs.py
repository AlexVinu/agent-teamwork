"""The local JSON, desktop and MCP paths use one schema and one transaction."""

import copy
import io
import json
import runpy
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from codex_pair import account, consent, jobs, planning, terminal, tools
from codex_pair.store import Project
from fake_vault import use_test_vault
from test_team import identity, member


SAMPLE = [
    {"id": "publish", "text": "Finish", "after": ["qa"], "to": "gamma"},
    {"id": "qa", "text": "Verify", "review_of": "code"},
    {"id": "code", "text": "Write", "to": "beta", "criteria": "All tests pass"},
]


def cli(*args):
    entry = Path(__file__).resolve().parents[1] / "plugins/codex-pair/main.py"
    with patch.object(sys, "path", sys.path.copy()), patch.object(sys, "argv", ["pair", *args]):
        return runpy.run_path(str(entry))["parse"]()


class Jobs(unittest.TestCase):
    def test_strict_preflight_keeps_user_bytes_and_copies_dependencies(self):
        original = [{"text": "  e\u0301\n\r 界  "}, {"text": "🔍", "after": [1], "review_of": 1}]
        result = jobs.validate(original)
        self.assertEqual(result, original)
        result[1]["after"].clear()
        self.assertEqual(original[1]["after"], [1])
        self.assertEqual(cli("distribute", json.dumps(original))["jobs"], original)
        maximum = [{"text": "v" * 16000, "after": list(range(1, i))} for i in range(1, 51)]
        self.assertEqual(jobs.validate(maximum), maximum)

    def test_invalid_cli_errors_do_not_quote_input(self):
        for body in ('[{"text":"private","text":"second"}]', '[{"text":"private", "owner":1}]',
                     '[{"text":"private","after":[true]}]', '{"text":"private"}', '[private'):
            with self.subTest(body=body), redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit):
                    cli("distribute", body)
                self.assertNotIn("private", err.getvalue())
        with self.assertRaises(ValueError):
            jobs.validate(jobs.loads("[" * 1100 + "]" * 1100))

    def test_reject_invalid_named_dependencies_and_fields(self):
        for draft in (
            SAMPLE + [SAMPLE[1]], [], SAMPLE[0:2],
            [{"id": "x", "text": "X", "after": ["x"]}],
            [dict(SAMPLE[0], after=["qa", "qa"]), *SAMPLE[1:]],
            [*SAMPLE[:2], dict(SAMPLE[2], after=["publish"])],
            [*SAMPLE[:2], dict(SAMPLE[2], review_of="qa")],
            [dict(SAMPLE[2], extra=None)], [dict(SAMPLE[2], criteria=" ")],
            [dict(SAMPLE[2], text="a" * 16000)], [dict(SAMPLE[2], after=[True])],
            [{"id": f"p{i}", "text": "test"} for i in range(51)],
        ):
            with self.subTest(size=len(draft)), self.assertRaises(ValueError):
                jobs.ordered(draft)


class Transactions(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        use_test_vault(self)
        self.enterContext(patch.object(account, "identity", identity))
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        work = folder / "work"
        work.mkdir()
        self.p = Project(work, folder / "state")
        await self.p.create("alpha")
        self.addCleanup(self.p.db.close)
        for name in ("beta", "gamma"):
            other = Project(work, folder / name)
            await other.create()
            self.addCleanup(other.db.close)
            self.p.edit(other.code, member(name))

    async def test_model_preview_reserves_later_assignments_and_leaves_no_database_rows(self):
        p = self.p
        preferred = p.team[p.choose(None)]["name"]
        draft = [dict(id="open", text="First", criteria="Ready"),
                 dict(id="fixed", text="Second", to=preferred, criteria="Done")]
        before = list(p.db.iterdump())
        with patch.object(p, "prepare_delivery", side_effect=AssertionError("unexpected delivery")):
            result = await tools.action(p, "plan", dict(draft=draft, max_tasks=2, max_per_agent=1))
        self.assertNotEqual(result["parts"][0]["to"], preferred)
        self.assertEqual(result["parts"][1]["to"], preferred)
        self.assertEqual(result["provider_quota"], "unknown")
        self.assertEqual(list(p.db.iterdump()), before)
        self.assertNotIn("to", draft[0])

    async def test_model_automatic_author_cannot_take_a_named_reviewers_place(self):
        p = self.p
        reviewer = p.team[p.choose(None)]["name"]
        draft = [dict(id="verify", text="Review", to=reviewer, review_of="work", criteria="Report"),
                 dict(id="work", text="Implement", criteria="Checked")]
        result = await tools.action(p, "plan", dict(draft=draft, max_tasks=2))
        self.assertNotEqual(result["parts"][0]["to"], reviewer)
        self.assertEqual(result["parts"][1]["to"], reviewer)
        self.assertEqual(result["parts"][1]["after"], ["work"])
        self.assertFalse(p.progress())

    async def test_model_rejects_bad_limits_cycles_missing_criteria_and_self_review_atomically(self):
        p = self.p
        first = dict(id="impl", text="Write", criteria="Works", to="beta")
        second = dict(id="test", text="Verify", criteria="Passes", to="gamma", review_of="impl")
        for change in (
            dict(max_tasks=1), dict(max_tasks=0), dict(max_tasks=51), dict(max_tasks="2"),
            dict(max_per_agent=0), dict(max_per_agent=True), dict(max_per_agent=1, draft=[
                first, dict(id="other", text="More", criteria="Done", to="beta")]),
            dict(draft=[first, dict(second, to="beta")]), dict(draft=[dict(first, after=["test"]), second]),
            dict(draft=[first, dict(second, criteria=" ")]), dict(draft=[dict(id="x", text="Write")]),
            dict(draft=[dict(first, id="sk-" + "z" * 25)]), dict(draft=[dict(first, criteria="sk-" + "a" * 30)]),
            dict(confirmed=True), dict(request_review=1)):
            with self.subTest(keys=tuple(change)), self.assertRaises(ValueError):
                await tools.action(p, "plan", dict(draft=[first, second], max_tasks=2, request_review=True) | change)
        self.assertFalse(consent.pending(p))
        self.assertFalse(p.progress())

    async def test_model_review_freezes_routing_across_load_changes_and_prevents_replay(self):
        p = self.p
        draft = [dict(id="build", text="Try", criteria="Report")]
        args = dict(draft=draft, max_tasks=1, request_review=True)
        held = await tools.action(p, "plan", args)
        self.assertEqual(await tools.action(p, "plan", args), held)
        key = held["request"]
        view = await consent.decide(p, key)
        name = view["deliveries"][0]["recipient"]
        p.send("task", "Other work", to=name)
        self.assertNotEqual(p.team[p.choose(None)]["name"], name)
        self.assertEqual(await consent.decide(p, key), view)
        with self.assertRaises(ValueError):
            await consent.decide(p, key, dict(view, draft=dict(view["draft"], max_tasks=5)))
        self.assertFalse(p.progress())
        approved, = await consent.decide(p, key, view)
        self.assertEqual(approved["to"], name)
        with self.assertRaises(ValueError):
            await consent.decide(p, key, view)
        self.assertEqual(len(p.progress()), 1)

    async def test_late_file_or_access_change_requires_a_fresh_plan(self):
        p = self.p
        file = p.root / "note.txt"
        file.write_text("first")
        p.configure(["task", "answer"], [], [], shares=[(file.name, "beta")])
        draft = [dict(id="pre", text="Prepare", criteria="Ready"),
                 dict(id="use", text="Study", criteria="Report", file=file.name)]
        args = dict(draft=draft, max_tasks=2, request_review=True)
        key = (await tools.action(p, "plan", args))["request"]
        view = await consent.decide(p, key)
        self.assertEqual(view["deliveries"][1]["recipient"], "beta")
        file.write_text("second")
        with self.assertRaises(ValueError):
            await consent.decide(p, key, view)
        file.write_text("first")
        p.configure(["task", "answer"], [], [])
        with self.assertRaises(ValueError):
            await consent.decide(p, key, view)
        with self.assertRaises(ValueError):
            await tools.action(p, "plan", args)
        self.assertFalse(p.progress())
        self.assertFalse(p.policy_state()["outbox"])

    async def test_invalid_last_job_cannot_read_the_first_attachment_or_create_requests(self):
        first = {"text": "write", "to": "beta", "file": "note.txt"}
        p = self.p
        (p.root / "note.txt").write_text("test file")
        p.configure(["task", "answer"], ["note.txt"], [])
        before = p.audit()
        with patch("codex_pair.store.read_file", side_effect=AssertionError("premature file read")):
            for fields in (
                {"text": ""}, {"text": " \n "}, {"text": b"bytes"}, {"text": "x" * 16001},
                {"role": "owner"}, {"after": [True]}, {"after": [1, 1]}, {"after": [1.0]},
                {"after": ["1"]}, {"after": [2]}, {"after": (1,)}, {"to": None}, {"file": "../escape"},
                {"review_of": False}, {"source": "not-an-id"}, {"source": "a" * 32, "file": "note.txt"},
            ):
                group = [first, {"text": "test", **fields}]
                with self.subTest(keys=tuple(fields)):
                    with self.assertRaises(ValueError):
                        p.distribute(group)
                    with self.assertRaises(ValueError):
                        await tools.action(p, "distribute", {"jobs": group})
                    with self.assertRaises(ValueError):
                        await consent.group(p, group)
                    with self.assertRaises(ValueError):
                        await consent.submit(p, "distribute", {"jobs": group}, force_review=True)
        self.assertEqual((p.progress(), consent.pending(p), p.audit()), ([], [], before))

    async def test_named_plan_preserves_independent_review_and_original_input(self):
        original = copy.deepcopy(SAMPLE)
        args = cli("plan", json.dumps(original))
        self.assertFalse(args["apply"])
        self.assertEqual(args["order"], ("code", "qa", "publish"))
        group = args["jobs"]
        unchanged = copy.deepcopy(group)
        self.assertEqual(group, planning.import_draft(tools.status(self.p), json.dumps(original)))
        self.assertEqual(group[1]["review_of"], 1)
        self.assertEqual(group[2]["after"], [2])
        self.assertEqual(original, SAMPLE)
        with redirect_stdout(io.StringIO()) as output:
            await terminal.plan(self.p, group, args["order"], False)
        view = json.loads(output.getvalue())["preview"]
        self.assertEqual(self.p.progress(), [])
        self.assertEqual(view["deliveries"][1]["recipient"], "gamma")
        self.assertIn("All tests pass", view["deliveries"][0]["payload"]["text"])
        with (
            patch("sys.stdin.isatty", return_value=True),
            redirect_stdout(io.StringIO()) as output,
            patch("sys.stdout.isatty", return_value=True),
            patch("builtins.input", return_value="yes"),
        ):
            await terminal.plan(self.p, group, args["order"], True)
        parts = self.p.progress(self.p.progress()[0]["batch"])
        self.assertEqual([x["status"] for x in parts], ["queued", "waiting", "waiting"])
        self.assertEqual(parts[1]["review_of"], 1)
        self.assertEqual(group, unchanged)
        self.assertNotIn("criteria", self.p.read(parts[0]["id"]))

    async def test_preview_cannot_commit_after_policy_changes_or_refusal(self):
        p = self.p
        names, draft = jobs.ordered(SAMPLE)

        def revoke(_):
            p.configure(["message"], [], [])
            return "yes"

        with (
            patch("sys.stdin.isatty", return_value=True),
            redirect_stdout(io.StringIO()),
            patch("sys.stdout.isatty", return_value=True),
            patch("builtins.input", side_effect=["no"]),
        ):
            with self.assertRaises(ValueError):
                await terminal.plan(p, draft, names, True)
            with patch("builtins.input", side_effect=revoke), self.assertRaises(ValueError):
                await terminal.plan(p, draft, names, True)
        self.assertEqual(p.progress(), [])
        with self.assertRaises(ValueError):
            planning.import_draft(tools.status(p), json.dumps(SAMPLE))
