"""Run directly with the bundled interpreter and a graphical session."""

import sys
import tempfile
import threading
import time
import tkinter as tk
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(root / "scripts"), str(root / "plugins/codex-pair/src")]
import graphical
from codex_pair import appearance, desktop, ui_pages

original = tk.Tk.mainloop


def widgets(parent):
    for child in parent.winfo_children():
        yield child
        yield from widgets(child)


async def demo(self, request):
    if request["op"] == "connect":
        return {"provider": "codex", "id": "test", "folders": ["demo"]}
    if request["op"] == "stop_all":
        return {"stopped": True}
    assert request["op"] in ("open", "status")
    return sample()


def sample():
    return {
        "project": "demo",
        "folders": ["demo"],
        "revision": 1,
        "public_id": "alpha",
        "invite": {"owner": "alpha"},
        "team": {
            "alpha": {"name": "alpha", "areas": [], "manager": None, "role": "owner"},
            "beta": {
                "name": "beta",
                "areas": ["art"],
                "manager": "alpha",
                "role": "worker",
            },
            "gamma": {"name": "gamma", "areas": [], "manager": "alpha", "role": "worker"},
        },
        "policy": {"types": ["message", "task", "answer"], "auto": [], "files": []},
        "active_tasks": {},
        "isolated": [],
        "running": False,
        "worker": None,
        "accept_files": False,
        "history": [],
        "approvals": [{"id":"synthetic", "operation":"delegate"}],
        "board": [{"id":"outgoing", "peer":"beta", "side":"out", "status":"delivered", "text":"title"}],
        "chat": [],
        "edits": [],
        "groups": [{"batch":"demo","answered":1,"total":2}],
    }


