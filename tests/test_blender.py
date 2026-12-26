"""Synthetic Blender data and authenticated transport. CI does not need Blender."""

import asyncio
import hashlib
import json
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from codex_pair import account, blender_assets as assets, blender_process, blender_spec, submission, tools
from codex_pair import blender_git, blender_panel, consent, contact_access, git_stream, reassignment, screens
from codex_pair import git_bundle, git_data as git, git_exchange
from codex_pair.link import Link
from codex_pair.store import Project
from test_network_processes import addresses
from test_project_join import Fixture

BOX = dict(shape="box", at=[0, 0, 1], size=[1, 2, 1], color="#123ABC", bevel=0.1)
SCENE = json.dumps({"parts": [BOX]})


def binary(extra=None):
    """Framing fixture only, deliberately not a parsable Blender project."""
    doc = dict(asset={"version": "2.0"}, buffers=[{"byteLength": 4}], meshes=[{}])
    doc.update(extra or {})
    info = json.dumps(doc).encode()
    info += b" " * (-len(info) % 4)
    header = struct.pack("<4sIII4s", b"glTF", 2, len(info) + 32, len(info), b"JSON")
    return b"BLENDER-v403" + bytes(600000), header + info + struct.pack("<I4sI", 4, b"BIN\0", 0)


async def solve(task):
    submission.before_send()
    return SCENE


