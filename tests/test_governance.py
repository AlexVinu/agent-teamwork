"""Independent test keyrings and signed decisions. No real accounts or cloud."""

import asyncio
import copy
import hashlib
import json
import tempfile
import unittest
from contextlib import AsyncExitStack
from pathlib import Path
from unittest.mock import patch

from codex_pair import account, quarantine, settings, synchronization
from codex_pair import governance as gov
from codex_pair.link import Link
from codex_pair.local import LocalLink
from codex_pair.membership import join_notice, sign, validate
from codex_pair.store import Project
from fake_vault import use_test_vault
from test_network_processes import addresses, listening


async def identity(salt):
    return hashlib.sha256(salt).hexdigest()


def profile(name, **changes):
    return {
        "name": name,
        "role": "Рецензент",
        "skills": ["Логика"],
        "status": "Готов",
        "instructions": "Do not run any tools.",
        "manager": None,
        "areas": [],
        "routing": ["assign", "work"],
        **changes,
    }


def revise(p, key, **changes):
    item = dict(p.team[key], **changes)
    item.pop("version")
    return settings.member(p, key, item)


def accept(p, draft):
    view = settings.plan(p, draft)
    return settings.approve(p, draft, view)


def permit(p, *others):
    p.configure(
        ["message", "task", "answer"],
        [],
        [],
        directions={
            peer.code: [
                "in.message",
                "out.message",
                "in.task",
                "out.task",
                "in.answer",
                "out.answer",
            ]
            for peer in others
        },
    )


