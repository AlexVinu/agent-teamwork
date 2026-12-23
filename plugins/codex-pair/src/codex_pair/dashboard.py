"""Private per-launch control panel. No remote HTTP interface."""

import asyncio
import json
import secrets
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer

from . import changes, consent, invites, maintenance, quarantine, reassignment, review
from .agents import DESKTOP_CLIENTS, PROVIDERS, Agent
from .local import LocalHub
from .membership import join_notice
from .privacy import safe_error
from .store import Project, check
from .tools import action, status

UI = Path(__file__).resolve().parents[2] / "ui"
ENTRY = UI.parent / "main.py"


class Panel:
    def __init__(self, home=None, agent=None, hub=None):
        self.hub = hub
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
        if op == "choose":
            if sys.platform == "darwin":
                command = [
                    "/usr/bin/osascript",
                    "-e",
                    'POSIX path of (choose folder with prompt "Agent Teamwork")',
                ]
            elif sys.platform == "win32":
                command = [
                    sys.executable,
                    "-I",
                    "-X",
                    "utf8",
                    "-c",
                    "from tkinter import Tk,filedialog; Tk().withdraw(); print(filedialog.askdirectory(mustexist=True))",
                ]
            elif shutil.which("zenity"):
                command = [
                    "zenity",
                    "--file-selection",
                    "--directory",
                    "--title=Agent Teamwork",
                ]
            elif shutil.which("kdialog"):
                command = ["kdialog", "--getexistingdirectory", str(Path.home())]
            else:
                raise ValueError(
                    "Нет диалога выбора папки. Введите полный путь вручную."
                )
            result = await asyncio.to_thread(
                subprocess.run,
                command,
                capture_output=True,
                encoding="utf-8",
                timeout=120,
                check=False,
            )
            return result.stdout.strip()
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
                    await p.create(d["name"] if d["mode"] == "owner" else None)
                await p.verify()
                self.remember([root] + [x for x in self.folders() if x != root])
            else:
                check(root in self.folders(), "Сначала выберите проект")
                await p.verify()
            if "revision" in d:
                check(d["revision"] == p.doc.get("revision"), "Состав команды изменился")
            result = None
            if op in ("preview_chat", "open_chat"):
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
            elif op == "invite":
                p.edit(
                    d["key"], {k: d[k] for k in ("name", "areas", "manager", "role")}
                )
            elif op == "remove":
                p.edit(d["key"], None)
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
                    expected=d.get("expected"),
                )
            elif op == "preview_reference":
                return changes.reference_plan(p, d["mode"], d["files"], d.get("repo"))
            elif op == "reference":
                changes.configure(p, d["mode"], d["files"], d.get("repo"), confirmed=d.get("confirmed"))
            elif op in ("preview_dispatch", "dispatch"):
                kind = {"send": "message", "delegate": "task", "answer": "answer", "edit": "task"}[d["action"]]
                args = dict(d["args"])
                if kind == "answer":
                    args["parent"] = args.pop("id")
                if op == "preview_dispatch":
                    if d["action"] == "edit":
                        check(p.doc["owner"] == p.code, "Только владелец")
                        args["text"] = changes.PREFIX + args["text"]
                    return p.dispatch_plan(p.prepare_packets(kind, **args))
                check(isinstance(d.get("confirmed"), dict), "Подтвердите отправку")
                if d["action"] == "edit":
                    result = changes.assign(p, **args, confirmed=d["confirmed"])
                else:
                    result = p.send(kind, **args, confirmed=d["confirmed"])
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
            elif op == "collect":
                result = await p.collect(d["batch"], 0)
            elif op == "assemble":
                result = review.assemble(p, d["ids"])
            elif op == "release":
                changes.release(p, d["id"], expected=d.get("expected"))
            elif op == "stop_auto":
                p.stop_auto()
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
                if d.get("network") in ("local", "mixed"):
                    self.hub.start(self.agent, root, count, d.get("presence") == "yes",
                                   mixed=d["network"] == "mixed", share_slot=d.get("share_slot") is True,
                                   gemini_text=gemini_text, report_stops=report_stops,epoch=epoch)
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
            edits = [
                dict(
                    zip(
                        ("id", "path", "base", "state", "detail", "sha"),
                        row,
                        strict=True,
                    )
                )
                for row in p.db.execute(
                    "SELECT e.*,r.sha FROM edits e LEFT JOIN results r ON r.id=e.id ORDER BY e.rowid DESC LIMIT 100"
                )
            ]
            return {
                **status(p),
                "folders": self.folders(),
                "policy_state": p.policy_state(),
                "roster_delivery": dict(p.db.execute(
                    "SELECT peer,status FROM q WHERE kind='roster' AND side='out'"
                )),
                "approvals": consent.pending(p),
                "chat_until": self.exchange.expires if self.exchange and
                    self.exchange.root == p.root and self.exchange.alive() else None,
                "running": self.running(root),
                "history": p.history(),
                "current_tasks": p.current_tasks(),
                "active_tasks": {
                    peer: count
                    for peer, count in p.db.execute(
                        "SELECT peer,count(*) FROM q WHERE kind='task' "
                        "AND status IN ('queued','waiting','received','running','delivered') "
                        "GROUP BY peer"
                    )
                },
                "board": p.timeline("task"),
                "chat": p.timeline("message"),
                "groups": p.progress(),
                "invite": p.doc,
                "active_link": invites.link(p),
                "result": result,
                "edits": edits,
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
        self.lock = threading.Lock()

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
                panel = Panel(agent.home, agent, self.hub)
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
        check(self.desktop or d["op"] not in ("open_chat", "preview_chat", "end_chat"),
              "Откройте настольную панель")
        panel = self.panels.get(d.get("agent"))
        check(panel, "Выберите аккаунт агента")
        if d["op"] == "list":
            await panel.agent.identity(b"panel")
        if d["op"] == "local_join":
            return await self.local_join(panel, d)
        result = await panel.call(d)
        if (
            isinstance(result, dict)
            and result.get("public_id")
            and result.get("invite", {}).get("owner") == result["public_id"]
        ):
            result["neighbors"] = [
                {"id": key, "provider": item.agent.provider}
                for key, item in self.panels.items()
                if item != panel and result["project"] in item.folders()
            ]
        return result

    async def local_join(self, owner, d):
        member = self.panels.get(d["neighbor"])
        check(member and member != owner, "Выберите другого агента")
        root = str(Path(d["root"]).resolve(strict=True))
        check(
            root in member.folders() and root in owner.folders(),
            "Сначала откройте одну папку в обоих профилях",
        )
        current = await owner.call({"op": "status", "root": root})
        check(current["public_id"] == current["invite"].get("owner"), "Только владелец")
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


def server(panel, token):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, body, mime="application/json", code=200):
            self.send_response(code)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'; object-src 'none'",
            )
            self.end_headers()
            self.wfile.write(body)

        def valid(self):
            return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

        def do_GET(self):
            names = {
                "/": ("index.html", "text/html"),
                "/app.js": ("app.js", "text/javascript"),
                "/app.css": ("app.css", "text/css"),
            }
            if not self.valid() or self.path not in names:
                return self.send_error(404)
            name, mime = names[self.path]
            self.respond((UI / name).read_bytes(), mime)

        def do_POST(self):
            # Drain a bounded request before closing. On Windows unread bytes
            # reset the TCP stream and can hide the actual 403 response.
            self.connection.settimeout(4)
            try:
                check(not self.headers.get("Transfer-Encoding")
                      and len(self.headers.get_all("Content-Length", [])) == 1, "Размер запроса")
                size = int(self.headers["Content-Length"])
                check(0 < size <= 1024 * 1024, "Размер запроса")
                raw = self.rfile.read(size)
                check(len(raw) == size, "Неполный запрос")
            except (OSError, ValueError):
                return self.send_error(400)
            if (
                not self.valid()
                or self.path != "/api"
                or self.headers.get("Origin") != "http://" + self.headers["Host"]
                or not secrets.compare_digest(
                    self.headers.get("Authorization", "").encode(), ("Bearer " + token).encode()
                )
            ):
                return self.send_error(403)
            try:
                body = json.loads(raw)
                check(not body.get("report_stops") and body.get("op") not in ("preview_approval", "approve_request", "dismiss_request"),
                      "Используйте настольную панель или терминал")
                with panel.lock:
                    maintenance.ready()
                    result = asyncio.run(panel.call(body))
                self.respond(json.dumps(result).encode())
            except Exception as exc:  # noqa: BLE001
                self.respond(
                    json.dumps(
                        {"error": safe_error(exc)}
                    ).encode(),
                    code=400,
                )

    class LoopbackServer(ThreadingHTTPServer):
        def server_bind(self):
            TCPServer.server_bind(self)
            self.server_name, self.server_port = self.server_address

    return LoopbackServer(("127.0.0.1", 0), Handler)


def launch():
    panel = Workspace()
    token = secrets.token_urlsafe(32)
    with server(panel, token) as srv:
        url = f"http://127.0.0.1:{srv.server_port}/#{token}"
        print("Agent Teamwork · Ctrl+C остановит панель и её подключения.", flush=True)
        if not webbrowser.open(url):
            raise ValueError("Не удалось открыть браузер. Используйте pair desktop.")
        try:
            srv.timeout = 0.3
            while not maintenance.stopping():
                srv.handle_request()
        finally:
            with panel.lock:
                panel.close()