def exercise_projects(window, invoke):
    dialogs = desktop.project_dialogs
    captured, copied = [], []

    def request(op, **fields):
        captured.append((op, fields))

    def modal():
        dialog = ui_pages.current(window)
        dialog.update_idletasks()
        assert dialog.winfo_reqwidth() <= 800 and dialog.winfo_reqheight() <= 750
        return dialog, [w for w in widgets(dialog) if w.winfo_class() == "TEntry"]

    dialogs.create(window, "demo", request)
    dialog, (title, name) = modal()
    options = [w for w in widgets(dialog) if w.winfo_class() == "TRadiobutton"]
    assert len(options) == 3 and options[2].instate(["selected"])
    options[1].invoke()
    assert title.get() == "Мой проект" and name.get() == "lead"
    title.delete(0, "end")
    name.delete(0, "end")
    title.insert(0, "Demo")
    name.insert(0, "alex")
    invoke(dialog, "Создать проект")
    op, fields = captured.pop()
    assert op == "open" and fields == dict(root="demo", mode="owner", name="alex", management="managed",
                                           project_title="Demo", visibility="listed")
    state = sample()
    state["invite"]["project"] = dict(title="Demo", visibility="listed", id="a"*64, creator="alpha")
    state["neighbors"] = [{"provider": "claude", "id": "neighbor"}]
    dialogs.invite(window, state, request, copied.append, local=True)
    dialog, fields = modal()
    fields[0].insert(0, "designer")
    invoke(dialog, "Профиль и задания…")
    editor, values = modal()
    assert values[0].get() == "designer"
    values[1].insert(0, "art")
    invoke(editor, "Отмена")
    assert ui_pages.current(window) is dialog and not fields[2].get()
    invoke(dialog, "Профиль и задания…")
    editor, values = modal()
    values[1].insert(0, "art")
    next(w for w in widgets(editor) if w.winfo_class() == "TCheckbutton"
         and w.cget("text") == "Выдавать задания").invoke()
    preset = '{"role":"Artist","status":"Busy","skills":["Drawing"],"instructions":"Review samples"}'
    with patch("tkinter.Misc.clipboard_get", return_value=preset), patch("codex_pair.ui_pages.askyesno", return_value=True):
        invoke(editor, "Вставить JSON")
    invoke(editor, "В приглашение")
    assert ui_pages.current(window) is dialog
    invoke(dialog, "Проверить добавление…")
    op, fields = captured.pop()
    assert op == "preview_local_project" and fields["neighbor"] == "neighbor"
    assert not fields["grant"]["head"] and not fields["grant"]["automatic"]
    assert fields["grant"]["routing"] == ["work"] and fields["grant"]["areas"] == ["art"]
    assert fields["grant"]["role"] == "Artist" and fields["grant"]["skills"] == ["Drawing"]
    assert fields["grant"]["status"] == "Busy" and fields["grant"]["instructions"] == "Review samples"
    dialogs.invite(window, state, request, copied.append)
    dialog, fields = modal()
    fields[0].insert(0, "artist")
    quick = next(w for w in widgets(dialog) if w.winfo_class() == "TRadiobutton"
                 and w.cget("text") == dialogs.AUTOMATIC)
    quick.invoke()
    head = next(w for w in widgets(dialog) if w.winfo_class() == "TCheckbutton")
    head.invoke()
    assert quick.instate(["disabled", "!selected"])
    head.invoke()
    quick.invoke()
    invoke(dialog, "Открыть приглашение через интернет…")
    review, _ = modal()
    assert not captured
    details = next(w for w in widgets(review) if w.winfo_class() == "Text")
    assert dialogs.INTERNET in details.get("1.0", "end") and details.cget("state") == "disabled"
    invoke(review, "Отмена")
    assert ui_pages.current(window) is dialog and not captured
    invoke(dialog, "Открыть приглашение через интернет…")
    review, _ = modal()
    invoke(review, "Подтвердить")
    op, fields = captured.pop()
    session = fields["session"]
    assert op == "project_session" and session.grant["automatic"]
    link = "teamwork://project/" + "a"*64 + "/" + "b"*64 + "/" + "c"*48
    session.render("Demo", link=link)
    dialog, _ = modal()
    assert session.image is None
    invoke(dialog, "Показать QR-код")
    assert session.image.width() > 100
    invoke(dialog, "Скрыть QR-код")
    invoke(dialog, "Копировать ссылку")
    invoke(dialog, "Копировать ID проекта")
    assert copied == [link, "a" * 64]
    invoke(dialog, "Отозвать ссылку")
    assert session.stopped.is_set()
    session.close()
    dialogs.invite(window, state, request, copied.append)
    dialog, fields = modal()
    fields[0].insert(0, "direct")
    invoke(dialog, "Профиль и задания…")
    editor, values = modal()
    for button in (w for w in widgets(editor) if w.winfo_class() == "TCheckbutton"):
        button.invoke()
    invoke(editor, "В приглашение")
    invoke(dialog, "Напрямую по IP…")
    route_dialog, (own,) = modal()
    own.insert(0, "127.0.0.1:41230")
    invoke(route_dialog, "Проверить приглашение…")
    review, _ = modal()
    summary = next(w for w in widgets(review) if w.winfo_class() == "Text").get("1.0", "end")
    assert dialogs.DIRECT in summary and dialogs.INTERNET not in summary
    assert dialogs.COMPATIBILITY in summary and "Выполнять задания · нет" in summary
    invoke(review, "Подтвердить")
    op, fields = captured.pop()
    host = fields["session"]
    assert host.grant["routing"] == []
    assert op == "project_session" and host.network == {"internet": False, "listen": "127.0.0.1:41230"}
    host.render("Demo", link=link)
    dialog, _ = modal()
    invoke(dialog, "Копировать адрес")
    assert copied.pop() == "127.0.0.1:41230"
    host.close()
    dialogs.connect(window, dict(state, revision=None), request, copied.append)
    dialog, (field, project_id) = modal()
    field.insert(0, link)
    project_id.insert(0, "a" * 64)
    invoke(dialog, "Напрямую по IP…")
    route_dialog, (own, remote) = modal()
    own.insert(0, "127.0.0.1:41231")
    remote.insert(0, "127.0.0.1:41231")
    with patch("codex_pair.ui_pages.showerror") as invalid:
        invoke(route_dialog, "Запросить условия")
        invalid.assert_called_once()
        assert not captured
    remote.delete(0, "end")
    remote.insert(0, "127.0.0.1:41230")
    invoke(route_dialog, "Запросить условия")
    op, fields = captured.pop()
    direct = fields["session"]
    assert op == "project_session" and direct.expected_id == "a" * 64
    assert direct.network == dict(internet=False, listen="127.0.0.1:41231", remote="127.0.0.1:41230")
    direct.close()
    dialogs.connect(window, dict(state, revision=None), request, copied.append)
    dialog, (field, project_id) = modal()
    field.insert(0, link)
    project_id.insert(0, "b" * 64)
    with patch("codex_pair.ui_pages.showerror") as invalid:
        invoke(dialog, "Проверить через интернет…")
        invalid.assert_called_once()
        assert not captured and dialog.winfo_exists()
    project_id.delete(0, "end")
    project_id.insert(0, "a" * 64)
    invoke(dialog, "Проверить через интернет…")
    op, fields = captured.pop()
    assert op == "project_session" and fields["session"].link == link
    assert fields["session"].expected_id == "a" * 64
    session = fields["session"]
    choice = dialogs.Future()
    offer = dict(project=dict(title="Demo", id="a"*64, creator="b"*64, visibility="listed"),
                 head=False, automatic=True, issuer="d"*64, name="lead",
                 history=[dict(heads=["b"*64, "d"*64])],
                 member=dialogs.roster.profile("guest", ["art"], role="Developer", routing=["work"],
                                               skills=["Terrain"], instructions="Read style guide"))
    session.events.put(("guest", dict(offer=offer, local="e"*64, root="demo"), choice))
    session.poll()
    text = next(w for w in widgets(session.page) if w.winfo_class() == "Text").get("1.0", "end")
    assert all(value in text for value in ("b"*64, "d"*64, "e"*64, "Проект неравноправный",
                                           "Terrain", "Read style guide", "Выдавать задания · нет"))
    assert link not in text and "c"*48 not in text
    invoke(session.box, "Отклонить")
    assert choice.result() is False
    session.close()
    assert not captured


def exercise_profile(window, invoke):
    from codex_pair import member_editor, profile_dialogs, project_roster

    state = sample()
    state["connection"] = {"title": "Project"}
    state["invite"].update(project=state["connection"], proof=[dict(heads=["alpha"])])
    state["team"] = {"alpha": project_roster.profile("alpha", [], head=True),
                     "beta": project_roster.profile("beta", ["art"])}
    state["participation"] = {"profile_change": None}
    calls = []

    def request(op, **fields):
        calls.append((op, fields))

    member_editor.editor(window, state, request, "beta")
    dialog = ui_pages.current(window)
    dialog.update_idletasks()
    entries = [w for w in widgets(dialog) if w.winfo_class() == "TEntry"]
    assert entries[0].instate(["readonly"])
    assert next(w for w in widgets(dialog) if w.winfo_class() == "TCombobox").instate(["disabled"])
    entries[2].delete(0, "end")
    entries[2].insert(0, "Designer")
    invoke(dialog, "Проверить изменения…")
    op, fields = calls.pop()
    assert op == "preview_project_profile" and fields["decision"] == "propose"
    assert fields["fields"]["member"]["role"] == "Designer"
    assert fields["fields"]["target"] == "beta"
    dialog.destroy()
    state["public_id"] = "beta"
    state["participation"]["profile_change"] = dict(stage="received", peer="alpha", delivery=None)
    profile_dialogs.show(window, state, request)
    dialog = ui_pages.current(window)
    dialog.update_idletasks()
    assert dialog.winfo_reqwidth() <= 800 and dialog.winfo_reqheight() <= 750
    for action in ("accept", "decline"):
        invoke(dialog, profile_dialogs.CHOICES[action] + "…")
        op, fields = calls.pop()
        assert op == "preview_project_profile" and fields["decision"] == action and fields["profile"] == "beta"
    dialog.destroy()


