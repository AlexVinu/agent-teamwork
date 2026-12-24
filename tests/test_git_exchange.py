"""Two synthetic local identities. No account login, external discovery, Git server or relay."""

import asyncio
import errno
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from codex_pair import changes, git_archive, git_data as data, git_exchange as ex
from codex_pair import git_merge, git_stream as stream, git_tasks as tasks
from codex_pair.store import Project
from test_git_tasks import TaskFixture
from test_network_processes import addresses


class ExchangeFixture(TaskFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        work = self.home / "worker"
        work.mkdir()
        self.worker = Project(work, self.home / "worker-state")
        await self.worker.create()
        self.addCleanup(self.worker.db.close)
        self.p.edit(self.worker.code, {"name": "helper", "role": "worker", "manager": None, "areas": []})
        self.worker.adopt(self.p.doc, self.p.code)
        self.p.configure(["task", "answer"], self.names, [], accept_from=["helper"])
        self.worker.configure(["task", "answer"], [], [], accept_from=["owner"])
        self.folder = self.home / "external"
        self.task = self.start(who="helper")
        self.key = self.task["id"]

    def params(self, outbound, routes):
        p, w = self.p, self.worker
        sender, receiver = (p, w) if outbound else (w, p)
        send = {"id": self.key, "internet": False, "listen": routes[sender.code],
                "route": routes[receiver.code]}
        recv = {"id": self.key, "internet": False, "listen": routes[receiver.code]}
        if outbound:
            recv.update(sender="owner", destination=self.folder, files=self.names)
        return (sender, "git-send" if outbound else "git-return", send), (
            receiver, "git-receive" if outbound else "git-collect", recv)

    def simulate(self, outbound=True):
        routes = {self.p.code: "127.0.0.1:34021", self.worker.code: "127.0.0.1:34022"}
        send, receive = self.params(outbound, routes)
        plan, raw = ex.prepare(*send)
        view, _ = ex.prepare(*receive)
        ex.note(send[0], plan, False)
        ex.persist(receive[0], view, plan["header"], raw)
        return plan, raw

    async def exchange(self, outbound=True):
        send, recv = self.params(outbound, addresses([self.p, self.worker]))
        return await self.transport(send, recv, ex.transfer)

    async def transport(self, send, recv, transfer):
        reviewed = await transfer(*send)
        approved = await transfer(*recv)
        bound = asyncio.Event()
        bind = stream.bind

        async def opened(project, options):
            endpoint = await bind(project, options)
            if not options["sender"]:
                bound.set()
            return endpoint

        async def run():
            receiver = asyncio.create_task(transfer(*recv, confirmed=approved))
            try:
                await bound.wait()
                results = await asyncio.gather(transfer(*send, confirmed=reviewed), receiver,
                                               return_exceptions=True)
                for item in reversed(results):
                    if isinstance(item, BaseException):
                        raise item
                return results
            finally:
                if not receiver.done():
                    receiver.cancel()
                await asyncio.gather(receiver, return_exceptions=True)
        with patch.object(stream, "bind", side_effect=opened):
            result, received = await asyncio.wait_for(run(), 135)
        self.assertEqual(result["sha256"], received["sha256"])
        self.assertEqual(result["bytes"], received["bytes"])
        self.assertEqual(result["transferred"], received["transferred"])
        return received

    def change(self):
        for name, value in self.expected.items():
            (self.folder / name).write_bytes(value)


class GitExchange(ExchangeFixture, unittest.IsolatedAsyncioTestCase):
    async def test_session_never_switches_peer_or_network_and_rechecks_after_discovery(self):
        project, peer = self.p, self.worker.code
        endpoint = MagicMock()
        endpoint.is_closed.return_value = False
        endpoint.id.return_value.to_bytes.return_value = bytes.fromhex(project.code)
        via = stream.Session(project, peer, True, None, endpoint)
        options = stream.network(listen=None, internet=True, remote=None, sender=True)
        operation = AsyncMock()
        guard = MagicMock()
        with patch.object(stream, "connect", AsyncMock()) as connect:
            for other in (via._replace(peer=project.code), via._replace(internet=False),
                          via._replace(profile=self.worker), via._replace(listen="127.0.0.1:39101")):
                with self.assertRaises(ValueError):
                    await stream.exchange(project, peer, options, operation, guard, via=other)
            connect.assert_not_awaited()
        denied = MagicMock(side_effect=[None, ValueError("revoked")])
        with patch.object(stream, "connect", AsyncMock(side_effect=ConnectionError)) as connect, \
                patch.object(stream.iroh, "IrohError", ConnectionError), \
                patch.object(stream.asyncio, "sleep", AsyncMock()):
            with self.assertRaisesRegex(ValueError, "revoked"):
                await stream.exchange(project, peer, options, operation, denied, via=via)
            connect.assert_awaited_once()
            operation.assert_not_awaited()

    async def test_session_does_not_repeat_an_operation_on_connection_loss(self):
        project, peer = self.p, self.worker.code
        endpoint, conn = MagicMock(), MagicMock()
        endpoint.is_closed.return_value = False
        endpoint.id.return_value.to_bytes.return_value = bytes.fromhex(project.code)
        conn.remote_id.return_value.to_bytes.return_value = bytes.fromhex(peer)
        conn.alpn.return_value = stream.ALPN
        via = stream.Session(project, peer, True, None, endpoint)
        options = stream.network(listen=None, internet=True, remote=None, sender=True)
        operation = AsyncMock(side_effect=ConnectionError)
        with patch.object(stream, "connect", AsyncMock(return_value=conn)) as connect, \
                patch.object(stream.iroh, "IrohError", ConnectionError):
            with self.assertRaises(ConnectionError):
                await stream.exchange(project, peer, options, operation, lambda: None, via=via)
            connect.assert_awaited_once()
            operation.assert_awaited_once()
            conn.close.assert_called_once()

    async def test_disk_full_and_failed_receipt_leave_no_partial_copy_or_bad_cache(self):
        send, receive = self.params(True, addresses([self.p, self.worker]))
        plan, raw = ex.prepare(*send)
        view, _ = ex.prepare(*receive)
        header = plan["header"]
        cache = ex.cache(self.worker, "snapshot", header["sha256"])

        def partial(path, body):
            path.write_bytes(body[:24])
            raise OSError(errno.ENOSPC, "disk full")

        with patch.object(ex, "private_file", side_effect=partial), self.assertRaises(OSError):
            ex.persist(self.worker, view, header, raw)
        self.assertFalse(cache.exists())
        self.assertFalse(self.folder.exists())
        self.assertFalse(list(self.worker.state.glob("git-receive-*")))
        with patch.object(self.worker, "save", side_effect=sqlite3.OperationalError("disk full")):
            with self.assertRaises(sqlite3.OperationalError):
                ex.persist(self.worker, view, header, raw)
        self.assertEqual(cache.read_bytes(), raw)
        self.assertFalse(self.folder.exists())
        self.assertFalse(list(self.home.glob(".teamwork-*")))
        self.assertIsNone(ex.remote_task(self.worker, self.key, required=False))
        ex.persist(self.worker, view, header, raw)
        self.assertEqual((self.folder / "code.py").read_bytes(), b"n = 1\n")

    async def test_do_not_replace_a_directory_that_appears_during_checkout(self):
        send, receive = self.params(True, addresses([self.p, self.worker]))
        plan, raw = ex.prepare(*send)
        view, _ = ex.prepare(*receive)
        original = ex.retain

        def occupy(*args):
            self.folder.mkdir()
            (self.folder / "mine").write_bytes(b"unfinished")
            return original(*args)

        with patch.object(ex, "retain", side_effect=occupy), self.assertRaises(ValueError):
            ex.persist(self.worker, view, plan["header"], raw)
        self.assertEqual(list(self.folder.iterdir()), [self.folder / "mine"])
        self.assertIsNone(ex.remote_task(self.worker, self.key, required=False))
        self.assertFalse(list(self.home.glob(".teamwork-*")))

    async def test_parallel_files_need_two_matching_previews_before_any_payload(self):
        routes = addresses([self.p, self.worker])
        send, receive = self.params(True, routes)
        alone = await ex.transfer(*send)
        path = self.names[0]
        args = (self.p, "qa", self.home / "other", [path], "Work independently")
        other = tasks.start(*args, parallel=True, confirmed=tasks.start(*args, parallel=True))
        holders = tasks.list_tasks(self.p, self.key)["overlap"]
        self.assertEqual(list(holders), [path])
        self.assertEqual(holders[path][0]["id"], other["id"])
        with patch.object(stream, "bind") as bind, self.assertRaises(ValueError):
            await ex.transfer(*send, confirmed=alone)
        bind.assert_not_called()
        reviewed, raw = ex.prepare(*send)
        self.assertEqual(reviewed["overlap"], [path])
        self.assertNotIn(other["id"], str(reviewed["header"]))
        self.assertNotIn(other["peer"], str(reviewed["header"]))
        with self.assertRaises(ValueError):
            ex.prepare(self.worker, receive[1], dict(receive[2], overlap=["other.txt"]))
        for selected in (None, self.names, self.names[1:]):
            view, _ = ex.prepare(self.worker, receive[1], dict(receive[2], overlap=selected))
            self.assertNotEqual(ex.intent(self.worker, view), ex.intent(self.p, reviewed))
            with self.assertRaises(ValueError):
                ex.persist(self.worker, view, reviewed["header"], raw)
        self.assertFalse(self.folder.exists())
        receive[2]["overlap"] = [path]
        await self.transport(send, receive, ex.transfer)
        self.assertEqual(ex.incoming(self.worker, self.key)["overlap"], [path])
        self.assertEqual(ex.incoming(self.worker)[0]["overlap"], [path])
        self.cancel(other["id"])
        self.assertEqual(tasks.list_tasks(self.p, self.key)["overlap"], {})
        self.assertEqual((await self.transport(send, receive, ex.transfer))["transferred"], 0)
        with self.assertRaisesRegex(ValueError, "согласовал"):
            self.start("too-many", who="qa", parallel=True)
        self.assertFalse((self.home / "too-many").exists())

    async def test_no_late_overlap_after_plain_delivery_or_lost_ack(self):
        self.simulate()
        with self.assertRaisesRegex(ValueError, "согласовал"):
            self.start("late", who="qa", parallel=True)
        self.assertEqual(list(changes.reservations(self.p)), self.names)

    async def test_both_consent_before_a_future_conflict_on_the_same_line(self):
        send, receive = self.params(True, addresses([self.p, self.worker]))
        for _, _, args in (send, receive):
            args["overlap"] = ["code.py"]
        await self.transport(send, receive, ex.transfer)
        args = self.p, "qa", self.home / "qa", ["code.py"], "Parallel change"
        other = tasks.start(*args, parallel=True, confirmed=tasks.start(*args, parallel=True))
        self.assertEqual(list(other["overlap"]), ["code.py"])
        alt = Path(other["directory"]) / "code.py"
        alt.write_bytes(b"n = 8\n")
        self.change()
        await self.exchange(False)
        self.finish(self.key, patch=ex.received(self.p, self.key))
        self.finish(other["id"])
        git_merge.merge(self.p, other["id"], confirmed=git_merge.merge(self.p, other["id"]))
        before = changes.current(self.p)
        conflict = git_merge.merge(self.p, self.key)
        self.assertFalse(conflict["clean"])
        self.assertIn("code.py", str(conflict["conflicts"]))
        with self.assertRaises(ValueError):
            git_merge.merge(self.p, self.key, confirmed=conflict)
        self.assertEqual(changes.current(self.p), before)
        self.assertEqual((self.root / "code.py").read_bytes(), alt.read_bytes())
        self.assertEqual((self.folder / "code.py").read_bytes(), self.expected["code.py"])

    async def test_real_loopback_snapshot_patch_receipts_and_owner_merge(self):
        p = self.p
        first = await self.exchange()
        self.assertEqual(first["text"], "Change both")
        self.assertTrue(tasks.record(p, self.key)["sent"]["delivered"])
        self.assertFalse((self.folder / "other.txt").exists())
        self.assertNotIn(self.base.encode(), data.git(self.folder, "rev-list", "--all", "--objects"))
        self.assertEqual(data.git(self.folder, "remote"), b"")
        self.change()
        duplicate = await self.exchange()
        self.assertEqual(duplicate["sha256"], first["sha256"])
        self.assertEqual(duplicate["transferred"], 0)
        self.assertEqual(first["transferred"], first["bytes"])
        self.assertEqual((self.folder / "code.py").read_bytes(), self.expected["code.py"])
        result = await self.exchange(False)
        duplicate = await self.exchange(False)
        self.assertEqual(duplicate["sha256"], result["sha256"])
        self.assertEqual(duplicate["transferred"], 0)
        self.assertEqual(tasks.ref_tip(p.root, self.task["branch"]), None)
        self.assertEqual((p.root / "code.py").read_bytes(), b"n = 1\n")
        packet = ex.received(p, self.key)
        self.assertEqual(data.digest(packet), result["sha256"])
        self.assertEqual(packet.count(b"diff --git "), 2)
        self.assertEqual(self.finish(self.key, patch=packet)["origin"], "iroh")
        merge = git_merge.merge(p, self.key)
        git_merge.merge(p, self.key, confirmed=merge)
        for name, value in self.expected.items():
            self.assertEqual((p.root / name).read_bytes(), value)
        self.assertFalse(p.history())
        self.assertFalse(self.worker.history())
        self.assertEqual(data.git(p.root, "rev-list", "--merges", "--count", "HEAD").strip(), b"1")

    async def test_real_archive_larger_than_queue_packet(self):
        p = self.p
        self.cancel(self.key)
        before = b"fixture line for a normal file\n" * 1950
        self.names = [f"note{i}.txt" for i in range(9)]
        for name in self.names:
            (p.root / name).write_bytes(before)
        changes.git(p, "add", *self.names)
        changes.git(p, "commit", "-m", "large independent files")
        p.configure(["task", "answer"], self.names, [], accept_from=["helper"])
        changes.configure(p, "commit", self.names)
        self.task = self.start("more", who="helper")
        self.key = self.task["id"]
        result = await self.exchange()
        self.assertGreater(result["bytes"], data.MAX_WIRE)
        self.assertLessEqual(result["bytes"], git_archive.MAX_ARCHIVE)
        for name in self.names:
            self.assertEqual((self.folder / name).read_bytes(), before)
        self.assertFalse(self.worker.history())
        self.assertFalse(any(before[:1000] in bytes(value) for value, in
                             self.worker.db.execute("SELECT v FROM state WHERE k GLOB 'git-in/*'")))

    async def test_foreign_payload_or_hidden_tar_bytes_cannot_land(self):
        args, recv = self.params(True, {self.p.code: "127.0.0.1:34021", self.worker.code: "127.0.0.1:34022"})
        plan, raw = ex.prepare(*args)
        view, _ = ex.prepare(*recv)
        header = plan["header"]
        for fields in ({"id": "0"*32}, {"from": self.worker.code}, {"to": self.p.code},
                       {"size": True}, {"extra": True}, {"snapshot": "z"*40},
                       {"files": ["code.py", "other.txt"]}, {"text": "password = 'example-value-1234'\n"},
                       {"size": git_archive.MAX_ARCHIVE + 1}, {"format": True}):
            with self.subTest(field=next(iter(fields))), self.assertRaises(ValueError):
                ex.persist(self.worker, view, dict(header, **fields), raw)
        for raw2 in (raw[:-512], raw + b"hidden data", raw.replace(b"code.py", b"../h.py")):
            damaged = dict(header, sha256=data.digest(raw2), size=len(raw2))
            with self.assertRaises(ValueError):
                ex.persist(self.worker, view, damaged, raw2)
        self.assertFalse(self.folder.exists())
        self.assertIsNone(self.worker.get(ex.REMOTE + self.key))

    async def test_replay_does_not_restore_edits_and_cannot_change_patch(self):
        plan, _ = self.simulate()
        self.assertNotIn(str(self.root), str(plan["header"]))
        self.assertNotIn(self.base, str(plan["header"]))
        self.change()
        self.simulate()
        self.assertEqual((self.folder / "code.py").read_bytes(), self.expected["code.py"])
        response, raw = self.simulate(False)
        self.assertEqual(ex.received(self.p, self.key), raw)
        (self.folder / "code.py").write_bytes(b"n = 9\n")
        with self.assertRaisesRegex(ValueError, "другой результат"):
            self.simulate(False)
        self.assertEqual(ex.received(self.p, self.key), raw)
        cache = ex.cache(self.p, "patch", response["header"]["sha256"])
        cache.write_bytes(b"edited")
        with self.assertRaisesRegex(ValueError, "изменилась"):
            ex.received(self.p, self.key)
        self.assertIsNone(tasks.ref_tip(self.root, self.task["branch"]))

    async def test_revocation_disallows_both_directions_before_any_connection(self):
        p, w = self.p, self.worker
        self.simulate()
        self.change()
        routes = {p.code: "127.0.0.1:34021", w.code: "127.0.0.1:34022"}
        send, receive = self.params(False, routes)
        approved = await ex.transfer(*send)
        accepted = await ex.transfer(*receive)
        w.configure(["task", "answer"], [], [], accept_from=["owner"],
                    directions={p.code: ["in.file", "in.task", "out.answer"]})
        p.configure(["task", "answer"], self.names, [], accept_from=["helper"])
        with patch.object(stream, "bind") as bind:
            with self.assertRaises(ValueError):
                await ex.transfer(*send, confirmed=approved)
            with self.assertRaises(ValueError):
                await ex.transfer(*receive, confirmed=accepted)
            bind.assert_not_called()
        w.configure(["task", "answer"], [], [], accept_from=["owner"],
                    directions={p.code: ["in.file", "in.task", "out.answer", "out.file"]})
        with self.assertRaises(ValueError):
            await ex.transfer(*send)
        self.assertFalse(tasks.record(p, self.key).get("received"))

    async def test_recipient_network_and_snapshot_confirmations_are_exact(self):
        p, w = self.p, self.worker
        send, receive = self.params(True, {p.code: "127.0.0.1:34021", w.code: "127.0.0.1:34022"})
        approved = await ex.transfer(*send)
        view = await ex.transfer(*receive)
        with patch.object(stream, "bind") as bind:
            with self.assertRaises(ValueError):
                await ex.transfer(p, send[1], dict(send[2], internet=True, route=None, listen=None),
                                  confirmed=approved)
            with self.assertRaises(ValueError):
                await ex.transfer(w, receive[1], dict(receive[2], files=["code.py"]), confirmed=view)
            with self.assertRaises(ValueError):
                await ex.transfer(w, receive[1], dict(receive[2], destination=w.root / "trial"))
            self.cancel(self.key)
            with self.assertRaises(ValueError):
                await ex.transfer(*send, confirmed=approved)
            bind.assert_not_called()
        full = self.start("full", who="helper", full_history=True)
        with self.assertRaisesRegex(ValueError, "ограниченный"):
            await ex.transfer(p, "git-send", dict(send[2], id=full["id"]))

    async def test_changed_roles_and_file_limits_precede_archive_or_patch_reads(self):
        p, w = self.p, self.worker
        send, receive = self.params(True, {p.code: "127.0.0.1:34021", w.code: "127.0.0.1:34022"})
        w.configure(["task", "answer"], [], [], accept_from=[])
        with self.assertRaisesRegex(ValueError, "приём"):
            await ex.transfer(*receive)
        p.configure(["task", "answer"], self.names, [], peers=[])
        with patch.object(git_archive, "make") as archive:
            with self.assertRaises(ValueError):
                await ex.transfer(*send)
            archive.assert_not_called()

    async def test_reply_interrupted_after_storage_then_ack_only(self):
        await self.exchange()
        self.change()
        with patch.object(stream, "acknowledge", side_effect=ConnectionError("lost ack")):
            with self.assertRaisesRegex(ConnectionError, "lost ack"):
                await self.exchange(False)
        self.assertIn(b"diff --git ", ex.received(self.p, self.key))
        self.assertFalse(ex.incoming(self.worker, self.key)["sent"]["delivered"])
        retried = await self.exchange(False)
        self.assertEqual(retried["transferred"], 0)
        self.assertTrue(ex.incoming(self.worker, self.key)["sent"]["delivered"])
        self.assertIsNone(tasks.ref_tip(self.root, self.task["branch"]))

    async def test_close_only_incoming_snapshot_and_preserve_local_edits(self):
        w = self.worker
        self.simulate()
        self.change()
        self.assertEqual(ex.incoming(w)[0]["id"], self.key)
        review = ex.close(w, self.key)
        ex.close(w, self.key, confirmed=review)
        self.assertTrue(ex.incoming(w)[0]["closed"])
        for way in (True, False):
            with self.assertRaisesRegex(ValueError, "закрыл"):
                self.simulate(way)
        self.assertEqual((self.folder / "code.py").read_bytes(), self.expected["code.py"])
        self.assertEqual(tasks.record(self.p, self.key)["state"], "working")

    async def test_revocation_between_chunks_prevents_next_write(self):
        send, _ = self.params(True, {self.p.code: "127.0.0.1:34021", self.worker.code: "127.0.0.1:34022"})
        plan, raw = ex.prepare(*send)
        intent = ex.intent(self.p, plan)
        conn = MagicMock()
        channel = MagicMock()
        conn.open_bi = AsyncMock(return_value=channel)
        writer = channel.send.return_value

        async def revoke(_body):
            self.p.configure([], [], [], peers=[])

        writer.write_all = AsyncMock(side_effect=revoke)
        writer.finish = AsyncMock()
        replies = [stream.READY + stream.receipt(value) for value in (intent, plan["header"])]
        with patch.object(stream.sync, "exchange", side_effect=replies), patch.object(stream, "CHUNK", 512):
            with self.assertRaises(ValueError):
                await stream.send(conn, intent, plan["header"], raw, lambda: ex.guard(self.p, plan))
        writer.write_all.assert_awaited_once_with(raw[:512])
        writer.finish.assert_not_awaited()

    async def test_short_stream_is_rejected_before_publication(self):
        args, recv = self.params(True, {self.p.code: "127.0.0.1:34021", self.worker.code: "127.0.0.1:34022"})
        plan, raw = ex.prepare(*args)
        target, _ = ex.prepare(*recv)
        intent = ex.intent(self.p, plan)
        first, second, body = MagicMock(), MagicMock(), MagicMock()
        first.recv.return_value.read_to_end = AsyncMock(return_value=ex.encode(intent))
        second.recv.return_value.read_to_end = AsyncMock(return_value=ex.encode(plan["header"]))
        body.recv.return_value.read = AsyncMock(side_effect=[raw[:-1], b""])
        conn = MagicMock()
        conn.accept_bi = AsyncMock(side_effect=[first, second, body])
        write = AsyncMock()
        with patch.object(stream.sync, "write", AsyncMock()):
            with self.assertRaisesRegex(ValueError, "неполная"):
                await stream.receive(conn, intent, lambda h: ex.validate(self.worker, target, h), write,
                                     lambda: ex.guard(self.worker, target))
        write.assert_not_awaited()
        body.send.assert_not_called()
        self.assertFalse(self.folder.exists())
