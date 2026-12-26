"""Atomic agent revisions on a synthetic Unity repository. No sign-in or cloud calls."""

import copy
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import test_team
from codex_pair import account, changes, consent, controls, git_data as data, git_edits as edits
from codex_pair import git_merge as merge, git_review, git_tasks as tasks, screens, tools

CODE = "Assets/Game Play/Jump.cs"
CONFIG = "Assets/Данные/Hero.json"
META = CODE + ".meta"
OTHER = "Assets/Game Play/Score.cs"
ASSET = "Assets/Image.png"
BODY = "public class Jump : UnityEngine.MonoBehaviour { public int Power = 1; }\n"
INITIAL = {CODE: BODY, CONFIG: '{"damage":1}\n', META: "fileFormatVersion: 2\nguid: " + "a"*32 + "\n",
           OTHER: "public class Score : UnityEngine.MonoBehaviour { public int Points = 0; }\n"}
UPDATED = {CODE: BODY.replace("= 1", "= 2"), CONFIG: '{"damage":2}\n'}


def seed(p):
    for name, body in {**INITIAL, "ProjectSettings/ProjectVersion.txt": "m_EditorVersion: 6000.6.9f1\n",
                       ".gitignore": "/Library/\n/Temp/\n/Logs/\n*.bak\n",
                       "Packages/manifest.json": '{"dependencies":{}}\n'}.items():
        (p.root / name).parent.mkdir(exist_ok=True, parents=True)
        (p.root / name).write_bytes(body.encode())
    (p.root / ASSET).write_bytes(b"fixture\0" * 10000)
    changes.git(p, "init", "-q", "--template=", "-b", "main")
    changes.git(p, "add", ".")
    changes.git(p, "commit", "-qm", "Synthetic Unity project")
    p.configure(["task", "answer"], list(INITIAL), [])
    return changes.configure(p, "commit", list(INITIAL))["base"]