def exercise_contact(window, invoke):
    state = sample()
    state["policy"]["directions"] = {}
    state["policy_state"] = {"epoch": 7}
    state["project"] = str(root)
    calls = []

    def request(op, **fields):
        calls.append((op, fields))

    dialog = desktop.contact_access.editor(window, state, "beta", request)
    dialog.update_idletasks()
    assert dialog.winfo_reqwidth() <= 800 and dialog.winfo_reqheight() <= 750
    invoke(dialog, "Поручать")
    with patch("tkinter.filedialog.askopenfilenames", return_value=(str(root / "README.md"),)):
        invoke(dialog, "Добавить файлы…")
    invoke(dialog, "Проверить изменения…")
    op, fields = calls.pop()
    assert op == "preview_contact" and fields["files"] == ["README.md"]
    assert fields["key"] == "beta" and fields["epoch"] == 7
    assert set(fields["directions"]) == {"out.task", "in.answer", "out.file"}
    invoke(dialog, "Выполнять")
    invoke(dialog, "Проверить изменения…")
    assert calls.pop()[1]["directions"] == ["in.task", "out.answer"]
    invoke(dialog, "Закрыть обмен")
    invoke(dialog, "Проверить изменения…")
    _, fields = calls.pop()
    assert fields["directions"] == [] and fields["files"] == []
    assert not calls and not state["policy"]["directions"]
    dialog.destroy()


def exercise_models(window, invoke):
    from codex_pair import blender_panel, blender_process, contact_access

    state = sample()
    shell = window.navigation.shell
    assert "models" not in shell.navbuttons and "edits" in shell.navbuttons
    state.update(project=str(root), provider="codex", heads=["alpha"], paused=False,
                 connection={"id": "test"}, policy_state={"epoch": 3})
    state["policy"]["directions"] = {}
    calls = []

    def request(op, **fields):
        calls.append((op, fields))

    def current():
        popup = ui_pages.current(window)
        popup.update_idletasks()
        assert popup.winfo_reqwidth() <= 800 and popup.winfo_reqheight() <= 750
        return popup

    contact_access.quick(window, state, "beta", request)
    assert calls.pop()[0] == "preview_contact"
    invoke(current(), "Принимать модели…")
    popup = current()
    peer, = [w for w in widgets(popup) if w.winfo_class() == "TCombobox"]
    assert tuple(peer.cget("values")) == ("beta",)
    invoke(popup, "Проверить изменения…")
    op, fields = calls.pop()
    assert op == "preview_contact" and fields["blender"] == "assign" and not fields["daily"]
    assert fields["directions"] == ["out.task", "in.answer", "in.file"]
    popup.destroy()
    state["policy"].update(directions={"beta": fields["directions"]}, accept_from=["beta"])
    chat = shell.chat
    chat.update(state)
    chat.target.current(0)
    chat.pick(None)
    chat.kind.current(2)
    chat.pick_mode(None)
    assert chat.mode == "blender" and chat.areas == ["art"]
    chat.body.insert("1.0", "Lantern")
    chat.edit()
    with patch.object(chat, "send") as send:
        chat.submit.invoke()
    draft, = send.call_args.args
    assert draft.fields(state)["args"] == dict(to="beta", area="art", text="Lantern")
    chat.sent(draft)
    key, answer = "9" * 32, "8" * 32
    receipt = dict(id=answer, parent=key, peer="beta", text="Lantern", size=555,
                   kind="model", filename=".blend + .glb", commit="a" * 40)
    row = dict(id=key, incoming=receipt)
    state.update(conversations=[dict(id=answer, parent=key, peer="beta", side="in", status="received",
                                     kind="answer", text="Model", more=False, blender=True, attachment=False)],
                 edits=[row], models=[receipt], git=dict(mode="commit", branch="main"))
    chat.update(state)
    assert chat.log.tag_ranges("result:" + key)
    desktop.git_dialogs.incoming(window, state, request, row, owner=True)
    popup = current()
    stem, = [w for w in widgets(popup) if w.winfo_class() == "TEntry"]
    stem.delete(0, "end")
    stem.insert(0, "Art/Lantern")
    invoke(popup, "Проверить ветку…")
    op, fields = calls.pop()
    assert op == "preview_git" and fields["action"] == "result"
    assert fields["args"] == dict(id=key, stem="Art/Lantern")
    desktop.git_dialogs.incoming(window, state, request, row, owner=False)
    popup = current()
    assert not any(w.winfo_class() == "TEntry" for w in widgets(popup))
    popup.destroy()
    chat.update(shell.state)
    state["public_id"] = "beta"
    state["policy"].update(directions={}, accept_from=[])
    contact_access.quick(window, state, "alpha", request)
    assert calls.pop()[0] == "preview_contact"
    invoke(current(), "Создавать модели…")
    popup = current()
    invoke(popup, "Проверить изменения…")
    op, fields = calls.pop()
    assert op == "preview_contact" and fields["blender"] == "build" and fields["daily"] == 1
    assert fields["directions"] == ["in.task", "out.answer", "out.file"]
    popup.destroy()
    state["policy"].update(directions={"alpha": fields["directions"]}, auto=["alpha"], daily=1)
    with patch.object(blender_process, "find", return_value="example"), \
         patch.object(blender_process.Program, "select", return_value=blender_process.Program(Path("example"), ())):
        blender_panel.dialog(window, state, request, "build", start=True)
        popup = current()
        invoke(popup, "Запустить без подтверждения каждой модели")
    op, fields = calls.pop()
    assert op == "start" and fields["blender_from"] == "alpha" and fields["blender_program"] == "example"
    assert fields["count"] == 1 and fields["network"] == "local" and fields["expected"] == {"epoch": 3}
    assert not fields["share_slot"] and fields["presence"] == "no"
    state["models"] = [{"id": "a" * 32}]
    with patch("tkinter.filedialog.askdirectory", return_value=str(root)):
        blender_panel.save(window, state, ("a" * 32,), request)
    op, fields = calls.pop()
    assert op == "blender_save" and fields["destination"] == str(root / ("Blender-" + "a" * 12))
    assert not fields["repository"]
    with patch("tkinter.filedialog.askdirectory", return_value=str(root)):
        blender_panel.save(window, state, ("a" * 32,), request, repository=True)
    op, fields = calls.pop()
    assert op == "blender_save" and fields["repository"]
    with patch("codex_pair.ui_pages.askyesno", return_value=False):
        blender_panel.save(window, state, ("a" * 32,), request, discard=True)
    assert not calls


