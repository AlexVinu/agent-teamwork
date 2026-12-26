"""Git line endings and agent collaboration in mixed Unity checkouts."""

import json
import runpy
import unittest
from pathlib import Path
from unittest.mock import patch

import test_git_edits as fixtures
from codex_pair import changes, git_data as data, git_exchange as ex, git_merge as merge, git_panel
from codex_pair import git_review, git_sync, git_tasks as tasks
from test_git_edits import BODY, CODE, CONFIG, OTHER
from test_git_exchange import ExchangeFixture
from test_network_processes import addresses


def windows(text):
    return text.replace("\n", "\r\n").encode()


class Endings(unittest.IsolatedAsyncioTestCase):
    new = fixtures.Edits.new
    asyncSetUp = fixtures.Edits.asyncSetUp
    reply = fixtures.Edits.reply

    def setup_eol(self, *, attributes=True):
        p = self.a
        if attributes:
            (p.root / ".gitattributes").write_bytes(
                b"*.cs text eol=crlf\n*.cs.meta text eol=crlf\n*.json text eol=crlf\n")
            changes.git(p, "add", ".gitattributes")
            changes.git(p, "commit", "-qm", "Unity text attributes")
        else:
            changes.git(p, "config", "core.autocrlf", "true")
        (p.root / CODE).unlink()
        changes.git(p, "checkout-index", "-u", "--", CODE)
        self.assertEqual((p.root / CODE).read_bytes(), windows(BODY))
        self.assertEqual(changes.git(p, "show", "HEAD:" + CODE), BODY.encode())
        self.assertEqual(changes.git(p, "status", "--porcelain", "--", CODE), b"")
        return changes.configure(p, "commit", [CODE, OTHER, CONFIG])

    def accept(self, key):
        return merge.merge(self.a, key, confirmed=merge.merge(self.a, key))

    async def test_v2_canonical_lf_in_git_and_crlf_in_workspace(self):
        p = self.a
        self.setup_eol()
        key = changes.assign(p, CODE, "edit", to="beta", also=[CONFIG])["id"]
        self.assertEqual(p.read(key)["file"]["content"], BODY)
        body = BODY.replace("1;", "3;")
        self.reply(key, json.dumps({"files": {CODE: windows(body).decode(), CONFIG: '{"damage":3}\r\n'}}))
        self.assertEqual(changes.integrate(p), "committed")
        self.assertNotIn("\r", tasks.review(p, key)["diff"])
        self.accept(key)
        self.assertEqual((p.root / CODE).read_bytes(), windows(body))
        self.assertEqual(changes.git(p, "show", "HEAD:" + CODE), body.encode())
        self.assertEqual((p.root / CONFIG).read_bytes(), b'{"damage":3}\r\n')
        self.assertEqual(changes.git(p, "show", "HEAD:" + CONFIG), b'{"damage":3}\n')
        self.assertEqual(changes.git(p, "status", "--porcelain"), b"")

    async def test_v1_uses_git_bytes_and_honors_repo_local_autocrlf(self):
        p = self.a
        self.setup_eol(attributes=False)
        key = changes.assign(p, CODE, "edit", to="beta")["id"]
        self.assertEqual(p.read(key)["file"]["content"], BODY)
        body = BODY.replace("1;", "4;")
        self.reply(key, json.dumps({"content": windows(body).decode()}))
        self.assertEqual(changes.integrate(p), "committed")
        self.accept(key)
        self.assertEqual((p.root / CODE).read_bytes(), windows(body))
        self.assertEqual(changes.git(p, "show", "HEAD:" + CODE), body.encode())

    async def test_trusted_worktree_is_normalized_without_running_git_in_a_received_copy(self):
        self.setup_eol()
        params = self.a, "beta", self.a.root.parent / "work", [CODE, OTHER], "Add force"
        plan = tasks.start(*params, full_history=True)
        task = tasks.start(*params, full_history=True, confirmed=plan)
        folder = Path(task["directory"])
        (folder / CODE).write_bytes(windows(BODY.replace("1;", "9;")))
        plan = tasks.finish(self.a, task["id"])
        self.assertEqual(list(plan["changes"]), [CODE])
        self.assertNotIn("\r", plan["diff"])
        original = {CODE: ("100644", BODY.encode())}
        with patch.object(data, "git", side_effect=AssertionError("unexpected Git invocation")):
            edited = data.copy_files(folder, original, trusted=True, key=self.a.key)
        self.assertIn(b"\r\n", edited[CODE][1])

    async def test_undeclared_or_mixed_endings_and_real_edits_are_rejected(self):
        p = self.a
        cfg = p.get("git")
        path = p.root / CODE
        path.write_bytes(windows(BODY))
        changes.git(p, "update-index", "--assume-unchanged", "--", CODE)
        with self.assertRaises(ValueError):
            changes.snapshots(p, cfg, [CODE])
        changes.git(p, "update-index", "--no-assume-unchanged", "--", CODE)
        self.setup_eol()
        changes.git(p, "update-index", "--assume-unchanged", "--", CODE)
        path.write_bytes(windows(BODY.replace("1;", "8;")))
        with self.assertRaises(ValueError):
            changes.assign(p, CODE, "edit", to="beta", also=[])
        mixed = b"a\r\nb\n"
        self.assertEqual(data.canonical_text(p.root, CODE, mixed, b"a\nb\n"), mixed)
        with self.assertRaisesRegex(ValueError, "Окончания строк"):
            data.write_tree(p.root, {CODE: ("100644", mixed)}, p.get("git")["base"])
        self.assertFalse(changes.reservations(p))

    async def test_native_crlf_blob_bom_and_real_whitespace_errors(self):
        p = self.a
        before = "\ufeff" + BODY
        (p.root / CODE).write_bytes(windows(before))
        changes.git(p, "commit", "-qam", "Keep BOM and original endings")
        changes.configure(p, "commit", [CODE])
        key = changes.assign(p, CODE, "edit", to="beta", also=[])["id"]
        self.reply(key, json.dumps({"files": {CODE: BODY.replace("1;", "7;")}}))
        self.assertEqual(changes.integrate(p), "committed")
        self.accept(key)
        self.assertEqual(changes.git(p, "show", "HEAD:" + CODE), windows(before.replace("1;", "7;")))
        key = changes.assign(p, CODE, "edit", to="beta", also=[])["id"]
        self.reply(key, json.dumps({"files": {CODE: BODY.replace("}\n", "}  \n")}}))
        self.assertEqual(changes.integrate(p), "blocked")
        self.assertIsNone(tasks.ref_tip(p.root, "teamwork/" + key))

    async def test_script_pair_with_checkout_endings_can_be_reversed(self):
        p = self.a
        self.setup_eol()
        name = "Assets/Boost.cs"
        key = changes.assign(p, name, "add", to="beta", create_script=True)["id"]
        self.reply(key, json.dumps({"files": {name: "public class Boost {}\r\n"}}))
        self.assertEqual(changes.integrate(p), "committed")
        self.accept(key)
        self.assertEqual((p.root / name).read_bytes(), b"public class Boost {}\r\n")
        self.assertEqual(changes.git(p, "show", "HEAD:" + name), b"public class Boost {}\n")
        self.assertEqual(changes.git(p, "status", "--porcelain"), b"")
        self.assertTrue((p.root / (name + ".meta")).read_bytes().endswith(b"\r\n"))
        undo = merge.revert(p, key, confirmed=merge.revert(p, key))
        self.accept(undo["id"])
        self.assertFalse((p.root / name).exists())


