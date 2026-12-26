import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from codex_pair import account, dashboard
from codex_pair.store import Project
from fake_vault import use_test_vault


class PanelTests(unittest.TestCase):
    def setUp(self):
        use_test_vault(self)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.panel = dashboard.Panel(self.root / "home")
        for mock in (
            patch.object(account, "identity", AsyncMock(return_value="mock")),
            patch.object(
                dashboard,
                "Project",
                lambda root: Project(root, self.root / (Path(root).name + "-state")),
            ),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def call(self, op, folder="demo", **kwargs):
        path = self.root / folder
        path.mkdir(exist_ok=True)
        return asyncio.run(self.panel.call(dict(op=op, root=str(path), **kwargs)))

    def test_native_log_only_shows_safe_event_metadata(self):
        from codex_pair.activity import rows

        self.call("open", mode="owner", name="alice")
        b = self.call("open","work",mode="member")
        self.call("invite", name="bob", key=b["public_id"], role="worker", manager=None, areas=[])
        (self.root/"demo/note.txt").write_text("private data")
        self.call("policy", types=["message"],files=["note.txt"],auto=[],accept=False,peers=["bob"])
        item, = self.call("send", args={"text":"private body","to":"bob","file":"note.txt"})["result"]
        data = self.call("audit")
        display = list(rows(data,files=True))
        self.assertEqual(len(display),1)
        self.assertEqual(display[0][-1],item["id"])
        self.assertEqual(list(rows(data,search=item["id"])),display)
        self.assertIn("В очереди",display[0])
        modified = dict(data[0], event="private", id="private", timestamp=-10**50)
        self.assertNotIn("private", str(list(rows([modified]))))
        for marker in ("alice","bob","private","note.txt",b["public_id"]):
            self.assertNotIn(marker,json.dumps(data))

    def test_manual_stop_does_not_change_permissions(self):
        from codex_pair.desktop import auto_label

        before = self.call("open", mode="owner", name="demo")
        after = self.call("stop_auto")
        self.assertEqual(before["policy"], after["policy"])
        self.assertGreater(after["policy_state"]["epoch"], before["policy_state"]["epoch"])
        self.assertIn("выключены", auto_label(after))
        after["worker"] = {"auto": True, "remaining": 10, "generating": True}
        after["policy"]["daily"] = 4
        after["auto_usage"]["used"] = 3
        self.assertIn("отвечает", auto_label(after))
        self.assertIn("· 1", auto_label(after))
        after["worker"].update(generating=False, remaining=0, reports=2)
        self.assertIn("исчерпан", auto_label(after))
        self.assertIn("Уведомления", auto_label(after))

    def test_signing_from_qr_application_and_native_sync(self):
        from codex_pair import directory, governance, settings, team_controls

        a = self.call("open", mode="owner", name="first", management="equal")
        b = self.call("open", "work", mode="member")
        link = self.call("issue_link", minutes=10)["result"]
        reply = self.call("reply_link", "work", link=link, owner=a["public_id"])[
            "result"
        ]
        fields = {
            "decision": "application",
            "link": link,
            "reply": reply,
            "name": "second",
            "key": b["public_id"],
            "revision": a["revision"],
        }
        plan = self.call("preview_settings", data=fields)
        self.assertIn("Равноправный проект", settings.summary(plan))
        self.assertNotIn(link, json.dumps(plan))
        self.assertNotIn(reply, json.dumps(plan))
        with self.assertRaises(ValueError):
            self.call("apply_settings", data=dict(fields, name="other"), confirmed=plan)
        pending = self.call("apply_settings", data=fields, confirmed=plan)
        self.assertIsNone(pending["active_link"])
        self.assertNotIn(b["public_id"], pending["team"])
        with self.assertRaises(ValueError):
            self.call("preview_settings", data=fields)
        draft = pending["participation"]["pending"]
        self.assertIn(b["public_id"], team_controls.details(pending))
        review = {"decision": "review", "offered": draft, "project_key": a["public_id"]}
        with self.assertRaises(ValueError):
            self.call(
                "preview_settings",
                "work",
                data=dict(review, project_key=b["public_id"]),
            )
        before = self.call("preview_settings", "work", data=review)
        member = self.call("apply_settings", "work", data=review, confirmed=before)
        self.assertEqual(governance.heads(member["invite"]), [])
        review["offered"] = member["invite"]
        approval = self.call("preview_settings", data=review)
        owner = self.call("apply_settings", data=review, confirmed=approval)
        self.assertEqual(member["invite"], owner["invite"])
        for state in (owner, member):
            self.assertIn("Равноправный", team_controls.header(state["invite"]))
            self.assertIn("Равноправный", directory.card(state, a["public_id"]))
            self.assertFalse(
                any(row[1] == "Глава" for _, row in directory.directory(state))
            )
            self.assertEqual(state["policy"]["directions"], {})
        table = self.call("preview_participation", "work", decision="sync")
        self.assertEqual(table["targets"], [a["public_id"]])
        self.assertNotIn("directions", table)
        for _ in range(2):
            end = self.call(
                "apply_participation", "work", decision="sync", confirmed=table
            )
            self.assertEqual(end["roster_delivery"], {a["public_id"]: "queued"})
        self.assertIn("Журнал подписанных настроек", team_controls.details(end))
        with self.assertRaises(ValueError):
            self.call(
                "preview_settings", data={"decision": "hold", "key": b["public_id"]}
            )

    def test_native_pause_invalidates_stale_confirmation_and_keeps_rights(self):
        from codex_pair import team_controls

        a = self.call("open", mode="owner", name="alice", management="managed")
        self.assertIn("Главы · alice", team_controls.header(a["invite"]))
        preview = self.call("preview_participation", decision="pause")
        self.call("stop_auto")
        with self.assertRaises(ValueError):
            self.call("apply_participation", decision="pause", confirmed=preview)
        pause = self.call("preview_participation", decision="pause")
        state = self.call("apply_participation", decision="pause", confirmed=pause)
        self.assertEqual(team_controls.status(state), "Участие приостановлено")
        with self.assertRaises(ValueError):
            self.call("issue_link", minutes=20)
        resume = self.call("preview_participation", decision="resume")
        after = self.call("apply_participation", decision="resume", confirmed=resume)
        self.assertFalse(after["running"])
        self.assertFalse(after["paused"])
        self.assertEqual(a["policy"], after["policy"])

    def test_one_time_qr_invitation(self):
        from codex_pair.invites import qr_png

        owner = self.call("open", mode="owner", name="first")
        new = self.call("open", "work", mode="member")
        link = self.call("issue_link", minutes=10)["result"]
        self.assertTrue(qr_png(link).startswith(b"iVBOR"))
        with self.assertRaises(ValueError):
            self.call("reply_link", "work", link=link, owner=new["public_id"])
        reply = self.call("reply_link", "work", link=link, owner=owner["public_id"])["result"]
        fields = {"link":link, "reply":reply, "name":"second", "key":new["public_id"],
                  "revision":owner["revision"], "consent":True}
        for change in ({"consent":False},{"reply":reply[:-1]+("0" if reply[-1]!="0" else "1")},
                       {"key":owner["public_id"]},{"name":"first"}):
            with self.assertRaises(ValueError):
                self.call("approve_link", **{**fields, **change})
        self.assertEqual(self.call("status")["active_link"], link)
        result = self.call("approve_link", **fields)
        self.assertIsNone(result["active_link"])
        self.assertEqual(result["team"][new["public_id"]]["role"], "worker")
        with self.assertRaises(ValueError):
            self.call("approve_link", **{**fields, "revision":result["revision"]})
        preview = self.call("preview_join","work",invite=json.dumps(result["invite"]),
                            owner=owner["public_id"])
        joined = self.call("join","work",token=preview["token"],consent=True)
        self.assertEqual(joined["team"],result["team"])
        with self.assertRaises(ValueError):
            self.call("issue_link","work",minutes=10)

    def test_invite_expiry_and_revocation(self):
        owner = self.call("open", mode="owner", name="first")
        new = self.call("open","work",mode="member")
        link = self.call("issue_link",minutes=1)["result"]
        reply = self.call("reply_link","work",link=link,owner=owner["public_id"])["result"]
        fields = {"link":link,"reply":reply,"name":"second","key":new["public_id"],
                  "revision":owner["revision"],"consent":True}
        with patch("codex_pair.invites.time.time", return_value=int(link.rsplit("/",1)[1])), self.assertRaises(ValueError):
            self.call("approve_link",**fields)
        self.call("cancel_link",link=link)
        with self.assertRaises(ValueError):
            self.call("approve_link",**fields)
        new_link = self.call("issue_link",minutes=10)["result"]
        with self.assertRaises(ValueError):
            self.call("approve_link",**{**fields,"link":new_link})

    def test_reassign_preview_and_exact_replacement(self):
        from codex_pair.reassignment import summary

        a = self.call("open", mode="owner", name="first")
        for name in ("second", "third"):
            member = self.call("open", name, mode="member")
            self.call(
                "invite",
                name=name,
                key=member["public_id"],
                role="worker",
                manager=a["public_id"],
                areas=[],
            )
        task = self.call("delegate", args={"text": "original", "to": "second"})[
            "result"
        ][0]
        fields = {"id": task["id"], "to": "third"}
        plan = self.call("preview_reassign", **fields)
        for name in ("original", "second", "third", task["id"]):
            self.assertIn(name, summary(plan))
        with self.assertRaises(ValueError):
            self.call("reassign", **fields)
        state = self.call("reassign", **fields, confirmed=plan)
        self.assertTrue(state["history"][0]["reassigned"])
        self.assertEqual(state["board"][0]["peer"], "third")
        with self.assertRaises(ValueError):
            self.call("reassign",**fields,confirmed=plan)

    def test_cancel_one_waiting_step_or_entire_dependency_tree_needs_exact_plan(self):
        from codex_pair.reassignment import cancel_summary

        self.call("open", mode="owner", name="alice")
        b = self.call("open", "work", mode="member")
        self.call("invite", name="bob", key=b["public_id"], role="worker", manager=None, areas=[])
        jobs = [dict(text=name, to="bob", after=after) for name, after in (
            ("start", []), ("step", [1]), ("end", [1, 2]), ("independent", []),
        )]
        preview = self.call("preview_group", jobs=jobs)
        posted = self.call("dispatch_group", jobs=jobs, confirmed=preview)
        key, middle, last, other = (r["id"] for r in posted["result"])
        plan = self.call("preview_cancel_task", id=key)
        self.assertEqual(plan["blocked"], [middle, last])
        self.assertIn(last, cancel_summary(plan))
        with self.assertRaises(ValueError):
            self.call("cancel_task", id=key)
        with self.assertRaises(ValueError):
            self.call("cancel_task", id=other, confirmed=plan)
        step = self.call("preview_cancel_task", id=middle)
        self.assertEqual(step["blocked"], [last])
        self.call("cancel_task", id=middle, confirmed=step)
        with self.assertRaises(ValueError):
            self.call("cancel_task", id=key, confirmed=plan)
        new = self.call("preview_cancel_task", id=key)
        self.assertFalse(new["blocked"])
        result = self.call("cancel_task", id=key, confirmed=new)
        self.assertEqual({row["id"]: row["status"] for row in result["board"]},
                         {key: "cancelled", middle: "cancelled", last: "blocked", other: "queued"})

    def test_group_preview_is_atomic_and_binds_routing_and_file(self):
        from codex_pair import planning

        self.call("open", mode="owner", name="alice")
        b = self.call("open", "work", mode="member")
        c = self.call("open", "other", mode="member")
        for peer, name in ((b, "bob"), (c, "carol")):
            self.call(
                "invite",
                name=name,
                key=peer["public_id"],
                role="worker",
                manager=None,
                areas=["api"],
            )
        path = self.root / "demo/note.txt"
        path.write_text("test data")
        state = self.call(
            "policy",
            types=["task", "answer"],
            files=[],
            auto=[],
            accept=False,
            peers=None,
            shares=[("note.txt", "bob")],
            fallback=["carol"],
        )
        jobs = [
            planning.part(state, 1, "write", area="api", file="note.txt"),
            planning.part(state, 2, "independent check", area="api", review="1"),
            planning.part(state, 3, "finish", area="api", after="1, 2"),
        ]
        for kwargs in (
            {"area": "art"},
            {"area": "api", "file": "note.txt", "recipient": "carol"},
            {"area": "api", "after": "1,1"},
            {"area": "api", "after": "2"},
            {"area": "api", "review": "-1"},
        ):
            with self.assertRaises(ValueError):
                planning.part(state, 2, "bad", **kwargs)
        with self.assertRaises(ValueError):
            planning.drop(jobs, 1)
        fields = {"jobs": jobs, "revision": state["revision"]}
        plan = self.call("preview_group", **fields)
        self.assertEqual(self.call("status")["groups"], [])
        self.assertEqual(
            [x["recipient"] for x in plan["deliveries"][:2]], ["bob", "carol"]
        )
        self.assertIn("test data", planning.summary(plan))
        self.assertEqual(plan["deliveries"][1]["after"], [1])
        with self.assertRaises(ValueError):
            self.call("dispatch_group", **fields)
        path.write_text("changed")
        with self.assertRaises(ValueError):
            self.call("dispatch_group", **fields, confirmed=plan)
        self.assertFalse(self.call("status")["policy_state"]["outbox"])
        path.write_text("test data")
        with self.assertRaises(ValueError):
            self.call(
                "dispatch_group",
                jobs=[jobs[0], dict(jobs[1], to="bob")],
                confirmed=plan,
            )
        self.assertFalse(self.call("status")["board"])
        result = self.call("dispatch_group", **fields, confirmed=plan)
        batch = result["groups"][0]["batch"]
        self.assertEqual(
            [row["status"] for row in result["result"]],
            ["queued", "waiting", "waiting"],
        )
        self.assertEqual(self.call("collect", batch=batch)["result"]["pending"], 3)
        with self.assertRaises(ValueError):
            self.call("dispatch_group", **fields, confirmed=plan)
        other = self.call("preview_group", jobs=[jobs[2] | {"after": []}])
        self.call("stop_auto")
        with self.assertRaises(ValueError):
            self.call("dispatch_group", jobs=[jobs[2] | {"after": []}], confirmed=other)
        self.assertEqual(len(self.call("status")["groups"]), 1)
        jobs.insert(0, {"text": "extra"})
        jobs[2]["review_of"] = 2
        jobs[3]["after"] = [2, 3]
        planning.drop(jobs, 1)
        self.assertEqual(jobs[1]["review_of"], 1)
        self.assertEqual(jobs[2]["after"], [1, 2])

    def test_directional_permissions_preview_and_routing(self):
        from codex_pair import controls, directory, planning

        self.call("open", mode="owner", name="alice")
        b = self.call("open", "work", mode="member")["public_id"]
        c = self.call("open", "other", mode="member")["public_id"]
        for key, name in ((b, "bob"), (c, "carol")):
            self.call("invite", name=name, key=key, role="lead", manager=None, areas=[])
        (self.root / "demo/note.txt").write_text("only for bob")
        state = self.call(
            "policy",
            types=["message", "task", "answer"],
            auto=["carol"],
            files=["note.txt"],
            daily=1,
            accept=True,
            peers=None,
        )
        before = controls.policy_form(state)
        draft = dict(
            before,
            directions={
                b: ["in.answer", "out.task", "out.file"],
                c: ["in.task", "out.answer"],
            },
        )
        summary = controls.policy_diff(state, draft)
        for label in (
            "Входящие",
            "Исходящие",
            "bob",
            "carol",
            b,
            c,
            "новых участников",
        ):
            self.assertIn(label, summary)
        state = self.call("policy", **controls.validate_form(state, draft))
        self.assertEqual(controls.policy_form(state), draft)
        self.assertFalse(controls.policy_diff(state, draft))
        self.assertEqual(planning.candidates(state, ""), {"bob": b})
        self.assertEqual(controls.available_files(state, [b]), ["note.txt"])
        self.assertEqual(controls.available_files(state, [c]), [])
        self.assertIn("note.txt", directory.card(state, b))
        card = directory.card(state, c)
        self.assertNotIn("note.txt", card)
        for label in (
            "Входящие · Задания",
            "Исходящие · Ответы",
            "Автоответы в политике · да",
            "запрещено для этого направления",
        ):
            self.assertIn(label, card)
        with self.assertRaises(ValueError):
            controls.validate_form(state, before)
        self.call("policy", **before)
        self.assertEqual(
            self.call("status")["policy"]["directions"], draft["directions"]
        )

    def test_native_policy_roundtrip_and_stale_consent(self):
        from codex_pair.controls import policy_diff, policy_form, validate_form

        a = self.call("open", mode="owner", name="alice")
        b = self.call("open", "work", mode="member")
        self.call("invite", name="bob", key=b["public_id"], role="worker", manager=a["public_id"], areas=[])
        file = self.root / "demo/note.txt"
        file.write_text("test")
        state = self.call("policy", types=["task","answer","message"], files=[],
                          auto=["bob"], accept=False, accept_from=["bob"], peers=None,
                          shares=[("note.txt","bob")], fallback=["bob"], daily=4, repeats=1, per_sender=2)
        draft = policy_form(state)
        self.assertFalse(policy_diff(state, draft))
        self.assertIsNone(draft["peers"])
        self.assertEqual(draft["shares"], [("note.txt","bob")])
        self.assertEqual(draft["accept_from"], ["bob"])
        draft["daily"] = 5
        approved = validate_form(state, draft)
        self.assertIn("4  →  5", policy_diff(state, draft))
        self.call("send", args={"text":"new","to":"bob"})
        with self.assertRaisesRegex(ValueError, "очередь"):
            self.call("policy", **approved)
        state = self.call("status")
        self.assertEqual(state["history"][0]["status"],"queued")
        approved = validate_form(state, draft)
        latest = self.call("policy", **approved)
        self.assertEqual(policy_form(latest),draft)
        self.assertEqual(latest["history"][0]["status"],"cancelled")
        with self.assertRaisesRegex(ValueError, "Права"):
            self.call("policy", **approved)
        file.unlink()
        self.call("policy", **dict(draft, auto=[], fallback=[], daily=0))
        with self.assertRaisesRegex(ValueError,"контакт"):
            self.call("policy", **dict(draft, peers=[], fallback=[], shares=[], accept_from=[]))

    def test_confirmed_attachment_is_bound_to_sender_recipient_and_bytes(self):
        from codex_pair.controls import available_files, dispatch_summary

        self.call("open", mode="owner", name="alice")
        b = self.call("open", "work", mode="member")
        c = self.call("open", "extra", mode="member")
        for peer, name in ((b,"bob"),(c,"carol")):
            self.call("invite",name=name,key=peer["public_id"],role="worker",manager=None,areas=[])
        file = self.root / "demo/note.txt"
        file.write_bytes(b"allowed")
        state = self.call("policy", types=["message"],files=[], auto=[],accept=False,peers=None,
                          shares=[("note.txt","bob")])
        self.assertEqual(available_files(state,[b["public_id"]]),["note.txt"])
        self.assertFalse(available_files(state,[b["public_id"],c["public_id"]]))
        args = {"to":"bob","file":"note.txt","text":"read"}
        fields = {"action":"send","args":args,"revision":state["revision"]}
        plan = self.call("preview_dispatch", **fields)
        self.assertIn(b["public_id"], dispatch_summary(plan))
        self.assertIn("allowed",dispatch_summary(plan))
        self.assertFalse(self.call("status")["history"])
        for change in ({"text":"different"},{"to":"carol"},{"to":"*"},{"file":None}):
            with self.assertRaises(ValueError):
                self.call("dispatch", **dict(fields,args=dict(args,**change)), confirmed=plan)
        file.write_bytes(b"other")
        with self.assertRaisesRegex(ValueError, "изменились"):
            self.call("dispatch",**fields,confirmed=plan)
        self.assertFalse(self.call("status")["history"])
        file.write_bytes(b"allowed")
        self.call("policy", types=["message"], files=[], auto=[], accept=False, peers=None)
        self.call("policy", types=["message"], files=[], auto=[], accept=False, peers=None,
                  shares=[("note.txt","bob")])
        with self.assertRaisesRegex(ValueError, "изменились"):
            self.call("dispatch", **fields, confirmed=plan)
        self.assertFalse(self.call("status")["history"])
        plan = self.call("preview_dispatch", **fields)
        done = self.call("dispatch",**fields,confirmed=plan)
        with self.assertRaises(ValueError):
            self.call("dispatch", **fields, confirmed=plan)
        self.assertEqual(len(self.call("status")["history"]), 1)
        read = self.call("read", args={"id":done["history"][0]["id"]})["result"]
        self.assertEqual(read["file"]["content"], "allowed")

    def test_project_controls(self):
        a = self.call("open", mode="owner", name="alice")
        b = self.call("open", "work", mode="member")
        c = self.call(
            "invite",
            name="bob",
            key=b["public_id"],
            role="worker",
            manager=a["public_id"],
            areas=["api"],
        )
        with self.assertRaisesRegex(ValueError, "Состав команды изменился"):
            self.call("send", args={"text": "old roster", "to": "*"}, revision=a["revision"])
        self.assertNotIn("secret", json.dumps(c))
        fields = {"invite": json.dumps(c["invite"]), "owner": a["public_id"]}
        with self.assertRaises(ValueError):
            self.call("join", "work", **fields)
        preview = self.call("preview_join", "work", **fields)
        self.assertIn("неравноправный", preview["warning"])
        self.assertIn("bob", preview["warning"])
        with self.assertRaises(ValueError):
            self.call("join", "work", token=preview["token"], consent=False)
        with self.assertRaises(ValueError):
            self.call("join", "work", token=preview["token"], consent=True)
        preview = self.call("preview_join", "work", **fields)
        with self.assertRaises(ValueError):
            self.call("join", "work", token=preview["token"], consent=True, **fields)
        self.assertFalse(self.call("status", "work")["revision"])
        preview = self.call("preview_join", "work", **fields)
        joined = self.call("join", "work", token=preview["token"], consent=True)
        with self.assertRaises(ValueError):
            self.call("join", "work", token=preview["token"], consent=True)
        self.assertEqual(len(joined["team"]), 2)
        jobs = [
            {"text": "first", "area": "api"},
            {"text": "second", "to": "bob", "area": "api"},
        ]
        group = self.call("distribute", args={"jobs": jobs})
        self.assertEqual(group["active_tasks"], {b["public_id"]: 2})
        batch = group["groups"][0]["batch"]
        self.assertEqual(group["groups"][0]["total"], 2)
        parts = self.call("progress", args={"batch": batch})["result"]
        self.assertEqual([x["to"] for x in parts], ["bob", "bob"])
        self.assertEqual(self.call("collect", batch=batch)["result"]["pending"], 2)
        self.assertEqual(self.call("status", "work")["groups"], [])
        self.call("send", args={"text": "private", "to": "bob"})
        panel = self.call("send", args={"text": "shared", "to": "*"})
        self.assertEqual([x["text"] for x in panel["chat"]], ["shared"])
        self.assertEqual([x["text"] for x in panel["board"]], ["second", "first"])
        self.assertEqual(self.call("status", "work")["chat"], [])
        cfg = self.call(
            "policy",
            "work",
            types=["task", "answer"],
            files=[],
            accept=False,
            peers=["alice"],
            auto=["alice"],
        )
        self.assertEqual(cfg["policy"]["auto"], [a["public_id"]])
        self.assertEqual(len(self.call("remove", key=b["public_id"])["team"]), 1)
        self.assertEqual(len(self.call("forget", "work")), 1)

    def test_two_agents_in_one_folder(self):
        # Use the actual project path resolver rather than the single-agent fixture.
        workspace = dashboard.Workspace(self.root / "profiles")
        self.addCleanup(workspace.close)
        root = str(self.root)

        def request(op, **data):
            return asyncio.run(workspace.call(dict(op=op, root=root, **data)))

        with (
            patch.object(dashboard, "Project", Project),
            patch(
                "codex_pair.agents.login", AsyncMock(return_value="test@localhost")
            ) as login,
        ):
            first = request("connect", provider="codex")["id"]
            owner = request("open", agent=first, mode="owner", name="first")
            second = request("connect", provider="claude")["id"]
            self.assertNotEqual(first, second)
            self.assertEqual(request("list", agent=second), [])
            member = request("open", agent=second, mode="member")
            invited = request(
                "invite",
                agent=first,
                name="second",
                key=member["public_id"],
                role="worker",
                manager=None,
                areas=[],
            )
            preview = request(
                "preview_join",
                agent=second,
                invite=json.dumps(invited["invite"]),
                owner=owner["public_id"],
            )
            joined = request("join", agent=second, token=preview["token"], consent=True)
            self.assertEqual(len(joined["team"]), 2)
            self.assertNotEqual(owner["public_id"], joined["public_id"])
            login.return_value = "different@localhost"
            with self.assertRaises(ValueError):
                request("status", agent=first)
            self.assertEqual(request("connect", provider="codex")["folders"], [])

    def test_published_member_profile_uses_exact_review_and_search(self):
        from codex_pair import directory

        a = self.call("open", mode="owner", name="first")
        b = self.call("open", "work", mode="member")
        key = b["public_id"]
        member = {
            "name": "second",
            "role": "Иллюстратор",
            "manager": a["public_id"],
            "areas": ["art"],
            "status": "Готов",
            "skills": ["Акварель", "Обложки"],
            "instructions": "Покажи два варианта.",
            "routing": ["work"],
        }
        fields = {"key": key, "member": member, "revision": a["revision"]}
        plan = self.call("preview_member", **fields)
        self.assertIsNone(plan["before"])
        self.assertNotIn(key, self.call("status")["team"])
        with self.assertRaises(ValueError):
            self.call("save_member", **fields)
        current = self.call("save_member", **fields, confirmed=plan)
        self.assertEqual(current["team"][key]["version"], 1)
        for term in ("иллюстратор", "готов", "обложки", "Акварель art"):
            self.assertEqual([k for k, _ in directory.directory(current, term)], [key])
        self.assertIn("Покажи два варианта.", directory.card(current, key))
        preview = self.call(
            "preview_join",
            "work",
            invite=json.dumps(current["invite"]),
            owner=a["public_id"],
        )
        self.assertIn("Покажи два варианта.", preview["warning"])
        self.call("join", "work", token=preview["token"], consent=True)
        fields.update(revision=current["revision"], member=dict(member, status="Занят"))
        with self.assertRaises(ValueError):
            self.call("preview_member", "work", **fields)
        plan = self.call("preview_member", **fields)
        self.assertEqual(plan["before"]["status"], "Готов")
        updated = self.call("save_member", **fields, confirmed=plan)
        self.assertEqual(updated["team"][key]["version"], 2)

    def test_preset_import_restricts_fields_and_secrets(self):
        from codex_pair.presets import parse_preset

        fields = {"role":"Design", "status":"Ready", "skills":["Review"], "instructions":"Hello"}
        self.assertEqual(parse_preset(json.dumps(fields)),fields)
        for extra in ({"auto":["agent"]},{"version":2},{"instructions":"sk-"+"a"*32},
                      {"skills":["test","TEST"]},{"instructions":"a"*9000}):
            with self.assertRaises(ValueError):
                parse_preset(json.dumps({**fields, **extra}))

    def test_local_preset_revisions_and_isolation(self):
        from codex_pair.presets import drafts, validate

        workspace = dashboard.Workspace(self.root / "profiles")
        self.addCleanup(workspace.close)
        root = str(self.root.resolve())
        def request(op, **data):
            return asyncio.run(workspace.call(dict(op=op,root=root,**data)))

        with patch.object(dashboard, "Project", Project), patch(
            "codex_pair.agents.login", AsyncMock(return_value="test@localhost")
        ):
            first=request("connect",provider="codex")["id"]
            owner=request("open",agent=first,mode="owner",name="first")
            second=request("connect",provider="claude")["id"]
            peer=request("open",agent=second,mode="member")
            def history(**kwargs):
                return asyncio.run(drafts(workspace.panels[first],root,owner["public_id"],**kwargs))
            data=validate("Иллюстратор","Занят",["Акварель","Обложки"],"local draft")
            self.assertEqual(history(expected=0,fields=data)[0]["version"],1)
            with self.assertRaises(ValueError):
                history(expected=0,fields=data)
            with self.assertRaises(ValueError):
                validate("a","b",["Test","test"],"")
            with self.assertRaises(ValueError):
                validate("a","b",[],"sk-"+"a"*32)
            self.assertEqual(asyncio.run(drafts(workspace.panels[second],root,peer["public_id"])),[])
            with self.assertRaises(ValueError):
                asyncio.run(drafts(workspace.panels[first],root,peer["public_id"]))
            for rev in range(1,22):
                history(expected=rev,fields=data)
            self.assertEqual([x["version"] for x in history()],list(range(22,2,-1)))
            snapshot=request("status",agent=first)
            self.assertNotIn("local draft",json.dumps(snapshot))
            self.assertEqual(snapshot["invite"],owner["invite"])
            self.assertEqual(snapshot["policy"],owner["policy"])

    def test_project_membership_in_three_native_profiles(self):
        from codex_pair import project_dialogs, screens, team_controls

        workspace = dashboard.Workspace(self.root / "profiles", desktop=True)
        self.addCleanup(workspace.close)

        def request(op, **data):
            return asyncio.run(workspace.call(dict(op=op, root=str(self.root), **data)))

        with (
            patch.object(dashboard, "Project", Project),
            patch("codex_pair.agents.login", AsyncMock(return_value="project@localhost")),
        ):
            lead, first, last = (request("connect", provider=name)["id"]
                                 for name in ("codex", "claude", "gemini"))
            origin = dict(mode="owner", agent=lead, management="managed", name="lead",
                          project_title="Game", visibility="listed")
            owner = request("open", **origin)
            self.assertIn(owner["connection"]["id"], team_controls.details(owner))
            with self.assertRaises(ValueError):
                request("open", **origin)
            one, two = (request("open", mode="member", agent=user) for user in (first, last))
            self.assertFalse(one["revision"])
            for other, name in ((first, "artist"), (last, "writer")):
                options = dict(agent=lead, neighbor=other, profile=owner["public_id"],
                               revision=owner["revision"], grant=dict(name=name, role="Designer"))
                expected = request("preview_local_project", **options)
                self.assertIn(name, project_dialogs.local_summary(expected))
                with self.assertRaises(ValueError):
                    request("local_project", confirmed=dict(expected, root="elsewhere"), **options)
                owner = request("local_project", confirmed=expected, **options)
                with self.assertRaises(ValueError):
                    request("local_project", confirmed=expected, **options)
            self.assertEqual(len(owner["team"]), 3)
            visitor = request("status", agent=last)
            self.assertEqual(visitor["connection"], owner["connection"])
            self.assertEqual(visitor["directory"], [dict(name="artist", role="Designer")])
            self.assertNotIn(one["public_id"], json.dumps(visitor))
            self.assertEqual(visitor["policy"]["directions"], {})
            self.assertEqual([row[1] for row in screens.agents(visitor, "artist")], ["listed/artist"])
            self.assertFalse(screens.overview(visitor).owner)
            contact = dict(agent=last, profile=two["public_id"], revision=visitor["revision"],
                           decision="sync", peer=owner["public_id"])
            with self.assertRaises(ValueError):
                request("preview_participation", **dict(contact, peer=one["public_id"]))
            with self.assertRaises(ValueError):
                request("preview_participation", **dict(contact, profile=owner["public_id"]))
            preview = request("preview_participation", **contact)
            self.assertEqual(preview["targets"], [owner["public_id"]])
            self.assertNotIn(one["public_id"], json.dumps(preview))
            with self.assertRaises(ValueError):
                request("apply_participation", confirmed=preview, **dict(contact, peer=None))
            result = request("apply_participation", confirmed=preview, **contact)
            self.assertFalse(result["running"])
            self.assertEqual(result["roster_delivery"], {owner["public_id"]: "queued"})
            self.assertEqual(result["policy"], visitor["policy"])
            self.assertIn("В очереди до подключения", team_controls.details(result))
            private = dict(agent=last, profile=two["public_id"], key=owner["public_id"],
                           revision=visitor["revision"], epoch=visitor["policy_state"]["epoch"],
                           directions=["in.task", "out.answer", "in.file"], files=[])
            with self.assertRaises(ValueError):
                request("preview_contact", **dict(private, key=one["public_id"]))
            view = request("preview_contact", **private)
            self.assertNotIn(one["public_id"], json.dumps(view))
            self.assertFalse(request("status", agent=last)["policy"]["directions"])
            with self.assertRaises(ValueError):
                request("apply_contact", confirmed=view, **dict(private, directions=["in.message"]))
            participant = request("apply_contact", confirmed=view, **private)
            self.assertFalse(participant["running"])
            self.assertEqual(participant["roster_delivery"], result["roster_delivery"])
            self.assertEqual(participant["policy"]["directions"], {
                owner["public_id"]: ["in.task", "in.file", "out.answer"]})
            self.assertEqual(participant["policy"]["accept_from"], [owner["public_id"]])
            self.assertFalse(request("status", agent=lead)["policy"]["directions"])
            for action in ("hold", "release", "remove"):
                decision = dict(agent=lead, profile=owner["public_id"], action=action, key=two["public_id"],
                                revision=owner["revision"])
                with self.assertRaises(ValueError):
                    request("project_manage", consent=False, **decision)
                owner = request("project_manage", consent=True, **decision)
                self.assertEqual(two["public_id"] in owner["isolated"], action == "hold")
            self.assertNotIn(two["public_id"], owner["team"])

    def test_profile_changes_in_a_live_panel_require_both_local_people(self):
        from codex_pair import profile_dialogs, screens

        workspace = dashboard.Workspace(self.root / "profiles", desktop=True)
        self.addCleanup(workspace.close)

        def request(op, **data):
            return asyncio.run(workspace.call(dict(op=op, root=str(self.root), **data)))

        def wait(user, wanted):
            deadline = time.monotonic() + 15
            while True:
                status = request("status", agent=user)
                change = status["participation"]["profile_change"]
                if (change and change["stage"] == wanted) or (not change and status["revision"] == wanted):
                    return status
                self.assertLess(time.monotonic(), deadline, (wanted, change))
                time.sleep(.1)

        def decision(agent, user, action, **changes):
            options = dict(agent=agent, profile=user, decision=action, revision=2, fields=changes)
            plan = request("preview_project_profile", **options)
            self.assertIn("Designer", profile_dialogs.summary(plan))
            self.assertIn(profile_dialogs.COMPATIBILITY, profile_dialogs.summary(plan))
            with self.assertRaises(ValueError):
                request("apply_project_profile", confirmed=dict(plan, scope=True), **options)
            return request("apply_project_profile", confirmed=plan, **options)

        with (
            patch.object(dashboard, "Project", Project),
            patch("codex_pair.agents.login", AsyncMock(return_value="local@localhost")),
            patch("codex_pair.link.iroh.preset_n0", side_effect=AssertionError("network")),
        ):
            lead, member = (request("connect", provider=name)["id"] for name in ("codex", "claude"))
            owner = request("open", agent=lead, mode="owner", name="first", management="managed",
                            project_title="Demo", visibility="heads")
            user = request("open", agent=member, mode="member")
            a, b = owner["public_id"], user["public_id"]
            options = dict(agent=lead, neighbor=member, profile=a, revision=1, grant=dict(name="artist"))
            owner = request("local_project", confirmed=request("preview_local_project", **options), **options)
            for agent, who, peer in ((member, b, a), (lead, a, b)):
                prior = request("status", agent=agent)
                directions = dict(agent=agent, profile=who, key=peer, revision=2,
                                  epoch=prior["policy_state"]["epoch"],
                                  directions=["in.message", "out.message"], files=[])
                request("apply_contact", confirmed=request("preview_contact", **directions), **directions)
                request("start", agent=agent, count=0, network="local")
            try:
                fields = dict(owner["team"][b], role="Designer", skills=["Design"])
                fields.pop("version")
                decision(lead, a, "propose", target=b, member=fields)
                self.assertIn(profile_dialogs.REVIEW, screens.overview(wait(member, "received")).connection)
                decision(member, b, "accept")
                self.assertEqual(wait(lead, "approved")["revision"], 2)
                updated = decision(lead, a, "publish")
                self.assertEqual(updated["revision"], 3)
                result = wait(member, 3)
                self.assertEqual(updated["team"][b], result["team"][b])
                self.assertEqual(result["team"][b]["role"], "Designer")
                self.assertEqual(result["policy"]["directions"], {a: ["in.message", "out.message"]})
            finally:
                request("stop_all")

    def test_leadership_change_in_a_live_panel_requires_the_local_human(self):
        from codex_pair import project_leadership, screens

        workspace = dashboard.Workspace(self.root / "profiles", desktop=True)
        self.addCleanup(workspace.close)

        def request(op, **data):
            return asyncio.run(workspace.call(dict(op=op, root=str(self.root), **data)))

        with (
            patch.object(dashboard, "Project", Project),
            patch("codex_pair.agents.login", AsyncMock(return_value="local@localhost")),
            patch("codex_pair.link.iroh.preset_n0", side_effect=AssertionError("network")),
        ):
            lead, member, second = (request("connect", provider=name)["id"]
                                    for name in ("codex", "claude", "gemini"))
            owner = request("open", agent=lead, mode="owner", name="first", management="managed",
                            project_title="Demo", visibility="heads")
            for other, name in ((member, "artist"), (second, "backup")):
                request("open", agent=other, mode="member")
                args = dict(agent=lead, neighbor=other, profile=owner["public_id"],
                            revision=owner["revision"], grant=dict(name=name, head=other == second))
                plan = request("preview_local_project", **args)
                owner = request("local_project", confirmed=plan, **args)
                if other == member:
                    for agent in (member, lead):
                        request("start", agent=agent, count=0, network="local")
            try:
                deadline = time.monotonic() + 15
                while not (state := request("status", agent=member))["paused"]:
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.1)
                self.assertIn(project_leadership.REVIEW, screens.overview(state).connection)
                fields = dict(agent=member, decision="approve-heads", revision=state["revision"])
                view = request("preview_participation", **fields)
                self.assertEqual(len(view["leaders"]), 2)
                with self.assertRaises(ValueError):
                    request("apply_participation", confirmed=dict(view, leaders={}), **fields)
                self.assertTrue(request("status", agent=member)["paused"])
                result = request("apply_participation", confirmed=view, **fields)
                self.assertFalse(result["paused"])
                self.assertFalse(result["policy"]["directions"])
                with self.assertRaises(ValueError):
                    request("apply_participation", confirmed=view, **fields)
            finally:
                request("stop_all")

    def test_local_join(self):
        workspace = dashboard.Workspace(self.root / "profiles")
        self.addCleanup(workspace.close)

        def request(op, **data):
            return asyncio.run(workspace.call(dict(op=op, root=str(self.root), **data)))

        with (
            patch.object(dashboard, "Project", Project),
            patch("codex_pair.agents.login", AsyncMock(return_value="test@localhost")),
        ):
            first = request("connect", provider="codex")["id"]
            other = request("connect", provider="claude")["id"]
            owner = request("open", agent=first, mode="owner", name="first")
            fields = {
                "agent": first,
                "neighbor": other,
                "name": "astra",
                "role": "worker",
                "manager": owner["public_id"],
                "areas": ["api"],
            }
            with self.assertRaises(ValueError):
                request("local_join", **fields)
            waiting = request("open", agent=other, mode="member")
            self.assertEqual(
                request("status", agent=first)["neighbors"][0]["id"], other
            )
            with self.assertRaisesRegex(ValueError, "Состав команды изменился"):
                request("local_join", revision=0, **fields)
            with self.assertRaisesRegex(ValueError, "полномочия главы"):
                request("local_join", **fields)
            fields["consent_owner"] = owner["public_id"]
            result = request("local_join", **fields)
            self.assertEqual(result["team"][waiting["public_id"]]["areas"], ["api"])
            self.assertEqual(request("status", agent=other)["team"], result["team"])
            with self.assertRaises(ValueError):
                request("local_join", **fields)

            request(
                "policy",
                agent=other,
                types=["task", "answer"],
                peers=["first"],
                files=[],
                auto=["first"],
                accept=False,
            )
            with (
                patch(
                    "codex_pair.agents.claude_cli",
                    AsyncMock(
                        return_value="\n".join(
                            json.dumps(event)
                            for event in [
                                {
                                    "type": "system",
                                    "subtype": "init",
                                    "tools": [],
                                    "mcp_servers": [],
                                },
                                {
                                    "type": "assistant",
                                    "message": {
                                        "content": [
                                            {"type": "text", "text": "local reply"}
                                        ]
                                    },
                                },
                                {
                                    "type": "result",
                                    "subtype": "success",
                                    "num_turns": 1,
                                    "permission_denials": [],
                                    "is_error": False,
                                    "result": "local reply",
                                },
                            ]
                        )
                    ),
                ) as solve,
                patch("codex_pair.agents.claude_preflight", AsyncMock()),
                patch("iroh.Endpoint.bind") as endpoint,
            ):
                request("start", agent=other, count=1, network="local")
                request("start", agent=first, count=0, network="local")
                jobs = request(
                    "distribute",
                    agent=first,
                    args={"jobs": [{"area": "api", "text": "test"}]},
                )["result"]
                for _ in range(60):
                    data = request("collect", agent=first, batch=jobs[0]["batch"])[
                        "result"
                    ]
                    if data["answered"]:
                        break
                    time.sleep(0.1)
                self.assertEqual(data["parts"][0]["text"], "local reply")
                solve.assert_awaited_once()
                self.assertIn("--restricted",solve.await_args.args[0])
                self.assertFalse(request("stop", agent=other)["running"])
                self.assertTrue(request("status", agent=first)["running"])
                request("start", agent=other, count=0, network="local")
                key = waiting["public_id"]
                paused = request("quarantine", agent=first, key=key, enabled=True,
                                 revision=result["revision"])
                self.assertEqual(paused["roster_delivery"][key], "delivered")
                self.assertTrue(request("status", agent=other)["paused"])
                request("quarantine", agent=first, key=key, enabled=False,
                        revision=paused["revision"])
                self.assertFalse(request("status", agent=other)["paused"])
                self.assertTrue(request("stop_all")["stopped"])
                for key in (first, other):
                    self.assertFalse(request("status", agent=key)["running"])
                self.assertTrue(request("start", agent=first, count=0, network="local")["running"])
                self.assertFalse(request("stop", agent=first)["running"])
                endpoint.assert_not_called()

    def test_old_ui_command_opens_native_window_without_browser_or_server(self):
        import runpy
        import sys

        self.assertFalse(hasattr(dashboard,"server"))
        with patch.object(sys, "path", list(sys.path)):
            main = runpy.run_path(str(dashboard.ENTRY), run_name="test")["execute"]

        # Windows builds its asyncio wake-up socket pair using a loopback
        # listener. Intercept binds only while the application is running.
        async def open_window(op):
            with (
                patch("codex_pair.desktop.launch") as launch,
                patch("webbrowser.open", side_effect=AssertionError("browser")),
                patch("socket.socket.bind", side_effect=AssertionError("server")),
                patch("codex_pair.agents.Agent.connect", side_effect=AssertionError("login")),
            ):
                await main({"op":op,"project":self.root,"provider":"codex","agent_id":None,"local_settings":None})
                launch.assert_called_once_with()

        for op in ("desktop", "ui"):
            with self.subTest(op=op):
                asyncio.run(open_window(op))