def exercise_git(window, invoke):
    state = sample()
    files = ["main.py", "test_main.py"]
    state["git"] = dict(mode="commit", branch="main", base="a" * 40, files=files)
    state["policy"]["files"] = files
    state["reservations"] = {"main.py": {"agent": "gamma"}}
    state["git_runtime"] = dict(git=True, gh=False, test_isolation=None)
    captured = []

    def request(op, **fields):
        captured.append((op, fields))

    desktop.dialogs.reference(window, state, request)
    dialog = ui_pages.current(window)
    delivery = next(w for w in widgets(dialog) if w.winfo_class() == "TCombobox")
    delivery.current(2)
    invoke(dialog, "Проверить эталон…")
    op, fields = captured.pop()
    assert op == "preview_reference" and fields["delivery"] == "iroh"
    desktop.dialogs.compose(window, state, request, "edit")
    dialog = ui_pages.current(window)
    box = next(w for w in widgets(dialog) if w.winfo_class() == "Listbox")
    box.selection_set(0, "end")
    next(w for w in widgets(dialog) if w.winfo_class() == "Text").insert("1.0", "Adjust both")
    invoke(dialog, "Проверить отправку…")
    op, fields = captured.pop()
    assert op == "preview_dispatch" and fields["action"] == "edit"
    assert [fields["args"]["file"], *fields["args"]["also"]] == files
    desktop.dialogs.compose(window, state, request, "edit")
    dialog = ui_pages.current(window)
    next(w for w in widgets(dialog) if w.winfo_class() == "Text").insert("1.0", "Create Coin")
    next(w for w in widgets(dialog) if w.winfo_class() == "TEntry").insert(0, "Assets/Coin.cs")
    invoke(dialog, "Проверить отправку…")
    op, fields = captured.pop()
    assert op == "preview_dispatch" and fields["args"]["file"] == "Assets/Coin.cs"
    assert fields["args"]["create_script"] and not fields["args"]["also"]
    desktop.git_dialogs.create(window, state, request)
    dialog = ui_pages.current(window)
    dialog.update_idletasks()
    assert dialog.winfo_reqwidth() <= 800 and dialog.winfo_reqheight() <= 750
    member, area, delivery = [w for w in widgets(dialog) if w.winfo_class() == "TCombobox"]
    assert member.get() == "beta"
    assert area.get() == "art"
    delivery.current(2)
    delivery.event_generate("<<ComboboxSelected>>")
    assert next(w for w in widgets(dialog) if w.winfo_class() == "TEntry").instate(["disabled"])
    box = next(w for w in widgets(dialog) if w.winfo_class() == "Listbox")
    assert "gamma" in box.get(0)
    box.selection_set(0, "end")
    next(w for w in widgets(dialog) if w.winfo_class() == "Text").insert("1.0", "Update")
    next(w for w in widgets(dialog) if w.winfo_class() == "TCheckbutton").invoke()
    invoke(dialog, "Проверить задачу…")
    op, fields = captured.pop()
    assert op == "preview_git" and fields["action"] == "start" and fields["args"] == {
        "delivery": "iroh", "files": files, "destination": None, "to": "beta",
        "text": "Update", "parallel": True, "full_history": False, "area": "art",
    }
    task = dict(id="1"*32, directory=None, files=files, live=True, agent="beta", state="review",
                received=True, sent=True, delivery="iroh", scope="snapshot", requested=False,
                undone=False, branch="teamwork/test", source="main", base="b"*40)
    artifact = dict(task, files=["Art/Lamp.glb", "Art/Lamp.blend"], scope="result", artifact="model")
    desktop.git_dialogs.manage(window, state, request, artifact)
    dialog = ui_pages.current(window)
    assert not any(w.winfo_class() == "TButton" and w.cget("text") == "Тесты…" for w in widgets(dialog))
    invoke(dialog, "Слияние…")
    op, fields = captured.pop()
    assert op == "preview_git" and fields["action"] == "merge"
    desktop.git_dialogs.manage(window, state, request, task)
    invoke(ui_pages.current(window), "Тесты…")
    dialog = ui_pages.current(window)
    next(w for w in widgets(dialog) if w.winfo_class() == "TEntry").insert(0, "test_main.py")
    invoke(dialog, "Проверить состав…")
    op, fields = captured.pop()
    assert op == "preview_git" and fields["action"] == "test"
    assert fields["args"]["tests"] == ["test_main.py"]
    state["git"].update(mode="pr", repo="demo/repo")
    stale = dict(task, live=False, renewable=True)
    desktop.git_dialogs.manage(window, state, request, stale, compare=True)
    dialog = ui_pages.current(window)
    assert {w.cget("text") for w in widgets(dialog) if w.winfo_class() == "TButton"} == {
        "Перепроверить…", "Снять резерв…", "Закрыть",
    }
    invoke(dialog, "Перепроверить…")
    op, fields = captured.pop()
    assert op == "preview_git" and fields["action"] == "renew" and fields["args"] == {"id": task["id"]}
    pending = dict(task, state="pending", scope="agent", context=files, received=False)
    state["edits"] = [dict(id=pending["id"], task=pending)]
    desktop.git_dialogs.manage(window, state, request, pending)
    invoke(ui_pages.current(window), "Переназначить…")
    invoke(ui_pages.current(window), "Проверить отправку…")
    op, fields = captured.pop()
    assert op == "preview_reassign" and fields == {"id": pending["id"], "to": "gamma", "revision": 1}
    for label, action, publication in [
        ("Черновик PR…", "pr-publish", None),
        ("Статус PR…", "pr-status", "published"),
        ("Сверить слияние PR…", "pr-inspect", "published"),
    ]:
        desktop.git_dialogs.manage(window, state, request, dict(task, publication=publication))
        dialog = ui_pages.current(window)
        dialog.update_idletasks()
        assert dialog.winfo_reqwidth() <= 800 and dialog.winfo_reqheight() <= 750
        invoke(dialog, label)
        op, fields = captured.pop()
        assert op == "preview_git" and fields["action"] == action and fields["args"] == {"id": task["id"]}
    state["git"]["mode"] = "branch"
    for label, action, publication in [
        ("Отправить ветку…", "branch-publish", None),
        ("Сверить ветку…", "branch-inspect", "published"),
    ]:
        desktop.git_dialogs.manage(window, state, request, dict(task, publication=publication))
        dialog = ui_pages.current(window)
        assert all("PR" not in w.cget("text") for w in widgets(dialog) if w.winfo_class() == "TButton")
        invoke(dialog, label)
        op, fields = captured.pop()
        assert op == "preview_git" and fields["action"] == action
    conflict = dict(action="merge", plan={"clean": False, "conflicts": {"main.py": "demo"}})
    desktop.git_dialogs.preview(window, conflict, lambda: captured.append(False))
    dialog = ui_pages.current(window)
    assert all(w.cget("text") != "Подтвердить" for w in widgets(dialog) if w.winfo_class() == "TButton")
    invoke(dialog, "Закрыть")
    assert not captured


