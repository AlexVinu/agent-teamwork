"""Actual foreground project enrollment, using only two loopback endpoints."""

import asyncio
import secrets
import unittest
from unittest.mock import patch

from codex_pair import project_connection as net, project_join as join, project_roster as roster
from codex_pair.membership import encode
from test_network_processes import addresses
from test_project_join import Fixture


class Connection(Fixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.owner = await self.new("a", "listed")
        self.member = await self.new("b")
        self.other = await self.new("c")
        self.enroll(self.owner, self.other, "existing", role="Developer")
        self.events = []
        self.pending = asyncio.Event()
        self.choice = asyncio.Event()
        self.answer = True
        self.enterContext(patch.object(net.iroh, "preset_n0", side_effect=AssertionError("public network")))

    async def decide(self, item):
        self.events.append(item["application"]["code"])
        self.pending.set()
        await self.choice.wait()
        return self.answer

    async def open(self, automatic):
        owner, member = self.owner, self.member
        opts = addresses([owner, member])
        self.client = {"listen": opts[member.code], "remote": opts[owner.code]}
        shown = asyncio.get_running_loop().create_future()

        def display(link, expires):
            shown.set_result(link)

        grant = join.configure(owner, "artist", areas=["art"], automatic=automatic, minutes=2)
        task = asyncio.create_task(net.host(owner, grant, display, self.decide, listen=opts[owner.code]))

        async def close():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        self.addAsyncCleanup(close)
        done, _ = await asyncio.wait([shown, task], timeout=15, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            await task
        self.assertIn(shown, done)
        link = shown.result()
        self.assertNotIn(owner.code, link)
        self.assertNotIn(member.code, link)
        self.assertNotIn(self.other.code, link)
        self.assertNotIn(net.parse(link)[2].encode(), encode(owner.get(join.PENDING)))
        return task, link

    async def test_automatic_link_preview_and_signed_result(self):
        task, link = await self.open(True)
        owner, user = self.owner, self.member
        preview = await net.preview(user, link, **self.client)
        self.assertFalse(user.doc)
        self.assertNotIn(user.code, owner.team)
        self.assertNotIn(self.other.code.encode(), encode(preview))
        self.assertNotIn(b"existing", encode(preview))
        self.assertNotIn(str(owner.root).encode(), encode(preview))
        self.assertEqual(preview["offer"]["member"]["areas"], ["art"])
        self.assertTrue(preview["offer"]["automatic"])
        with self.assertRaises(ValueError):
            await net.enroll(user, link, dict(preview, remote="127.0.0.1:10102"), self.fail, **self.client)
        self.assertEqual(await net.enroll(user, link, preview, self.fail, **self.client), "joined")
        self.assertEqual(await asyncio.wait_for(task, 10), "joined")
        self.assertFalse(self.events)
        self.assertEqual(set(user.team), {user.code, owner.code})
        self.assertEqual(user.doc["directory"], [{"name": "existing", "role": "Developer"}])
        self.assertEqual(user.doc, roster.for_peer(owner.doc, user.code))
        self.assertIsNone(owner.get(join.PENDING))
        self.assertFalse(user.allowed(owner.code))

    async def test_interrupted_grant_retries_same_identity_and_revision_once(self):
        task, link = await self.open(True)
        view = await net.preview(self.member, link, **self.client)
        exchange = net.sync.exchange
        applied = []

        async def lose_first(conn, request):
            reply = await exchange(conn, request)
            if b'"granted"' in reply:
                applied.append(request)
                if len(applied) == 1:
                    raise OSError("reply lost")
            return reply

        prior = self.owner.doc["revision"]
        with patch.object(net.sync, "exchange", lose_first):
            work = net.enroll(self.member, link, view, self.fail, **self.client)
            self.assertEqual(await asyncio.wait_for(work, 20), "joined")
        self.assertEqual(await asyncio.wait_for(task, 10), "joined")
        self.assertEqual(len(applied), 2)
        self.assertEqual(applied[0], applied[1])
        self.assertEqual(self.owner.doc["revision"], prior + 1)
        self.assertEqual(self.member.doc, roster.for_peer(self.owner.doc, self.member.code))
        with self.assertRaises(ValueError):
            join.submit(self.owner, net.parse(link)[-1], net.sync.decode(applied[0])["request"], self.other.code)

    async def test_other_window_revokes_active_listener(self):
        task, _ = await self.open(False)
        join.revoke(self.owner, join.pending(self.owner)["offer"]["ticket"])
        with self.assertRaisesRegex(ValueError, "отозвано"):
            await asyncio.wait_for(task, 10)
        self.assertIsNone(self.owner.get(join.PENDING))
        self.assertFalse(self.member.doc)

    async def test_manual_requires_exact_leader_approval(self):
        task, link = await self.open(False)
        owner, user = self.owner, self.member
        preview = await net.preview(user, link, **self.client)
        waiting = asyncio.Event()
        work = asyncio.create_task(net.enroll(user, link, preview, waiting.set, **self.client))
        try:
            await asyncio.wait_for(asyncio.gather(waiting.wait(), self.pending.wait()), 15)
            self.assertEqual(self.events, [user.code])
            self.assertNotIn(user.code, owner.team)
            self.assertFalse(user.doc)
            self.choice.set()
            self.assertEqual(await asyncio.wait_for(work, 20), "joined")
            self.assertEqual(await asyncio.wait_for(task, 10), "joined")
            self.assertIn(user.code, owner.team)
        finally:
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)

    async def test_manual_decline_reaches_applicant_and_consumes_link(self):
        task, link = await self.open(False)
        expected = self.owner.doc
        view = await net.preview(self.member, link, **self.client)
        self.answer = False
        self.choice.set()
        work = net.enroll(self.member, link, view, lambda: None, **self.client)
        self.assertEqual(await asyncio.wait_for(work, 20), "declined")
        self.assertEqual(await asyncio.wait_for(task, 10), "declined")
        self.assertEqual(self.owner.doc, expected)
        self.assertFalse(self.member.doc)
        self.assertIsNone(self.owner.get(join.PENDING))
        self.assertIsNone(self.member.get(join.CLAIM))

    async def test_guest_cancelled_before_approval_is_not_enrolled(self):
        task, link = await self.open(False)
        view = await net.preview(self.member, link, **self.client)
        waiting = asyncio.Event()
        work = asyncio.create_task(net.enroll(self.member, link, view, waiting.set, **self.client))
        try:
            await asyncio.wait_for(asyncio.gather(waiting.wait(), self.pending.wait()), 15)
        finally:
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
        self.choice.set()
        await asyncio.sleep(.2)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.assertIsNone(self.owner.get(join.PENDING))
        self.assertIsNone(self.member.get(join.CLAIM))
        self.assertNotIn(self.member.code, self.owner.team)
        self.assertFalse(self.member.doc)

    async def test_verify_project_id_before_account_or_network_access(self):
        project = self.owner.doc["project"]["id"]
        link = net.PREFIX + project + "/" + "1" * 64 + "/" + "2" * 48
        self.assertEqual(net.parse(link, expected_id=" " + project.upper() + "\n")[0], project)
        with patch.object(net, "preflight") as preflight, patch.object(net, "endpoint") as endpoint:
            for other in (project[:12], "0" * 64, "", link, 42):
                with self.assertRaisesRegex(ValueError, "ID проекта не совпадает"):
                    await net.preview(self.member, link, internet=True, expected_id=other)
        preflight.assert_not_called()
        endpoint.assert_not_called()
        self.assertFalse(self.member.doc)

    async def test_wrong_link_and_closed_host_disclose_nothing(self):
        task, link = await self.open(True)
        for value in (link + "?any=1", link.replace("project", "invite"), "https://example.org/"):
            with self.assertRaises(ValueError):
                net.parse(value)
        changed = link.rsplit("/", 1)[0] + "/" + secrets.token_hex(24)
        with self.assertRaises(ValueError):
            await net.preview(self.member, changed, **self.client)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.assertIsNone(self.owner.get(join.PENDING))
        self.assertNotIn(self.member.code, self.owner.team)
        self.assertFalse(self.member.doc)
