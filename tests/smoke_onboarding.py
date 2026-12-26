"""Two real desktop clients, synthetic identities and iroh on 127.0.0.1 only.

Run separately from unittest discovery in a graphical session. The folder picker and
the user-to-user copy handoff are simulated. No real clipboard or account is touched.
"""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import tkinter as tk
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "plugins/codex-pair/src"), str(ROOT / "tests")]
from codex_pair import agents, dashboard, desktop, local, permissions, project_connection as net, vault
from codex_pair.link import Link
from codex_pair.store import Project
from fake_vault import MemoryVault
from test_network_processes import addresses

ROUTES = ("head", "guest", "head-enroll", "guest-enroll")


def widgets(parent):
    for w in parent.winfo_children():
        yield w
        yield from widgets(w)


class Trial:
    def __init__(self, base, role, decline):
        self.decline = decline
        self.home = base / role
        self.home.mkdir()
        self.project = self.home / "Workshop"
        self.project.mkdir()
        self.base, self.role = base, role
        self.owner = role == "head"
        self.routes = json.loads((base / "routes").read_text())
        assert self.routes.keys() == set(ROUTES)
        for route in self.routes.values():
            host, port = route.split(":")
            assert host == "127.0.0.1" and port.isascii() and port.isdigit() and 0 < int(port) < 65536
        self.actions = []
        self.started = False
        self.completed = False
        self.read_clipboard = False
        self.submissions = []

    def choose(self, **kw):
        self.actions.append("folder")
        return str(self.project)

    def copy(self, text):
        assert self.owner and net.parse(text)
        marker = self.base / "writing"
        marker.write_text(text)
        marker.rename(self.base / "offer")

    def paste(self):
        assert not self.owner
        self.read_clipboard = True
        return (self.base / "offer").read_text()

    def install(self, stack):
        stack.enter_context(patch.object(Path, "home", return_value=self.home))
        stack.enter_context(patch.object(vault, "backend", return_value=MemoryVault()))
        stack.enter_context(patch.object(agents, "login", AsyncMock(return_value=self.role)))
        stack.enter_context(patch.object(net.iroh, "preset_n0", side_effect=AssertionError("external network")))
        stack.enter_context(patch("tkinter.filedialog.askdirectory", side_effect=self.choose))
        stack.enter_context(patch("tkinter.Misc.clipboard_clear"))
        stack.enter_context(patch("tkinter.Misc.clipboard_append", side_effect=self.copy))
        stack.enter_context(patch("tkinter.Misc.clipboard_get", side_effect=self.paste))
        stack.enter_context(patch.object(tk.Tk, "mainloop", lambda w: self.drive(w)))
        # Retain exactly the same invitation, application and two decisions, replacing only the route.
        for name in ("host", "preview", "enroll"):
            original = getattr(net, name)

            async def direct(*args, call=original, **kwargs):
                assert kwargs.pop("internet") is True
                kwargs.update(listen=self.routes[self.role + "-enroll"])
                if not self.owner:
                    kwargs.update(remote=self.routes["head-enroll"])
                return await call(*args, **kwargs)

            stack.enter_context(patch.object(net, name, direct))
        call = dashboard.Workspace.call

        async def route(workspace, request):
            if request["op"] == "dispatch":
                self.submissions.append((request["action"], request["args"]))
            if request["op"] == "start":
                assert request["network"] == "internet" and request["presence"] == "no"
                assert request["count"] == 0 and not request["report_stops"] and not request["share_slot"]
                assert not self.started
                self.started = True
                request = dict(request, network="local")
            try:
                return await call(workspace, request)
            except Exception as error:
                self.failed = error
                raise

        stack.enter_context(patch.object(dashboard.Workspace, "call", route))

        async def run(hub, agent, root, count, presence, mixed, share_slot, gemini_text, report_stops, epoch, blender):
            assert not any((count, presence, mixed, share_slot, gemini_text, report_stops, blender))
            project = Project(root, agent=agent)
            await project.verify()
            link = Link(project, epoch=epoch)
            routes = {key: self.routes["head" if member["name"] == "lead" else "guest"]
                      for key, member in project.team.items()}
            await link.start(listen=routes[project.code], routes=routes)

            async def serve():
                try:
                    async with asyncio.TaskGroup() as group:
                        for serve_one in (link.listen, link.outgoing, link.health):
                            group.create_task(serve_one())
                finally:
                    await link.close()
                    project.db.close()

            hub.tasks[agent.id, root] = hub.loop.create_task(serve())

        stack.enter_context(patch.object(local.LocalHub, "_start", run))

    def drive(self, window):
        self.window = window
        self.nav = window.navigation
        self.shell = self.nav.shell
        # Each role runs once at the real startup size and once at the minimum.
        if self.owner == self.decline:
            window.geometry("800x500")
        errors = []
        steps = self.steps()
        timeout = time.monotonic() + 120

        def fail(_kind, error, _trace):
            if not errors:
                print(self.role, repr(error), file=sys.stderr, flush=True)
                errors.append(error)
                window.destroy()

        def advance():
            if hasattr(self, "failed"):
                raise self.failed
            if time.monotonic() > timeout:
                raise TimeoutError((self.role, self.actions, self.current()))
            try:
                next(steps)
            except StopIteration:
                self.completed = True
                window.destroy()
                return
            window.after(50, advance)

        window.report_callback_exception = fail
        window.after(250, advance)
        tk.Misc.mainloop(window)
        if errors:
            raise errors[0]
        assert self.completed

    def current(self):
        return self.nav.current.title() if self.nav.current else self.shell.selected if self.shell.in_project else "home"

    def click(self, label):
        while True:
            matches = [w for w in widgets(self.window) if w.winfo_class() == "TButton" and w.winfo_ismapped()
                       and w.cget("text") == label and w.instate(["!disabled"])]
            if matches:
                break
            yield
        assert len(matches) == 1, (self.current(), label)
        target = matches[0]
        self.window.update_idletasks()
        self.visible(target, label)
        assert not any(isinstance(w, tk.Toplevel) for w in widgets(self.window))
        self.actions.append(label)
        print(self.role, len(self.actions), label, flush=True)
        target.invoke()
        yield

    def visible(self, target, label):
        x, y = target.winfo_rootx(), target.winfo_rooty()
        width, height = target.winfo_width(), target.winfo_height()
        assert width >= target.winfo_reqwidth() and height >= target.winfo_reqheight(), (
            self.current(), label, width, height, target.winfo_reqwidth(), target.winfo_reqheight())
        parent = target.master
        while parent:
            dx, dy = x - parent.winfo_rootx(), y - parent.winfo_rooty()
            assert dx >= 0 and dy >= 0 and dx + width <= parent.winfo_width() and dy + height <= parent.winfo_height(), (
                self.current(), label, parent.winfo_class(), dx, dy, width, height,
                parent.winfo_width(), parent.winfo_height())
            parent = parent.master

    def ready(self, title):
        while self.current() != title:
            yield

    def message(self, text):
        body, = [w for w in widgets(self.nav.current) if w.winfo_class() == "Text"]
        body.insert("1.0", text)
        self.actions.append("text")
        yield from self.click("Проверить отправку…")
        yield from self.click("Подтвердить")

    def update_until(self, predicate):
        while not predicate(self.shell.state):
            yield

    def prompt(self, peer):
        yield from self.click("Чат")
        chat = self.shell.chat
        assert chat.peer == peer and chat.mode == "delegate"
        self.visible(chat.submit, "Проверить отправку…")
        text = "Describe the lantern\nin three words"
        if self.owner:
            assert chat.submit.instate(["disabled"])
            chat.body.insert("1.0", text)
            yield from self.click("Проверить отправку…")
            yield from self.ready("Отправить из проекта")
            preview = next(w for w in widgets(self.nav.current) if w.winfo_class() == "Text")
            assert text in preview.get("1.0", "end") and peer in preview.get("1.0", "end")
            yield from self.click("Отмена")
            assert len(self.submissions) == 1 and chat.text() == text
            yield from self.click("Проверить отправку…")
            yield from self.click("Подтвердить")
            yield from self.update_until(lambda s: text in chat.log.get("1.0", "end") and not chat.text())
            assert self.submissions[-1] == ("delegate", {"to": "member", "text": text})
            yield from self.update_until(lambda s: "Copper teal lantern" in chat.log.get("1.0", "end"))
            assert not self.shell.state["chat"]
            (self.base / "direct").touch()
        else:
            assert chat.submit.instate(["disabled"]) and chat.body.cget("state") == "disabled"
            yield from self.update_until(lambda s: text in chat.log.get("1.0", "end"))
            row, = [r for r in self.shell.state["conversations"] if r["text"] == text]
            assert row["kind"] == "task" and row["peer"] == peer and chat.can_reply(row)
            assert not row["blender"] and not row["attachment"]
            tag = "reply:" + row["id"]
            index = chat.log.tag_ranges(tag)[0]
            chat.log.see(index)
            yield
            x, y, _, _ = chat.log.bbox(index)
            chat.log.event_generate("<Motion>", x=x + 2, y=y + 2)
            chat.log.event_generate("<Button-1>", x=x + 2, y=y + 2)
            yield from self.ready("Ответить")
            yield from self.message("Copper teal lantern")
            while not (self.base / "direct").exists():
                yield
        assert len(self.submissions) == 2 and not self.nav.current
        print(self.role, "direct prompt and reply, no local model, no group delivery", flush=True)

    def steps(self):
        if self.owner:
            yield from self.click("Создать проект")
            yield from self.ready("Создать проект")
            yield from self.click("Создать проект")
            yield from self.click("Пригласить участника")
            yield from self.click("Создать ссылку через интернет")
            yield from self.click("Копировать ссылку")
            yield from self.click("Принять заявку")
        else:
            yield from self.click("Присоединиться по ссылке")
            while not (self.base / "offer").is_file():
                yield
            assert not self.read_clipboard
            yield from self.click("Проверить ссылку из буфера")
            assert self.read_clipboard
            yield from self.click("Подтвердить вступление")
        yield from self.ready("Права участника")
        state = self.shell.state
        peer, = state["team"].keys() - {state["public_id"]}
        assert not permissions.any_exchange(state["policy"], peer)
        assert not state["running"] and not self.started
        if self.decline:
            yield from self.click("Пока не разрешать")
            yield from self.ready("team")
            assert not permissions.any_exchange(self.shell.state["policy"], peer)
            yield
            yield from self.click("Права участника")
            yield from self.click("В обе стороны")
            if self.owner:
                yield from self.click("Подтвердить права")
                expected = {side + "." + kind for side in ("in", "out") for kind in ("message", "task", "answer")}
            else:
                yield from self.click("Пока не разрешать")
                expected = set()
            yield from self.ready("team")
            yield from self.reopen(peer, expected)
            assert not self.started
            yield from self.click("Чат")
            if not self.owner:
                assert self.shell.chat.submit.instate(["disabled"]) and not self.shell.chat.areas
                assert not self.submissions
            print(self.role, "independent consent, no connection or automatic access", flush=True)
            return
        yield from self.click("Подтвердить права")
        yield from self.ready("Запуск связи")
        state = self.shell.state
        expected = {"out.task", "in.answer"} if self.owner else {"in.task", "out.answer"}
        assert set(state["policy"]["directions"][peer]) == expected
        assert not any((state["policy"]["files"], state["policy"]["auto"], state["running"], self.started))
        yield from self.click("Запустить связь через интернет")
        while not self.shell.state["running"]:
            yield
        assert self.started
        ready = len(self.actions)
        assert ready == (9 if self.owner else 6), self.actions
        print(self.role, "ready", ready, self.actions, flush=True)
        if self.owner:
            yield from self.click("Поручить задание")
            yield from self.message("Check the lantern")
            assert len(self.actions) == ready + 4
            yield from self.update_until(lambda s: any(
                task["side"] == "in" and task["kind"] == "answer" and task["text"] == "Lantern checked"
                for task in s["history"]))
            (self.base / "received").touch()
        else:
            yield from self.update_until(lambda s: any(row["text"] == "Check the lantern" for row in s["board"]))
            yield from self.click("Задания")
            task = self.shell.state["board"][0]["id"]
            table = next(w for w in widgets(self.shell.panes["board"]) if w.winfo_class() == "Treeview")
            table.selection_set(task)
            self.actions.append("select")
            yield from self.click("Ответить")
            yield from self.message("Lantern checked")
            while not (self.base / "received").exists():
                yield
        yield from self.prompt(peer)
        assert not self.nav.current
        yield from self.click("Настройки")
        yield from self.click("Остановить")
        while self.shell.state["running"]:
            yield
        yield from self.reopen(peer, expected)
        print(self.role, "delivered, stopped and reopened, no secondary windows", flush=True)

    def reopen(self, peer, expected):
        state = self.shell.state
        self.shell.project_menu.invoke(0)
        yield
        self.shell.recent_list.focus("0")
        self.shell.recent_list.selection_set("0")
        self.shell.open_recent(type("Return", (), {"type": tk.EventType.KeyPress}))
        yield from self.ready("team")
        assert self.shell.state["public_id"] == state["public_id"]
        assert set(self.shell.state["policy"]["directions"].get(peer, ())) == expected
        assert not self.shell.state["running"]
        assert not self.shell.state["policy"]["auto"]
        assert not any(isinstance(w, tk.Toplevel) for w in widgets(self.window))