def exercise_refresh(window, buttons):
    """A pending status read must not consume a click or replace a newer snapshot."""
    shell = window.navigation.shell
    requested, release = threading.Event(), threading.Event()
    calls = []

    async def delayed(workspace, request):
        calls.append(request["op"])
        if request["op"] == "status":
            requested.set()
            assert release.wait(5)
            return dict(sample(), revision=2)
        assert request["op"] == "start" and request["network"] == "local" and not request["count"]
        return dict(sample(), revision=3)

    shell.state["policy_state"] = {"epoch": 1}
    shell.select("settings")
    window.update_idletasks()
    with patch.object(desktop.Workspace, "call", delayed), patch.object(shell, "refresh", wraps=shell.refresh) as render:
        try:
            buttons["Обновить"].invoke()
            assert requested.wait(5)
            buttons["Обновить"].invoke()
            buttons["Права"].invoke()
            page = ui_pages.current(window)
            assert page and page.title() == "Права проекта"
            page.destroy()
            buttons["Локально"].invoke()
        finally:
            release.set()
        deadline = time.monotonic() + 5
        while shell.state["revision"] != 3 and time.monotonic() < deadline:
            window.update()
            time.sleep(.01)
        assert shell.state["revision"] == 3 and calls == ["status", "start"], calls
        assert all(call.args[0]["revision"] != 2 for call in render.call_args_list)
    shell.select("team")


