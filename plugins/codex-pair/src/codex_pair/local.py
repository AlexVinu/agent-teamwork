"""In-process delivery for authenticated agents in the same dashboard session."""

import asyncio
import json
import sqlite3
import threading
import time

from . import blender_assets, blender_git, governance, maintenance, project_removal, project_roster, quarantine, synchronization
from .files import check
from .link import Link
from .native import status_io
from .store import Project


class LocalLink(Link):
    def __init__(self, project, count, hub, share_slot=False, gemini_text=False,
                 report_stops=False, epoch=None, blender=None):
        super().__init__(project, count, share_slot=share_slot, gemini_text=gemini_text,
                         report_stops=report_stops, epoch=epoch, blender=blender)
        self.network = "local"
        self.hub = hub
        self.routes = hub.links

    async def start(self, *, presence=False, mixed=False):
        maintenance.ready()
        await self.verify()
        check(self.p.code in self.p.team, "Нужно приглашение")
        check(self.p.code not in self.hub.links, "Агент уже подключён")
        self.mixed = mixed
        if mixed:
            try:
                await super().start(internet=True, presence=presence)
                check(self.p.code not in self.hub.links, "Агент уже подключён")
                self.hub.links[self.p.code] = self
                self.hub.known.add(self.p.code)
            except BaseException:
                if self.endpoint:
                    await self.endpoint.close()
                if hasattr(self, "lock"):
                    self.lock.close()
                raise
            return
        await self.check_generation()
        self.presence = presence
        maintenance.ready()
        self.lock = self.p.connection_lock()
        try:
            synchronization.reconnect(self.p)
            self.hub.links[self.p.code] = self
            self.hub.known.add(self.p.code)
        except BaseException:
            self.lock.close()
            raise

    def network_peer(self, peer):
        return peer not in self.hub.known

    def synchronize(self):
        """Reconcile verified settings of active local members of this project."""
        current = self.p.doc
        check(not self.p.get(project_removal.RECEIPT), project_removal.ENDED)
        if governance.modern(current):
            links = tuple(self.hub.links.items())
            if project_roster.active(current):
                # Only a known lead can confirm exclusion. Check the creator first
                # in case a worker already has a newer directory without us.
                heads = governance.heads(current)
                links = sorted(links, key=lambda row: (row[0] != current["owner"], row[0] not in heads))
            for peer, link in links:
                if peer == self.p.code or peer not in current["members"] or self.p.isolated(peer):
                    continue
                other = link.p.doc
                if other.get("owner") != current["owner"]:
                    continue
                if other["revision"] < current["revision"] and not project_roster.other_branch(
                    current, self.p.code, peer, other["revision"], synchronization.digest(other)
                ):
                    continue
                if project_roster.restricted(other) and other["audience"] != "*":
                    # The head can only get a newer full directory from another head.
                    continue
                if (project_roster.active(current) and self.p.code not in other["members"]
                        and peer in governance.heads(current) and project_removal.recognized(link.p, self.p.code)):
                    notice = project_removal.reply(link.p, self.p.code, current["revision"],
                                                   governance.fingerprint(current))
                    project_removal.accept(self.p, peer, notice)
                    self.contacts.clear()
                    raise ValueError(project_removal.ENDED)
                if self.p.code in other.get("suspended",[]):
                    if peer in governance.heads(other):
                        quarantine.accept(self.p,peer,quarantine.notice(link.p,self.p.code))
                    raise ValueError(quarantine.PAUSED)
                if not project_roster.compatible(current, other):
                    shared = project_roster.for_peer(other, self.p.code)
                    current=synchronization.reconcile(self.p,peer,shared)
            return current
        owner = self.hub.links.get(current["owner"])
        if owner is None or owner is self:
            return current
        if owner.p.isolated(self.p.code):
            quarantine.accept(self.p, owner.p.code, quarantine.notice(owner.p, self.p.code))
            raise ValueError(quarantine.PAUSED)
        latest = owner.p.doc
        if current != latest:
            self.p.adopt(latest, owner.p.code)
        return latest

    def permitted(self, task):
        try:
            # A pre-submission transaction must only check state, not adopt
            # a new roster inside a transaction that may be rolled back.
            current = self.p.doc if self.p.db.in_transaction else self.synchronize()
            source = self.hub.links.get(task["sender"])
            if source and (not project_roster.compatible(source.p.doc, current)
                           or source.p.paused() or source.p.isolated(self.p.code)):
                return False
            return super().permitted(task)
        except (ValueError, KeyError, TypeError, sqlite3.Error):
            return False

    async def deliver(self, peer, item):
        if self.mixed and self.network_peer(peer):
            self.synchronize()
            return await super().deliver(peer, item)
        # A stopped local peer stays local until this panel exits.

        dest = self.hub.links[peer]
        await self.verify()
        await dest.verify()
        check(
            self.hub.links.get(peer) is dest and dest.p.code == peer, "Агент отключился"
        )
        sender = self.p.code
        if self.p.isolated(peer):
            check(self.pending_hold(peer, item), "Карантин")
            quarantine.accept(dest.p, sender, quarantine.notice(self.p,peer))
            dest.contacts.clear()
            self.p.finish_delivery(peer,item,accepted=True)
            return
        # An absent owner cannot resolve a fork. Keep the packet queued.
        current = self.synchronize()
        destination = dest.synchronize()
        check(project_roster.compatible(current, destination),
              "Сначала синхронизируйте состав")
        if item is None and not (self.can_probe(peer) and dest.can_probe(sender)):
            return
        if governance.modern(current):
            check(not self.p.paused() and not dest.p.paused(), quarantine.PAUSED)
            synchronization.record(self.p,peer,current,"current")
            synchronization.record(dest.p,sender,destination,"current")
        if item is not None:
            wire = self.p.prepare_delivery(peer, item, expected=current)
            if wire is None:
                return
            try:
                packet = json.loads(wire)
                if blender_assets.result(packet):
                    blender_assets.preflight(dest.p, sender, packet, destination)
                    epochs = self.p.grant_epoch(), dest.p.grant_epoch()
                    payload = blender_assets.contents(self.p, packet)
                    model = await asyncio.to_thread(blender_git.verify, packet["parent"], packet["blender"], payload)
                    await self.verify()
                    await dest.verify()
                    check(epochs == (self.p.grant_epoch(), dest.p.grant_epoch())
                          and self.hub.links.get(peer) is dest and self.p.prepare_delivery(
                        peer, item, expected=current) == wire, "Доступ изменился")
                    dest.p.receive(sender, packet, expected=destination, model=model)
                else:
                    dest.p.receive(sender, packet, expected=destination)
            except (ValueError, TypeError, KeyError, sqlite3.IntegrityError):
                self.p.finish_delivery(peer, item, accepted=False)
                return
            self.p.finish_delivery(peer, item, accepted=True)
        for link, other in ((self, peer), (dest, sender)):
            link.last = "local"
            if item is not None:
                link.delivery.delivered("local")
            if link.can_probe(other):
                link.contacts[other] = {"timestamp": time.time(), "path": "local"}
        if item is None and dest.offers_slot(sender):
            self.contacts[peer]["slot"] = True

    async def serve(self):
        try:
            async with asyncio.TaskGroup() as group:
                if self.endpoint:
                    group.create_task(self.listen())
                for fn in (
                    maintenance.watch,
                    self.outgoing,
                    self.worker,
                    self.health,
                    self.monitor,
                    self.integrate,
                ):
                    group.create_task(fn())
        except* maintenance.StopRequested:
            pass
        finally:
            self.hub.links.pop(self.p.code, None)
            try:
                if self.mixed:
                    await self.close()
                else:
                    status_io((self.p.state / "status.json").unlink, missing_ok=True)
                    self.lock.close()
            finally:
                self.p.db.close()