def child(base, role, decline):
    with ExitStack() as stack:
        trial = Trial(base, role, decline)
        trial.install(stack)
        desktop.launch()


def check(scenario):
    with tempfile.TemporaryDirectory(prefix="teamwork-ui-") as folder:
        root = Path(folder).resolve()
        routes = addresses(SimpleNamespace(code=key) for key in ROUTES)
        assert len(set(routes.values())) == 4
        (root / "routes").write_text(json.dumps(routes))
        children = []
        try:
            for role in ("head", "guest"):
                children.append(subprocess.Popen(
                    [sys.executable, "-IB", "-X", "utf8", str(Path(__file__).resolve()), role, scenario], cwd=root,
                    env=dict(os.environ, HOME=folder, USERPROFILE=folder, FASTMCP_TELEMETRY_MODE="off"),
                    stdin=subprocess.DEVNULL,
                ))
            deadline = time.monotonic() + 150
            while any(child.poll() is None for child in children):
                if any(child.returncode not in (0, None) for child in children):
                    raise RuntimeError("The other test panel stopped")
                if time.monotonic() >= deadline:
                    raise TimeoutError("Desktop scenario")
                time.sleep(.2)
            assert all(child.returncode == 0 for child in children)
        finally:
            for child in children:
                if child.poll() is None:
                    child.terminate()
                    child.wait(timeout=10)


if __name__ == "__main__":
    if len(sys.argv) == 1:
        check("exchange")
        check("decline")
    else:
        assert len(sys.argv) == 3 and sys.argv[1] in ("head", "guest") and sys.argv[2] in ("exchange", "decline")
        assert Path.cwd().name.startswith("teamwork-ui-") and Path.home().resolve() == Path.cwd()
        child(Path.cwd(), sys.argv[1], sys.argv[2] == "decline")