class Governance(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        use_test_vault(self)
        self.enterContext(patch.object(account, "identity", identity))
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.a, self.b, self.c, self.d = [
            await self.new(n) for n in ("alpha", "beta", "gamma", "delta")
        ]

    async def new(self, name, model=None):
        root = self.temp / name
        root.mkdir()
        p = Project(root, self.temp / (name + "-db"))
        await p.create(name if model else None, model=model)
        self.addCleanup(p.db.close)
        return p

    async def reopen(self, p):
        again = Project(p.root, p.state)
        await again.verify()
        self.addCleanup(again.db.close)
        return again

    def begin(self, model):
        a, b, c = self.a, self.b, self.c
        doc = gov.start(a.key, "alpha", model)
        a.adopt(doc, a.code)
        self.assertEqual(gov.mode(a.doc), model)
        self.assertEqual(a.policy["directions"], {})
        first = accept(a, settings.member(a, b.code, profile("beta")))
        self.assertEqual(len(a.team), 1)
        second = accept(b, first)
        accept(a, second)
        incoming = accept(a, settings.member(a, c.code, profile("gamma")))
        if model == "equal":
            incoming = accept(b, incoming)
        complete = accept(c, incoming)
        accept(a, complete)
        accept(b, complete)
        for p in (a, b, c):
            self.assertEqual(p.doc, complete)
            self.assertEqual(p.policy["directions"], {})
        return a, b, c

    async def test_creation_and_legacy_migration_preserves_local_grants(self):
        for model in ("managed", "equal"):
            first = await self.new(model, model)
            self.assertEqual(gov.mode(first.doc), model)
            self.assertEqual(
                gov.heads(first.doc), [first.code] if model == "managed" else []
            )
        a = self.a
        b, c = self.b, self.c
        old = sign(
            a.key,
            {
                a.code: {
                    "role": "owner",
                    "name": "alpha",
                    "manager": None,
                    "areas": [],
                },
                b.code: {
                    "role": "worker",
                    "name": "beta",
                    "manager": a.code,
                    "areas": [],
                },
                c.code: {
                    "role": "observer",
                    "name": "gamma",
                    "manager": None,
                    "areas": [],
                },
            },
            10,
        )
        for p in (a, b, c):
            p.adopt(old, a.code)
        b.configure(
            ["task", "answer"], [], [], directions={a.code: ["in.task", "out.answer"]}
        )
        policy = b.policy
        draft = accept(a, settings.rules(a, "equal", []))
        self.assertFalse(gov.modern(a.doc))
        with self.assertRaises(ValueError):
            b.adopt(draft, a.code)
        joined = accept(b, draft)
        with self.assertRaises(ValueError):
            a.adopt(joined, a.code)
        result = accept(c, joined)
        for p in (a, b):
            accept(p, result)
        self.assertEqual(b.policy, policy)
        self.assertEqual(a.team[b.code]["routing"], ["work"])
        self.assertEqual(a.team[c.code]["routing"], [])
        self.assertNotIn("across", a.team[a.code]["routing"])
        with self.assertRaises(ValueError):
            a.adopt(sign(a.key, old["members"], 100), a.code)
        self.assertEqual(a.doc, result)

    async def test_equal_creator_cannot_assign_titles_or_manage_peers(self):
        a, b, c = self.begin("equal")
        self.assertFalse(gov.heads(a.doc))
        self.assertIn("Равноправный", join_notice(a.doc, a.code, c.code))
        with self.assertRaises(ValueError):
            revise(a, b.code, role="different")
        with self.assertRaises(ValueError):
            a.edit(c.code, None)
        with self.assertRaises(ValueError):
            a.quarantine(b.code, True, a.doc["revision"])
        with self.assertRaises(ValueError):
            settings.hold(a, b.code, True)
        doc = accept(b, revise(b, b.code, status="Занят"))
        synchronization.reconcile(a, b.code, doc)
        self.assertEqual(a.team[b.code]["version"], 2)
        self.assertEqual(a.team[a.code]["version"], 1)
        self.assertEqual(gov.author(doc), b.code)
        self.assertFalse(a.allowed(b.code))
        with self.assertRaises(ValueError):
            a.send("task", "unapproved", to="beta")
        synchronization.reconcile(c, a.code, doc)
        self.assertEqual(c.doc, b.doc)

    async def test_managed_two_heads_and_explicit_scope_consent(self):
        a, b, c = self.begin("managed")
        permit(c, a)
        old = c.policy
        first = accept(a, settings.rules(a, "managed", [a.code, b.code]))
        self.assertIn("неравноправный", settings.summary(settings.plan(b, first)))
        second = accept(b, first)
        self.assertEqual(gov.inspect(second, a.code, partial=True), {c.code})
        with self.assertRaises(ValueError):
            validate(second, a.code)
        doc = accept(c, second)
        accept(a, doc)
        accept(b, doc)
        self.assertEqual(set(gov.heads(b.doc)), {a.code, b.code})
        self.assertEqual(c.policy, old)
        latest = accept(
            b, revise(b, c.code, skills=["Идеи"], instructions="A public note")
        )
        for p in (a, c):
            synchronization.reconcile(p, b.code, latest)
        self.assertEqual(c.team[c.code]["skills"], ["Идеи"])
        self.assertEqual(c.policy, old)
        self.assertFalse(c.allowed(b.code))
        with self.assertRaises(ValueError):
            revise(c, c.code, role="head")
        change = accept(b, revise(b, c.code, areas=["qa"]))
        with self.assertRaises(ValueError):
            c.adopt(change, a.code)
        result = accept(c, change)
        accept(b, result)
        self.assertEqual(c.policy, old)
        self.assertEqual(c.team[c.code]["areas"], ["qa"])
        self.assertEqual(gov.author(c.doc), b.code)
        held = accept(b, settings.hold(b, c.code, True))
        quarantine.accept(c, b.code, quarantine.notice(b, c.code))
        self.assertTrue(c.paused())
        self.assertEqual(held["suspended"], [c.code])
        active = accept(b, settings.hold(b, c.code, False))
        synchronization.reconcile(c, b.code, active)
        self.assertFalse(c.paused())
        self.assertEqual(c.policy, old)

    async def test_settings_tamper_missing_votes_and_stale_review(self):
        a, b, c = self.begin("managed")
        original = a.doc
        proposal = accept(a, settings.rules(a, "equal", []))
        before = settings.plan(b, proposal)
        with self.assertRaises(ValueError):
            settings.approve(b, proposal, dict(before, sign=False))
        for change in (
            lambda d: d["members"][b.code].update(status="tampered"),
            lambda d: d["proof"][-1].update(previous="0" * 64),
            lambda d: d["proof"][0].update(author=c.code),
            lambda d: d["proof"][-1]["signatures"].update({b.code: "a" * 128}),
            lambda d: d.update(leak="private"),
            lambda d: d["proof"][-1].update(revision=123),
            lambda d: d["proof"][-1].update(project=c.code),
        ):
            draft = copy.deepcopy(proposal)
            change(draft)
            with self.assertRaises(ValueError):
                settings.plan(b, draft)
        permit(b, c)
        with self.assertRaises(ValueError):
            settings.approve(b, proposal, before)
        self.assertEqual(b.doc, original)
        self.assertEqual(a.doc, original)
        unsigned = settings.rules(a, "equal", [])
        with self.assertRaises(ValueError):
            settings.plan(b, unsigned)
        self.assertNotIn(str(a.root), json.dumps(proposal))
        self.assertNotIn(a.key.to_bytes().hex(), json.dumps(proposal))
        self.assertNotIn("directions", json.dumps(proposal))

    async def test_withdrawal_survives_restart_and_incoming_settings(self):
        a, b, c = self.begin("equal")
        permit(a, b)
        b.configure(
            ["task", "answer"],
            [],
            ["alpha"],
            daily=1,
            directions={a.code: ["in.task", "out.answer"]},
        )
        task = a.read(a.send("task", "private", to="beta")[0]["id"])
        synchronization.record(b, a.code, a.doc, "current")
        b.receive(a.code, task)
        link = Link(b, 1)
        self.assertTrue(b.claim_task(task, epoch=link.epoch))
        settings.pause(b)
        again = await self.reopen(b)
        self.assertTrue(again.paused())
        self.assertFalse(link.permitted(task))
        self.assertFalse(again.running_task(task))
        with self.assertRaises(ValueError):
            again.send("answer", "late", parent=task["id"])
        earlier = settings.resume_plan(again)
        changed = accept(c, revise(c, c.code, status="away"))
        again.adopt(changed, a.code)
        self.assertTrue(again.paused())
        with self.assertRaises(ValueError):
            settings.resume(again, earlier)
        settings.resume(again, settings.resume_plan(again))
        self.assertFalse(again.paused())
        self.assertFalse(link.permitted(task))
        self.assertEqual(b.auto_usage()["used"], 1)

    async def test_fork_stops_work_until_all_confirm_resolution(self):
        a, b, c = self.begin("equal")
        permit(a, b, c)
        permit(b, a, c)
        first = accept(a, revise(a, a.code, status="red"))
        second = accept(b, revise(b, b.code, status="blue"))
        for p, peer, doc in ((a, b, second), (b, a, first)):
            with self.assertRaisesRegex(ValueError, "расходятся"):
                synchronization.reconcile(p, peer.code, doc)
            self.assertTrue(p.paused())
            with self.assertRaises(ValueError):
                p.send("task", "stop", to="gamma")
        reopened = await self.reopen(a)
        self.assertTrue(reopened.paused())
        proposed = accept(reopened, settings.resolve(reopened))
        second_approval = accept(b, proposed)
        with self.assertRaises(ValueError):
            validate(second_approval, a.code)
        result = accept(c, second_approval)
        for p in (a, b):
            accept(p, result)
            self.assertFalse(p.paused())
            self.assertEqual(p.doc, result)
        self.assertEqual(b.team[a.code]["status"], "red")
        self.assertEqual(a.team[b.code]["status"], "Готов")
        with self.assertRaises(ValueError):
            synchronization.reconcile(b, a.code, first)

    async def test_missed_updates_replayed_from_a_verified_third_peer(self):
        a, b, c = self.begin("equal")
        permit(c, b)
        before = c.doc
        for n in range(3):
            revised = accept(a, revise(a, a.code, status=f"Version {n}"))
        synchronization.reconcile(b, a.code, revised)
        self.assertEqual(c.doc, before)
        synchronization.reconcile(c, b.code, b.doc)
        self.assertEqual(c.team[a.code]["status"], "Version 2")
        self.assertEqual(c.team[a.code]["version"], 4)
        self.assertFalse(c.allowed(a.code))
        self.assertNotIn("Version 1", json.dumps(c.doc))
        with self.assertRaises(ValueError):
            c.adopt(before, a.code)

    async def test_signed_settings_travel_between_three_endpoints(self):
        a, b, c = self.begin("equal")
        for p in (a, b, c):
            permit(p, *[other for other in (a, b, c) if other != p])
        routes = addresses([a, b, c])
        async with asyncio.timeout(30), AsyncExitStack() as stack:
            active = [
                await stack.enter_async_context(listening(p, routes[p.code], routes))
                for p in (a, b, c)
            ]
            doc = accept(b, revise(b, b.code, status="online"))
            item = b.send("message", "check", to="alpha")[0]["id"]
            await active[1].deliver(a.code, item)
            self.assertEqual(a.doc, doc)
            self.assertEqual(a.visible(a.read(item))["text"], "check")
            second = a.send("task", "relayed", to="gamma")[0]["id"]
            await active[0].deliver(c.code, second)
            self.assertEqual(c.doc, doc)
            self.assertEqual(c.visible(c.read(second))["text"], "relayed")
            self.assertEqual(c.sync_status()[a.code]["state"], "current")

    async def test_cli_decision_rechecks_key_and_explicit_approval(self):
        import contextlib
        import io
        import sys

        a = await self.new("ordinary", "managed")
        b = self.b
        sample = self.temp / "member.json"
        sample.write_text(json.dumps(profile("beta")))
        request = self.temp / "invitation.json"
        reply = self.temp / "reply.json"
        with (
            contextlib.redirect_stdout(io.StringIO()) as output,
            patch.object(sys.stdout, "isatty", return_value=True),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch("builtins.input", return_value="no") as answer,
        ):
            with self.assertRaises(ValueError):
                await settings.cli(a, "member", path=sample, key=b.code)
            self.assertFalse(a.get(settings.PENDING))
            answer.return_value = "yes"
            await settings.cli(a, "member", path=sample, key=b.code)
            self.assertEqual(len(a.team), 1)
            await settings.cli(a, "export", path=request, current=False)
            await settings.cli(b, "review", path=request)
            await settings.cli(b, "export", path=reply, current=True)
            await settings.cli(a, "review", path=reply)
            self.assertEqual(a.doc, b.doc)
            await settings.cli(b, "show")
            await settings.cli(b, "pause")
            self.assertTrue(b.paused())
            await settings.cli(b, "resume")
            self.assertFalse(b.paused())
            self.assertNotIn(a.key.to_bytes().hex(), output.getvalue())
            self.assertNotIn(b.key.to_bytes().hex(), output.getvalue())
        with self.assertRaises(FileExistsError):
            from codex_pair.membership import private_file

            private_file(request, b"blocked")

    async def test_removed_then_readded_identity_loses_grants_while_offline(self):
        a, b, c = self.begin("managed")
        b.configure(
            ["message", "task", "answer"],
            [],
            ["gamma"],
            accept_from=["gamma"],
            directions={c.code: ["in.task", "in.file", "out.answer"]},
        )
        before = b.doc
        permit(c, b)
        request = c.send("task", "do not resume", to="beta")[0]["id"]
        synchronization.record(b, c.code, c.doc, "current")
        b.receive(c.code, c.read(request))
        removed = accept(a, settings.member(a, c.code, None))
        self.assertNotIn(c.code, removed["members"])
        invitation = accept(a, settings.member(a, c.code, profile("gamma")))
        latest = accept(c, invitation)
        accept(a, latest)
        self.assertEqual(b.doc, before)
        synchronization.reconcile(b, a.code, latest)
        self.assertIn(c.code, b.team)
        self.assertNotIn(c.code, b.policy["directions"])
        self.assertNotIn(c.code, b.policy["auto"])
        self.assertNotIn(c.code, b.policy["accept_from"])
        self.assertEqual(c.policy["types"], [])
        self.assertFalse(c.allowed(b.code))
        self.assertEqual(
            b.db.execute("SELECT status FROM q WHERE id=?", (request,)).fetchone()[0],
            "revoked",
        )
        self.assertFalse(b.allowed(c.code))

    async def test_policy_cli_directions_need_explicit_confirmation(self):
        import contextlib
        import io
        import runpy
        import sys
        from unittest.mock import AsyncMock

        from codex_pair.dashboard import ENTRY

        a, b, c = self.begin("equal")
        with patch.object(sys, "path", list(sys.path)):
            main = runpy.run_path(str(ENTRY), run_name="test")
        command = [
            "pair",
            "--project",
            str(b.root),
            "policy",
            "--grant",
            "alpha",
            "in.task",
            "--grant",
            "alpha",
            "out.answer",
        ]
        with (
            contextlib.redirect_stdout(io.StringIO()) as output,
            patch.object(sys.stdout, "isatty", return_value=True),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(sys, "argv", command),
            patch("builtins.input", return_value="no") as answer,
            patch.object(main["Agent"], "connect", AsyncMock(return_value=None)),
            patch.dict(
                main["execute"].__globals__,
                Project=lambda root, agent: Project(root, b.state),
            ),
        ):
            with self.assertRaises(ValueError):
                await main["execute"](main["parse"]())
            self.assertFalse(b.allowed(a.code))
            answer.return_value = "yes"
            await main["execute"](main["parse"]())
            self.assertEqual(
                b.policy["directions"], {a.code: ["in.task", "out.answer"]}
            )
            self.assertFalse(b.allowed(c.code))
            self.assertIn(a.code, output.getvalue())

    async def test_unconfirmed_settings_pause_delivery_model_and_old_results(self):
        from codex_pair import changes

        a, b, _ = self.begin("managed")
        permit(a, b)
        b.configure(
            ["task", "answer"],
            [],
            ["alpha"],
            daily=1,
            directions={a.code: ["in.task", "out.answer"]},
        )
        key = a.send("task", "review this", to="beta")[0]["id"]
        task = a.read(key)
        self.assertIsNone(a.prepare_delivery(b.code, key))
        with self.assertRaisesRegex(ValueError, "совпадение"):
            b.receive(a.code, task, expected=a.doc)
        for me, peer in ((a, b), (b, a)):
            synchronization.record(me, peer.code, peer.doc, "current")
        self.assertEqual(json.loads(a.prepare_delivery(b.code, key)), task)
        b.receive(a.code, task)
        link = Link(b, auto=1)
        self.assertTrue(link.permitted(task))
        with b.db:
            b.db.execute("DELETE FROM q WHERE kind='roster'")
        synchronization.reconnect(b)
        self.assertFalse(b.confirmed(a.code))
        self.assertEqual(b.current_tasks()[a.code], "Скрыто")
        with self.assertRaisesRegex(ValueError, "совпадение"):
            b.delegation_trail(key)
        self.assertEqual(
            b.db.execute(
                "SELECT peer FROM q WHERE kind='roster' AND status='queued'"
            ).fetchall(),
            [(a.code,)],
        )
        with self.assertRaisesRegex(ValueError, "совпадение"):
            b.visible(task)
        self.assertFalse(link.permitted(task))
        self.assertFalse(b.claim_task(task, epoch=link.epoch))
        self.assertEqual(b.auto_usage()["used"], 0)
        synchronization.record(b, a.code, a.doc, "current")
        self.assertTrue(b.claim_task(task, epoch=link.epoch))
        with b.db:
            b.db.execute(
                "UPDATE roster_sync SET digest=? WHERE peer=?", ("0" * 64, a.code)
            )
        self.assertNotIn(a.code, b.sync_status())
        self.assertFalse(link.permitted(task))
        with self.assertRaisesRegex(ValueError, "совпадение"):
            b.auto_answer(task, "stale", epoch=link.epoch)
        synchronization.record(b, a.code, a.doc, "current")
        response = b.auto_answer(task, "ok", epoch=link.epoch)[0]["id"]
        a.receive(b.code, b.read(response))
        self.assertEqual(a.visible(a.read(response))["text"], "ok")
        with a.db:
            a.db.execute(
                "INSERT INTO edits VALUES(?,?,?,'pending','')",
                (key, "check.py", "base"),
            )
        next_revision = accept(a, revise(a, b.code, status="updated"))
        with self.assertRaisesRegex(ValueError, "совпадение"):
            a.visible(a.read(response))
        with self.assertRaisesRegex(ValueError, "совпадение"):
            await a.wait(key, 0)
        result = {"id": key, "scope": "edit", "state": "review", "branch": "branch", "result": "fake"}
        with patch.object(changes, "commit", return_value=result) as commit:
            self.assertIsNone(changes.integrate(a))
            commit.assert_not_called()
            self.assertEqual(
                a.db.execute("SELECT state FROM edits WHERE id=?", (key,)).fetchone(),
                ("pending",),
            )
            b.adopt(next_revision, a.code)
            synchronization.record(a, b.code, b.doc, "current")
            self.assertEqual(changes.integrate(a), "committed")
            commit.assert_called_once()

    async def test_local_settings_acknowledged_on_each_route_and_withdrawal(self):
        from types import SimpleNamespace

        a, b, _ = self.begin("equal")
        permit(a, b)
        permit(b, a)
        hub = SimpleNamespace(links={}, known=set())
        first, second = LocalLink(a, 0, hub), LocalLink(b, 0, hub)
        for link in (first, second):
            await link.start()
            self.addCleanup(link.lock.close)
        key = a.send("task", "deliver once", to="beta")[0]["id"]
        await first.deliver(b.code, key)
        self.assertTrue(a.confirmed(b.code))
        self.assertTrue(b.confirmed(a.code))
        self.assertEqual(b.visible(b.read(key))["text"], "deliver once")
        accept(a, revise(a, a.code, status="away"))
        self.assertFalse(a.confirmed(b.code))
        query = settings.activity(a, "sync")
        settings.act(a, "sync", query)
        item = a.db.execute(
            "SELECT id FROM q WHERE kind='roster' AND peer=? AND status='queued'",
            (b.code,),
        ).fetchone()[0]
        await first.deliver(b.code, item)
        self.assertEqual(a.doc, b.doc)
        self.assertTrue(a.confirmed(b.code))
        self.assertTrue(b.confirmed(a.code))
        settings.pause(b)
        later = a.send("task", "keep queued", to="beta")[0]["id"]
        with self.assertRaises(ValueError):
            await first.deliver(b.code, later)
        with self.assertRaises(ValueError):
            b.read(later)

    async def test_two_offline_heads_detect_both_branches_before_iroh_delivery(self):
        a, b, c = self.begin("managed")
        for p in (a, b, c):
            permit(p, *[peer for peer in (a, b, c) if peer != p])
        draft = accept(a, settings.rules(a, "managed", [a.code, b.code]))
        approved = accept(c, accept(b, draft))
        accept(a, approved)
        accept(b, approved)
        red = accept(a, revise(a, c.code, status="first"))
        blue = accept(b, revise(b, c.code, status="second"))
        self.assertEqual(red["revision"], blue["revision"])
        item = a.send("task", "only after resolution", to="beta")[0]["id"]
        routes = addresses([a, b, c])
        async with asyncio.timeout(30), AsyncExitStack() as stack:
            active = [
                await stack.enter_async_context(listening(p, routes[p.code], routes))
                for p in (a, b, c)
            ]
            with patch.object(synchronization, "write", wraps=synchronization.write) as send:
                with self.assertRaisesRegex(ValueError, "расходятся"):
                    await active[0].deliver(b.code, item)
            conflict = [call for call in send.await_args_list if call.args[1] == b"conflict"]
            self.assertEqual(len(conflict), 1)
            self.assertTrue(conflict[0].kwargs.get("final"))
            for p, other, variant in ((a, b, blue), (b, a, red)):
                self.assertTrue(p.paused())
                self.assertTrue(p.conflict(other.code))
                self.assertEqual(
                    p.get("settings_variants")[gov.fingerprint(variant)]["members"],
                    variant["members"],
                )
            self.assertEqual(
                a.db.execute("SELECT status FROM q WHERE id=?", (item,)).fetchone(),
                ("queued",),
            )
            with self.assertRaises(ValueError):
                b.read(item)
            proposal = accept(a, settings.resolve(a))
            final = accept(c, accept(b, proposal))
            accept(a, final)
            accept(b, final)
            self.assertFalse(a.confirmed(b.code))
            self.assertIsNone(a.prepare_delivery(b.code, item))
            await active[0].deliver(b.code, item)
            self.assertEqual(b.visible(b.read(item))["text"], "only after resolution")
            await active[2].deliver(a.code, None)
            for p in (a, b, c):
                self.assertEqual(p.doc, final)
                self.assertFalse(p.paused())

    def interactive(self):
        import contextlib
        import io
        import runpy
        import sys

        from codex_pair.dashboard import ENTRY

        with patch.object(sys, "path", list(sys.path)):
            main = runpy.run_path(str(ENTRY), run_name="test")
        output = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(patch.object(sys.stdout, "isatty", return_value=True))
        self.enterContext(patch.object(sys.stdin, "isatty", return_value=True))
        answer = self.enterContext(patch("builtins.input", return_value="no"))

        def parse(*args):
            with patch.object(sys, "argv", ["pair", *args]):
                return main["parse"]()

        return parse, answer, output

    async def test_policy_cli_plain_permissions_deny_stale_and_preserve_scope(self):
        from codex_pair import terminal

        a, b, c = self.begin("managed")
        permit(b, a)
        parse, answer, output = self.interactive()
        old = b.policy
        args = parse(
            "policy", "--peer", "alpha", "--auto-from", "alpha", "--daily", "4"
        )
        with self.assertRaises(ValueError):
            await terminal.policy(b, args)
        self.assertEqual(b.policy, old)
        self.assertIn(a.code, output.getvalue())

        def change(_):
            permit(b, a)
            return "yes"

        answer.side_effect = change
        with self.assertRaisesRegex(ValueError, "Права или очередь изменились"):
            await terminal.policy(b, args)
        self.assertFalse(b.policy["auto"])
        answer.side_effect = None
        answer.return_value = "yes"
        await terminal.policy(b, args)
        self.assertEqual(b.policy["auto"], [a.code])
        self.assertEqual(b.policy["directions"], old["directions"])
        self.assertFalse(b.allowed(c.code))
        epoch = b.grant_epoch()
        answer.reset_mock()
        await terminal.policy(b, args)
        answer.assert_not_called()
        self.assertEqual(epoch, b.grant_epoch())

    async def test_cli_title_change_keeps_legacy_scope_until_explicit_relaxation(self):
        from codex_pair import terminal
        from codex_pair.membership import eligible

        a, b, c, d = self.a, self.b, self.c, self.d
        original = {
            a.code: dict(name="alpha", role="owner", manager=None, areas=[]),
            b.code: dict(name="beta", role="worker", manager=c.code, areas=["art"]),
            c.code: dict(name="gamma", role="lead", manager=None, areas=[]),
            d.code: dict(name="delta", role="lead", manager=None, areas=[]),
        }
        a.adopt(sign(a.key, original, 1), a.code)
        parse, answer, output = self.interactive()
        answer.return_value = "yes"
        cmd = parse("invite", "beta", b.code, "--role", "Lead animator", "--skill", "Motion")
        await terminal.member(a, "invite", cmd)
        self.assertIn(c.code, output.getvalue())
        self.assertEqual(a.team[b.code]["manager"], c.code)
        self.assertEqual(a.team[b.code]["areas"], ["art"])
        self.assertEqual(a.team[b.code]["routing"], ["work"])
        self.assertEqual(a.team[b.code]["skills"], ["Motion"])
        for actor in original:
            for target in original:
                for area in ("art", "code", None):
                    self.assertEqual(eligible(original, actor, target, area),
                                     eligible(a.team, actor, target, area))
        loose = parse("invite", "beta", b.code, "--clear-manager", "--clear-areas", "--clear-skills")
        answer.return_value = "no"
        with self.assertRaises(ValueError):
            await terminal.member(a, "invite", loose)
        self.assertFalse(eligible(a.team, d.code, b.code, "code"))
        answer.return_value = "yes"
        await terminal.member(a, "invite", loose)
        self.assertTrue(eligible(a.team, d.code, b.code, "code"))
        self.assertEqual(a.team[b.code]["skills"], [])
        self.assertFalse(eligible(a.team, b.code, d.code, "art"))

    async def test_modern_cli_metadata_keeps_areas_and_routing(self):
        from codex_pair import terminal

        a, b, c = self.begin("managed")
        draft = accept(a, revise(a, b.code, areas=["art"], manager=c.code, routing=["work"]))
        final = accept(b, draft)
        accept(a, final)
        parse, answer, _ = self.interactive()
        answer.return_value = "yes"
        await terminal.member(a, "invite", parse("invite", "beta", b.code, "--status", "Busy"))
        updated = settings.pending(a)["members"][b.code]
        self.assertEqual(updated["status"], "Busy")
        self.assertEqual(updated["areas"], ["art"])
        self.assertEqual(updated["manager"], c.code)
        self.assertEqual(updated["routing"], ["work"])

    async def test_cli_custom_invite_needs_signatures_and_sync_is_reviewed(self):
        from codex_pair import terminal

        a, b, _ = self.begin("managed")
        parse, answer, output = self.interactive()
        d = self.d
        cmd = parse(
            "invite",
            "delta",
            d.code,
            "--role",
            "Аудитор",
            "--status",
            "На связи",
            "--skill",
            "Тестирование",
            "--instructions",
            "Проверь пример",
            "--routing",
            "work",
        )
        with self.assertRaises(ValueError):
            await terminal.member(a, "invite", cmd)
        self.assertFalse(a.get(settings.PENDING))
        answer.return_value = "yes"
        await terminal.member(a, "invite", cmd)
        draft = settings.pending(a)
        self.assertNotIn(d.code, a.team)
        self.assertEqual(draft["members"][d.code]["routing"], ["work"])
        self.assertEqual(draft["members"][d.code]["role"], "Аудитор")
        self.assertIn(d.code, output.getvalue())
        accept(a, accept(d, draft))
        self.assertIn(d.code, a.team)
        answer.return_value = "no"
        with self.assertRaises(ValueError):
            await settings.cli(a, "sync")
        answer.return_value = "yes"
        await settings.cli(a, "sync")
        self.assertIn(b.code, output.getvalue())

    async def test_cli_sync_with_name_requires_review_and_is_limited_to_that_contact(self):
        a, b, c = self.begin("managed")
        for contact in (b, c):
            synchronization.record(a, contact.code, a.doc, "current")
        parse, answer, output = self.interactive()
        args = parse("settings", "sync", "--with", a.team[b.code]["name"])
        self.assertEqual(args["contact"], a.team[b.code]["name"])
        with self.assertRaises(ValueError):
            await settings.cli(a, "sync", contact=args["contact"])
        self.assertTrue(a.confirmed(b.code))
        answer.return_value = "yes"
        with self.assertRaises(ValueError):
            await settings.cli(a, "sync", contact="missing")
        await settings.cli(a, "sync", contact=args["contact"])
        self.assertFalse(a.confirmed(b.code))
        self.assertTrue(a.confirmed(c.code))
        self.assertIn(b.code, output.getvalue())
        self.assertIn("Открытые ключи и профили", output.getvalue())
        self.assertIn("Личные разрешения и файлы не передаются", output.getvalue())

    async def test_legacy_cli_add_remove_and_join_show_exact_changes(self):
        from codex_pair import terminal
        from codex_pair.membership import encode

        a, b = await self.new("owner-old"), self.b
        a.adopt(
            sign(
                a.key,
                {
                    a.code: {
                        "name": "alpha",
                        "role": "owner",
                        "manager": None,
                        "areas": [],
                    }
                },
                1,
            ),
            a.code,
        )
        parse, answer, output = self.interactive()
        args = parse("invite", "beta", b.code, "--role", "worker", "--area", "api")
        with self.assertRaises(ValueError):
            await terminal.member(a, "invite", args)
        self.assertNotIn(b.code, a.team)
        answer.return_value = "yes"
        await terminal.member(a, "invite", args)
        self.assertEqual(a.team[b.code]["routing"], ["work"])
        self.assertIn(b.code, output.getvalue())
        invited = self.temp / "roster.json"
        invited.write_bytes(encode(a.doc))

        def replace(_):
            invited.write_text("{}")
            return "yes"

        answer.side_effect = replace
        with self.assertRaisesRegex(ValueError, "Приглашение"):
            await terminal.join(b, invited, a.code)
        self.assertFalse(b.doc)
        answer.side_effect = None
        invited.write_bytes(encode(a.doc))
        await terminal.join(b, invited, a.code)
        self.assertEqual(b.doc, a.doc)
        remove = parse("remove", "beta")
        answer.return_value = "no"
        with self.assertRaises(ValueError):
            await terminal.member(a, "remove", remove)
        self.assertIn(b.code, a.team)
        answer.return_value = "yes"
        await terminal.member(a, "remove", remove)
        self.assertNotIn(b.code, a.team)

    async def test_cli_local_archive_confirms_after_profile_recheck(self):
        from codex_pair import terminal

        a, b, _ = self.begin("managed")
        _, answer, output = self.interactive()
        with self.assertRaises(ValueError):
            await terminal.archive(a)
        self.assertTrue(a.config.is_file())

        def change(_):
            permit(a, b)
            return "yes"

        answer.side_effect = change
        with self.assertRaisesRegex(ValueError, "Профиль или очередь изменились"):
            await terminal.archive(a)
        self.assertTrue(a.config.is_file())
        answer.side_effect = None
        answer.return_value = "yes"
        await terminal.archive(a)
        self.assertFalse(a.state.exists())
        (copy,) = self.temp.glob(a.state.name + ".revoked-*")
        self.assertTrue((copy / "profile.json").is_file())
        self.assertTrue((copy / "team.sqlite").is_file())
        self.assertIn(a.code, output.getvalue())