def exercise_layout(window, menu, table):
    """Measure mapped controls, including each notebook tab, after real Tk layout."""
    shell = window.navigation.shell
    panel = window.navigation.main
    tabs = next(w for w in widgets(shell.panes["settings"]) if w.winfo_class() == "TNotebook")
    tracked = {"Чаты…", "Скрыть", "Остановить все связи", "Права", "Копировать JSON"}

    def buttons():
        window.update_idletasks()
        return [w for w in widgets(window) if w.winfo_ismapped() and w.winfo_class() in ("TButton", "TMenubutton")]

    def measure(size, lang, theme):
        visible = buttons()
        for control in visible:
            w, x = control.winfo_width(), control.winfo_rootx() - panel.winfo_rootx()
            h, y = control.winfo_height(), control.winfo_rooty() - panel.winfo_rooty()
            assert w >= control.winfo_reqwidth() and h >= control.winfo_reqheight() and x >= 0 and y >= 0 and (
                x + w <= panel.winfo_width() and y + h <= panel.winfo_height()
            ), (size, lang, theme, shell.selected, control.cget("text"), x, y, w, h,
                control.winfo_reqwidth(), control.winfo_reqheight())
        return visible

    def check_layout(expected, *, native=True):
        size = "%dx%d" % expected
        window.update()
        if native:
            actual = window.winfo_width(), window.winfo_height()
            assert actual == expected, (expected, actual, window.maxsize())
        actual = panel.winfo_width(), panel.winfo_height()
        assert actual == expected, (expected, actual)
        for lang, theme in (("Русский", 3), ("Русский", 4), ("English", 3), ("English", 4)):
            menu.invoke(lang)
            menu.invoke(theme)
            shell.home()
            assert len(measure(size, lang, theme)) == 5
            shell.show()
            found = {}
            for key, nav in shell.navbuttons.items():
                nav.invoke()
                assert shell.selected == key
                if key == "settings":
                    for tab in tabs.tabs():
                        tabs.select(tab)
                        for item in measure(size, lang, theme):
                            if item.cget("text") in tracked:
                                found[item.cget("text")] = (item.winfo_width(), item.winfo_reqwidth())
                    tabs.select(0)
                else:
                    measure(size, lang, theme)
                    if key == "team":
                        space = table.winfo_height()
                        assert space >= 128, (size, lang, theme, space)
            if lang == "Русский":
                assert set(found) == tracked, found
            print("Panel" if native else "Frame", size, lang, ("light", "dark")[theme - 3],
                  "roster", space, found, flush=True)

    available = appearance.panel_size(window)
    compact = min(1024, available[0]), min(640, available[1])
    for dimensions in dict.fromkeys(((800, 500), compact, available)):
        window.geometry("%dx%d" % dimensions)
        check_layout(dimensions)
    if available != (1120, 665):
        # A small desktop can cap a top-level window. Also lay out the entire
        # application frame at the reference size without changing the display.
        panel.pack_forget()
        try:
            panel.place(x=0, y=0, width=1120, height=665)
            check_layout((1120, 665), native=False)
        finally:
            panel.place_forget()
            panel.pack(fill="both", expand=True)
    menu.invoke("Русский")
    menu.invoke("Светлая тема")
    shell.select("team")
    window.update_idletasks()


