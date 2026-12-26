"""Per-account native panel state and connection management."""

import asyncio
import json
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import (
    blender_assets,
    changes,
    consent,
    contact_access,
    governance,
    invites,
    maintenance,
    member_editor,
    project_join,
    project_profiles,
    project_roster,
    quarantine,
    reassignment,
    review,
    screens,
)
from . import settings as team_settings
from .agents import DESKTOP_CLIENTS, PROVIDERS, Agent
from .local import LocalHub
from .membership import join_notice
from .store import Project, check
from .tools import action, status

ENTRY = Path(__file__).resolve().parents[2] / "main.py"


class Panel:
    def __init__(self, home=None, agent=None, hub=None, *, desktop=False):
        self.hub = hub
        self.desktop = desktop
        self.agent = agent
        self.home = home or Path.home() / ".local/share/codex-teamwork"
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.index = self.home / "folders.json"
        self.jobs = {}
        self.pending_join = None
        self.exchange = None
        self.lock = threading.RLock()

    def folders(self):
        return json.loads(self.index.read_text()) if self.index.exists() else []

    def forget(self, root):
        self.remember([x for x in self.folders() if x != root])

    def remember(self, roots):
        temp = self.index.with_suffix(".tmp")
        temp.write_text(json.dumps(roots))
        temp.replace(self.index)

    def close_exchange(self, root=None):
        with self.lock:
            if self.exchange and (root is None or self.exchange.root == Path(root)):
                self.exchange.close()
                self.exchange = None

    def stop(self, root):
        self.close_exchange(root)
        if self.hub:
            self.hub.stop((self.agent.id, root))
        job = self.jobs.pop(root, None)
        if job and job.poll() is None:
            if maintenance.stopping():
                # Child workers close their endpoints and cancel model calls themselves.
                job.wait()
                return
            job.terminate()
            try:
                job.wait(timeout=5)
            except subprocess.TimeoutExpired:
                job.kill()
                job.wait()

    async def call(self, d):
        op = d["op"]
        if op == "list":
            return self.folders()
        root = str(Path(d["root"]).expanduser().resolve())
        # Stopping a grant must work even when its project has disappeared.
        if op == "end_chat":
            self.close_exchange(root)
            return {"closed": True}
        if op == "stop":
            self.stop(root)
        if op == "forget":
            self.stop(root)
            self.forget(root)
            return self.folders()
        p = Project(root, agent=self.agent) if self.agent else Project(root)
        try:
            if op == "open":
                check(not d.get("project_title") or not p.config.exists(),
                      "В папке уже есть профиль. Откройте его или выберите другую папку.")
                if not p.config.exists():
                    check(p.provider not in DESKTOP_CLIENTS or d.get("mode") == "member",
                          "Создайте участника чата и добавьте его через профиль владельца")
                    check(
                        d["mode"] in ("owner", "member"),
                        "В этой папке пока нет профиля",
                    )
                    check(
                        d["mode"] != "owner" or d.get("name"), "Введите имя владельца"
                    )
                    await p.create(d["name"] if d["mode"] == "owner" else None,
                                   model=d.get("management") if d["mode"]=="owner" else None,
                                   project_title=d.get("project_title"), visibility=d.get("visibility"))
                await p.verify()
                self.remember([root] + [x for x in self.folders() if x != root])
            else:
                check(root in self.folders(), "Сначала выберите проект")
                await p.verify()
            if "revision" in d:
                check(d["revision"] == p.doc.get("revision"), "Состав команды изменился")
            result = None
            if op == "project_session":
                check(self.agent and p.code == d["profile"] and d["revision"] == p.doc.get("revision"),
                      "Профиль проекта изменился")
                result = await d["session"].run(p)
            elif op in ("preview_project_profile", "apply_project_profile"):
                with p.transaction():
                    check(p.code == d["profile"] and d["revision"] == p.doc["revision"], project_profiles.STALE)
                    if op == "preview_project_profile":
                        return project_profiles.plan(p, d["decision"], **d["fields"])
                    result = project_profiles.act(p, d["decision"], d["confirmed"], **d["fields"])
            elif op in ("preview_project_resolution", "project_resolution"):
                from . import project_resolution

                check(p.code == d["profile"] and d["revision"] == p.doc["revision"], project_roster.STALE)
                if op == "preview_project_resolution":
                    return project_resolution.preview(p)
                project_resolution.apply(p, d["confirmed"])
            elif op == "project_manage":
                check(d.get("consent") is True and p.code == d["profile"] and d["revision"] == p.doc["revision"],
                      "Подтвердите изменение проекта")
                with p.transaction():
                    check(d["revision"] == p.doc["revision"], project_roster.STALE)
                    doc = project_roster.manage(p, d["key"], d["action"])
                    p.adopt(doc, doc["owner"])
                if self.hub:
                    notice = quarantine.notice(p, d["key"]) if d["action"] == "hold" else None
                    self.hub.notify_quarantine(doc, notice)
            elif op in ("preview_settings","apply_settings"):
                data=d["data"]
                if op=="preview_settings":
                    return team_settings.decide(p,data)
                check(isinstance(d.get("confirmed"),dict), "Подтвердите настройки")
                result=team_settings.decide(p,data,d["confirmed"])
                if self.hub and data["decision"] in ("hold","release") and not result["pending"]:
                    notice=quarantine.notice(p,data["key"]) if data["decision"]=="hold" else None
                    self.hub.notify_quarantine(p.doc,notice)
            elif op in ("preview_participation","apply_participation"):
                peer = d.get("peer")
                if peer is not None:
                    check(p.code == d.get("profile") and d.get("revision") == p.doc.get("revision"),
                          "Профиль проекта изменился")
                if op=="preview_participation":
                    with p.transaction():
                        return team_settings.activity(p,d["decision"],peer=peer)
                result=team_settings.act(p,d["decision"],d.get("confirmed"),peer=peer)
                if d["decision"]=="pause":
                    self.stop(root)
            elif op in ("preview_chat", "open_chat"):
                from . import desktop_chat
                params = {"to": d.get("to"), "task": d.get("task")}
                if op == "preview_chat":
                    with p.transaction():
                        return desktop_chat.preview(p, **params)
                with self.lock:
                    check(not self.exchange or not self.exchange.alive(), desktop_chat.BUSY)
                    self.close_exchange()
                    self.exchange = desktop_chat.Exchange(p, params, d.get("confirmed"))
            elif op == "issue_link":
                result = invites.issue(p, d["minutes"])
            elif op == "reply_link":
                result = invites.respond(p, d["link"], d["owner"])
            elif op == "cancel_link":
                invites.revoke(p,d["link"])
            elif op == "approve_link":
                check(d.get("consent") is True, "Подтвердите приём")
                invites.approve(p,d["link"],d["reply"],d["key"],d["name"],d["revision"])
            elif op == "quarantine":
                check(p.doc.get("owner") == p.code, "Только владелец")
                self.stop(root)
                p.quarantine(d["key"], d["enabled"], d["revision"])
                if self.hub:
                    with p.transaction():
                        doc = p.doc
                        notice = quarantine.notice(p,d["key"]) if d["enabled"] else None
                        queued = dict(p.db.execute(
                            "SELECT peer,id FROM q WHERE kind='roster' AND side='out' AND status='queued'"
                        ))
                    for target in self.hub.notify_quarantine(doc, notice):
                        if target in queued:
                            p.finish_delivery(target, queued[target], accepted=True)
            elif op == "preview_join":
                doc = json.loads(d["invite"])
                warning = join_notice(doc, d["owner"], p.code)
                token = secrets.token_urlsafe(24)
                with self.lock:
                    self.pending_join = (token, root, p.code, doc, d["owner"], time.monotonic() + 300)
                return {"warning": warning, "token": token}
            elif op == "join":
                with self.lock:
                    pending = self.pending_join
                    self.pending_join = None
                check(pending and pending[:3] == (d.get("token"), root, p.code)
                      and pending[5] > time.monotonic() and d.get("consent") is True and "invite" not in d and "owner" not in d,
                      "Сначала проверьте приглашение и подтвердите полномочия главы")
                p.adopt(pending[3], pending[4])
            elif op in ("preview_member","save_member"):
                with p.transaction():
                    params = (p,d["key"],d["member"],d["revision"])
                    if op == "preview_member":
                        return member_editor.prepare(*params)
                    member_editor.apply(*params,d.get("confirmed"))
            elif op == "invite":
                p.edit(
                    d["key"], {k: d[k] for k in ("name", "areas", "manager", "role")}
                )
            elif op == "remove":
                p.edit(d["key"], None)
            elif op in ("preview_contact", "apply_contact"):
                fields = {k: d[k] for k in ("key", "profile", "revision", "epoch", "directions", "files")}
                if "blender" in d:
                    fields.update(blender=d["blender"], daily=d.get("daily"))
                if op == "preview_contact":
                    return contact_access.preview(p, **fields)
                contact_access.apply(p, d.get("confirmed"), **fields)
            elif op == "policy":
                check(p.provider not in DESKTOP_CLIENTS or not d["auto"], "Доступен только ручной ответ")
                p.configure(
                    d["types"],
                    d["files"],
                    d["auto"],
                    d["accept"],
                    d["peers"],
                    d.get("fallback", []),
                    shares=d.get("shares", []),
                    accept_from=d.get("accept_from", []),
                    revision=d.get("revision"),
                    daily=d.get("daily"),
                    repeats=d.get("repeats"),
                    per_sender=d.get("per_sender"),
                    directions=d.get("directions"),
                    expected=d.get("expected"),
                )
            elif op in ("preview_git", "apply_git"):
                from . import git_panel

                check(d.get("revision") == p.doc.get("revision"), "Состав команды изменился")
                if op == "preview_git":
                    return git_panel.perform(p, d["action"], d["args"])
                check(isinstance(d.get("confirmed"), dict), "Подтвердите действие Git")
                result = git_panel.perform(p, d["action"], d["args"], confirmed=d["confirmed"])
            elif op == "preview_reference":
                return changes.reference_plan(p, d["mode"], d["files"], d.get("repo"),
                                              delivery=d.get("delivery"))
            elif op == "reference":
                check(isinstance(d.get("confirmed"), dict), "Подтвердите эталон Git")
                changes.configure(p, d["mode"], d["files"], d.get("repo"),
                                  delivery=d.get("delivery"), confirmed=d["confirmed"])
            elif op in ("preview_dispatch", "dispatch"):
                check(d.get("action") in ("send", "delegate", "answer", "edit", "blender"),
                      "Неизвестное действие")
                if op == "preview_dispatch":
                    return await consent.dispatch(p, d["action"], d["args"])
                check(isinstance(d.get("confirmed"), dict), "Подтвердите отправку")
                result = await consent.dispatch(p, d["action"], d["args"], d["confirmed"])
            elif op == "preview_group":
                return await consent.group(p, d["jobs"])
            elif op == "dispatch_group":
                check(isinstance(d.get("confirmed"), dict), "Подтвердите отправку")
                result = await consent.group(p, d["jobs"], d["confirmed"])
            elif op == "preview_approval":
                return await consent.decide(p, d["id"])
            elif op == "approve_request":
                check(isinstance(d.get("confirmed"), dict), "Подтвердите отправку")
                result = await consent.decide(p, d["id"], d["confirmed"])
            elif op == "dismiss_request":
                consent.dismiss(p, d["id"])
            elif op == "preview_reassign":
                return reassignment.plan(p, d["id"], d["to"])
            elif op == "reassign":
                result = reassignment.apply(p, d["id"], d["to"], d.get("confirmed"))
            elif op == "preview_cancel_task":
                return reassignment.cancellation(p, d["id"])
            elif op == "cancel_task":
                result = reassignment.cancel(p, d["id"], d.get("confirmed"))
            elif op == "collect":
                result = await action(p, op, {"batch": d["batch"], "seconds": 0})
            elif op == "preview_assemble":
                return review.assembly_plan(p,d["ids"])
            elif op == "assemble":
                check(isinstance(d.get("confirmed"), dict),"Подтвердите сборку")
                result = review.assemble(p,d["ids"],confirmed=d["confirmed"])
            elif op == "release":
                changes.release(p, d["id"], expected=d.get("expected"))
            elif op == "audit":
                return p.audit(1000)
            elif op == "stop_auto":
                p.stop_auto()
            elif op == "blender_save":
                result = blender_assets.export(p, d["id"], d["destination"], repository=d.get("repository", False))
            elif op == "blender_discard":
                blender_assets.discard(p, d["id"])
            elif op == "start":
                if "expected" in d:
                    check(d["expected"] == p.policy_state(), "Права или очередь изменились. Обновите проект")
                check(p.code in p.team, "Примите приглашение")
                check(
                    not status(p)["worker"] and not self.running(root),
                    "Связь уже запущена",
                )
                maintenance.ready()
                count = int(d["count"])
                check(p.provider not in DESKTOP_CLIENTS or
                      (not count and d.get("network") == "local" and not d.get("share_slot")),
                      "Профиль чата работает только локально без автоответов")
                epoch = d["expected"]["epoch"] if "expected" in d else p.grant_epoch()
                report_stops = d.get("report_stops") is True
                check(not report_stops or (count > 0 and "expected" in d),
                      "Подтвердите уведомления об остановке")
                gemini_text = bool(count and p.provider == "gemini" and d.get("gemini_text") is True)
                if count and p.provider == "gemini":
                    check(gemini_text and "expected" in d, "Подтвердите передачу текста в Gemini CLI")
                    check(p.policy.get("daily") is not None, "Задайте суточный лимит для автоответов")
                check(0 <= count <= 100, "Лимит 0–100")
                blender = None
                if "blender_from" in d or "blender_program" in d:
                    check("expected" in d and count and not d.get("share_slot")
                          and d.get("blender_from") and d.get("blender_program"), blender_assets.RIGHTS)
                    _, program = blender_assets.select(p, count, d["blender_from"], d["blender_program"])
                    blender = d["blender_from"], str(program.path)
                if d.get("network") in ("local", "mixed"):
                    self.hub.start(self.agent, root, count, d.get("presence") == "yes",
                                   mixed=d["network"] == "mixed", share_slot=d.get("share_slot") is True,
                                   gemini_text=gemini_text, report_stops=report_stops, epoch=epoch,
                                   **({"blender": blender} if blender else {}))
                else:
                    check(d.get("network") == "internet", "Выберите способ связи")
                    self.jobs[root] = await asyncio.to_thread(
                        subprocess.Popen,
                        [
                            sys.executable,
                            "-IB",
                            "-X",
                            "utf8",
                            str(ENTRY),
                            *(
                                [
                                    "--provider",
                                    self.agent.provider,
                                    "--agent-id",
                                    self.agent.id,
                                ]
                                if self.agent
                                else []
                            ),
                            *(["--local-settings", json.dumps(vars(self.agent.model))]
                              if self.agent and self.agent.provider == "local" else []),
                            "--project",
                            root,
                            "run",
                            "--internet",
                            "--auto",
                            str(count),
                            "--grant-epoch",
                            str(epoch),
                            *(["--blender-from=" + blender[0], "--blender-program", blender[1]] if blender else []),
                            *(["--report-stops"] if report_stops else []),
                            *(["--gemini-text"] if gemini_text else []),
                            *(["--share-slot"] if d.get("share_slot") is True else []),
                            *(["--presence"] if d.get("presence") == "yes" else []),
                        ],
                        stdin=subprocess.DEVNULL,
                    )
            elif op in (
                "send",
                "delegate",
                "answer",
                "read",
                "review",
                "edit",
                "distribute",
                "progress",
            ):
                result = await action(p, op, d["args"])
            elif op not in ("status", "open", "stop"):
                raise ValueError("Неизвестное действие")
            return {
                **screens.snapshot(p, desktop=self.desktop),
                "folders": self.folders(),
                "chat_until": self.exchange.expires if self.exchange and
                    self.exchange.root == p.root and self.exchange.alive() else None,
                "running": self.running(root),
                "result": result,
            }
        finally:
            if p.db:
                p.db.close()

    def running(self, root):
        return bool(self.hub and self.hub.running((self.agent.id, root))) or (
            root in self.jobs and self.jobs[root].poll() is None
        )


