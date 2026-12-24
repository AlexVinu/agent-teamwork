"""Two disposable participants, real iroh loopback, no provider account."""

import asyncio
import json
import sys
import unittest
from contextlib import AsyncExitStack
from unittest.mock import AsyncMock, patch

import iroh
from codex_pair import account, diagnostics, submission
from codex_pair import device_check as trial
from fake_vault import use_test_vault
from test_network_processes import address


class DeviceCheck(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.vault = use_test_vault(self)
        self.enterContext(
            patch.object(account, "identity", AsyncMock(return_value="fixture"))
        )
        self.solve = self.enterContext(
            patch.object(account, "solve", AsyncMock(return_value="31"))
        )
        self.enterContext(
            patch.object(iroh, "preset_n0", side_effect=AssertionError("Internet off"))
        )
        self.host = await self.enterAsyncContext(trial.temporary_project(host=True))
        self.guest = await self.enterAsyncContext(trial.temporary_project(host=False))

    def pair(self, host=3, guest=1):
        a, b = self.host, self.guest
        offer = a.invite(b.code, host)
        reply = b.join(a.code, offer, guest)
        a.limit = reply["attempts"]
        return a, b

    async def test_declined_consent_never_binds_or_authenticates(self):
        before = self.vault.items.copy()
        with (
            patch("sys.stdin.isatty", return_value=True),
            patch("sys.stdout.isatty", return_value=True),
            patch("builtins.print"),
            patch("builtins.input", return_value="no"),
            patch.object(trial, "endpoint", new_callable=AsyncMock) as bind,
            patch.object(trial.Agent, "connect", new_callable=AsyncMock) as connect,
        ):
            for peer in (None, self.host.code):
                with self.assertRaisesRegex(ValueError, "отменена"):
                    await trial.run(peer, 10, 1)
            bind.assert_not_awaited()
            connect.assert_not_awaited()
        self.assertEqual(self.vault.items, before)

    async def test_paste_retry_keeps_host_key_and_stop_never_binds(self):
        before = self.host.code
        logs = []
        read = AsyncMock(side_effect=[None, "private fixture", before, self.guest.code])
        with patch.object(trial, "endpoint", new_callable=AsyncMock) as bind:
            self.assertEqual(
                await trial.wait_peer(self.host, read, logs.append), self.guest.code
            )
            self.assertEqual(self.host.code, before)
            self.assertEqual(len(logs), 2)
            self.assertNotIn("private fixture", str(logs))
            self.assertNotIn(before, str(logs))
            with (
                patch("sys.stdin.isatty", return_value=True),
                patch("sys.stdout.isatty", return_value=True),
                patch("builtins.input", return_value="yes"),
                patch("builtins.print") as output,
                patch.object(
                    trial, "terminal", return_value=AsyncMock(side_effect=["", "stop"])
                ),
            ):
                await trial.run(None, 1, 0, report=True)
                messages = [c.args[0] for c in output.call_args_list if c.args and c.args[0].startswith("REPORT ")]
                self.assertEqual(len(messages), 1)
                summary = json.loads(messages[0].removeprefix("REPORT "))
                self.assertEqual(summary["scope"], "host")
                self.assertIsNone(summary["connection"])
            bind.assert_not_awaited()
        self.solve.assert_not_awaited()

    async def test_cancel_before_pairing_and_during_key_exchange(self):
        before = self.vault.items.copy()
        started = asyncio.Event()

        async def hold():
            async with trial.temporary_project(host=True) as p:

                async def never():
                    started.set()
                    await asyncio.Event().wait()

                await trial.wait_peer(p, never)

        task = asyncio.create_task(hold())
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.vault.items, before)
        self.solve.assert_not_awaited()

    async def test_temp_credential_cleanup_on_exception_and_failed_verify(self):
        previous = self.vault.items.copy()
        with self.assertRaises(RuntimeError):
            async with trial.temporary_project(host=True) as p:
                self.assertEqual(len(self.vault.items), len(previous) + 1)
                raise RuntimeError("cancelled")
        self.assertFalse(p.root.exists())
        self.assertEqual(self.vault.items, previous)
        with (
            patch.object(trial.CheckProject, "verify", side_effect=RuntimeError()),
            self.assertRaises(RuntimeError),
        ):
            async with trial.temporary_project(host=False):
                self.fail("unverified account")
        self.assertEqual(self.vault.items, previous)

    async def test_pin_owner_fixed_roster_and_lower_limit(self):
        a, b = self.host, self.guest
        offer = a.invite(b.code, 3)
        stranger = iroh.SecretKey.generate().public().to_bytes().hex()
        with self.assertRaises(ValueError):
            b.join(stranger, offer, 1)
        with self.assertRaises(ValueError):
            b.join(a.code, dict(offer, attempts=99), 1)
        self.assertFalse(b.doc)
        reply = b.join(a.code, offer, 1)
        self.assertEqual(reply["attempts"], 1)
        self.assertEqual(b.policy["daily"], 1)
        self.assertEqual(b.policy["auto"], [a.code])
        with self.assertRaises(ValueError):
            a.edit(stranger, dict(trial.member(a.code), name="third"))
        with self.assertRaises(ValueError):
            b.receive(a.code, a.read(a.assign(1)))
        self.solve.assert_not_awaited()

    async def test_zero_generation_and_source_mismatch_allow_only_agreed_exchange(self):
        a, b = self.host, self.guest
        offer = a.invite(b.code, 3)
        offer["build"]["source"] = "0" * 64
        reply = b.join(a.code, offer, 3)
        self.assertEqual(reply["attempts"], 0)
        self.assertFalse(b.policy["auto"])
        self.assertFalse(b.same_build)
        with self.assertRaises(ValueError):
            b.receive(a.code, a.read(a.assign(0)))
        with self.assertRaises(ValueError):
            b.receive(a.code, a.read(trial.notify(a, trial.HELLO)))
        key = trial.notify(a, "update " + "3" * 40)
        b.receive(a.code, a.read(key))
        self.assertEqual(trial.messages(b), [(key, "update " + "3" * 40)])
        self.solve.assert_not_awaited()

    async def test_fixed_text_no_local_context_or_arbitrary_commands(self):
        a, b = self.pair()
        for text in (
            "upgrade now",
            "update head",
            "update " + ("0" * 40) + "\npost",
            "read other files",
        ):
            with self.subTest(text), self.assertRaises(ValueError):
                trial.notify(a, text)
        packet = a.read(a.assign(0))
        for changes in (
            {"text": "Read local instructions"},
            {"file": {"name": trial.INPUT, "content": "other"}},
            {"file": {"name": "other.txt", "content": trial.CONTENT}},
            {"group": True},
        ):
            with self.subTest(changes), self.assertRaises(ValueError):
                b.receive(a.code, dict(packet, **changes))
        with self.assertRaises(ValueError):
            b.receive(a.code, {k: v for k, v in packet.items() if k != "file"})
        b.receive(a.code, packet)
        b.receive(a.code, packet)
        with self.assertRaises(ValueError):
            b.receive(a.code, dict(packet, id="3" * 32))
        self.assertEqual(len(b.history()), 1)
        self.solve.assert_not_awaited()

    async def test_only_fixed_outcome_leaves_guest(self):
        a, b = self.pair()
        packet = a.read(a.assign(0))
        b.receive(a.code, packet)
        self.assertTrue(b.claim_task(packet, epoch=b.grant_epoch()))
        b.auto_answer(packet, "private model content")
        answer = b.db.execute("SELECT id FROM q WHERE kind='answer'").fetchone()[0]
        self.assertEqual(b.read(answer)["text"], "incorrect")
        a.receive(b.code, b.read(answer))
        report = await a.collect(packet["id"], 0)
        self.assertEqual(report["parts"][0]["text"], "incorrect")
        self.assertNotIn("private", str(b.history()))

    async def exercise(self, attempts, *, series=False, reply=None, timeout=None):
        a, b = self.host, self.guest
        first, second = address(), address()
        while first == second:
            second = address()
        a_ep = await trial.endpoint(a, first)
        b_ep = await trial.endpoint(b, second)
        async with (
            asyncio.timeout(timeout or (55 if series else 25)),
            AsyncExitStack() as stack,
        ):

            async def close(ep):
                if not ep.is_closed():
                    await ep.close()

            stack.push_async_callback(close, a_ep)
            stack.push_async_callback(close, b_ep)
            versions = await asyncio.gather(
                trial.offer_project(a_ep, a, b.code, 3, second),
                trial.accept_project(b_ep, b, a.code, attempts),
            )
            self.assertEqual(versions, [trial.build(), trial.build()])
            self.assertEqual((a.limit, b.limit), (attempts, attempts))
            left = await stack.enter_async_context(
                trial.online(a_ep, a, b.code, listen=first, route=second)
            )
            right = await stack.enter_async_context(
                trial.online(b_ep, b, a.code, listen=second, route=first)
            )
            events = []
            commands = asyncio.Queue()

            def log(msg):
                events.append(msg)
                if msg.startswith("Локальная точка"):
                    # An internet rebind gets a new UDP port. The loopback
                    # fixture supplies a new route explicitly, without n0.
                    moved = address()
                    left.options["bind_addr"] = moved
                    right.routes[a.code] = moved
                if "файл подтверждён" in msg:
                    commands.put_nowait("suite" if series else "test")
                    if not attempts and not series:
                        commands.put_nowait("update " + "a" * 40)
                if (msg.startswith("Тест 1") and not series) or msg.startswith(
                    "Серия завершена"
                ):
                    commands.put_nowait("code" if reply else "update " + "a" * 40)
                if msg.startswith(("Проверка кода завершена", "Нет согласия гостя")):
                    commands.put_nowait("stop")
                if "Запрос обновления · delivered" in msg:
                    commands.put_nowait("stop")

            async def read():
                await asyncio.sleep(0.08)
                return None if commands.empty() else commands.get_nowait()

            async with asyncio.TaskGroup() as group:

                async def accept():
                    self.assertTrue(
                        any("По P2P поступило" in event for event in events)
                    )
                    self.assertEqual(self.solve.await_count, attempts)
                    self.assertEqual(b.code_limit, 0)
                    return reply

                group.create_task(trial.guest_session(b, log, link=right, read=accept))
                await trial.host_session(a, left, read, log)
            expected = attempts + (
                int(reply[-1]) if reply and reply.startswith("yes ") else 0
            )
            self.assertEqual(self.solve.await_count, expected)
            self.assertEqual(left.last, "direct")
            self.assertEqual(right.last, "direct")
            if not reply:
                self.assertIn("agent-teamwork/commit/" + "a" * 40, "\n".join(events))
            self.assertNotIn("excluded.txt", str(b.history()))
            self.assertEqual(b.auto_usage()["used"], expected)
            if series:
                report = diagnostics.report(a, link=left, scope="host")
                guest = diagnostics.report(b, link=right, scope="guest")
                self.assertEqual(guest["audit"]["model_reservations"], expected)
                self.assertEqual(guest["audit"]["model_admissions"],
                                 sum(row["event"] == "model_allowed" for row in b.audit()))
                self.assertGreater(report["audit"]["deliveries"], report["audit"]["distinct_deliveries"])
                route = report["connection"]
                self.assertEqual(route["before"], "direct")
                self.assertEqual(route["after"], "direct")
                self.assertGreaterEqual(route["disconnects"], 1)
                self.assertGreaterEqual(route["recovery_ms"], 0)
                for private in (a.code, b.code, trial.INPUT, trial.CONTENT, trial.HELLO):
                    self.assertNotIn(private, str([report, guest]))
            return events

    async def test_real_transport_task_receipt_and_update_request(self):
        events = await self.exercise(1)
        self.assertIn("Тест 1 · correct", "\n".join(events))

    async def test_real_transport_without_model_permission(self):
        events = await self.exercise(0)
        self.assertNotIn("Отправлено тестовое задание", "\n".join(events))

    async def test_provider_failure_only_returns_fixed_reason(self):
        self.solve.side_effect = ValueError("private diagnostic")
        events = await self.exercise(1)
        self.assertIn("Тест 1 · unavailable", "\n".join(events))
        self.assertNotIn("private diagnostic", str(events) + str(self.host.history()))

    async def test_complete_series_with_zero_attempts(self):
        events = "\n".join(await self.exercise(0, series=True))
        self.assertIn("Связь восстановлена", events)
        self.assertIn("Серия завершена", events)
        self.assertNotIn("Отправлено тестовое задание", events)
        self.assertEqual(self.guest.auto_usage()["used"], 0)

    async def test_complete_series_with_three_distinct_tasks(self):
        async def submit(task):
            submission.before_send()
            return dict(trial.CASES)[task["text"]]

        self.solve.side_effect = submit
        events = "\n".join(await self.exercise(3, series=True))
        self.assertEqual(diagnostics.report(self.guest)["audit"]["model_admissions"], 3)
        timings = list(trial.task_timings(self.host))
        self.assertEqual(
            [(n, count) for n, count, _ in timings], [(1, 1), (2, 1), (3, 1)]
        )
        for n, _, seconds in timings:
            self.assertIsInstance(seconds, int)
            self.assertGreaterEqual(seconds, 0)
            self.assertIn(
                f"Задание {n} · ответов 1 · от очереди до ответа {seconds} с", events
            )
        self.assertIn("Повторная доставка", events)
        self.assertIn("Связь восстановлена", events)
        for i in range(1, 4):
            self.assertEqual(events.count(f"Тест {i} · correct"), 1)
        self.assertEqual(
            [call.args[0]["text"] for call in self.solve.await_args_list],
            [text for text, _ in trial.CASES],
        )
        self.assertEqual(
            sum(body == trial.HELLO for _, body in trial.messages(self.guest)), 1
        )
        self.assertEqual(
            sum(body == trial.RECEIPT for _, body in trial.messages(self.host)), 1
        )

    async def test_guest_login_scoped_to_disposable_home_and_closed_on_failure(self):
        started = []

        async def change(base, *, login, agent=None):
            started.append((base, login))
            marker = base / "codex-auto" / "login"
            if login:
                self.assertEqual(agent.home, base)
                marker.parent.mkdir()
                marker.touch(mode=0o600)
            else:
                marker.unlink()

        with (
            patch("builtins.input", return_value="yes"),
            patch.object(
                account, "codex_login", AsyncMock(return_value="local-fixture")
            ),
            patch.object(trial.codex_profile, "manage", change),
            patch.object(trial.codex_profile, "preflight", AsyncMock()),
        ):
            previous = self.vault.items.copy()
            async with trial.trial_login(False) as agent:
                self.assertIsNone(agent)
            self.assertFalse(started)
            with self.assertRaises(RuntimeError):
                async with trial.trial_login(True) as agent:
                    self.assertTrue(trial.codex_profile.enabled(agent.base))
                    self.assertFalse((agent.base / "agents.sqlite").exists())
                    raise RuntimeError("interrupted")
            self.assertEqual(started, [(agent.base, True), (agent.base, False)])
            self.assertFalse(agent.base.exists())
            self.assertEqual(previous, self.vault.items)

    async def test_guest_refusal_never_touches_existing_login(self):
        with (
            patch("builtins.input", return_value="no"),
            patch.object(trial.codex_profile, "manage", AsyncMock()) as manage,
            self.assertRaises(ValueError),
        ):
            async with trial.trial_login(True):
                self.fail("no consent")
        manage.assert_not_awaited()

    async def test_code_offer_and_two_way_review_in_same_session(self):
        self.solve.side_effect = [answer for _, answer in trial.CASES] + [
            '{"order":"sorted(spans)","stop":"min(end,limit)","left":"max(start,right)","right":"stop"}',
            '{"condition":"xs[mid] <= x","xs":[0],"x":0,"expected":0}',
            '{"condition":"xs[mid] < x","xs":[1,1],"x":1,"expected":0}',
        ]
        events = "\n".join(await self.exercise(3, series=True, reply="yes 3"))
        self.assertIn("3255/3255", events)
        self.assertIn("15444/15444", events)
        self.assertIn("correct · xs[mid] <= x · xs=[1, 1]", events)

    async def test_code_offer_refusal_no_new_attempts(self):
        events = "\n".join(await self.exercise(1, reply="no"))
        self.assertIn("Нет согласия гостя", events)
        self.assertNotIn("Задание с кодом 1", events)

    async def test_code_offer_cannot_be_forged_and_unsafe_answers_are_not_sent(self):
        a, b = self.pair()
        from codex_pair import code_trial as code

        with self.assertRaises(ValueError):
            a.send("task", code.FIX, to="guest", area="qa")
        with self.assertRaises(ValueError):
            a.receive(b.code, b.read(trial.notify(b, code.ACCEPT[3])))
        self.assertFalse(a.code_choice)
        for text in (
            '{"message":"personal"}',
            '{"order":"tool()"}',
            "x" * 800,
            '{"xs":[false],"x":1,"expected":0,"condition":"xs[mid] > x"}',
        ):
            for stage in range(3):
                self.assertEqual(code.sanitize(stage, text), code.INVALID)

    async def test_code_sequence_binds_review_to_actual_answer_and_replays(self):
        from codex_pair import code_trial as code

        a, b = self.pair(3, 3)
        a.code_limit = b.code_limit = 3

        def task(prompt):
            return a.read(a.send("task", prompt, to="guest", area="qa")[0]["id"])

        def answer(d, text):
            self.assertTrue(b.claim_task(d, epoch=b.grant_epoch()))
            b.auto_answer(d, text)

        fix, mutate = task(code.FIX), task(code.MUTATE)
        review = task(code.review(code.FAULTS[0]))
        with self.assertRaises(ValueError):
            b.receive(a.code, mutate)
        b.receive(a.code, fix)
        with self.assertRaises(ValueError):
            b.receive(a.code, mutate)
        answer(fix, "not a valid fix")
        b.receive(a.code, mutate)
        with self.assertRaises(ValueError):
            b.receive(a.code, review)
        answer(mutate, '{"condition":"xs[mid]<=x","xs":[3],"x":3,"expected":0}')
        with self.assertRaises(ValueError):
            b.receive(a.code, task(code.review(code.FAULTS[1])))
        b.receive(a.code, review)
        for packet in (review, fix, mutate):
            b.receive(a.code, packet)
        self.assertEqual(len([s for s in b.history() if s["kind"] == "task"]), 3)

    async def test_code_rejects_split_tokens_duplicate_keys_and_invalid_stages(self):
        from codex_pair import code_trial as code

        example = '{"condition":"xs [ mid ] <= x","xs":[0],"x":0,"expected":0}'
        answer = code.sanitize(1, example)
        self.assertTrue(code.validate(1, answer))
        self.assertIn('"xs[mid] <= x"', answer)
        for invalid in (
            example.replace("<=", "< ="),
            example.replace("mid", "m id"),
            example.replace('"x":0', '"x":0,"x":1'),
            example.replace('x"', 'x\\u200b"'),
        ):
            self.assertEqual(code.sanitize(1, invalid), code.INVALID)
            self.assertFalse(code.validate(1, invalid))
        for stage in (False, True, 3, -1):
            self.assertEqual(code.sanitize(stage, example), code.INVALID)

    def chat_script(self):
        from pathlib import Path

        with patch.object(
            sys,
            "path",
            [str(Path(__file__).resolve().parents[1] / "scripts"), *sys.path],
        ):
            import guest_chat

            return guest_chat

    def test_open_chat_owner_limit_requires_unambiguous_decision(self):
        chat = self.chat_script()
        with patch.object(chat, "log") as log:
            for n in (1, 2, 3):
                for transport in (True, False):
                    self.assertEqual(
                        chat.decision(0, str(n).encode(), transport=transport), n
                    )
            self.assertEqual(chat.decision(0, b"0", transport=True), 0)
            log.assert_not_called()
            for rc, value in (
                (0, b"0"),
                (0, b""),
                (0, b"no"),
                (0, b"timeout"),
                (0, b"11"),
                (0, b"1\n2"),
                (0, b"private fixture"),
                (1, b"3"),
            ):
                self.assertIsNone(chat.decision(rc, value, transport=False))
            self.assertEqual(log.call_count, 8)
            self.assertNotIn("private fixture", str(log.call_args_list))
            self.assertEqual(len({entry.args[0] for entry in log.call_args_list}), 3)

    async def test_open_chat_six_answers_no_cli_or_provider_login(self):
        chat = self.chat_script()
        agent = chat.OpenChat(self.guest.root.parent)
        self.guest = await self.enterAsyncContext(
            trial.temporary_project(host=False, agent=agent)
        )
        self.solve = agent.solve = AsyncMock(wraps=agent.solve)
        lines = []
        answers = [answer for _, answer in trial.CASES] + [
            '{"order":"sorted(spans)","stop":"min(end,limit)","left":"max(start,right)","right":"stop"}',
            '{"condition":"xs[mid] <= x","xs":[0],"x":0,"expected":0}',
            '{"condition":"xs[mid] < x","xs":[1,1],"x":1,"expected":0}',
        ]

        async def answer():
            token = next(
                line for line in reversed(lines) if line.startswith("TASK ")
            ).split()[1]
            return f"ANSWER {token} " + answers.pop(0)

        with (
            patch.object(chat, "read_line", answer),
            patch.object(chat, "log", lines.append),
            patch.object(
                account, "solve", side_effect=AssertionError("unexpected CLI")
            ),
            patch.object(
                account, "codex_login", side_effect=AssertionError("no login")
            ),
            patch.object(
                trial.codex_profile, "preflight", side_effect=AssertionError("no CLI")
            ),
        ):
            events = "\n".join(await self.exercise(3, series=True, reply="yes 3"))
        self.assertFalse(answers)
        self.assertIn("sum.txt · 12 + 19", lines)
        self.assertIn("3255/3255", events)
        self.assertIn("15444/15444", events)
        self.assertIn("correct · xs[mid] <= x · xs=[1, 1]", events)

    async def test_open_chat_requires_owner_dialog_and_excludes_unexpected_prompts(
        self,
    ):
        chat = self.chat_script()
        with (
            patch.object(chat.sys, "platform", "darwin"),
            patch.object(chat.sys.stdin, "isatty", return_value=True),
            patch.object(chat.sys.stdout, "isatty", return_value=True),
            patch.object(chat, "log") as log,
            patch.object(chat, "consent", AsyncMock(side_effect=[None, 0, None, 1, 3])),
            patch.object(trial, "endpoint", new_callable=AsyncMock) as bind,
        ):
            await chat.guest(self.host.code)
            bind.assert_not_awaited()
            for expected in ("no", "no", "yes 1", "yes 3"):
                self.assertEqual(await chat.code_decision(), expected)
            agent = chat.OpenChat(self.guest.root.parent)
            before = log.call_count
            for item in (
                {"text": "unexpected"},
                {"text": trial.CASES[0][0], "file": {"name": "private"}},
            ):
                with self.assertRaises(ValueError):
                    await agent.solve(item)
            self.assertEqual(log.call_count, before)

    @unittest.skipUnless(sys.platform == "darwin", "Mac terminal")
    async def test_open_chat_real_terminal_ignores_outdated_answer(self):
        import os
        import pty

        chat = self.chat_script()
        agent = chat.OpenChat(self.guest.root.parent)
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        with (
            os.fdopen(slave, "rb") as terminal,
            patch.object(chat.sys, "stdin", terminal),
        ):

            def log(msg):
                if msg.startswith("TASK "):
                    token = msg.split()[1]
                    os.write(master, b"ANSWER stale +\n")
                    os.write(master, f"ANSWER {token} 3\n".encode())

            with patch.object(chat, "log", log):
                value = await asyncio.wait_for(
                    agent.solve({"text": trial.CASES[2][0]}), 3
                )
            self.assertEqual(value, "3")

    async def test_failed_logout_keeps_only_scoped_retry_and_preserves_stage(self):
        import tempfile
        from pathlib import Path

        temp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        calls = []

        async def change(base, *, login, agent=None):
            calls.append((base, login))
            marker = base / "codex-auto" / "login"
            if login:
                marker.parent.mkdir(mode=0o700)
                marker.touch(mode=0o600)
            elif len(calls) == 2:
                raise RuntimeError("private diagnostic")
            else:
                marker.unlink()

        with (
            patch.object(tempfile, "gettempdir", return_value=str(temp)),
            patch.object(
                trial.account, "codex_login", AsyncMock(return_value="local-fixture")
            ),
            patch.object(trial.codex_profile, "manage", change),
            patch.object(
                trial.codex_profile,
                "preflight",
                AsyncMock(side_effect=ValueError("private diagnostic")),
            ),
            patch("builtins.input", return_value="yes") as answer,
            patch("builtins.print"),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(sys.stdout, "isatty", return_value=True),
        ):
            with self.assertRaisesRegex(
                ValueError, "проверка профиля.*guest-logout"
            ) as error:
                async with trial.trial_login(True):
                    self.fail("failed preflight must not start a session")
            self.assertNotIn("private", str(error.exception))
            tag = str(error.exception).split()[-1]
            base = trial.guest_folder(tag)
            self.assertTrue(trial.codex_profile.enabled(base))
            with self.assertRaises(ValueError):
                await trial.retry_logout("../another")
            with self.assertRaises(ValueError):
                await trial.retry_logout(tag)
            self.assertEqual(len(calls), 2)
            answer.return_value = tag
            unrelated = base / "unrelated"
            unrelated.write_text("keep")
            with self.assertRaises(ValueError):
                await trial.retry_logout(tag)
            self.assertEqual(unrelated.read_text(), "keep")
            unrelated.rename(temp / "safe")
            await trial.retry_logout(tag)
            self.assertFalse(base.exists())
            with self.assertRaises(ValueError):
                await trial.retry_logout(tag)
            self.assertEqual(calls, [(base, True), (base, False), (base, False)])

    async def test_no_logout_or_recovery_if_preflight_never_opened_browser(self):
        import tempfile
        from pathlib import Path

        temp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        with (
            patch.object(tempfile, "gettempdir", return_value=str(temp)),
            patch.object(
                trial.account, "codex_login", AsyncMock(return_value="local-fixture")
            ),
            patch.object(
                trial.codex_profile,
                "manage",
                AsyncMock(side_effect=ValueError("pre-login")),
            ) as manage,
            patch("builtins.input", return_value="yes"),
        ):
            with self.assertRaisesRegex(ValueError, "pre-login"):
                async with trial.trial_login(True):
                    self.fail("no permission")
            manage.assert_awaited_once()
            self.assertFalse(list(temp.iterdir()))