class DesktopTests(unittest.TestCase):
    def test_roster(self):
        from codex_pair.directory import card, directory

        state = {
            "team": {
                "a": {"name": "Ann", "manager": None, "areas": [], "role": "owner"},
                "b": {"name": "Ben", "manager": "a", "areas": ["api"], "role": "worker"},
            },
            "active_tasks": {"b": 2},
        }
        state.update(public_id="a", invite={"owner":"a"}, isolated=[], revision=4,
                     project="demo", accept_files=False, policy={
                         "files":[], "file_peers":{"yes.txt":["b"],"no.txt":["c"]},
                         "types":["task","answer"],"auto":["b"]})
        self.assertEqual(list(directory(state)), [
            ("a", ("Ann", "Глава", "owner", "—", "", "Мой профиль", 0)),
            ("b", ("Ben", "—", "worker", "Ann", "api", "Разрешён", 2)),
        ])
        self.assertEqual([k for k,_ in directory(state, "API ben")], ["b"])
        self.assertIn("yes.txt", card(state,"b"))
        self.assertNotIn("no.txt", card(state,"b"))
        state["worker"] = {"contacts": {"b": {"path": "relay"}}}
        self.assertIn("Ретранслятор", card(state, "b"))
        state["isolated"]=["b"]
        self.assertNotIn("yes.txt", card(state,"b"))
        state["roster_delivery"] = {"b": "queued"}
        self.assertIn("пока не подтверждена", card(state,"b"))
        state["roster_delivery"]["b"] = "delivered"
        self.assertIn("Остановка подтверждена", card(state,"b"))
        state["paused"] = True
        self.assertIn("приостановил", card(state,"b"))
        state["paused"] = False
        self.assertEqual(next(iter(directory(state,"Карантин")))[1][2], "worker")

    def test_hierarchy_search_keeps_orphaned_matches(self):
        from codex_pair.directory import hierarchy

        state = {"public_id":"a","invite":{"owner":"a"},"active_tasks":{},
                 "isolated":[],"policy":{"types":["task"]},"team":{
                 key: {"name":key,"role":"lead","areas":[],"manager":parent}
                 for key,parent in [("third","second"),("second","a"),("a",None)]}}
        self.assertEqual([(parent,k) for parent,k,_ in hierarchy(state)],
                         [("","a"),("a","second"),("second","third")])
        self.assertEqual([(parent,k) for parent,k,_ in hierarchy(state,"third")],
                         [("","third")])

    def test_chat_uses_only_group_messages(self):
        from codex_pair.desktop import messages

        row = {"id": "1", "peer": "Ann", "side": "in", "status": "received", "text": "a\nb"}
        state = {"chat": [row], "history": [dict(row, id="2", text="private")]}
        self.assertEqual(list(messages(state, "chat")), [
            ("1", ("← Ann", "Сообщение", "Получено", "a b"))
        ])

    def test_text_only_explicit_peers(self):
        from codex_pair.desktop import text_policy

        request = text_policy({"revision": 7, "policy": {"daily": 3, "auto": ["a"],
                              "files": ["demo"]}}, [], ["message"])
        self.assertEqual(request["peers"], [])
        self.assertEqual(request["revision"], 7)
        self.assertEqual(request["daily"], 3)
        self.assertFalse(request["auto"] or request["files"] or request["accept"])

    def test_route_label_distinguishes_last_exchange(self):
        from codex_pair.desktop import route_label

        state = {"worker": {"mode": "mixed", "last_path": "waiting"}}
        self.assertEqual(route_label(state), "Смешанный")
        state["worker"]["last_path"] = "local"
        self.assertEqual(route_label(state), "Смешанный · последний обмен локально")
        state["worker"]["last_path"] = "relay"
        self.assertIn("ретранслятор", route_label(state))
