"""Bundle history and return branch validation with the actual Git executable."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codex_pair import changes, git_bundle as bundle, git_data as data, git_exchange as ex
from codex_pair import git_merge, git_tasks as tasks, settings, synchronization
from codex_pair.store import Project
from test_git_exchange import ExchangeFixture
from test_governance import accept, profile


class Bundles(ExchangeFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cancel(self.key)
        self.task = self.start("trusted", who="helper", full_history=True)
        self.key = self.task["id"]

    def params(self, outbound, routes):
        items = super().params(outbound, routes)
        for _, _, args in items:
            args["full_history"] = True
        return items

    async def test_complete_branch_then_incremental_result_via_real_iroh(self):
        p = self.p
        first = await self.exchange()
        self.assertEqual(first["kind"], "history")
        self.assertEqual(data.git(self.folder, "rev-parse", "HEAD").decode().strip(), self.base)
        self.assertTrue((self.folder / "other.txt").exists())
        self.assertEqual(data.git(self.folder, "remote"), b"")
        self.change()
        result = await self.exchange(False)
        self.assertEqual(result["kind"], "result")
        task = tasks.record(p, self.key)
        header = task["received"]
        raw = ex.load(p, "result", header)
        self.assertIn(b"\n-" + self.base.encode(), raw.split(b"\n\n")[0])
        self.assertIsNone(tasks.ref_tip(p.root, task["branch"]))
        # A worker pack is not copied into the owner's object store.
        data.run(p.root, "cat-file", "-e", header["tip"], codes=(1, 128))
        view = tasks.review(p, self.key, patch=ex.received(p, self.key))
        self.assertEqual(view["received_commit"], header["tip"])
        self.assertEqual(view["diff"].count("diff --git "), 2)
        reviewed = self.finish(self.key, patch=ex.received(p, self.key))
        self.assertEqual(reviewed["result"], header["tip"])
        git_merge.merge(p, self.key, confirmed=git_merge.merge(p, self.key))
        for name, value in self.expected.items():
            self.assertEqual((self.root / name).read_bytes(), value)
        self.assertEqual((self.root / "other.txt").read_bytes(), b"keep this out\n")

    async def test_personal_history_denial_and_explicit_reapproval(self):
        p = self.p
        self.cancel(self.key)
        p.configure(["task", "answer"], self.names, [], accept_from=["helper"],
                    shares=[("other.txt", "qa")])
        self.task = self.start("another", who="helper", full_history=True)
        self.key = self.task["id"]
        send, _ = self.params(True, {p.code: "127.0.0.1:34021", self.worker.code: "127.0.0.1:34022"})
        with patch.object(bundle, "create") as create:
            with self.assertRaisesRegex(ValueError, "персональный"):
                ex.prepare(*send)
            create.assert_not_called()
        with self.assertRaisesRegex(ValueError, "ограниченный"):
            ex.prepare(p, "git-send", dict(send[2], full_history=False))

    async def test_no_import_of_mismatched_ref_truncated_pack_or_wrong_base(self):
        raw = bundle.create(self.root, self.base)
        cases = [raw.replace(bundle.REF.encode(), b"refs/heads/another"), raw[:-12],
                 raw.replace(b"@object-format=sha1", b"@object-format=sha1\n@filter=blob:none"),
                 raw.replace(b"\n\nPACK", b"\n" + self.base.encode() + b" refs/heads/extra\n\nPACK")]
        for value in cases:
            with tempfile.TemporaryDirectory() as work, self.assertRaises(ValueError):
                bundle.fetch(Path(work), value, self.base, self.p.key)
        with tempfile.TemporaryDirectory() as work, self.assertRaises(ValueError):
            bundle.fetch(Path(work), raw, self.base, self.p.key, base="a" * 40)
        self.assertEqual(changes.current(self.p)["base"], self.base)

    async def test_old_protected_path_or_secret_blocks_history_even_after_deletion(self):
        p = self.p
        self.cancel(self.key)
        for name, body, error in (("credentials.txt", b"private\n", "Имя похоже"),
                                  ("unused.txt", b"password = 'example-value-1234'\n", "Возможный секрет")):
            changes.git(p, "switch", "-c", "case-" + name, self.base)
            path = self.root / name
            path.write_bytes(body)
            changes.git(p, "add", name)
            changes.git(p, "commit", "-m", "temporary extra")
            before = changes.current(p)["base"]
            path.unlink()
            changes.git(p, "commit", "-am", "retired")
            head = changes.current(p)["base"]
            with self.assertRaisesRegex(ValueError, error):
                bundle.inspect(self.root, head, p.key)
            with self.assertRaisesRegex(ValueError, error):
                bundle.inspect(self.root, before, p.key)
        changes.configure(p, "commit", self.names)
        limited = self.start("limited", who="helper")
        self.assertNotIn(head.encode(), data.git(Path(limited["directory"]), "rev-list", "--all", "--objects"))

    async def test_hidden_commit_metadata_blocks_history(self):
        changes.git(self.p, "commit", "--allow-empty", "-m", "password = 'example-value-1234'")
        changes.git(self.p, "commit", "--allow-empty", "-m", "current")
        with self.assertRaisesRegex(ValueError, "секрет"):
            bundle.inspect(self.root, changes.current(self.p)["base"], self.p.key)

    async def test_unreachable_object_cannot_enter_the_imported_history(self):
        unrelated = data.git(self.root, "hash-object", "-w", "--stdin", data=b"not on branch\n").strip()
        package = bundle.create(self.root, self.base)
        header = package.split(b"\n\n", 1)[0]
        pack = data.git(self.root, "pack-objects", "--stdout", "--revs",
                        data=self.base.encode() + b"\n" + unrelated + b"\n")
        with tempfile.TemporaryDirectory() as work, self.assertRaises(ValueError):
            bundle.fetch(Path(work), header + b"\n\n" + pack, self.base, self.p.key)
        self.assertEqual(changes.current(self.p)["base"], self.base)

    async def test_return_cannot_introduce_a_third_file_or_unreviewed_commit_message(self):
        p = self.p
        plan, _ = self.simulate()
        self.assertIn("other.txt", plan["history"]["paths"])
        self.assertIn("private subject", plan["history"]["commits"][self.base])
        self.change()
        send, receive = self.params(False, {p.code: "127.0.0.1:34021", self.worker.code: "127.0.0.1:34022"})
        approved, _ = ex.prepare(*send)
        view, _ = ex.prepare(*receive)
        for path, content in (("other.txt", b"extra\n"), ("code.py", b"n = 2\n")):
            tree = data.write_tree(self.folder, {path: ("100644", content)}, self.base)
            extra = data.oid(data.git(self.folder, "commit-tree", tree, "-p", self.base,
                                       "-m", "unapproved", date=self.task["created"]))
            raw = bundle.create(self.folder, extra, base=self.base)
            header = dict(approved["header"], sha256=data.digest(raw), size=len(raw), tip=extra)
            with self.assertRaises(ValueError):
                ex.persist(p, view, header, raw)
            data.run(p.root, "cat-file", "-e", extra, codes=(1, 128))
            self.assertFalse(tasks.record(p, self.key).get("received"))
        self.assertEqual(changes.current(p)["base"], self.base)

    async def test_return_uses_a_verified_base_even_if_local_git_metadata_is_broken(self):
        self.simulate()
        self.change()
        (self.folder / ".git/config").write_bytes(b"invalid\n")
        response, _ = self.simulate(False)
        self.assertEqual(tasks.record(self.p, self.key)["received"]["tip"], response["header"]["tip"])
        self.assertIn("diff --git a/code.py", response["diff"])

    async def test_checkout_and_return_use_attributes_from_the_verified_bundle(self):
        self.cancel(self.key)
        p = self.p
        (p.root / "lib/.gitattributes").write_bytes(b"*.json text eol=crlf\n")
        changes.git(p, "add", "lib/.gitattributes")
        changes.git(p, "commit", "-qm", "Windows checkout")
        self.base = changes.configure(p, "commit", self.names)["base"]
        self.task = self.start("with-attributes", who="helper", full_history=True)
        self.key = self.task["id"]
        self.simulate()
        name = "lib/settings.json"
        self.assertEqual((self.folder / name).read_bytes(), b'{"value": 1}\r\n')
        (self.folder / ".git/config").write_bytes(b"invalid\n")
        (self.folder / "lib/.gitattributes").write_bytes(b"*.json -text\n")
        (self.folder / name).write_bytes(b'{"value": 2}\r\n')
        result, _ = self.simulate(False)
        self.assertNotIn("\r", result["diff"])
        reviewed = self.finish(self.key, patch=ex.received(p, self.key))
        self.assertEqual(reviewed["result"], result["header"]["tip"])
        git_merge.merge(p, self.key, confirmed=git_merge.merge(p, self.key))
        self.assertEqual(changes.git(p, "show", "HEAD:" + name), self.expected[name])
        self.assertEqual((self.root / name).read_bytes(), b'{"value": 2}\r\n')
        self.assertEqual(changes.git(p, "status", "--porcelain"), b"")

    async def test_limits_before_checkout_and_permitted_object_format(self):
        raw = bundle.create(self.root, self.base)
        with patch.object(bundle, "MAX_ITEM", 3), self.assertRaises(ValueError):
            bundle.inspect(self.root, self.base, self.p.key)
        with patch.object(bundle, "MAX_COMMITS", 0), self.assertRaises(ValueError):
            bundle.inspect(self.root, self.base, self.p.key)
        with patch.object(bundle, "MAX_BUNDLE", 4), self.assertRaises(ValueError):
            bundle.validate_header(raw, self.base, None, self.p.key)
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            data.git(folder, "init", "-q", "--template=", "-b", "main", "--object-format=sha256")
            tree = data.write_tree(folder, {"code.py": ("100644", b"n = 3\n")})
            oid = data.oid(data.git(folder, "commit-tree", tree, "-m", "sha256", date=946684800))
            packet = bundle.create(folder, oid)
            with tempfile.TemporaryDirectory() as target:
                report = bundle.fetch(Path(target), packet, oid, None)
                self.assertEqual(report["paths"], ["code.py"])
                self.assertEqual(len(oid), 64)

    async def test_signed_membership_and_direction_checks_before_sharing(self):
        a = Project(self.root, self.home / "managed-owner")
        b = Project(self.worker.root, self.home / "managed-worker")
        await a.create("owner", model="managed")
        await b.create()
        self.addCleanup(a.db.close)
        self.addCleanup(b.db.close)
        invitation = accept(a, settings.member(a, b.code, profile("helper")))
        confirmed = accept(b, invitation)
        accept(a, confirmed)
        a.configure(["task", "answer"], self.names, [], accept_from=["helper"],
                    directions={b.code: ["out.task", "in.answer", "out.file", "in.file"]})
        b.configure(["task", "answer"], [], [], accept_from=["owner"],
                    directions={a.code: ["in.task", "out.answer", "in.file", "out.file"]})
        changes.configure(a, "commit", self.names)
        args = a, "helper", self.home / "managed", self.names, "Change both"
        with self.assertRaises(ValueError):
            tasks.start(*args, full_history=True)
        synchronization.record(a, b.code, confirmed, "current")
        synchronization.record(b, a.code, confirmed, "current")
        plan = tasks.start(*args, full_history=True)
        task = tasks.start(*args, full_history=True, confirmed=plan)
        params = dict(id=task["id"], full_history=True, listen="127.0.0.1:34021",
                      route="127.0.0.1:34022", internet=False)
        preview = await ex.transfer(a, "git-send", params)
        self.assertIn("other.txt", preview["history"]["paths"])
        with a.transaction():
            synchronization.invalidate(a, b.code)
        with patch.object(bundle, "create") as create:
            with self.assertRaises(ValueError):
                await ex.transfer(a, "git-send", params, confirmed=preview)
            create.assert_not_called()
