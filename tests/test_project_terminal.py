"""Human-only terminal enrollment. Use fresh synthetic profiles and direct loopback only."""

import asyncio
import contextlib
import io
import runpy
import sys
import unittest
import warnings
from pathlib import Path
from unittest.mock import AsyncMock, patch

from codex_pair import device_check, project_connection as net, project_join as join, project_terminal as cli
from codex_pair import project_dialogs as dialogs, tools
from codex_pair.store import Project
from test_network_processes import addresses
from test_project_join import Fixture

DIRECT = "127.0.0.1:45450"
ROUTE = "127.0.0.1:45451"
LINK = net.PREFIX + "a" * 64 + "/" + "b" * 64 + "/" + "c" * 48


class Terminal(Fixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.a = await self.new("owner", "listed")
        self.b = await self.new("guest")
        self.other = await self.new("other")
        self.enroll(self.a, self.other, "existing", role="Music")
        self.enterContext(patch.object(net.iroh, "preset_n0", side_effect=AssertionError("public discovery")))
        self.main = runpy.run_path(str(Path(__file__).resolve().parents[1] / "plugins/codex-pair/main.py"))

    def parse(self, *args):
        with patch.object(sys, "argv", ["pair", *args]):
            return self.main["parse"]()

    def empty(self):
        root = self.home / "empty"
        root.mkdir()
        blank = Project(root, self.home / "empty-state")
        self.addCleanup(lambda: blank.db and blank.db.close())
        return blank

    async def test_creation_defaults_to_hidden_contacts_and_id_is_separate_from_profile(self):
        p = self.empty()
        args = self.parse("init", "--name", "lead", "--title", "New game")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            await cli.create(p, **{k: args[k] for k in ("owner", "management", "title", "visibility")})
            cli.identifier(p)
        self.assertEqual(p.doc["project"]["visibility"], "heads")
        self.assertEqual(output.getvalue().splitlines()[-1], p.doc["project"]["id"])
        self.assertNotEqual(p.code, p.doc["project"]["id"])
        self.assertNotIn(p.key.to_bytes().hex(), output.getvalue())
        with self.assertRaises(ValueError):
            await cli.create(p, owner="other", title="Game", management="managed", visibility="all")

    async def test_parser_refuses_secrets_modes_and_network_ambiguities(self):
        got = self.parse("project-invite", "worker", "--role", "Writer", "--area", "story",
                         "--automatic", "--listen", DIRECT)
        self.assertEqual((got["role"], got["area"], got["automatic"]), ("Writer", ["story"], True))
        got = self.parse("project-join", "--internet", "--expect-id", "a" * 64)
        self.assertNotIn("link", got)
        self.assertEqual(got["expect_id"], "a" * 64)
        for args in (["project-join", LINK, "--internet"], ["project-join"],
                     ["project-invite", "bob", "--head", "--automatic", "--internet"],
                     ["project-invite", "bob", "--internet", "--listen", DIRECT]):
            with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
                self.parse(*args)
            self.assertNotIn(LINK, err.getvalue())
        for op in ("project-invite", "project-join", "project-id"):
            self.assertNotIn(op, tools.OPERATIONS)
        for opts in (dict(internet=True, listen=DIRECT), dict(internet=False, listen=DIRECT),
                     dict(internet=False, listen=DIRECT, remote=DIRECT), dict(internet=True, remote=ROUTE),
                     dict(internet=False, listen="0.0.0.0:80", remote=ROUTE),
                     dict(internet=False, listen=DIRECT, remote="example.org:443")):
            with self.assertRaises(ValueError):
                net.network(guest=True, **opts)

    async def test_no_terminal_no_secret_and_no_network(self):
        with (patch.object(sys.stdout, "isatty", return_value=False), patch.object(cli.getpass, "getpass") as secret,
              patch.object(net, "endpoint") as endpoint, self.assertRaises(ValueError)):
            await cli.enter(self.b, expect_id=None, listen=None, route=None, internet=True)
        secret.assert_not_called()
        endpoint.assert_not_called()

        def unsupported(*_):
            warnings.warn("no hidden input", cli.getpass.GetPassWarning)
            self.fail("echo fallback")

        with (patch.object(cli, "interactive"), patch.object(cli.getpass, "getpass", side_effect=unsupported),
              self.assertRaisesRegex(ValueError, "Скрытый ввод")):
            cli.read_link()

    async def test_independent_task_flags_and_preset_files_never_invite_without_review(self):
        opts = self.parse("project-invite", "worker", "--skill", "Tests", "--skill", "Unity",
                          "--status", "Review", "--routing", "work", "assign", "--internet")
        self.assertEqual(cli.details(None, opts["status"], opts["skill"], None, opts["routing"]),
                         dict(role=None, status="Review", skills=["Tests", "Unity"], routing=["assign", "work"]))
        observer = self.parse("project-invite", "watcher", "--routing", "--listen", DIRECT)
        self.assertEqual(observer["routing"], [])
        preset = self.home / "sample.json"
        good = '{"role":"Editor","status":"Busy","skills":["Scenes"],"instructions":"Human notes"}'
        preset.write_text(good)
        grant = join.configure(self.a, "reader", **cli.details(None, None, None, preset, []))
        self.assertEqual(grant["member"]["instructions"], "Human notes")
        self.assertNotIn(str(preset), str(grant))
        with (patch.object(cli, "interactive"), patch.object(net, "host") as host,
              patch.object(cli.terminal, "approve", side_effect=ValueError("Отменено")) as review):
            with self.assertRaisesRegex(ValueError, "Отменено"):
                await cli.invite(self.a, name="reader", role=None, area=[], minutes=1, head=False,
                                 automatic=True, listen=DIRECT, internet=False, preset=preset, routing=[])
            text = review.call_args.args[2]
            self.assertIn("Human notes", text)
            self.assertIn("Editor", text)
            self.assertIn(dialogs.COMPATIBILITY, text)
            self.assertNotIn(str(preset), text)
            host.assert_not_called()
        for bad in (dict(role="Override"), dict(skill=["extra"]), dict(routing=["assign", "assign"])):
            with self.assertRaises(ValueError):
                cli.details(**(dict(role=None, status=None, skill=None, preset=preset, routing=None) | bad))
        for raw in (good.replace('{"role"', '{"role":"Hidden","role"'), "x"*65537, "{}", "[]"):
            preset.write_text(raw)
            with self.assertRaises(ValueError):
                cli.details(None, None, None, preset, None)

    async def test_reject_before_network_and_before_writing_an_empty_profile(self):
        p = self.empty()
        opts = dict(listen=DIRECT, route=ROUTE, internet=False)
        with (patch.object(cli, "interactive"), patch.object(cli.getpass, "getpass", return_value=LINK),
              patch.object(net, "endpoint") as endpoint, patch("builtins.input", return_value="no") as answer,
              contextlib.redirect_stdout(io.StringIO()) as output):
            with self.assertRaisesRegex(ValueError, "ID проекта"):
                await cli.enter(p, expect_id="b" * 64, **opts)
            answer.assert_not_called()
            with self.assertRaisesRegex(ValueError, "Отменено"):
                await cli.enter(p, expect_id="a" * 64, **opts)
            self.assertIn(ROUTE, output.getvalue())
            self.assertNotIn(LINK, output.getvalue())
            endpoint.assert_not_called()
            self.assertFalse(p.config.exists())

    async def invite(self, automatic, *, guest=None, decision=True, decline_guest=False, **fields):
        a, b = self.a, guest or self.b
        ports = addresses([a, self.b])
        published = asyncio.get_running_loop().create_future()
        prompts = []

        async def consent(p, question, info):
            prompts.append((p.code, question, info))
            if p is b and decline_guest:
                raise ValueError("Отменено")

        def display(link, expires):
            published.set_result(link)

        async def approve():
            await asyncio.sleep(.01)
            return b.code[-8:] if decision else ""

        with (patch.object(cli, "interactive"), patch.object(cli, "display", display),
              patch.object(cli.terminal, "approve", side_effect=consent),
              patch.object(device_check, "terminal", return_value=approve) as keyboard,
              contextlib.redirect_stdout(io.StringIO()) as output):
            host = asyncio.create_task(cli.invite(
                a, name="artist", role="Art director", area=["art"], minutes=2, head=False,
                automatic=automatic, listen=ports[a.code], internet=False, **fields))
            try:
                done, _ = await asyncio.wait([published, host], timeout=10, return_when=asyncio.FIRST_COMPLETED)
                if host in done:
                    await host
                link = published.result()
                with patch("builtins.input", return_value="yes"), patch.object(cli.getpass, "getpass", return_value=link):
                    async with asyncio.timeout(35):
                        status = await cli.enter(b, expect_id=a.doc["project"]["id"], listen=ports[self.b.code],
                                                 route=ports[a.code], internet=False)
                self.assertEqual(status, await asyncio.wait_for(host, 15))
                self.assertEqual(keyboard.call_count, int(not automatic))
                self.assertEqual(status, "joined" if decision else "declined")
                self.assertEqual(len(prompts), 2)
                for code, _, preview in prompts:
                    self.assertIn(dialogs.DIRECT, preview)
                    self.assertIn("Art director", preview)
                    self.assertIn("art", preview)
                    self.assertIn(a.code, preview)
                    self.assertNotIn(self.other.code, preview)
                    self.assertIn(code, preview)
                    if fields:
                        self.assertIn(dialogs.COMPATIBILITY, preview)
                        self.assertIn("Textures", preview)
                        self.assertIn("Busy", preview)
                        self.assertIn("Выдавать задания · нет", preview)
                    else:
                        self.assertNotIn(dialogs.COMPATIBILITY, preview)
                self.assertNotIn(link, str(prompts) + output.getvalue())
                self.assertNotIn(net.parse(link)[-1], str(prompts) + output.getvalue())
            finally:
                host.cancel()
                await asyncio.gather(host, return_exceptions=True)

    async def test_one_time_manual_confirmation_checks_both_keys_over_direct_connection(self):
        await self.invite(False)
        a, b = self.a, self.b
        self.assertEqual(b.doc["directory"], [dict(name="existing", role="Music")])
        self.assertNotIn(self.other.code, b.team)
        self.assertEqual(b.team[b.code]["role"], "Art director")
        self.assertEqual(a.team[b.code]["areas"], ["art"])
        self.assertFalse(a.allowed(b.code) or b.allowed(a.code))
        self.assertIsNone(a.get(join.PENDING))

    async def test_custom_routing_and_skills_match_both_consent_screens_over_direct_ip(self):
        await self.invite(False, routing=["work"], status="Busy", skill=["Textures"])
        self.assertEqual(self.b.team[self.b.code], self.a.team[self.b.code])
        self.assertEqual(self.b.team[self.b.code]["routing"], ["work"])
        self.assertEqual(self.b.team[self.b.code]["skills"], ["Textures"])
        self.assertFalse(self.b.allowed(self.a.code))
        self.assertNotIn("Textures", tools.mcp_output(self.b, "status", tools.status(self.b)))
        self.assertIsNone(self.a.get(join.PENDING))

    async def test_first_connection_can_create_new_profile_and_use_preauthorized_link(self):
        p = self.empty()
        await self.invite(True, guest=p)
        self.assertIn(p.code, self.a.team)
        self.assertFalse(p.allowed(self.a.code))
        self.assertIsNone(self.a.get(join.PENDING))

    async def test_manual_refusal_and_no_reuse_of_pending_link(self):
        await self.invite(False, decision=False)
        self.assertFalse(self.b.doc)
        self.assertNotIn(self.b.code, self.a.team)
        self.assertIsNone(self.a.get(join.PENDING))

    async def test_guest_declines_after_inspection_and_issuer_revokes_on_exit(self):
        with self.assertRaisesRegex(ValueError, "Отменено"):
            await self.invite(True, decline_guest=True)
        self.assertFalse(self.b.doc)
        self.assertNotIn(self.b.code, self.a.team)
        self.assertIsNone(self.a.get(join.PENDING))

    async def test_panel_uses_chosen_direct_route_for_both_steps_and_never_switches_modes(self):
        session = object.__new__(dialogs.Session)
        session.network = dict(internet=False, listen=DIRECT, remote=ROUTE)
        session.grant, session.expected_id, session.link = None, "a" * 64, LINK
        session.prompt = AsyncMock(return_value=True)
        info = {"test": True}
        with patch.object(net, "preview", return_value=info) as preview, patch.object(net, "enroll") as enroll:
            await session.exchange(self.b)
            preview.assert_awaited_once_with(self.b, LINK, expected_id=session.expected_id, **session.network)
            self.assertEqual(enroll.await_args.kwargs, session.network)
            self.assertEqual(enroll.await_args.args[:3], (self.b, LINK, info))