class Specialist(ExchangeFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cancel(self.key)
        self.p.edit(self.worker.code, {"name": "helper", "role": "worker", "manager": None,
                                       "areas": ["art", "qa"]})
        self.worker.adopt(self.p.doc, self.p.code)
        self.worker.configure(["task", "answer"], [], [], accept_from=["owner"])
        self.p.configure(["task", "answer"], self.names, [], accept_from=["helper"])
        changes.configure(self.p, "commit", self.names)

    async def test_worktree_and_cli_bind_the_selected_area(self):
        parse = runpy.run_path(str(Path(__file__).resolve().parents[1] / "plugins/codex-pair/main.py"))["parse"]
        with patch("sys.argv", ["pair", "git-start", "helper", "checkout", "--area", "art",
                               "--text", "Edit", "--file", "code.py"]):
            self.assertEqual(parse()["area"], "art")
        args = dict(to="helper", files=self.names, text="art", delivery="local", parallel=False,
                    destination=str(self.home / "art"), full_history=True)
        for area in (None, "code", "art\n", ["art"]):
            with self.assertRaises(ValueError):
                git_panel.perform(self.p, "start", dict(args, area=area))
        plan = git_panel.perform(self.p, "start", dict(args, area="art"))
        with self.assertRaises(ValueError):
            git_panel.perform(self.p, "start", dict(args, area="qa"), confirmed=plan)
        task = git_panel.perform(self.p, "start", dict(args, area="art"), confirmed=plan)
        receipt = self.finish(self.edit(task))
        self.assertEqual(receipt["area"], "art")
        self.assertEqual(tasks.cards(self.p)[0]["area"], "art")
        merge.merge(self.p, task["id"], confirmed=merge.merge(self.p, task["id"]))

    async def test_both_specialists_agree_on_area_before_files_return_and_sync(self):
        self.key = self.start("art", who="helper", area="art")["id"]
        peers = [self.p, self.worker]
        send, receive = self.params(True, addresses(peers))
        with self.assertRaises(ValueError):
            ex.prepare(*receive)
        receive[2]["area"] = "qa"
        request, _ = ex.prepare(*send)
        wrong, _ = ex.prepare(*receive)
        with self.assertRaises(ValueError):
            ex.validate(self.worker, wrong, request["header"])
        self.assertFalse(self.folder.exists())
        receive[2]["area"] = "art"
        await self.transport(send, receive, ex.transfer)
        self.assertEqual(ex.incoming(self.worker, self.key)["area"], "art")
        self.change()
        await self.exchange(False)
        self.finish(self.key, patch=ex.received(self.p, self.key))
        merge.merge(self.p, self.key, confirmed=merge.merge(self.p, self.key))
        send, receive = self.params(True, addresses(peers))
        sender = (self.p, git_sync.OPS[0], send[2])
        target = (self.worker, git_sync.OPS[1], dict(receive[2], destination=self.home / "accepted"))
        result = await self.transport(sender, target, git_sync.transfer)
        self.assertEqual((Path(result["directory"]) / "code.py").read_bytes(), self.expected["code.py"])

    async def test_verdict_is_tied_to_the_reviewers_own_area(self):
        self.key = self.edit(self.start("code", who="dev"))
        task = self.finish(self.key)
        send, receive = self.params(True, addresses([self.p, self.worker]))
        ask = (self.p, git_review.ASK, dict(send[2], reviewer="helper", area="qa"))
        read = (self.worker, git_review.READ, dict(receive[2], area="qa"))
        with self.assertRaises(ValueError):
            git_review.prepare(self.p, git_review.ASK, dict(ask[2], area="other"))
        await self.transport(ask, read, git_review.transfer)
        self.assertEqual(git_review.show(self.worker, self.key)["request"]["area"], "qa")
        send, receive = self.params(False, addresses([self.p, self.worker]))
        reply = (self.worker, git_review.ANSWER, dict(send[2], decision="approve"))
        collect = (self.p, git_review.COLLECT, receive[2])
        await self.transport(reply, collect, git_review.transfer)
        preview = merge.merge(self.p, self.key)
        self.assertEqual(preview["checks"]["peer_review"]["area"], "qa")
        receipt = merge.merge(self.p, task["id"], confirmed=preview)
        self.assertEqual(receipt["state"], "accepted")