def exercise(window):
    errors = []
    completed = []

    def step():
        controls = [w for w in widgets(window) if w.winfo_class() == "TButton"]
        if window.title() == "Agent Teamwork":
            buttons = {w.cget("text"): w for w in controls}
            qr = tk.PhotoImage(master=window, data=desktop.invites.qr_png("teamwork://invite/demo"))
            assert qr.width() == qr.height() > 100
            shell = window.navigation.shell
            if not completed:
                if not shell.cta.winfo_ismapped() or not all(b.winfo_ismapped() for b in shell.shortcuts.values()):
                    window.after(50, step)
                    return
                visible = [w for w in widgets(window) if w.winfo_ismapped()
                           and w.winfo_class() in ("TButton", "TMenubutton")]
                assert 3 <= len(visible) <= 5, [w.cget("text") for w in visible]
                shell.providers.invoke("Codex")
                completed.append("connect")
            elif completed == ["connect"] and shell.folders:
                shell.recent_list.focus("0")
                shell.recent_list.event_generate("<Return>")
                if not shell.recent_list.focus_get() == shell.recent_list:
                    shell.recent("demo")
                completed.append("open")
            table = next(w for w in widgets(shell.panes["team"]) if w.winfo_class() == "Treeview")
            if not table.exists("beta"):
                window.after(50, step)
                return
            exercise_refresh(window, buttons)
            search = next(w for w in widgets(window) if w.winfo_class() == "TEntry")
            search.insert(0, "ART")
            assert table.get_children() == ("beta",)
            table.selection_set("beta")
            buttons["Чаты…"].invoke()
            dialog = ui_pages.current(window)
            assert isinstance(dialog, ui_pages.Page) and dialog.title() == "Чаты приложений"
            dialog.destroy()
            desktop.activity.show(window,[{"event":"model_allowed","attachment":1,"id":"b"*32,
                                          "kind":"task","side":"in","timestamp":123}],lambda op: None)
            dialog = ui_pages.current(window)
            assert dialog.title()=="Журнал действий"
            events=next(w for w in widgets(dialog) if w.winfo_class()=="Treeview")
            assert len(events.get_children()) == 1
            query=next(w for w in widgets(dialog) if w.winfo_class()=="TEntry")
            query.insert(0,"no-such-event")
            assert not events.get_children()
            dialog.destroy()
            buttons["Карточка"].invoke()
            member = next(w for w in widgets(window)
                          if isinstance(w, ui_pages.Page) and "beta" in w.title())
            member.update_idletasks()
            assert member.winfo_reqwidth() <= 800
            sync = next(w for w in widgets(member)
                        if w.winfo_class() == "TButton" and w.cget("text") == "Синхронизировать")
            assert sync.instate(["!disabled"])
            member.destroy()
            board = next(w for w in widgets(window) if w.winfo_class() == "Treeview" and w.exists("outgoing"))
            board.selection_set("outgoing")
            buttons["Переназначить…"].invoke()
            dialog = ui_pages.current(window)
            assert (
                isinstance(dialog, ui_pages.Page)
                and dialog.title() == "Переназначить задание"
            )
            target = next(w for w in widgets(dialog) if w.winfo_class() == "TCombobox")
            assert tuple(target.cget("values")) == ("gamma",)
            dialog.destroy()
            buttons["Разделить…"].invoke()
            group = ui_pages.current(window)
            assert (
                isinstance(group, ui_pages.Page) and group.title() == "Разделить работу"
            )

            def invoke(dialog, label):
                next(
                    w
                    for w in widgets(dialog)
                    if w.winfo_class() == "TButton" and w.cget("text") == label
                ).invoke()

            invoke(group, "Добавить часть")
            edit = ui_pages.current(window)
            assert edit is not group and edit.title().endswith("1")
            next(w for w in widgets(edit) if w.winfo_class() == "Text").insert(
                "1.0", "test task"
            )
            invoke(edit, "Сохранить часть")
            assert ui_pages.current(window) is group
            parts = next(w for w in widgets(group) if w.winfo_class() == "Treeview")
            assert len(parts.get_children()) == 1
            invoke(group, "Убрать")
            assert not parts.get_children()
            invoke(group, "Импорт плана")
            paste = ui_pages.current(window)
            assert paste.title() == "Импорт плана"
            body = next(w for w in widgets(paste) if w.winfo_class() == "Text")
            body.insert("1.0", '[{"id":"a","text":"loop","after":["a"]}]')
            invoke(paste, "Проверить план")
            assert ui_pages.current(window) is paste and not parts.get_children()
            body.delete("1.0", "end")
            body.insert("1.0", '[{"id":"review","text":"check","review_of":"work"},{"id":"work","text":"write"}]')
            invoke(paste, "Проверить план")
            assert ui_pages.current(window) is group and len(parts.get_children()) == 2
            assert parts.set("1", "text") == "write" and str(parts.set("2", "check")) == "1"
            group.destroy()
            from codex_pair import planning

            planning.results(
                window,
                {
                    "batch": "demo",
                    "parts": [
                        {
                            "id": "sample",
                            "to": "beta",
                            "status": "answered",
                            "answer": "reply",
                            "text": "test result",
                        }
                    ],
                    "answered": 1,
                    "pending": 0,
                    "failed": 0,
                },
                lambda *a, **kw: None,
            )
            group = ui_pages.current(window)
            assert group.title() == "Сводка группы"
            assert "test result" in next(
                w for w in widgets(group) if w.winfo_class() == "Text"
            ).get("1.0", "end")
            group.destroy()
            for action, title in (
                ("Группы…", "Группы заданий"),
                ("Права", "Права проекта"),
                ("Настроить Git…", "Эталон Git"),
                ("Запросы MCP", "Запросы MCP"),
                ("Поручить", "Поручить задание"),
                ("Написать всем", "Общий чат"),
            ):
                buttons[action].invoke()
                dialog = ui_pages.current(window)
                assert isinstance(dialog, ui_pages.Page) and dialog.title() == title
                if action == "Права":
                    tabs = next(w for w in widgets(dialog) if w.winfo_class() == "TNotebook")
                    tabs.select(1)
                    page = tabs.nametowidget(tabs.select())
                    checks = [w for w in widgets(page) if w.winfo_class() == "TCheckbutton"]
                    assert len(checks) == 9 and checks[1].instate(["disabled"])
                    checks[0].invoke()
                    checks[1].invoke()
                    assert not checks[1].instate(["selected"])
                    choose = next(w for w in widgets(page) if w.winfo_class() == "TCombobox")
                    for i, enabled in ((1, True), (0, False)):
                        choose.current(i)
                        choose.event_generate("<<ComboboxSelected>>")
                        assert checks[1].instate(["selected"]) == enabled
                dialog.destroy()
            menu_button = next(w for w in widgets(window) if w.winfo_class() == "TMenubutton"
                               and w.cget("text") == "Настройки")
            menu = menu_button.nametowidget(menu_button.cget("menu"))
            menu.invoke("English")
            assert buttons["Права"].cget("text") == "Permissions"
            assert table.heading("#0","text") == "Member"
            menu.invoke("Dark theme")
            assert window.cget("background") == "#151d2b"
            buttons["Права"].invoke()
            dialog = ui_pages.current(window)
            assert dialog.title() == "Project permissions"
            dialog.destroy()
            menu.invoke("Русский")
            menu.invoke("Светлая тема")
            assert buttons["Права"].cget("text") == "Права"
            assert window.cget("background") == "#f5f7fb"
            search.delete(0, "end")
            exercise_layout(window, menu, table)
            table.selection_set("gamma")
            window.update_idletasks()
            buttons["Поручить задание"].invoke()
            dialog = ui_pages.current(window)
            assert next(w for w in widgets(dialog) if w.winfo_class() == "TCombobox").get() == "gamma"
            dialog.destroy()
            buttons["Права на файлы"].invoke()
            dialog = ui_pages.current(window)
            tabs = next(w for w in widgets(dialog) if w.winfo_class() == "TNotebook")
            assert tabs.tab(tabs.select(), "text") == "Файлы"
            dialog.destroy()
            chat = shell.chat
            shell.select("chat")
            window.update_idletasks()
            assert not chat.peer and chat.submit.instate(["disabled"])
            chat.target.current(0)
            chat.pick(None)
            assert chat.peer == "beta" and chat.areas == ["art"]
            chat.body.insert("1.0", "Only to beta")
            chat.target.current(1)
            chat.pick(None)
            assert chat.peer == "gamma" and not chat.text()
            chat.target.current(0)
            chat.pick(None)
            assert chat.text() == "Only to beta"
            chat.kind.current(1)
            chat.pick_mode(None)
            assert chat.mode == "send" and not chat.text()
            chat.update(dict(sample(), public_id="gamma"))
            assert not chat.text() and not chat.drafts and not chat.peer
            chat.update(shell.state)
            shell.select("team")
            exercise_git(window, invoke)
            assert {"Создать проект", "Присоединиться по ссылке", "Открыть проект…"} <= buttons.keys()
            exercise_projects(window, invoke)
            exercise_profile(window, invoke)
            exercise_contact(window, invoke)
            exercise_models(window, invoke)
            captured = []

            def save(dialog, revision, fields):
                captured.append((revision, fields))
                dialog.destroy()

            preset = {
                "role": "Custom",
                "status": "Ready",
                "skills": ["Design", "Review"],
                "instructions": "demo",
            }
            captured_profiles = []
            def capture(op, **fields):
                captured_profiles.append((op,fields))

            desktop.team_controls.create(window,"folder",capture)
            new_project=ui_pages.current(window)
            next(w for w in widgets(new_project) if w.winfo_class()=="TEntry").insert(0,"alice")
            radios=[w for w in widgets(new_project) if w.winfo_class()=="TRadiobutton"]
            assert len(radios)==2
            radios[1].invoke()
            invoke(new_project,"Создать команду")
            assert captured_profiles.pop()==("open",{"root":"folder","mode":"owner","management":"equal","name":"alice"})
            view=sample()
            view["invite"].update(revision=1,members=view["team"])
            desktop.team_controls.show(window,view,capture,lambda value: None)
            manage=ui_pages.current(window)
            assert manage.title()=="Настройки команды"
            invoke(manage,"Синхронизировать")
            op,fields=captured_profiles.pop()
            assert op=="preview_participation" and fields["decision"]=="sync"
            tabs=next(w for w in widgets(manage) if w.winfo_class()=="TNotebook")
            tabs.select(1)
            radios=[w for w in widgets(manage) if w.winfo_class()=="TRadiobutton"]
            radios[1].invoke()
            invoke(manage,"Проверить изменения…")
            op,fields=captured_profiles.pop()
            assert op=="preview_settings" and fields["data"]=={"decision":"rules","management":"equal","head":[]}
            manage.destroy()
            desktop.member_editor.editor(
                window, sample(), lambda op, **args: captured_profiles.append((op, args)), "beta"
            )
            profile = ui_pages.current(window)
            assert profile.title() == "Профиль участника"
            title = [w for w in widgets(profile) if w.winfo_class() == "TEntry"][2]
            title.delete(0, "end")
            title.insert(0, "Lead animator")
            invoke(profile,"Проверить изменения…")
            assert captured_profiles[0][0] == "preview_member"
            revised = captured_profiles[0][1]["member"]
            assert revised["routing"] == ["work"] and revised["role"] == "Lead animator"
            assert revised["areas"] == ["art"] and revised["manager"] == "alpha"
            profile.destroy()
            desktop.presets.editor(window, [dict(preset, version=3)], save)
            next(
                w
                for w in widgets(window)
                if w.winfo_class() == "TButton"
                and w.cget("text") == "Сохранить новую версию"
            ).invoke()
            assert captured == [(3, preset)]
            while ui_pages.current(window):
                ui_pages.current(window).destroy()
            assert not any(isinstance(w, tk.Toplevel) for w in widgets(window))
            completed[:] = ["panel"]
            window.tk.call(window.protocol("WM_DELETE_WINDOW"))
            return
        start = next(w for w in controls if w.cget("text") == "Установить")
        if not completed:
            languages = next(w for w in widgets(window) if w.winfo_class() == "TCombobox")
            languages.current(1)
            languages.event_generate("<<ComboboxSelected>>")
            assert window.title()=="Agent Teamwork · Setup" and start.cget("text")=="Install"
            languages.current(0)
            languages.event_generate("<<ComboboxSelected>>")
            assert start.cget("text")=="Установить"
            # Keep CI isolated from the real user menu.
            next(
                w
                for w in widgets(window)
                if w.winfo_class() == "TCheckbutton" and "меню" in w.cget("text")
            ).invoke()
            completed.append("started")
            start.invoke()
        if any(
            w.cget("text") == "Открыть панель" and not w.instate(["disabled"])
            for w in controls
        ):
            completed.append("setup")
            window.destroy()
        else:
            window.after(50, step)

    def fail(_kind, error, _trace):
        errors.append(error)
        window.destroy()

    window.report_callback_exception = fail
    window.after(100, step)
    window.after(30000, lambda: fail(None, TimeoutError(), None))
    original(window)
    if errors:
        raise errors[0]
    assert completed in (["panel"], ["started", "setup"])


def install(names, report, *, create_shortcut, registered):
    assert names == [] and not create_shortcut
    report("OK")


if __name__ == "__main__":
    with (
        tempfile.TemporaryDirectory() as home,
        patch.object(tk.Tk, "mainloop", exercise),
        patch("webbrowser.open", side_effect=AssertionError),
        patch("graphical.shortcut", side_effect=AssertionError),
    ):
        graphical.launch(
            install, lambda: {"codex": False, "claude": True, "gemini": False}, Path(home)
        )
        graphical.launch(
            install, lambda: {"codex": False, "claude": True, "gemini": False}, Path(home),
            bundled=False, intel=True,
        )
        with patch.object(desktop.Workspace, "call", demo), patch.object(Path, "home", return_value=Path(home)):
            desktop.launch()
