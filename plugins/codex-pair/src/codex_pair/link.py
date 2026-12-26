"""One authenticated iroh endpoint per project, with durable delivery acknowledgements."""

import asyncio
import ipaddress
import json
import sqlite3
import time
from contextlib import nullcontext

import iroh

from . import (
    account,
    blender_assets,
    blender_git,
    gemini,
    maintenance,
    permissions,
    project_removal,
    quarantine,
    submission,
    synchronization,
)
from .agents import DESKTOP_CLIENTS
from .diagnostics import Routes
from .files import MAX_WIRE, check
from .inference import LowMemory
from .native import check_database, status_io, worker_lock

PING = b'{"kind":"presence"}'
PONG = b"available"
SLOT = b"available:slot"
ALPN = b"codex-teamwork/3"


def route(conn):
    path = next((p for p in conn.paths() if p.is_selected), None)
    if path and path.is_ip:
        return "direct"
    return "relay" if path and path.is_relay else "unknown"


def address(value):
    host, _, port = value.rpartition(":")
    host = ipaddress.ip_address(host.strip("[]"))
    check(
        not host.is_multicast
        and not host.is_unspecified
        and 1024 <= int(port) <= 65535,
        "Укажите unicast IP и порт 1024–65535.",
    )
    return f"[{host}]:{int(port)}" if host.version == 6 else f"{host}:{int(port)}"