class LocalHub:
    def __init__(self):
        self.links = {}
        self.known = set()
        self.loop = None
        self.tasks = {}

    @staticmethod
    def _run_loop(loop):
        asyncio.set_event_loop(loop)
        try:
            loop.run_forever()
        finally:
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.run_until_complete(loop.shutdown_default_executor())
            loop.close()
            asyncio.set_event_loop(None)

    def start(self, agent, root, count, presence, mixed=False, share_slot=False, gemini_text=False,
              report_stops=False, epoch=None, blender=None):
        if self.loop is None:
            self.loop = asyncio.new_event_loop()
            self.thread = threading.Thread(target=self._run_loop, args=(self.loop,), daemon=True)
            self.thread.start()
        return asyncio.run_coroutine_threadsafe(
            self._start(agent, root, count, presence, mixed, share_slot, gemini_text,
                        report_stops,epoch,blender), self.loop
        ).result()

    async def _start(self, agent, root, count, presence, mixed, share_slot=False, gemini_text=False,
                     report_stops=False, epoch=None, blender=None):
        project = Project(root, agent=agent)
        link = LocalLink(project, count, self, share_slot, gemini_text, report_stops, epoch, blender)
        try:
            await link.start(presence=presence, mixed=mixed)
        except BaseException:
            if project.db:
                project.db.close()
            raise
        task = self.loop.create_task(link.serve())
        self.tasks[(agent.id, root)] = task

    def running(self, key):
        task = self.tasks.get(key)
        return bool(task and not task.done())

    def notify_quarantine(self, doc, notice):
        """Stop other active profiles in this panel without waiting for a reconnect."""
        if not self.loop:
            return []
        return asyncio.run_coroutine_threadsafe(self._notify_quarantine(doc, notice), self.loop).result()

    async def _notify_quarantine(self, doc, notice):
        owner = doc["owner"]
        actor = notice["owner"] if notice else governance.author(doc)
        delivered = []
        for key, link in tuple(self.links.items()):
            if key == actor or key not in doc["members"]:
                continue
            p = link.p
            try:
                if p.doc.get("owner") != owner:
                    continue
                if key in doc.get("suspended", []):
                    if not notice or key != notice["recipient"]:
                        continue
                    quarantine.accept(p, actor, notice)
                    link.contacts.clear()
                else:
                    p.adopt(project_roster.for_peer(doc, key), owner)
                    for peer in doc.get("suspended", []):
                        link.contacts.pop(peer, None)
                delivered.append(key)
            except (ValueError, sqlite3.Error):
                # The durable outbox still holds the update for this peer.
                continue
        return delivered

    async def _stop(self, key):
        task = self.tasks.pop(key, None)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def stop(self, key):
        if self.loop:
            asyncio.run_coroutine_threadsafe(self._stop(key), self.loop).result()

    def close(self):
        if self.loop:
            for key in list(self.tasks):
                self.stop(key)
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join()
            self.loop = None