class Workspace:
    """One dashboard, one independent controller per signed-in provider account."""

    def __init__(self, base=None, *, desktop=False):
        self.desktop = desktop
        self.base = base
        self.panels = {}
        self.hub = LocalHub()

    async def call(self, d):
        if d["op"] == "stop_all":
            await asyncio.to_thread(self.close)
            return {"stopped": True}
        if self.desktop and d["op"] in ("connect", "open"):
            for existing in self.panels.values():
                existing.close_exchange()
        if d["op"] == "connect":
            provider = d["provider"]
            check(provider in PROVIDERS or self.desktop and provider in DESKTOP_CLIENTS,
                  "Неизвестный агент")
            try:
                if provider == "local":
                    agent = await Agent.connect(provider, self.base, settings=d.get("settings"))
                else:
                    agent = await Agent.connect(provider, self.base)
            except FileNotFoundError as e:
                raise ValueError(
                    "Клиент не найден. Установите его и войдите в аккаунт."
                ) from e
            if provider == "local" and agent.id in self.panels:
                check(self.panels[agent.id].agent.model == agent.model,
                      "Чтобы изменить лимиты, перезапустите панель")
            if agent.id not in self.panels:
                panel = Panel(agent.home, agent, self.hub, desktop=self.desktop)
                legacy = agent.base / "folders.json"
                if (
                    provider == "codex"
                    and legacy.is_file()
                    and not panel.index.exists()
                ):
                    roots = []
                    for path in json.loads(legacy.read_text()):
                        root = Path(path)
                        if root.is_dir() and agent.owns(agent.state(root)):
                            roots.append(path)
                    panel.remember(roots)
                self.panels[agent.id] = panel
            return {
                "id": agent.id,
                "provider": provider,
                "folders": self.panels[agent.id].folders(),
            }
        check(self.desktop or d["op"] not in ("open_chat", "preview_chat", "end_chat", "project_session",
                                              "preview_contact", "apply_contact",
                                              "preview_reassign", "reassign", "preview_cancel_task", "cancel_task",
                                              "preview_project_resolution", "project_resolution",
                                              "preview_project_profile", "apply_project_profile",
                                              "preview_local_project", "local_project", "project_manage",
                                              "preview_git", "apply_git"),
              "Откройте настольную панель")
        panel = self.panels.get(d.get("agent"))
        check(panel, "Выберите аккаунт агента")
        if d["op"] == "list":
            await panel.agent.identity(b"panel")
        if d["op"] == "local_join":
            return await self.local_join(panel, d)
        if d["op"] in ("preview_local_project", "local_project"):
            return await self.local_project(panel, d)
        if d["op"]=="lookup_neighbor":
            member=self.panels.get(d["neighbor"])
            root=str(Path(d["root"]).resolve(strict=True))
            check(member and member!=panel and root in member.folders() and root in panel.folders(),
                  "Сначала откройте одну папку в обоих профилях")
            current=await panel.call({"op":"status","root":root})
            check(governance.modern(current["invite"]) and
                  governance.own_resources(current["invite"],current["public_id"]) and
                  d["revision"]==current["revision"],"Состав команды изменился")
            profile=await member.call({"op":"status","root":root})
            check(not profile["revision"],"Этот агент уже состоит в команде")
            return {"key":profile["public_id"]}
        result = await panel.call(d)
        if (
            isinstance(result, dict)
            and result.get("public_id")
            and governance.own_resources(result.get("invite",{}),result["public_id"])
        ):
            result["neighbors"] = [
                {"id": key, "provider": item.agent.provider}
                for key, item in self.panels.items()
                if item != panel and result["project"] in item.folders()
            ]
        return result

    async def local_project(self, panel, d):
        other = self.panels.get(d["neighbor"])
        root = str(Path(d["root"]).resolve(strict=True))
        check(other and other != panel and root in panel.folders() and root in other.folders(),
              "Сначала откройте одну папку в обоих профилях")
        owner = Project(root, agent=panel.agent)
        guest = Project(root, agent=other.agent)
        try:
            await owner.verify()
            await guest.verify()
            check(owner.doc.get("revision") == d["revision"] and owner.code == d["profile"], project_roster.STALE)
            grant = project_join.configure(owner, **d["grant"])
            if d["op"] == "preview_local_project":
                return project_join.local_plan(owner, guest, grant)
            project_join.local_join(owner, guest, grant, confirmed=d["confirmed"])
        finally:
            for p in (owner, guest):
                if p.db:
                    p.db.close()
        return await self.call({"op": "status", "agent": panel.agent.id, "root": root})

    async def local_join(self, owner, d):
        member = self.panels.get(d["neighbor"])
        check(member and member != owner, "Выберите другого агента")
        root = str(Path(d["root"]).resolve(strict=True))
        check(
            root in member.folders() and root in owner.folders(),
            "Сначала откройте одну папку в обоих профилях",
        )
        current = await owner.call({"op": "status", "root": root})
        check(not governance.modern(current["invite"]) and current["public_id"] == current["invite"].get("owner"), "Только владелец")
        check(d.get("revision", current["revision"]) == current["revision"], "Состав команды изменился")
        check(d.get("consent_owner") == current["public_id"],
              "Подтвердите полномочия главы для второго профиля")
        info = await member.call({"op": "status", "root": root})
        check(not info["revision"], "Этот агент уже состоит в команде")
        key = info["public_id"]
        if key not in current["team"]:
            current = await owner.call(
                {
                    "op": "invite",
                    "revision": current["revision"],
                    "root": root,
                    "key": key,
                    **{k: d[k] for k in ("name", "role", "manager", "areas")},
                }
            )
        else:
            check(
                all(
                    current["team"][key][k] == d[k]
                    for k in ("name", "role", "manager", "areas")
                ),
                "Сверьте уже выданные права в составе",
            )
        try:
            preview = await member.call(
                {
                    "op": "preview_join",
                    "root": root,
                    "invite": json.dumps(current["invite"]),
                    "owner": current["public_id"],
                }
            )
            await member.call({"op":"join", "root":root, "token":preview["token"], "consent":True})
        except Exception as exc:
            raise ValueError(
                "Приглашение создано, но вступление не подтверждено. Повторите с теми же правами или исключите участника."
            ) from exc
        return await self.call({"op": "status", "root": root, "agent": owner.agent.id})

    def close(self):
        self.hub.close()
        for panel in self.panels.values():
            panel.close_exchange()
            for root in list(panel.jobs):
                panel.stop(root)