class Link:
    def __init__(self, project, auto=0, *, share_slot=False, gemini_text=False,
                 report_stops=False, epoch=None, blender=None):
        check(not report_stops or auto > 0, "Для уведомлений нужны автоответы")
        self.reports = 50 if report_stops is True else 0
        self.epoch = epoch
        if auto and self.epoch is None and project.db is not None:
            self.epoch = project.grant_epoch()
        self.gemini_text = gemini_text is True
        self.share_slot = share_slot
        self.p = project
        self.blender = blender
        self.artist = self.head = None
        self.left = auto
        self.auto = bool(auto)
        self.generating = False
        self.endpoint = None
        self.reconnecting = False
        self.closing = False
        self.remote = None
        self.active = set()
        self.network = None
        self.mixed = False
        self.last = "waiting"
        self.delivery = Routes()
        self.error = None
        self.model_error = None
        self.contacts = {}
        self.presence = False
        self.guard = asyncio.Lock()

    async def verify(self):
        async with self.guard:
            await self.p.verify()

    async def check_generation(self):
        check(not self.p.get(project_removal.RECEIPT), project_removal.ENDED)
        check(not self.left or self.p.provider not in DESKTOP_CLIENTS, "Доступен только ручной ответ")
        check(not self.left or not self.p.paused(), quarantine.PAUSED)
        if self.left and self.epoch is None:
            self.epoch = self.p.grant_epoch()
        if self.epoch is not None:
            check(self.epoch == self.p.grant_epoch(), "Права изменились. Проверьте запуск заново")
        if self.blender is not None:
            self.head, self.artist = blender_assets.select(self.p, self.left, *self.blender)
        if self.left and self.p.provider == "codex" and self.p.agent:
            from . import codex_profile

            await codex_profile.preflight(self.p.agent)
        if self.left and self.p.provider == "claude" and self.p.agent:
            from .agents import claude_preflight

            await claude_preflight()
        if self.left and self.p.provider == "gemini":
            check(self.gemini_text, "Подтвердите передачу текста в Gemini CLI")
            check(self.p.policy.get("daily") is not None, "Задайте суточный лимит для автоответов")
            await gemini.preflight()

    async def start(self, *, internet=False, listen=None, routes=None, presence=False):
        check(self.p.provider not in DESKTOP_CLIENTS, "Профиль чата работает только локально")
        await self.verify()
        await self.check_generation()
        check(self.p.code in self.p.team, "Нужно приглашение")
        maintenance.ready()
        self.network = "internet" if internet else "direct"
        self.presence = presence
        self.routes = routes or {}
        opts = {"secret_key": self.p.key.to_bytes(), "alpns": [ALPN]}
        if internet:
            opts.update(preset=iroh.preset_n0())
        else:
            opts.update(
                preset=iroh.preset_minimal(),
                bind_addr=address(listen),
                relay_mode=iroh.RelayMode.disabled(),
            )
        self.options = opts
        self.lock = self.p.connection_lock()
        self.closing = False
        try:
            self.endpoint = await self.bind()
            synchronization.reconnect(self.p)
        except BaseException:
            try:
                if self.endpoint:
                    await self.endpoint.close()
                    self.endpoint = None
            finally:
                self.lock.close()
            raise

    async def bind(self):
        return await iroh.Endpoint.bind(iroh.EndpointOptions(**self.options))

    def network_peer(self, peer):
        return True

    async def accept(self, incoming):
        endpoint = self.endpoint
        conn = None
        try:
            async with asyncio.timeout(90):
                conn = await (await incoming.accept()).connect()
                peer = conn.remote_id().to_bytes().hex()
                check(
                    conn.alpn() == ALPN and peer != self.p.code,
                    "Неизвестный участник",
                )
                check(self.network_peer(peer) and not self.p.isolated(peer), "Нет доступа")
                if peer not in self.p.team:
                    check(project_removal.recognized(self.p, peer), "Нет доступа")
                    await self.verify()
                    await synchronization.removal_reply(self, conn, peer)
                    return
                await self.verify()
                purpose, agreement = await synchronization.incoming(self, conn, peer)
                if purpose == "hold":
                    self.contacts.clear()
                    return
                stream = await conn.accept_bi()
                raw = await stream.recv().read_to_end(MAX_WIRE)
                if not self.network_peer(peer) or (raw == PING and not self.can_probe(peer)):
                    return
                if agreement != self.p.doc:
                    return
                await self.verify()
                try:
                    if raw == PING:
                        check(purpose == "probe", "Неверная цель")
                        check(self.can_probe(peer), "Нет доступа")
                        ack = SLOT if self.offers_slot(peer) else PONG
                    else:
                        d = synchronization.decode(raw)
                        check(isinstance(d, dict) and purpose == ("roster" if d["kind"] == "roster" else "data"),
                              "Неверная цель")
                        check(self.network_peer(peer), "Маршрут изменился")
                        if blender_assets.result(d):
                            blender_assets.preflight(self.p, peer, d, agreement)
                            ack = blender_assets.READY
                        else:
                            self.p.receive(peer, d, expected=agreement)
                            ack = d["id"].encode()
                    self.seen(peer, conn)
                except (
                    KeyError,
                    ValueError,
                    TypeError,
                    sqlite3.IntegrityError,
                    RecursionError,
                ):
                    ack = b"rejected"
                self.last = route(conn)
                if ack == blender_assets.READY:
                    await synchronization.write(stream, ack)
                    await blender_assets.receive(self, conn, peer, d, agreement)
                    if not self.reconnecting and self.endpoint is endpoint:
                        self.delivery.delivered(self.last)
                    return
                if (raw != PING and ack != b"rejected" and not self.reconnecting
                        and self.endpoint is endpoint):
                    self.delivery.delivered(self.last)
                send = stream.send()
                await send.write_all(ack)
                await send.finish()
                await send.stopped()
        except (
            iroh.IrohError,
            KeyError,
            TypeError,
            RecursionError,
            TimeoutError,
            ValueError,
            RuntimeError,
            OSError,
            sqlite3.Error,
        ):
            pass
        finally:
            if conn:
                conn.close(0, b"done")

    async def listen(self):
        while not self.closing:
            try:
                while incoming := await self.endpoint.accept_next():
                    if len(self.active) >= 12:
                        await incoming.refuse()
                        continue
                    task = asyncio.create_task(self.accept(incoming))
                    self.active.add(task)
                    task.add_done_callback(self.active.discard)
            except (iroh.IrohError, OSError):
                pass
            if self.closing:
                return
            self.reconnecting = True
            self.delivery.disconnected()
            synchronization.reconnect(self.p)
            self.contacts = {k:v for k,v in self.contacts.items() if v["path"] == "local"}
            if not self.endpoint.is_closed():
                await self.endpoint.close()
            # Drop the native handle before binding the same local port.
            self.endpoint = None
            delay = 1
            while not self.closing:
                await asyncio.sleep(delay)
                maintenance.ready()
                await self.verify()
                try:
                    endpoint = await self.bind()
                except (iroh.IrohError, OSError):
                    delay = min(60, delay * 2)
                    continue
                if self.closing:
                    await endpoint.close()
                    return
                self.endpoint = endpoint
                self.reconnecting = False
                self.last = "waiting"
                break

    def can_probe(self, peer):
        return (
            self.presence
            and peer != self.p.code
            and peer in self.p.team
            and self.p.allowed(peer)
        )

    def generation_slot(self):
        if not self.p.agent:
            return nullcontext()
        # Multiple loopback services may compete for the same device memory.
        folder = (self.p.agent.base / "local-generation" if self.p.provider == "local"
                  else self.p.agent.home / "generation")
        folder.mkdir(parents=True, mode=0o700, exist_ok=True)
        return worker_lock(folder)

    def offers_slot(self, peer):
        if (self.blender is not None or not self.share_slot or not self.left or self.epoch != self.p.grant_epoch()
                or not self.can_probe(peer)):
            return False
        policy = self.p.policy
        if not permissions.auto(policy, peer):
            return False
        usage = self.p.auto_usage()
        limit = policy.get("daily")
        individual = policy.get("per_sender")
        if limit is not None and usage["used"] >= limit:
            return False
        if individual is not None and usage["by_sender"].get(self.p.team[peer]["name"],0) >= individual:
            return False
        try:
            with self.generation_slot():
                return True
        except OSError:
            return False

    def seen(self, peer, conn, free=False):
        if self.can_probe(peer):
            self.contacts[peer] = {"timestamp": time.time(), "path": route(conn)}
            if free:
                self.contacts[peer]["slot"] = True

    async def probe(self, peer):
        if not self.can_probe(peer):
            return
        try:
            async with asyncio.timeout(12):
                await self.deliver(peer, None)
        except (TimeoutError, iroh.IrohError, OSError, KeyError, ValueError):
            # A failed check is not proof of disconnection.
            pass

    async def monitor(self):
        if not self.presence:
            return
        while True:
            peers = [
                k
                for k in self.p.team
                if self.can_probe(k)
                and (self.network == "internet" or k in self.routes)
            ]
            for i in range(0, len(peers), 4):
                await asyncio.gather(*(self.probe(k) for k in peers[i : i + 4]))
            await asyncio.sleep(60)

    async def deliver(self, peer, item):
        check(not self.p.paused(), quarantine.PAUSED)
        if self.p.isolated(peer):
            check(self.pending_hold(peer, item), "Карантин")
        if self.reconnecting:
            raise OSError("Восстановление связи")
        addresses = [] if self.network == "internet" else [address(self.routes[peer])]
        dest = iroh.EndpointAddr(
            iroh.EndpointId.from_bytes(bytes.fromhex(peer)), None, addresses
        )
        async with asyncio.timeout(100):
            endpoint = self.endpoint
            conn = await endpoint.connect(dest, ALPN)
            try:
                check(
                    conn.remote_id().to_bytes().hex() == peer and conn.alpn() == ALPN,
                    "Ошибка адресата",
                )
                for _ in range(25):
                    if route(conn) == "direct":
                        break
                    await asyncio.sleep(0.1)
                await self.verify()
                if item is None:
                    check(self.can_probe(peer), "Нет доступа")
                    await synchronization.outgoing(self, conn, peer, "probe")
                    check(self.can_probe(peer), "Нет доступа")
                    stream = await conn.open_bi()
                    send = stream.send()
                    check(self.network_peer(peer), "Маршрут изменился")
                    await send.write_all(PING)
                    await send.finish()
                    ack = await stream.recv().read_to_end(64)
                    if ack in (PONG, SLOT):
                        self.seen(peer, conn, free=ack == SLOT)
                    return
                row = self.p.db.execute("SELECT kind FROM q WHERE id=? AND peer=? AND status='queued' AND side='out'",
                                        (item,peer)).fetchone()
                if not row:
                    return
                if self.p.isolated(peer):
                    check(row[0] == "roster" and self.network_peer(peer), "Карантин")
                    packet = quarantine.notice(self.p, peer)
                    ack = await synchronization.exchange(conn, synchronization.encode(packet))
                    check(ack == synchronization.HELD + synchronization.digest(packet).encode(),
                          "Ошибка подтверждения карантина")
                    self.p.finish_delivery(peer, item, accepted=True)
                    return
                purpose = "roster" if row[0] == "roster" else "data"
                agreement = await synchronization.outgoing(self, conn, peer, purpose)
                await self.verify()
                stream = await conn.open_bi()
                check(self.network_peer(peer), "Маршрут изменился")
                wire = self.p.prepare_delivery(peer, item, expected=agreement)
                if wire is None:
                    return
                send = stream.send()
                await send.write_all(wire)
                await send.finish()
                ack = await stream.recv().read_to_end(64)
                packet = synchronization.decode(wire) if row[0] == "answer" else {}
                if blender_assets.result(packet):
                    check(ack in (blender_assets.READY, b"rejected"), blender_assets.INVALID)
                if ack == blender_assets.READY:
                    check(blender_assets.result(packet), blender_assets.INVALID)
                    await self.verify()
                    await blender_assets.transmit(self, conn, peer, packet, agreement)
                    ack = item.encode()
                check(ack in (item.encode(), b"rejected"), "Ошибка подтверждения")
                self.last = route(conn)
                if ack == item.encode():
                    if not self.reconnecting and self.endpoint is endpoint:
                        self.delivery.delivered(self.last)
                    self.seen(peer, conn)
                self.p.finish_delivery(peer, item, accepted=ack == item.encode())
            finally:
                conn.close(0, b"done")

    def pending_hold(self, peer, item):
        return self.p.db.execute(
            "SELECT 1 FROM q WHERE id=? AND peer=? AND side='out' AND status='queued' AND kind='roster' "
            "AND json_extract(CAST(data AS TEXT),'$.profile') IS NULL",
            (item,peer),
        ).fetchone() is not None

    async def outgoing(self):
        backoff = {}
        pending = {}

        async def try_one(peer, item):
            try:
                await self.deliver(peer, item)
                backoff.pop(peer, None)
            except (TimeoutError, iroh.IrohError, OSError, KeyError, ValueError) as exc:
                delay = min(60, backoff.get(peer, (0, 1))[1] * 2)
                backoff[peer] = (time.monotonic() + delay, delay)
                if (
                    not self.reconnecting
                    and delay >= 4
                    and not isinstance(exc, ValueError)
                    and self.presence
                    and self.p.policy.get("fallback")
                ):
                    contacts = {
                        k
                        for k, v in self.contacts.items()
                        if k not in backoff and 0 <= time.time() - v["timestamp"] < 150
                    }
                    self.p.reroute(peer, contacts)

        async with asyncio.TaskGroup() as group:
            while True:
                pending = {k: t for k, t in pending.items() if not t.done()}
                if self.p.paused():
                    self.contacts.clear()
                    if self.p.get(project_removal.RECEIPT):
                        raise maintenance.StopRequested()
                    await asyncio.sleep(.5)
                    continue
                rows = self.p.db.execute("""SELECT peer,id FROM q WHERE side='out' AND status='queued'
                    AND (kind='roster' OR peer NOT IN (SELECT peer FROM quarantine))
                    ORDER BY kind='roster' DESC,rowid""")
                for peer, key in rows:
                    if len(pending) >= 8:
                        break
                    if (
                        peer not in pending
                        and backoff.get(peer, (0,))[0] <= time.monotonic()
                    ):
                        pending[peer] = group.create_task(try_one(peer, key))
                self.error = len(backoff)
                await asyncio.sleep(0.5)

    def permitted(self, task):
        if self.blender is not None and "blender" not in task:
            return False
        if "blender" in task and (self.artist is None or task.get("sender") != self.head):
            return False
        if self.p.provider in DESKTOP_CLIENTS:
            return False
        if self.epoch is not None and self.epoch != self.p.grant_epoch():
            return False
        if "trail" in task or "source" in task:
            return False
        if self.p.provider in ("local", "gemini") and "file" in task:
            return False
        if self.p.provider == "gemini" and (not self.gemini_text or self.p.policy.get("daily") is None):
            return False
        try:
            self.p.authorize(task["sender"], self.p.code, task)
            return self.p.confirmed(task["sender"]) and permissions.auto(self.p.policy, task["sender"])
        except ValueError:
            return False

    async def generate(self, item):
        solve = self.p.agent.solve if self.p.agent else account.solve
        check(self.permitted(item) and self.p.running_task(item), "Доступ изменился")

        def before_send():
            maintenance.ready()
            with self.p.transaction():
                check(self.permitted(item) and self.p.running_task(item), "Разрешение отозвано")
                self.p.visible(item)
                self.p.db.execute(
                    "INSERT INTO audit(ts,event,item,side,kind,attachment) "
                    "VALUES(strftime('%s','now'),'model_allowed',?,'in','task',?)",
                    (item["id"], int("file" in item)),
                )

        async def produce():
            if "blender" in item:
                self.artist.verify()
            answer = await submission.run(before_send, solve, item)
            if "blender" not in item:
                return answer
            await self.verify()
            check(self.permitted(item) and self.p.running_task(item), "Доступ изменился")
            files = await self.artist.build(answer, key=self.p.key)
            check(self.permitted(item) and self.p.running_task(item), "Доступ изменился")
            return await asyncio.to_thread(blender_git.create, item["id"], files)

        job = asyncio.create_task(produce())
        next_login = time.monotonic() + 15
        try:
            while not job.done():
                await asyncio.wait([job], timeout=0.2)
                if maintenance.stopping():
                    raise maintenance.StopRequested
                if not self.p.running_task(item) or not self.permitted(item):
                    self.p.change(item["id"], "running", "interrupted")
                    raise ValueError("Разрешение отозвано")
                if time.monotonic() >= next_login and not job.done():
                    await self.verify()
                    next_login = time.monotonic() + 15
            return job.result()
        finally:
            if not job.done():
                job.cancel()
            await asyncio.gather(job, return_exceptions=True)

    async def report_stop(self,item):
        if not self.reports or not self.permitted(item):
            return
        # A failed identity check or a policy change must not send a notification.
        await self.verify()
        maintenance.ready()
        if self.permitted(item) and self.p.report_stop(item,self.epoch):
            self.reports -= 1

    async def worker(self):
        while self.left or self.reports:
            if self.epoch != self.p.grant_epoch():
                self.model_error = self.auto_stop_reason()
                self.left = self.reports = 0
                return
            rows = self.p.db.execute(
                "SELECT data FROM q WHERE side='in' AND status='received' AND kind='task' ORDER BY rowid"
            )
            item = next(
                (d for d in (json.loads(row[0]) for row in rows) if self.permitted(d)),
                None,
            )
            if not item:
                await asyncio.sleep(0.7)
                continue
            await self.verify()
            if maintenance.stopping():
                raise maintenance.StopRequested
            try:
                slot = self.generation_slot() if self.left else nullcontext()
            except (BlockingIOError, PermissionError):
                await asyncio.sleep(0.7)
                continue
            with slot:
                if not self.p.claim_task(item, exhausted=not self.left, epoch=self.epoch):
                    await self.report_stop(item)
                    continue
                self.left -= 1
                self.generating = True
                try:
                    answer = await self.generate(item)
                    await self.verify()
                    if maintenance.stopping():
                        raise maintenance.StopRequested
                    check(self.permitted(item), "Доступ изменился")
                    self.p.auto_answer(item, answer, epoch=self.epoch)
                    self.model_error = None
                except LowMemory:
                    self.model_error = "memory"
                    if self.p.change(item["id"], "running", "memory"):
                        await self.report_stop(item)
                except (
                    RuntimeError,
                    ValueError,
                    OSError,
                    TimeoutError,
                    sqlite3.IntegrityError,
                ):
                    if self.p.change(item["id"], "running", "failed"):
                        self.model_error = "unavailable"
                        await self.report_stop(item)
                finally:
                    self.generating = False
                    self.p.change(item["id"], "running", "interrupted")

    async def integrate(self):
        from . import git_edits
        from .changes import integrate
        from .store import Project

        def apply_next():
            local = Project(self.p.root, self.p.state)
            local.code = self.p.code
            local.key = self.p.key
            check_database(local.state / "team.sqlite")
            local.db = sqlite3.connect(local.state / "team.sqlite", timeout=6)
            try:
                return integrate(local)
            finally:
                local.db.close()

        while True:
            if self.p.db.execute(
                "SELECT 1 FROM edits JOIN q ON q.parent=edits.id WHERE edits.state='pending' LIMIT 1"
            ).fetchone() or git_edits.pending(self.p).fetchone():
                await self.verify()
                maintenance.ready()
                # Cancelling to_thread does not stop Git. Hold the connection lock
                # until the SQLite transaction and the subprocess have both ended.
                applying = asyncio.create_task(asyncio.to_thread(apply_next))
                try:
                    await asyncio.shield(applying)
                except asyncio.CancelledError:
                    await applying
                    raise
            await asyncio.sleep(2)

    def auto_stop_reason(self):
        return (
            "stopped" if self.p.get("auto_stop") == self.p.grant_epoch() else "policy"
        )

    def auto_status(self):
        if self.auto and self.epoch != self.p.grant_epoch():
            return {
                "auto": False,
                "remaining": 0,
                "reports": 0,
                "generating": False,
                "model_error": self.auto_stop_reason(),
            }
        return {
            "auto": self.auto,
            **({"blender_from": self.head} if self.artist else {}),
            "auto_epoch": self.epoch,
            "remaining": self.left,
            "reports": self.reports,
            "generating": self.generating,
            "model_error": self.model_error,
        }

    def delivery_status(self):
        return {"mode": "mixed" if self.mixed else self.network, "delivery": self.delivery.snapshot()}

    async def health(self):
        path = self.p.state / "status.json"
        while True:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(
                    {
                        "timestamp": time.time(),
                        **self.delivery_status(),
                        "last_path": self.last,
                        **self.auto_status(),
                        "retry": self.error,
                        "reconnecting": self.reconnecting,
                        "presence": self.presence,
                        "contacts": {
                            key: value
                            for key, value in self.contacts.items()
                            if self.can_probe(key)
                            and 0 <= time.time() - value["timestamp"] < 150
                        },
                    }
                )
            )
            status_io(tmp.replace, path)
            await asyncio.sleep(2)

    async def run(self, **network):
        await self.start(**network)
        print("Agent Teamwork запущен. Для остановки нажмите Ctrl+C.", flush=True)
        try:
            async with asyncio.TaskGroup() as group:
                for fn in (
                    maintenance.watch,
                    self.listen,
                    self.outgoing,
                    self.worker,
                    self.integrate,
                    self.health,
                    self.monitor,
                ):
                    group.create_task(fn())
        except* maintenance.StopRequested:
            pass
        finally:
            await self.close()
        if self.p.get(project_removal.RECEIPT):
            print(project_removal.ENDED, flush=True)

    async def close(self):
        self.closing = True
        for task in list(self.active):
            task.cancel()
        await asyncio.gather(*self.active, return_exceptions=True)
        if self.endpoint:
            await self.endpoint.close()
        status_io((self.p.state / "status.json").unlink, missing_ok=True)
        self.lock.close()