class Geometry(unittest.TestCase):
    def test_strict_data_only_shape_language(self):
        triangle = {"shape": "mesh", "at": [0, 0, 0], "color": "#ffffff",
                    "vertices": [[0, 0, 0], [1, 0, 0], [0, 1, 0]], "faces": [[0, 1, 2]]}
        shapes = [BOX, triangle, *(dict(shape=kind, size=[1, 1, 1], at=[0, 1, 1],
                                       color="#FFFf00", rotate=[0, 0, 30], metallic=0.1, sides=12)
                                   for kind in ("sphere", "cone", "torus", "cylinder"))]
        request = {"parts": shapes}
        self.assertEqual(json.loads(blender_spec.parse(json.dumps(request))), request)
        for part in (dict(BOX, filename="file"), dict(BOX, shape="script"), dict(BOX, script="run()"),
                     dict(BOX, at=[0, False, 0]), dict(BOX, size=[0, 1, 2]), dict(BOX, bevel=1),
                     dict(BOX, at=[float("nan"), 0, 0]), dict(BOX, metallic=float("inf")),
                     dict(BOX, rotate=[0, 0, 1e10]), dict(BOX, color="material"),
                     dict(shapes[-1], sides=300), dict(shapes[-1], sides=True),
                     dict(triangle, faces=[[0, 1, -1]]), dict(triangle, faces=[[0, 0, 1]]),
                     dict(triangle, faces=[[0, 1, True]]), dict(triangle, faces=[[1, 2, 3]]),
                     dict(triangle, vertices=[[0, 0, 0], [0, 0, 1], [0, 0, 2]])):
            with self.subTest(part=part), self.assertRaises(ValueError):
                blender_spec.parse(json.dumps({"parts": [part]}))
        for raw in ('{"parts":[]}', '{"parts":[],' + SCENE[1:], "prefix\n" + SCENE,
                    "[" * 5000, json.dumps({"parts": [BOX] * 97}), "a" * 16001):
            with self.assertRaises(ValueError):
                blender_spec.parse(raw)

    def test_environment_and_fixed_program_never_contain_prompt_or_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp).resolve()
            app = path / "Blender.app/Contents/MacOS/Blender"
            app.parent.mkdir(parents=True)
            app.write_text("fixture")
            with patch.dict(os.environ, {"OPENAI_API_KEY": "test", "PYTHONPATH": "fixture",
                                         "BLENDER_USER_SCRIPTS": "other", "CODEX_HOME": "unsafe"}):
                env = blender_process.environment(path)
            for name in ("OPENAI_API_KEY", "PYTHONPATH", "CODEX_HOME", "BLENDER_USER_SCRIPTS"):
                self.assertNotIn(name, env)
            self.assertEqual(env["HOME"], str(path))
            args = blender_process.command(app, path)
            for option in ("--factory-startup", "--offline-mode", "--background", "--disable-autoexec"):
                self.assertIn(option, args)
            self.assertNotIn("--python-expr", args)
            self.assertEqual(args[-2:], ["--python", str(path / "build.py")])
            with patch.object(blender_process, "executable", return_value=app):
                with self.assertRaises(ValueError):
                    blender_process.Program.select(str(app), path)
                approved = blender_process.Program.select(str(app), path / "other")
                approved.verify()
                app.write_text("replaced-program")
                with self.assertRaises(ValueError):
                    approved.verify()

    def test_no_external_resources_and_no_truncated_or_oversize_binary(self):
        blend, glb = binary()

        def verify(pair):
            return blender_git.validate_files(*pair)

        self.assertEqual(verify((blend, glb)), (blend, glb))
        for bad in ((b"foreign" + blend, glb), (blend, glb[:-1]), (blend, glb + b"x"),
                    binary(dict(buffers=[dict(byteLength=4, uri="file")])),
                    binary(dict(images=[{"uri": "example"}])), binary(dict(meshes=[])),
                    binary(dict(asset={"version": "1.0"}))):
            with self.assertRaises(ValueError):
                verify(bad)
        for bad in (False, 0, -1, 2**40):
            with self.assertRaises(ValueError):
                assets.envelope(dict(blend=bad, glb=128, sha256="0" * 64, commit="0" * 40, size=1))
        with self.assertRaises(ValueError):
            verify((blend + bytes(blender_process.LIMIT), glb))


    def test_git_bundle_accepts_only_two_blobs_and_the_exact_root_commit(self):
        task = "a" * 32
        bundle = blender_git.create(task, binary())
        header = bundle.metadata()
        self.assertEqual(blender_git.verify(task, header, bundle.raw), bundle)
        with tempfile.TemporaryDirectory() as work, self.assertRaises(ValueError):
            git_bundle.fetch(Path(work), bundle.raw, bundle.commit, None)
        for key, info, raw in (
            (task, header, bundle.raw[:-1]),
            (task, dict(header, commit="0" * 40), bundle.raw),
            (task, dict(header, glb=header["glb"] + 1), bundle.raw),
            ("b" * 32, header, bundle.raw),
            (task, dict(header, extra=True), bundle.raw),
            (task, dict(header, size=True), bundle.raw),
            (task, dict(header, size=1, sha256=git.digest(b"x")), b"x"),
        ):
            with self.assertRaises(ValueError):
                blender_git.verify(key, info, raw)
        for case in ("name", "extra", "mode", "parent", "metadata", "link"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as work:
                root = Path(work)
                files = {name: ("100644", body) for name, body in zip(blender_git.NAMES, binary())}
                if case == "name":
                    files["another.blend"] = files.pop("model.blend")
                if case == "extra":
                    files["extra"] = files["model.glb"]
                if case == "mode":
                    files["model.blend"] = ("100755", files["model.blend"][1])
                title = blender_git.subject(task)
                tip = git.seed(root, files, message=title if case != "metadata" else "Other message")
                if case == "parent":
                    tip = git.oid(git.git(root, "commit-tree", tip + "^{tree}", "-p", tip, "-m", title,
                                          date=git.SNAPSHOT_TIME))
                if case == "link":
                    listing = git.git(root, "ls-tree", "-z", tip).replace(b"100644 ", b"120000 ", 1)
                    tree = git.oid(git.git(root, "mktree", "-z", data=listing))
                    tip = git.oid(git.git(root, "commit-tree", tree, "-m", title, date=git.SNAPSHOT_TIME))
                raw = git_bundle.create(root, tip)
                info = dict(header, size=len(raw), sha256=git.digest(raw), commit=tip)
                with self.assertRaises(ValueError):
                    blender_git.verify(task, info, raw)


class Models(Fixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.a = await self.new("a", "heads")
        self.b = await self.new("b")
        self.enroll(self.a, self.b, "artist", areas=["art"], automatic=True)
        self.a.configure(["task", "answer"], [], [], accept_from=["artist"],
                         directions={self.b.code: ["out.task", "in.answer", "in.file"]})
        self.b.configure(["task", "answer"], [], ["lead"], daily=3, repeats=1,
                         directions={self.a.code: ["in.task", "out.answer", "out.file"]})

    async def ask(self):
        return (await tools.action(self.a, "blender", dict(to="artist", text="Lantern", area="art")))["id"]

    async def worker(self, program=None):
        link = Link(self.b, 1, blender=("lead", "local"))
        if program is None:
            program = Mock(build=AsyncMock(return_value=binary()))
        with patch.object(blender_process.Program, "select", return_value=program):
            await link.check_generation()
        return link

    async def send(self):
        a, b = self.a, self.b
        source, destination = await self.links(a, b)
        await source.deliver(b.code, self.queued(a, b))
        task = await self.ask()
        await source.deliver(b.code, task)
        self.assertIn("blender", b.visible(b.read(task)))
        return destination, task

    async def produce(self, task, program=None):
        actor = await self.worker(program)
        with patch.object(account, "solve", side_effect=solve) as stub:
            self.assertTrue(actor.permitted(self.b.read(task)))
            await asyncio.wait_for(actor.worker(), 100)
            stub.assert_awaited_once()
        self.assertIsNone(actor.model_error)
        return self.b.db.execute("SELECT id FROM q WHERE parent=?", (task,)).fetchone()[0]

    async def exercise(self, program=None):
        a, b = self.a, self.b
        link, task = await self.send()
        self.assertFalse(Link(b, 5).permitted(b.read(task)))
        self.assertFalse(a.policy["files"] or b.policy["files"])
        answer = await self.produce(task, program)
        out = assets.contents(b, b.read(answer))
        self.assertTrue(out.startswith(b"# v3 git bundle\n"))
        tip = b.read(answer)["blender"]["commit"]
        self.assertEqual(len(list(b.state.glob("git-*.model.bundle"))), 1)
        await link.deliver(a.code, answer)
        self.assertEqual(b.db.execute("SELECT count(*) FROM models").fetchone()[0], 0)
        self.assertFalse(list(b.state.glob("git-*.model.bundle")))
        record = await tools.action(a, "wait", {"id": task, "seconds": 1})
        self.assertEqual(record["id"], answer)
        self.assertEqual(record["blender"]["sha256"], hashlib.sha256(out).hexdigest())
        self.assertEqual(record["blender"]["commit"], tip)
        self.assertEqual(assets.inbox(a)[0]["commit"], tip)
        self.assertLess(len(tools.mcp_output(a, "wait", record)), 1500)
        self.assertFalse(list(a.root.iterdir()) or list(b.root.iterdir()))
        destination = self.home / "Model"
        assets.export(a, task, destination)
        self.assertEqual({f.name for f in destination.iterdir()}, set(blender_git.NAMES))
        checkout = self.home / "Git copy"
        assets.export(a, answer, checkout, repository=True)
        self.assertEqual(git.oid(git.git(checkout, "rev-parse", "HEAD")), tip)
        self.assertEqual(git.git(checkout, "status", "--porcelain"), b"")
        self.assertEqual(git.git(checkout, "remote"), b"")
        for name in blender_git.NAMES:
            data = git.git(checkout, "show", "HEAD:" + name, limit=blender_process.LIMIT)
            self.assertEqual((destination / name).read_bytes(), data)
            self.assertEqual((checkout / name).read_bytes(), data)
        if not program:
            self.assertEqual(tuple((destination / name).read_bytes() for name in blender_git.NAMES), binary())
        with self.assertRaises(ValueError):
            assets.export(a, answer, destination)
        return destination

    async def test_real_transport_sends_only_matching_binary_to_requester(self):
        await self.exercise()

    async def test_text_cannot_launch_blender_and_model_cannot_be_reassigned_or_delegated(self):
        a, b = self.a, self.b
        lead, _ = await self.links(a, b)
        await lead.deliver(b.code, self.queued(a, b))
        fake = a.send("task", blender_spec.REQUEST + " " + SCENE, to="artist", area="art")[0]["id"]
        await lead.deliver(b.code, fake)
        worker = await self.worker()
        self.assertFalse(worker.permitted(b.read(fake)))
        self.assertTrue(Link(b, 1).permitted(b.read(fake)))
        task = await self.ask()
        await lead.deliver(b.code, task)
        current = b.read(task)
        self.assertTrue(worker.permitted(current))
        for field in ("file", "source", "outcome", "group"):
            self.assertFalse(worker.permitted(dict(current, **{field: {}})))
        with self.assertRaises(ValueError):
            b.delegation_trail(task)
        with self.assertRaises(ValueError):
            reassignment.plan(a, task, "artist")
        with self.assertRaises(ValueError):
            assets.request(b, "lead", "Lantern", "art")

    async def test_invalid_provider_data_never_starts_a_program(self):
        _, task = await self.send()
        worker = await self.worker(blender_process.Program(self.home, blender_process.marker(self.home)))

        async def invalid(item):
            submission.before_send()
            return '{"parts":[],"command":"run"}'

        with patch.object(account, "solve", side_effect=invalid), patch.object(blender_process.cli_process, "child") as run:
            await asyncio.wait_for(worker.worker(), 10)
            run.assert_not_called()
        self.assertEqual(self.b.db.execute("SELECT status FROM q WHERE id=?", (task,)).fetchone(), ("failed",))
        self.assertFalse(self.b.db.execute("SELECT 1 FROM models").fetchone())

    async def test_stop_during_blender_cancels_the_program_and_prevents_delivery(self):
        _, task = await self.send()
        started, stopped = asyncio.Event(), asyncio.Event()

        async def build(*args, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        worker = await self.worker(Mock(build=AsyncMock(side_effect=build)))
        with patch.object(account, "solve", side_effect=solve):
            run = asyncio.create_task(worker.worker())
            await asyncio.wait_for(started.wait(), 10)
            self.b.stop_auto()
            await asyncio.wait_for(run, 10)
        self.assertTrue(stopped.is_set())
        self.assertEqual(self.b.db.execute("SELECT status FROM q WHERE id=?", (task,)).fetchone(), ("interrupted",))
        self.assertFalse(self.b.db.execute("SELECT 1 FROM q WHERE parent=?", (task,)).fetchone())

    async def test_lost_receipt_then_discard_and_retry_does_not_restore_data(self):
        a, b = self.a, self.b
        link, task = await self.send()
        key = await self.produce(task)
        with patch.object(git_stream, "acknowledge", side_effect=OSError("lost")), \
                self.assertRaises((ValueError, RuntimeError, git_stream.iroh.IrohError, OSError)):
            await link.deliver(a.code, key)
        self.assertEqual(len(assets.inbox(a)), 1)
        self.assertTrue(assets.contents(b, b.read(key)))
        assets.discard(a, task)
        await link.deliver(a.code, key)
        self.assertEqual(assets.inbox(a), [])
        self.assertEqual(a.db.execute("SELECT count(*) FROM q WHERE parent=?", (task,)).fetchone(), (1,))
        self.assertEqual(b.db.execute("SELECT status FROM q WHERE id=?", (key,)).fetchone(), ("delivered",))
        for project in (a, b):
            self.assertFalse(list(project.state.glob("git-*.model.bundle")))

    async def test_no_ack_or_receipt_for_missing_or_corrupt_payload_and_stop_clears_outbox(self):
        a, b = self.a, self.b
        _, task = await self.send()
        key = await self.produce(task)
        packet = b.read(key)
        with self.assertRaises(ValueError):
            a.receive(b.code, packet)
        with self.assertRaises(ValueError):
            a.receive(b.code, packet, model=b"invalid")
        with patch.object(assets, "CAPACITY", 0), self.assertRaises(OSError):
            assets.preflight(a, b.code, packet, a.doc)
        self.assertFalse(a.db.execute("SELECT 1 FROM q WHERE parent=?", (task,)).fetchone())
        bundle = blender_git.verify(task, packet["blender"], assets.contents(b, packet))
        with patch.object(git_exchange, "retain", side_effect=OSError("no space")), self.assertRaises(OSError):
            a.receive(b.code, packet, model=bundle)
        self.assertFalse(a.db.execute("SELECT 1 FROM models").fetchone())
        self.assertFalse(a.db.execute("SELECT 1 FROM q WHERE parent=?", (task,)).fetchone())
        b.stop_auto()
        self.assertFalse(list(b.state.glob("git-*.model.bundle")))
        with self.assertRaises(ValueError):
            assets.contents(b, packet)

    async def test_untrusted_context_still_needs_local_review_from_the_lead(self):
        a = self.a
        with a.transaction():
            a.save(consent.EXPOSURE, {"items": [], "overflow": True})
        result = await consent.submit(a, "blender", dict(to="artist", text="Lantern", area="art"))
        self.assertEqual(result["status"], "needs_confirmation")
        self.assertFalse(a.db.execute("SELECT 1 FROM q WHERE kind='task'").fetchone())

    async def test_local_hub_uses_same_git_bundle_and_retries_after_inbox_full(self):
        from codex_pair.local import LocalHub, LocalLink

        a, b = self.a, self.b
        hub = LocalHub()
        lead, artist = LocalLink(a, 0, hub), LocalLink(b, 0, hub)
        for link in (lead, artist):
            await link.start()
            self.addAsyncCleanup(link.close)
        await lead.deliver(b.code, self.queued(a, b))
        with patch.object(assets.shutil, "which", return_value=None), self.assertRaises(ValueError):
            await self.ask()
        task = await self.ask()
        await lead.deliver(b.code, task)
        key = await self.produce(task)
        out = assets.contents(b, b.read(key))
        with patch.object(assets, "CAPACITY", 0), self.assertRaises(OSError):
            await artist.deliver(a.code, key)
        self.assertEqual(assets.contents(b, b.read(key)), out)
        await artist.deliver(a.code, key)
        self.assertEqual(assets.contents(a, a.read(key)), out)
        self.assertFalse(list(b.state.glob("git-*.model.bundle")))


class Autonomous(Fixture, unittest.IsolatedAsyncioTestCase):
    async def run_project(self, answer, *, program=None):
        from codex_pair import agents, mcp_server
        from test_mcp import Client

        self.enterContext(patch.object(agents, "login", AsyncMock(return_value="local")))
        agent = await agents.Agent.connect("codex", self.home / "service")
        self.enterContext(patch.object(agents.Agent, "connect", AsyncMock(return_value=agent)))
        root = self.home / "head"
        root.mkdir()
        a = Project(root, agent=agent)
        await a.create("lead", project_title="Workshop", visibility="heads")
        self.addCleanup(a.db.close)
        b = await self.new("artist")
        self.enroll(a, b, "artist", areas=["art"], automatic=True)
        for participant, other, mode, daily in ((b, a, "build", 1), (a, b, "assign", None)):
            state = screens.snapshot(participant)
            fields = blender_panel.grant(state, other.code, mode, daily)
            view = contact_access.preview(participant, **fields)
            self.assertFalse(participant.allowed(other.code))
            contact_access.apply(participant, view, **fields)
            self.assertIn(other.code, blender_panel.choices(screens.snapshot(participant), mode, ready=True).values())
        if not program:
            program = "fixture"
            self.enterContext(patch.object(blender_process.Program, "select",
                                           return_value=Mock(build=AsyncMock(return_value=binary()))))

        async def provider(task):
            if not callable(answer):
                submission.before_send()
            prompt = account.prompt_for(task)
            self.assertIn("lantern", prompt)
            self.assertIn("parts", prompt)
            for value in (a.code, b.code, str(self.home), str(program)):
                self.assertNotIn(value, prompt)
            return await answer(prompt) if callable(answer) else answer

        provider_call = self.enterContext(patch.object(account, "solve", side_effect=provider))
        routes = addresses([a, b])
        lead = Link(a)
        artist = Link(b, 1, blender=("lead", str(program)), report_stops=True)
        for link in (lead, artist):
            await link.start(listen=routes[link.p.code], routes=routes)
            self.addAsyncCleanup(link.close)
        jobs = [asyncio.create_task(fn()) for fn in
                (lead.listen, artist.listen, lead.outgoing, artist.outgoing, artist.worker)]
        try:
            async with Client(mcp_server.create_server(root)) as client:
                request = await client.call_tool("pair_blender", dict(to="artist", text="A brass lantern", area="art"))
                task = json.loads(request.content[0].text)["id"]
                result = await client.call_tool("pair_wait", dict(id=task, seconds=90))
                packet = json.loads(result.content[0].text)
                self.assertEqual(packet.get("parent"), task, str(packet.get("status")))
                self.assertIn("blender", packet)
                self.assertLess(len(result.content[0].text), 1500)
                self.assertEqual(b.auto_usage()["used"], 1)
                provider_call.assert_awaited_once()
                async with asyncio.timeout(10):
                    while b.db.execute("SELECT 1 FROM models").fetchone():
                        await asyncio.sleep(.05)
                self.assertFalse(list(root.iterdir()) or list(b.root.iterdir()))
                saved = self.home / "Result"
                assets.export(a, task, saved, repository=True)
                self.assertEqual(git.oid(git.git(saved, "rev-parse", "HEAD")), packet["blender"]["commit"])
                self.assertEqual(git.git(saved, "status", "--porcelain"), b"")
                self.assertEqual(git.git(saved, "rev-list", "--count", "HEAD").strip(), b"1")
                return saved
        finally:
            for job in jobs:
                job.cancel()
            for error in await asyncio.gather(*jobs, return_exceptions=True):
                if isinstance(error, BaseException) and not isinstance(error, asyncio.CancelledError):
                    raise error

    async def test_mcp_to_automatic_worker_and_back_without_prompting_the_artist(self):
        await self.run_project(SCENE)
