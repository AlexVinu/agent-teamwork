"""Verify two ways to join a project without exporting invitations from either process."""

import asyncio

import iroh

from codex_pair import governance, project_connection as net, project_join as join
from codex_pair import project_roster as roster, synchronization as sync
from codex_pair.files import check
from codex_pair.link import address
from codex_pair.membership import encode
from codex_pair.store import Project


class Trial:
    """The public exchange pins a disposable courier on each machine, never a link."""

    def __init__(self, run):
        self.run = run
        self.owner = run.role == "owner"
        self.key = iroh.SecretKey.generate()
        self.id = governance.public(self.key)
        self.project_id = run.project.doc["project"]["id"] if self.owner else None
        self.other = None
        self.manual = 0

    async def rendezvous(self, publish, local):
        run = self.run
        run.stage = "project_rendezvous"
        record = {"key": self.id}
        if self.owner:
            record["project"] = self.project_id
        if not run.internet:
            record.update(control=local, listen=run.here)
        publish(run.exchange / (run.role + ".json"), record)
        peer = "worker" if self.owner else "owner"
        path = run.exchange / (peer + ".json")
        await run.wait("project_rendezvous", path.exists)
        check(path.is_file() and not path.is_symlink() and path.stat().st_size <= 512,
              "Invalid rendezvous file")
        data = sync.decode(path.read_bytes())
        key = data.pop("key")
        check(governance.identifier(key) and key != self.id, "Unexpected endpoint")
        if not self.owner:
            self.project_id = data.pop("project")
            check(governance.identifier(self.project_id), "Invalid project ID")
        self.control = self.remote = None
        if not run.internet:
            self.control = address(data.pop("control"))
            self.remote = address(data.pop("listen"))
            check(all(x.startswith("127.0.0.1:") for x in (self.control, self.remote)), "Local only")
        check(not data, "Unexpected public fields")
        return key

    async def deliver(self, service, peer, tag, link):
        """Use a separate authenticated connection instead of a public invitation artifact."""
        while incoming := await service.accept_next():
            conn = None
            try:
                async with asyncio.timeout(15):
                    conn = await (await incoming.accept()).connect()
                    if conn.alpn() != net.ALPN or conn.remote_id().to_bytes().hex() != peer:
                        continue
                    stream = await conn.accept_bi()
                    if await stream.recv().read_to_end(32) != tag:
                        continue
                    await sync.write(stream, link.encode("ascii"), final=True)
                    return
            except (TimeoutError, iroh.IrohError):
                continue
            finally:
                if conn:
                    conn.close(0, b"done")
        raise ValueError("Closed rendezvous")

    async def invite(self, service, peer, name, automatic):
        p = self.run.project
        grant = join.configure(p, name, role="Tester", areas=["qa" if not automatic else "art"],
                               automatic=automatic, minutes=5)
        shown = asyncio.get_running_loop().create_future()

        async def approve(item):
            check(not automatic and item["offer"]["member"] == grant["member"]
                  and item["application"]["code"] not in p.team, "Wrong application")
            self.manual += 1
            return True

        async with asyncio.TaskGroup() as group:
            task = group.create_task(net.host(
                p, grant, lambda value, _end: shown.set_result(value), approve,
                internet=self.run.internet, listen=self.run.here,
            ))
            link = await shown
            project, _channel, secret = net.parse(link)
            check(project == self.project_id and secret.encode() not in encode(p.get(join.PENDING)),
                  "Invalid invitation")
            await self.deliver(service, peer, name.encode(), link)
        check(task.result() == "joined" and not p.get(join.PENDING), "Missing acknowledgement")
        check(not p.allowed(p.resolve(name)), "Enrollment granted permission")

    async def enter(self, service, peer, name, automatic):
        run = self.run
        conn = await net.connect(service, peer, self.control, internet=run.internet)
        try:
            link = (await sync.exchange(conn, name.encode())).decode("ascii")
        finally:
            conn.close(0, b"done")
        check(net.parse(link)[0] == self.project_id, "Wrong project")
        p = run.project
        if automatic:
            work = run.folder / "other-work"
            work.mkdir()
            self.other = p = Project(work, run.folder / "other-state")
            await p.create()
        options = dict(internet=run.internet, listen=run.here, remote=self.remote)
        view = await net.preview(p, link, expected_id=self.project_id, **options)
        offer = view["offer"]
        check(not p.doc and offer["project"]["id"] == self.project_id
              and offer["member"]["name"] == name and offer["automatic"] is automatic
              and offer["project"]["visibility"] == roster.LISTED, "Preview changed")
        waiting = asyncio.Event()
        result = await net.enroll(p, link, view, waiting.set, **options)
        check(result == "joined" and waiting.is_set() == (not automatic), "Wrong admission mode")
        self.manual += int(waiting.is_set())
        check(set(p.team) == {p.code, p.doc["owner"]} and not p.allowed(p.doc["owner"]),
              "Unexpected contact or permission")
        if automatic:
            check(p.doc["directory"] == [{"name": "beta", "role": "Tester"}]
                  and run.project.code.encode() not in encode(p.doc), "First contact disclosed")
            check(p.doc["owner"] == run.project.doc["owner"] and p.code != run.project.code,
                  "Wrong project or identity")
        else:
            check(not p.doc["directory"] and p.doc["revision"] == 2, "Unexpected initial membership")

    async def connect(self, publish, loopback):
        run = self.run
        local = None if run.internet else loopback()
        while local is not None and local == run.here:
            local = loopback()
        try:
            async with net.endpoint(self.key, internet=run.internet, listen=local) as service:
                peer = await self.rendezvous(publish, local)
                for name, automatic in (("beta", False), ("gamma", True)):
                    run.stage = "automatic" if automatic else "manual"
                    operation = self.invite if self.owner else self.enter
                    await operation(service, peer, name, automatic)
            check(self.manual == 1, "Manual confirmation missing")
            if self.owner:
                check(len(run.project.team) == 3, "Missing a member")
            else:
                check(run.project.doc["revision"] == 2, "Offline revision changed")
            if not run.internet:
                contact = run.project.resolve("beta" if self.owner else "alpha")
                run.routes[contact] = self.remote
        finally:
            if self.other and self.other.db:
                self.other.db.close()

    def verify(self):
        p = self.run.project
        check(p.doc["project"]["id"] == self.project_id and p.doc["revision"] == 3,
              "Directory was not updated")
        if not self.owner:
            check(set(p.team) == {p.code, p.doc["owner"]}
                  and p.doc["directory"] == [{"name": "gamma", "role": "Tester"}]
                  and self.other.code.encode() not in encode(p.doc), "Second contact disclosed")
        return {"manual": self.manual, "automatic": 1, "revision": p.doc["revision"],
                "visibility": "listed", "contacts": len(p.team) - 1}