class Edits(unittest.IsolatedAsyncioTestCase):
    new = test_team.Team.new

    async def asyncSetUp(self):
        await test_team.Team.asyncSetUp(self)
        self.base = seed(self.a)
        self.b.configure(["task", "answer"], [], [], accept_from=["alpha"])
        self.c.configure(["task", "answer"], [], [], accept_from=["alpha"])
        self.args = dict(file=CODE, text="Change jump and damage", to="beta", also=[CONFIG])

    def send(self):
        return changes.assign(self.a, **self.args)["id"]

    def reply(self, key, text, peer=None):
        worker = peer or self.b
        worker.receive(self.a.code, self.a.read(key))
        out = worker.send("answer", text, parent=key)[0]
        self.a.receive(worker.code, worker.read(out["id"]))
        return out["id"]

    async def test_one_consent_both_files_one_branch_and_canonical_merge(self):
        a = self.a
        request = await consent.submit(a, "edit", self.args)
        self.assertEqual(request["status"], "needs_confirmation")
        self.assertFalse(tasks.active(a))
        plan = await consent.decide(a, request["request"])
        for path in UPDATED:
            self.assertIn(INITIAL[path], controls.dispatch_summary(plan))
        key = (await consent.decide(a, request["request"], plan))["id"]
        self.assertEqual(set(changes.reservations(a)), set(UPDATED))
        self.assertEqual(screens.snapshot(a)["edits"][0]["state"], "pending")
        with self.assertRaises(ValueError):
            changes.assign(a, CONFIG, "other", to="gamma")
        packet = json.loads(a.prepare_delivery(self.b.code, key))
        prompt = account.prompt_for(packet)
        self.assertIn(CONFIG, prompt)
        self.assertNotIn(ASSET, prompt)
        self.assertNotIn(self.base, prompt)
        answer = self.reply(key, json.dumps({"files": UPDATED}))
        self.assertEqual(changes.integrate(a), "committed")
        self.assertIsNone(changes.integrate(a))
        view = await tools.action(a, "review", {"id": key})
        consent.remember(a, "review", view)
        self.assertEqual(a.get(consent.EXPOSURE)["items"][0]["id"], answer)
        self.assertEqual(view["paths"], sorted(UPDATED))
        self.assertEqual(changes.current(a)["base"], self.base)
        self.assertEqual(tasks.ref_tip(a.root, "teamwork/" + key), view["commit"])
        git_review.verify_diff(a, sorted(UPDATED), view["diff"].encode())
        self.assertEqual(changes.git(a, "rev-parse", view["commit"]+"^").strip().decode(), self.base)
        accepted = merge.merge(a, key, confirmed=merge.merge(a, key))
        self.assertEqual(accepted["state"], "accepted")
        self.assertFalse(changes.reservations(a))
        self.assertEqual((a.root/ASSET).read_bytes(), b"fixture\0"*10000)
        for name, body in UPDATED.items():
            self.assertEqual((a.root/name).read_bytes(), body.encode())
        self.assertEqual((a.root/META).read_bytes(), INITIAL[META].encode())

    async def test_personal_grant_checked_before_read_and_automatic_routing(self):
        a = self.a
        a.configure(["task", "answer"], [CODE], [], shares=[(CONFIG, "gamma")])
        changes.configure(a, "commit", [CODE, CONFIG])
        with patch.object(changes, "snapshots") as snapshot, self.assertRaises(ValueError):
            self.send()
        snapshot.assert_not_called()
        key = changes.assign(a, CODE, "edit", also=[CONFIG])["id"]
        self.assertEqual(a.read(key)["to"], self.c.code)
        a.configure(["task", "answer"], [CODE], [])
        self.assertIsNone(a.prepare_delivery(self.c.code, key))
        self.assertEqual(tasks.record(a, key)["state"], "cancelled")
        self.assertFalse(changes.reservations(a))

    async def test_revoke_regrant_and_cancel_cannot_restart_a_delivery(self):
        a = self.a
        key = self.send()
        a.configure(["task", "answer"], [], [])
        a.configure(["task", "answer"], list(INITIAL), [])
        self.assertIsNone(a.prepare_delivery(self.b.code, key))
        self.assertFalse(changes.reservations(a))
        key = self.send()
        tasks.cancel(a, key, confirmed=tasks.cancel(a, key))
        self.assertIsNone(a.prepare_delivery(self.b.code, key))
        self.assertFalse(changes.reservations(a))
        with self.assertRaises(ValueError):
            self.reply(key, json.dumps({"files": UPDATED}))

    async def test_stale_preview_local_and_bad_packets(self):
        a = self.a
        before = await consent.dispatch(a, "edit", self.args)
        (a.root / CONFIG).write_bytes(b"{}\n")
        with self.assertRaises(ValueError):
            await consent.dispatch(a, "edit", self.args, confirmed=before)
        self.assertFalse(changes.reservations(a))
        (a.root / CONFIG).write_bytes(INITIAL[CONFIG].encode())
        key = self.send()
        for bad in ([{"name": CODE, "content": "duplicate"}], [3], {},
                    [{"name": CONFIG, "content": "x"*65536}], [{"name": "../x", "content": "wrong"}]):
            packet = copy.deepcopy(a.read(key))
            packet["file"]["related"] = bad
            with self.assertRaises(ValueError):
                self.b.receive(a.code, packet)
        packet = copy.deepcopy(a.read(key))
        packet["file"]["related"][0]["content"] = "sk-" + "0"*28
        with self.assertRaises(ValueError):
            self.b.visible(packet)
        with self.assertRaises(ValueError):
            account.prompt_for(packet)
        changes.configure(a, "commit", list(INITIAL), delivery="local")
        self.assertIsNone(a.prepare_delivery(self.b.code, key))
        with patch.object(changes, "snapshots") as read, self.assertRaises(ValueError):
            self.send()
        read.assert_not_called()

    async def test_invalid_reply_never_creates_a_partial_branch(self):
        for raw in ('{}', '{"files":{},"files":{}}', json.dumps({"files": {CODE: "new", OTHER: "bad"}}),
                    json.dumps({"files": {CODE: "new", CONFIG: "invalid"}}),
                    json.dumps({"files": {CONFIG: 1}})):
            key = self.send()
            self.reply(key, raw)
            self.assertEqual(changes.integrate(self.a), "blocked")
            self.assertIsNone(tasks.ref_tip(self.a.root, "teamwork/"+key))
            self.assertFalse(changes.reservations(self.a))
        self.assertEqual(changes.current(self.a)["base"], self.base)

    async def test_guid_and_lfs_pointer_cannot_be_substituted(self):
        key = changes.assign(self.a, CODE, "bad", to="beta", also=[META])["id"]
        self.reply(key, json.dumps({"files": {CODE: UPDATED[CODE], META: INITIAL[META].replace("a"*32,"b"*32)}}))
        self.assertEqual(changes.integrate(self.a), "blocked")
        key = changes.assign(self.a, META, "bad", to="beta")["id"]
        self.reply(key, json.dumps({"content": "guid: " + "b"*32 + "\n"}))
        self.assertEqual(changes.integrate(self.a), "blocked")
        with self.assertRaises(ValueError):
            data.unchanged_identity(CODE, b"version https://git-lfs.github.com/spec/v1\n", b"new")

    async def test_small_git_diff_for_a_large_script_is_scoped_and_rechecked(self):
        body = "// fixture\n"*3000 + BODY
        original = {CODE: ("100644", body.encode())}
        target = {CODE: ("100644", body.replace("= 1", "= 2").encode())}
        diff = data.patch_for(original, target, self.a.key)
        compact = b"".join(row for row in diff.splitlines(keepends=True) if not row.startswith(b"index "))
        self.assertLess(len(compact), 512)
        with self.assertRaises(ValueError):
            data.apply_patch(original, compact, self.a.key)
        for bad in (compact.replace(CODE.encode(), OTHER.encode()), compact+compact, compact[:-13]):
            with self.assertRaises(ValueError):
                edits.response(original, json.dumps({"patch":bad.decode()}), self.a.key)
        result, canonical = edits.response(original, json.dumps({"patch":compact.decode()}), self.a.key)
        self.assertEqual((result, canonical), (target, diff))
        (self.a.root / CODE).write_bytes(body.encode())
        changes.git(self.a, "commit", "-qam", "Longer script")
        changes.configure(self.a, "commit", list(INITIAL))
        key = changes.assign(self.a, CODE, "change", to="beta", also=[])["id"]
        self.reply(key, json.dumps({"patch":compact.decode()}))
        self.assertEqual(changes.integrate(self.a), "committed")
        self.assertEqual(edits.inspect(self.a, key)["diff"].encode(), canonical)

    async def test_parallel_replies_after_owner_accepts_first_task(self):
        a = self.a
        first = self.send()
        second = changes.assign(a, OTHER, "update score", to="gamma", also=[])["id"]
        self.reply(first, json.dumps({"files": UPDATED}))
        self.assertEqual(changes.integrate(a), "committed")
        merge.merge(a, first, confirmed=merge.merge(a, first))
        self.reply(second, json.dumps({"files": {OTHER: INITIAL[OTHER].replace("0", "7")}}), self.c)
        self.assertEqual(changes.integrate(a), "committed")
        self.assertEqual(tasks.record(a, second)["base"], self.base)
        merge.merge(a, second, confirmed=merge.merge(a, second))
        self.assertIn("7", (a.root / OTHER).read_text())
        self.assertEqual((a.root / CODE).read_text(), UPDATED[CODE])

    async def test_worktree_ignores_only_ignored_unity_caches(self):
        a, folder = self.a, self.root / "unity-worktree"
        params = a, "beta", folder, [CODE], "Change jump"
        plan = tasks.start(*params, full_history=True)
        key = tasks.start(*params, full_history=True, confirmed=plan)["id"]
        for name in ("Library", "Temp", "Logs"):
            (folder/name).mkdir()
            (folder/name/"cache").write_bytes(b"binary\0")
        (folder/CODE).write_bytes(UPDATED[CODE].replace("\n", "\r\n").encode())
        other = folder/"other.bak"
        other.write_bytes(b"ignore")
        with self.assertRaisesRegex(ValueError, "пределами"):
            tasks.finish(a,key)
        other.unlink()
        view = tasks.finish(a,key)
        self.assertEqual(list(view["changes"]), [CODE])
        self.assertNotIn("cache", view["diff"])
        (folder/CODE).write_bytes(UPDATED[CODE].replace("\n", "  \r\n").encode())
        with self.assertRaises(ValueError):
            tasks.finish(a, key)

    async def test_path_aliases_and_nested_or_controlled_paths(self):
        for names in ([CODE, CODE.upper()], ["Assets/.git/hidden"], ["Assets/A\u202eB.cs"],
                      ["Assets/../evil"], ["Assets/Bad\nName.cs"], ["-unsafe"]):
            with self.assertRaises(ValueError):
                data.paths(names)
