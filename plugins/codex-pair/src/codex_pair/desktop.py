"""Desktop controller. Tk stays on the main thread, Workspace owns the workers."""

import asyncio
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import (
    __version__,
    activity,
    appearance,
    blender_panel,
    changes,
    codex_profile,
    consent,
    contact_access,
    desktop_export,
    git_dialogs,
    governance,
    invites,
    language,
    maintenance,
    member_editor,
    permissions,
    planning,
    presets,
    project_dialogs,
    profile_dialogs,
    project_leadership,
    project_profiles,
    reassignment,
    screens,
    team_controls,
    transfer,
)
from . import controls as dialogs
from .dashboard import ENTRY, Workspace
from .directory import can_sync, card
from .language import tr
from .privacy import safe_error
from .screens import auto_label, messages, route_label, text_policy  # noqa: F401 - existing panel API


def launch():
    from . import ui_chat, ui_pages as pages, ui_shell
    from .ui_shell import button, flow
    import tkinter as tk
    from tkinter import filedialog, ttk
    from tkinter.scrolledtext import ScrolledText

    language.select("ru")
    window = tk.Tk()
    window.title("Agent Teamwork")
    window.minsize(*appearance.PANEL_MIN)
    window.geometry("%dx%d" % appearance.panel_size(window))
    nav = pages.Navigator(window)
    workspace = Workspace(desktop=True)
    folders = []
    settings = None
    pending_choice = None
    executor = ThreadPoolExecutor(max_workers=1)
    agent = None
    state = None
    busy = False
    status_read = None

    def manage_codex():
        nonlocal busy
        if busy:
            return
        login = not codex_profile.enabled(maintenance.BASE)
        panel = workspace.panels.get(agent)
        if login and (not panel or panel.agent.provider != "codex"):
            notice.set(tr("Сначала подключите профиль Codex"))
            return
        if appearance.active_count(workspace):
            notice.set(tr("Сначала остановите связь в панели"))
            return
        if not pages.askyesno(
            tr("Автоответы Codex…"),
            tr(codex_profile.LOGIN if login else codex_profile.LOGOUT),
            default="no",
            parent=window,
        ):
            return
        busy = True
        notice.set(tr("Завершите вход в браузере") if login else tr("Подождите…"))
        job = executor.submit(
            asyncio.run,
            codex_profile.manage(
                maintenance.BASE, login=login, agent=panel.agent if login else None
            ),
        )

        def finish():
            nonlocal busy
            if not job.done():
                window.after(100, finish)
                return
            busy = False
            try:
                job.result()
                notice.set(
                    tr(
                        "Отдельный вход подтверждён"
                        if login
                        else "Сессия автоответов завершена"
                    )
                )
            except (ValueError, RuntimeError, OSError) as error:
                notice.set(tr(safe_error(error)))

        finish()

    def move(mode, fields=None, approved=None):
        nonlocal busy
        if busy or not agent:
            notice.set(tr("Сначала подключите профиль"))
            return
        if workspace.panels[agent].agent.provider in desktop_export.CLIENTS:
            notice.set(tr("Профиль чата привязан к устройству"))
            return
        if fields is None:
            fields = transfer.choose(window, mode, state)
        if fields is None:
            return
        busy = True
        notice.set(tr("Подождите…"))
        task = transfer.native_operation(
            workspace.panels[agent].agent, mode, **fields, approved=approved
        )
        future = executor.submit(asyncio.run, task)

        def finish():
            nonlocal busy, state
            if not future.done():
                window.after(50, finish)
                return
            busy = False
            try:
                result = future.result()
            except Exception as exc:  # noqa: BLE001 - conceal private errors
                notice.set(tr(safe_error(exc)))
                return
            if approved is None:
                notice.set(tr("Проверьте параметры"))
                dialogs.confirm(
                    window,
                    tr("Перенос профиля"),
                    transfer.consent(mode, result),
                    lambda: move(mode, fields, result),
                )
            elif mode == "export":
                state = None
                render()
                notice.set(
                    tr(
                        "Профиль приостановлен. Храните зашифрованный файл отдельно от пароля."
                    )
                )
            else:
                request("open", root=fields["root"], mode="existing")

        finish()

    def request(op, *, exit_panel=False, parent=None, chat_draft=None, **fields):
        nonlocal busy, status_read
        if busy and op in ("stop_all", "stop", "stop_auto"):
            notice.set(tr("Остановка после текущей операции…"))
            target = (agent, (state or {}).get("project"))

            def retry_stop():
                if op == "stop_all" or target == (agent, (state or {}).get("project")):
                    request(op, exit_panel=exit_panel)

            window.after(100, retry_stop)
            return
        if busy or (not state and op not in ("open", "connect", "stop_all")):
            return
        # A read uses the same serial executor as a user action but must never
        # disable controls. Coalesce reads and discard a superseded result.
        if op == "status":
            if status_read is not None:
                return
            snapshot, page = state, nav.current
        else:
            status_read = None
            busy = True
            notice.set(tr("Подождите…"))
        data = dict(op=op, agent=agent, **fields)
        if state:
            data.setdefault("root", state["project"])
        future = executor.submit(asyncio.run, workspace.call(data))
        if op == "status":
            status_read = future

        def finish():
            nonlocal agent, state, busy, pending_choice, status_read
            if op == "status" and status_read is not future:
                return
            if not future.done():
                window.after(50, finish)
                return
            if op == "status":
                status_read = None
                if busy or state is not snapshot or nav.current is not page:
                    return
            else:
                busy = False
            previous = state
            if op == "project_session":
                fields["session"].close()
            try:
                result = future.result()
            except Exception as error:  # noqa: BLE001 - show worker errors in the window
                if op == "connect":
                    pending_choice = None
                notice.set(tr(safe_error(error)))
                if op == "preview_contact" and parent is not None and hasattr(parent, "failed_rights"):
                    if parent.winfo_exists():
                        parent.failed_rights(tr(safe_error(error)))
                    return
                if op in ("project_session", "local_project", "preview_local_project", "project_manage") or (
                    op == "open" and fields.get("project_title")
                ):
                    pages.showerror(tr("Проект"), tr(safe_error(error)), parent=window)
                    if op in ("project_session", "local_project"):
                        request("status")
                if parent is not None and parent.winfo_exists():
                    pages.showerror(
                        parent.title(), tr(safe_error(error)), parent=parent
                    )
                return
            if op == "audit":
                notice.set(tr("Журнал действий"))
                activity.show(window, result, request)
                return
            if op == "forget":
                state = None
                search.set("")
                folders[:] = result
                render()
                settings.update(previous, state)
                notice.set(tr("Проект скрыт. История и настройки сохранены."))
                return
            if op == "preview_git":
                notice.set(tr("Проверьте параметры"))
                git_dialogs.preview(window, result, lambda: request("apply_git", **fields, confirmed=result))
                return
            if op == "preview_assemble":
                notice.set(tr("Проверьте параметры"))
                dialogs.confirm(
                    window,
                    tr("Собрать правки"),
                    dialogs.assembly_summary(result),
                    lambda: request("assemble", **fields, confirmed=result),
                )
                return
            if op == "preview_local_project":
                notice.set(tr("Проверьте параметры"))
                dialogs.confirm(
                    window, tr("Подключить профиль этого компьютера"), project_dialogs.local_summary(result),
                    lambda: request("local_project", **fields, confirmed=result),
                )
                return
            if op == "preview_project_profile":
                if parent is not None and parent.winfo_exists():
                    notice.set(tr("Проверьте параметры"))
                    dialogs.confirm(
                        parent, tr("Профиль участника"), profile_dialogs.summary(result),
                        lambda: request("apply_project_profile", parent=parent, **fields, confirmed=result),
                    )
                return
            if op == "preview_project_resolution":
                if parent is not None and parent.winfo_exists():
                    dialogs.confirm(
                        parent, tr("Согласовать состав…"), project_dialogs.resolution_summary(result),
                        lambda: request("project_resolution", parent=parent, **fields, confirmed=result),
                    )
                return
            if op == "preview_contact":
                if parent is not None and parent.winfo_exists():
                    notice.set(tr("Проверьте параметры"))
                    if hasattr(parent, "preview_rights"):
                        parent.preview_rights(result, fields)
                        return
                    dialogs.confirm(
                        parent, tr("Права участника"), contact_access.summary(result),
                        lambda: request("apply_contact", parent=parent, **fields, confirmed=result),
                    )
                return
            if op == "lookup_neighbor":
                member_editor.editor(
                    window,
                    state,
                    request,
                    result["key"],
                    initial={
                        "name": fields["name"],
                        "areas": fields["areas"],
                    },
                )
                return
            if op in ("preview_settings", "preview_participation"):
                if parent is not None and not parent.winfo_exists():
                    return
                decision = op == "preview_settings"
                if decision:
                    details = team_controls.settings.summary(result)
                elif fields["decision"] == "sync":
                    details = team_controls.settings.sync_summary(result)
                elif fields["decision"] == "approve-heads":
                    details = project_leadership.summary(result)
                else:
                    details = (tr(team_controls.PARTICIPATION[fields["decision"]])
                               + "\n\n" + json.dumps(result, ensure_ascii=False, indent=2))
                notice.set(tr("Проверьте параметры"))
                dialogs.confirm(
                    parent or window,
                    tr("Настройки команды"),
                    details,
                    lambda: request(
                        "apply_settings" if decision else "apply_participation",
                        parent=parent,
                        **fields,
                        confirmed=result,
                    ),
                )
                return
            if op == "preview_member":
                if parent is not None and parent.winfo_exists():
                    notice.set(tr("Проверьте параметры"))
                    dialogs.confirm(
                        parent,
                        tr("Профиль участника"),
                        member_editor.summary(result),
                        lambda: request(
                            "save_member", parent=parent, **fields, confirmed=result
                        ),
                    )
                return
            if op == "preview_group":
                if parent is not None and parent.winfo_exists():
                    notice.set(tr("Проверьте параметры"))
                    dialogs.confirm(
                        parent,
                        tr("Группы заданий"),
                        planning.summary(result),
                        lambda: request(
                            "dispatch_group", parent=parent, **fields, confirmed=result
                        ),
                    )
                return
            if op == "preview_chat":
                notice.set(tr("Проверьте параметры"))
                dialogs.confirm(
                    window,
                    tr("Чаты приложений"),
                    desktop_export.summary(result),
                    lambda: request("open_chat", **fields, confirmed=result),
                )
                return
            if op == "end_chat":
                state["chat_until"] = None
                render()
                notice.set(tr("Обмен закрыт"))
                return
            if op == "preview_approval":
                notice.set(tr("Проверьте параметры"))
                dialogs.confirm(
                    window,
                    tr("Запросы MCP"),
                    consent.summary(result),
                    lambda: request("approve_request", **fields, confirmed=result),
                )
                return
            if op == "preview_cancel_task":
                notice.set(tr("Проверьте параметры"))
                dialogs.confirm(
                    window, tr("Отменить задание"), reassignment.cancel_summary(result),
                    lambda: request("cancel_task", **fields, confirmed=result),
                )
                return
            if op == "preview_reassign":
                notice.set(tr("Проверьте параметры"))
                dialogs.confirm(
                    window,
                    tr("Переназначить задание"),
                    reassignment.summary(result),
                    lambda: request("reassign", **fields, confirmed=result),
                )
                return
            if op in ("preview_dispatch", "preview_reference"):
                dispatch = op == "preview_dispatch"
                if chat_draft and not chat_draft.matches(result):
                    notice.set(tr(ui_chat.CHANGED))
                    return
                summary = (
                    dialogs.dispatch_summary(result)
                    if dispatch
                    else git_dialogs.reference_summary(result)
                )
                if chat_draft:
                    summary = tr(ui_chat.MODES[chat_draft.mode]) + "\n\n" + summary
                    if chat_draft.mode == "delegate":
                        summary += "\n\n" + tr(ui_chat.PRIVATE)
                    if not state["running"] and not state.get("worker"):
                        summary += "\n\n" + tr(ui_chat.OFFLINE)
                notice.set(tr("Проверьте параметры"))
                dialogs.confirm(
                    window,
                    tr("Отправить из проекта")
                    if dispatch
                    else tr("Изменить эталон Git"),
                    summary,
                    lambda: request(
                        "dispatch" if dispatch else "reference",
                        chat_draft=chat_draft,
                        **fields,
                        confirmed=result,
                    ),
                )
                return
            if op == "preview_join":
                notice.set(tr("Вступление отменено"))
                if pages.askyesno(
                    tr("Вступление в проект"),
                    result["warning"] + tr("\n\nПринять условия и вступить?"),
                    default="no",
                    parent=window,
                ):
                    request("join", token=result["token"], consent=True)
                return
            if op == "stop_all":
                settings.update()
                if exit_panel:
                    settings.destroy()
                    window.destroy()
                else:
                    if state:
                        state["chat_until"] = None
                        state["running"] = False
                        state["worker"] = None
                        render()
                    notice.set(
                        tr(
                            "Подключения этой панели остановлены. Внешние процессы работают независимо."
                        )
                    )
                return
            if op in ("connect", "open"):
                search.set("")
                presence.set(False)
                share_slot.set(False)
                report_stops.set(False)
            if op == "connect":
                state = None
                agent = result["id"]
                identity.set(result["provider"].title() + " · " + agent[:7])
                folders[:] = result["folders"]
                notice.set(tr("Выберите папку проекта"))
            else:
                state = result
                folders[:] = state["folders"]
                if op != "status":
                    notice.set(tr("Проект · ") + state["project"])
            render()
            settings.update(previous, state)
            if op == "connect":
                if pending_choice is not None:
                    mode, pending_choice = pending_choice, None
                    choose(mode)
                return
            if op == "open":
                shell.show()
            if op == "dispatch" and chat_draft:
                chat.sent(chat_draft)
                notice.set(tr("Добавлено в очередь") + " · " + chat_draft.name)
                return
            if op == "apply_project_profile":
                if parent is not None and parent.winfo_exists():
                    parent.destroy()
                change = state["participation"].get("profile_change")
                if change:
                    notice.set(tr(profile_dialogs.LABELS[change["stage"]]))
                elif fields["decision"] == "dismiss":
                    notice.set(tr("Предложение убрано"))
                else:
                    notice.set(tr("Изменения будут доставлены участникам при следующей связи."))
                return
            if op == "project_resolution":
                if parent is not None and parent.winfo_exists():
                    parent.destroy()
                notice.set(tr("Изменения будут доставлены участникам при следующей связи."))
                return
            if op == "apply_contact":
                choice = getattr(parent, "connection_choice", None)
                if parent is not None and parent.winfo_exists():
                    parent.destroy()
                    if choice is not None and screens.overview(state).can_start and not state["paused"]:
                        project_dialogs.start_choice(window, state, request, internet=choice)
                notice.set(tr("Права участника сохранены. Связь и автоответы не запускаются автоматически."))
                return
            if op == "blender_save":
                notice.set(tr("Модель сохранена. Открывайте с отключённым автозапуском скриптов.") + " · "
                           + fields["destination"])
                return
            if op == "blender_discard":
                notice.set(tr("Модель удалена из очереди."))
                return
            if op == "open" and fields.get("mode") == "member" and not fields.get("legacy") and not state["revision"]:
                project_dialogs.connect(window, state, request, copy)
                return
            if op in ("project_session", "local_project"):
                message = {
                    "joined": "Участник в проекте. Выберите права и отдельно запустите связь.",
                    "declined": "Вступление отклонено.",
                    "unconfirmed": "Участник добавлен. Подтверждение доставки не получено.",
                    "stopped": "Окно подключения закрыто. Проверьте текущий состав.",
                }[state["result"] or "joined"]
                notice.set(tr(message))
                if op == "local_project" or state["result"] == "joined":
                    session = fields.get("session")
                    peer = session.peer if session else None
                    if not peer:
                        added = state["team"].keys() - previous["team"].keys() - {state["public_id"]}
                        peer = next(iter(added)) if len(added) == 1 else None
                    if peer and contact_access.available(state, peer):
                        team.selection_set(peer)
                        team.see(peer)
                        internet = None if session else False
                        if session and session.network["internet"]:
                            internet = True
                        contact_access.quick(window, state, peer, request, connection=internet)
                elif state["result"] == "unconfirmed":
                    pages.showwarning(tr("Проект"), tr(message), parent=window)
                return
            if op == "apply_git":
                done = state["result"]
                if fields["action"] == "initialize":
                    notice.set(tr("Создан локальный Git. Выберите результат для проверки."))
                    return
                if tables["edits"].exists(done["id"]):
                    tables["edits"].selection_set(done["id"])
                    tables["edits"].see(done["id"])
                if fields["action"] == "result":
                    notice.set(tr("Ветка готова к проверке. Выберите «Открыть результат»."))
                elif fields["action"] in ("pr-inspect", "branch-inspect"):
                    next_step = done["confirmation"]
                    git_dialogs.preview(window, next_step, lambda: request(
                        "apply_git", action=next_step["action"], args={"id": done["id"]},
                        revision=state["revision"], confirmed=next_step,
                    ))
                else:
                    git_dialogs.outcome(window, fields["action"], done)
                return
            if op == "assemble":
                bundle = state["result"]
                pages.showinfo(
                    tr("Локальная ветка создана"),
                    bundle["branch"] + "\n" + bundle["commit"],
                    parent=window,
                )
                return
            if op in ("apply_settings", "apply_participation"):
                if parent is not None and parent.winfo_exists():
                    parent.destroy()
                if state["result"].get("pending"):
                    notice.set(tr("Ожидаются подписи"))
                    team_controls.show(window, state, request, copy)
                elif state["result"].get("decision") in ("sync", "approve-heads"):
                    notice.set(
                        tr(
                            "Настройки поставлены в очередь. Для передачи нужна активная связь."
                        )
                    )
                else:
                    notice.set(tr("Настройки применены"))
                return
            if op == "save_member":
                if parent is not None and parent.winfo_exists():
                    parent.destroy()
                return
            if op == "dispatch_group":
                if parent is not None and parent.winfo_exists():
                    parent.destroy()
                request("collect", batch=state["result"][0]["batch"])
                return
            if op == "collect":
                planning.results(window, state["result"], request)
                return
            if op == "stop_auto":
                notice.set(
                    tr(
                        "Автоответы отключены до нового запуска связи. Уже переданные ответы отозвать нельзя."
                    )
                )
            if op == "open_chat":
                tip = (
                    tr(
                        "В чате вызовите pair_inbox, затем pair_answer. Проверьте ответ в разделе «Запросы MCP»."
                    )
                    if fields.get("task")
                    else tr(
                        "В чате вызовите pair_send для участника {name}. Проверьте сообщение в разделе «Запросы MCP»."
                    ).format(name=fields["to"])
                )
                pages.showinfo(tr("Обмен открыт на 10 минут"), tip, parent=window)
            if op in ("issue_link", "reply_link"):
                show_link(state["result"])
            elif op == "approve_link":
                notice.set(
                    tr("Участник добавлен. Передайте ему обновлённый JSON состава.")
                )
            if op in ("read", "review"):
                content = state["result"]
                preview = pages.Page(window)
                preview.title(
                    tr("Внешние данные · ")
                    + (content["path"] if op == "review" else tr("Сообщение"))
                )
                body = ScrolledText(preview, wrap="none" if op == "review" else "word")
                body.pack(fill="both", expand=True)
                body.insert(
                    "1.0", content["diff"] if op == "review" else content["text"]
                )
                if op == "read" and "file" in content:
                    for attachment in (content["file"], *content["file"].get("related", [])):
                        body.insert("end", tr("\n\nВнешнее вложение · ") + attachment["name"] + "\n\n")
                        body.insert("end", consent.escaped(attachment["content"]))
                body.configure(state="disabled")

        finish()

    def preset(dialog=None, expected=None, fields=None):
        nonlocal busy
        if busy or not state:
            return
        busy = True
        notice.set(tr("Проверка профиля…"))
        task = presets.drafts(
            workspace.panels[agent],
            state["project"],
            state["public_id"],
            expected=expected,
            fields=fields,
        )
        future = executor.submit(asyncio.run, task)

        def finish():
            nonlocal busy
            if not future.done():
                window.after(50, finish)
                return
            busy = False
            try:
                history = future.result()
            except Exception as exc:  # noqa: BLE001 - handle worker errors on the Tk thread
                notice.set(safe_error(exc))
                pages.showerror(
                    tr("Пресет"),
                    safe_error(exc),
                    parent=dialog if dialog and dialog.winfo_exists() else window,
                )
                return
            if fields is None:
                notice.set(tr("Локальный черновик"))
                presets.editor(window, history, preset)
            else:
                if dialog.winfo_exists():
                    dialog.destroy()
                notice.set(
                    tr("Черновик сохранён · версия ") + str(history[0]["version"])
                )

        finish()

    def render_agents(*_):
        selected = team.selection()
        scroll = team.yview()[0]
        collapsed = {
            k
            for k in (state or {}).get("team", {})
            if team.exists(k) and team.get_children(k) and not team.item(k, "open")
        }
        team.delete(*team.get_children())
        for parent, key, name, values in screens.agents(state, search.get()):
            contact = values[4]
            if contact in (tr("Нет обмена"), tr("Запрещён"), tr("Разрешён")):
                contact = tr("Неизвестно")
            values = (*values[:4], contact, *values[5:], tr(contact_access.local_mode(state, key)))
            team.insert(parent, "end", iid=key, text=name, open=key not in collapsed, values=values)
        team.yview_moveto(scroll)
        if selected and team.exists(selected[0]):
            team.selection_set(selected[0])

    def render():
        shell.refresh(state, folders, bool(agent))
        chat.update(state)
        render_agents()
        for key, table in tables.items():
            previous = table.selection()
            scroll = table.yview()[0]
            table.delete(*table.get_children())
            if not state:
                continue
            for item_id, values in screens.rows(state, key):
                table.insert("", "end", iid=item_id, values=values)
            if key == "edits":
                tested = any(row.get("task", {}).get("tests") for row in state.get("edits", ()))
                table.configure(displaycolumns="#all" if tested else (0, 1, 2, 4))
            retained = [key for key in previous if table.exists(key)]
            if retained:
                table.selection_set(*retained)
                table.yview_moveto(scroll)
        view = screens.overview(state)

        def enable(button, enabled):
            button.configure(state="normal" if enabled else "disabled")

        for control in owner_actions:
            enable(control, view.owner)
        cfg = (state or {}).get("git", {})
        enable(queue_edit, view.owner and cfg.get("mode") in changes.TASK_MODES
               and cfg.get("delivery") != "local")
        for control in project_actions:
            enable(control, bool(state))
        scoped = bool((state or {}).get("connection"))
        build = scoped and state.get("provider") == "codex" and not state.get("paused")
        enable(model_start, build and view.can_start)
        joining = bool(state) and not view.has_roster
        change = scoped and state["participation"].get("profile_change")
        title = profile_dialogs.REVIEW if change else profile_dialogs.EDIT if scoped else "Участник…"
        member_button.configure(text=tr("Подключиться…" if joining else title))
        enable(member_button, joining or (bool(change or view.owner) and not state.get("paused")))
        invite_button.configure(text=tr("Пригласить участника" if scoped else "QR / ссылка"))
        enable(invite_button, bool(state) and (view.head if scoped else True))
        enable(join_file, bool(state) and not scoped)
        enable(join_json, bool(state) and not scoped)
        git_summary.set(git_dialogs.status(state, view.owner) if state else "")
        git_enabled = view.owner and cfg.get("mode") in changes.TASK_MODES
        setup_git.master.show(setup_git, view.owner)
        git_start.master.show(git_start, git_enabled and bool(cfg.get("files")))
        queue_edit.master.show(queue_edit, git_enabled and cfg.get("delivery") != "local")
        update_results()
        enable(quarantine_button, view.head)
        enable(copy_settings_button, view.has_roster and not scoped)
        for widget in (join_file, join_json, copy_settings_button):
            widget.master.show(widget, bool(state) and not scoped)
        member_button.master.show(member_button, joining or bool(change or view.owner))
        model_start.master.show(model_start, build and bool(blender_panel.choices(state, "build", ready=True)))
        invite_button.master.show(invite_button, not scoped or view.head)
        route.set(view.connection)
        worker = (state or {}).get("worker") or {}
        online = bool(state and state["running"])
        if state and state.get("paused"):
            label = "Приостановлен"
        elif worker.get("reconnecting") or worker.get("model_error"):
            label = "Проверьте связь"
        elif online:
            label = "Связь запущена"
        else:
            label = "Внешний процесс" if worker else "Связь выключена"
        connection.set(tr(label))
        shell.connection.configure(style="Online.TButton" if label == "Связь запущена" else "Quiet.TButton")
        auto_summary.set(view.automatic)
        stats.set(view.stats)
        enable(stop_generation, view.can_stop_auto)
        enable(stop, view.can_stop)
        for action in starts:
            enable(action, view.can_start and (not view.manual or action is starts[0]))
        update_contact()
        for bar in (team_actions, manage_actions, legacy, *toolbars):
            bar.schedule()

    def choose(mode):
        nonlocal pending_choice
        if busy:
            return
        if not agent:
            pending_choice = mode
            request("connect", provider="codex")
            return
        path = filedialog.askdirectory(parent=window, title=tr("Папка проекта на этом устройстве"), mustexist=True)
        if path:
            if mode == "project":
                project_dialogs.create(window, path, request)
            elif mode == "owner":
                team_controls.create(window, path, request)
            else:
                request("open", root=path, mode="member" if mode == "legacy" else mode,
                        name=None, legacy=mode == "legacy")

    def advanced():
        if busy:
            return
        page = pages.Page(window, tr("Дополнительные действия"))
        body = ttk.Frame(page, padding=22)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text=tr("Команды прежнего формата"), style="Section.TLabel").pack(anchor="w")
        ttk.Label(body, wraplength=620, text=tr(
            "Для существующих команд с ключами, QR и JSON. Новый проект использует одноразовую ссылку."
        )).pack(anchor="w", pady=12)

        def open_mode(mode):
            page.destroy()
            choose(mode)

        actions = flow(body)
        button(actions, tr("Создать команду"), lambda: open_mode("owner"))
        button(actions, tr("Я участник"), lambda: open_mode("legacy"))
        ttk.Label(body, text=tr("Приложение"), style="Strong.TLabel").pack(anchor="w", pady=10)
        button(flow(body), tr("Обновить плагин…"), select_update)

    def close():
        if nav.current:
            nav.back()
            return
        if busy:
            window.bell()
            return
        if appearance.active_count(workspace):
            choice = pages.askyesnocancel(
                tr("Активная связь"),
                tr(
                    "Остановить все подключения панели и выйти?\nНет — свернуть окно и сохранить связь."
                ),
                parent=window,
            )
            if choice is None:
                return
            if not choice:
                settings.minimize()
                return
        request("stop_all", exit_panel=True)

    notice = tk.StringVar(window)
    connection = tk.StringVar(window)
    route = tk.StringVar(window)
    identity = tk.StringVar(window, value="Codex")

    def show_network():
        shell.select("settings")
        preferences.select(config)

    shell = ui_shell.Shell(nav, identity, connection, notice, choose,
                           lambda path: request("open", root=path, mode="existing"),
                           lambda provider: request("connect", provider=provider),
                           show_network)
    roster = shell.panes["team"]
    preferences = ttk.Notebook(shell.panes["settings"])
    preferences.pack(fill="both", expand=True)
    config, team_config, app_config = [ttk.Frame(preferences, padding=12) for _ in range(3)]
    for tab, label in ((config, "Связь"), (team_config, "Права и команда"), (app_config, "Профиль и приложение")):
        preferences.add(tab, text=tr(label))

    def connect_model():
        dialog = pages.Page(window)
        dialog.title(tr("Модель на этом устройстве"))
        ttk.Label(
            dialog,
            text=tr("Профиль на этом устройстве · без файлов, инструментов и облака"),
        ).pack(padx=16, pady=8)
        entries = {}
        for key, label, default in [
            ("model", tr("Модель из /v1/models"), ""),
            ("host", tr("Адрес loopback"), "127.0.0.1"),
            ("port", tr("Порт"), "11434"),
            (
                "min_free_mib",
                tr("Минимум доступной памяти в МиБ · 0 без проверки"),
                "512",
            ),
            ("max_tokens", tr("Максимум токенов ответа"), "2048"),
            ("context", tr("Максимум байт на входе"), "16384"),
            ("timeout", tr("Время ответа в секундах"), "120"),
        ]:
            ttk.Label(dialog, text=label).pack(anchor="w", padx=16)
            field = ttk.Entry(dialog, width=36)
            field.insert(0, default)
            field.pack(padx=16, pady=4)
            entries[key] = field

        def submit():
            try:
                settings = {
                    k: v.get() if k in ("model", "host") else int(v.get())
                    for k, v in entries.items()
                }
            except ValueError:
                pages.showerror(
                    tr("Настройки"), tr("Введите целые числа"), parent=dialog
                )
                return
            dialog.destroy()
            request("connect", provider="local", settings=settings)

        ttk.Button(dialog, text=tr("Проверить и подключить"), command=submit).pack(
            pady=12
        )
        entries["model"].focus_set()

    def chats():
        if not busy:
            selection = tables["board"].selection()
            desktop_export.choose(
                window, state, request, selection[0] if selection else None
            )

    def forget():
        if (
            state
            and not busy
            and pages.askyesno(
                tr("Скрыть проект"),
                state["project"]
                + "\n"
                + tr(
                    "Остановить связь этой панели с проектом и убрать его из списка? История и настройки сохранятся."
                ),
                default="no",
                parent=window,
            )
        ):
            request("forget")

    stats = tk.StringVar(window)
    presence = tk.BooleanVar(window, value=False)
    share_slot = tk.BooleanVar(window, value=False)
    report_stops = tk.BooleanVar(window, value=False)
    auto_summary = tk.StringVar(window)
    toolbars = []
    ttk.Label(config, textvariable=route, style="Strong.TLabel", wraplength=530).pack(anchor="w", pady=(0, 8))
    network = flow(config)
    toolbars.append(network)

    def options():
        page = pages.Page(window, tr("Параметры связи"))
        panel = ttk.Frame(page, padding=18)
        panel.pack(fill="both", expand=True)
        ttk.Label(panel, text=tr("Эти параметры действуют при следующем запуске связи."), wraplength=560).pack(anchor="w")
        ttk.Checkbutton(panel, text=tr("Проверять доступность и маршрут"), variable=presence,
                        command=lambda: share_slot.set(False) if not presence.get() else None).pack(anchor="w", pady=6)
        ttk.Checkbutton(panel, text=tr("Сообщать о свободном месте для автоответа"), variable=share_slot,
                        command=lambda: presence.set(True) if share_slot.get() else None).pack(anchor="w", pady=6)
        ttk.Checkbutton(panel, text=tr("Сообщать об остановке"), variable=report_stops).pack(anchor="w", pady=6)
        ttk.Button(panel, text=tr("Готово"), command=page.destroy).pack(anchor="e", pady=6)

    def start_network(kind):
        if not state or busy:
            return
        count = 0
        senders = [
            state["team"][key]["name"]
            for key in state["policy"]["auto"]
            if permissions.available(state, key, "in", "task")
            and permissions.auto(state["policy"], key)
        ]
        if senders:
            count = pages.askinteger(
                tr("Лимит на запуск"),
                tr("Разрешены автоответы для ")
                + ", ".join(senders)
                + tr(
                    "\nКаждая попытка расходует ресурсы модели. Введите 0 для связи без автоответов."
                ),
                minvalue=0,
                maxvalue=100,
                initialvalue=0,
                parent=window,
            )
            if count is None:
                return
        share = bool(count and presence.get() and share_slot.get())
        if (
            count
            and state["provider"] == "codex"
            and not codex_profile.enabled(maintenance.BASE)
        ):
            notice.set(tr(codex_profile.SIGN_IN))
            return
        report = bool(count and report_stops.get())
        if kind != "local" or count:
            summary = [
                state["project"],
                state["public_id"],
                tr("Профиль") + " · " + state["provider"],
                tr(
                    "Интернет-связь может использовать обнаружение и ретрансляторы iroh."
                )
                if kind != "local"
                else tr("На этом устройстве"),
                tr("Автоответы · максимум попыток") + " · " + str(count),
                tr("Присутствие и маршрут")
                + " · "
                + tr("да" if presence.get() else "нет"),
                tr("Свободное место") + " · " + tr("да" if share else "нет"),
            ]
            if count:
                summary.append(tr("Отправители") + " · " + ", ".join(senders))
                summary.append(
                    tr(
                        "Teamwork сам запускает модель для прямых задач, включая ожидающие. Открытый чат не требуется. Обычные сообщения остаются без автоответа."
                    )
                )
                if report:
                    summary.append(
                        tr(
                            "Сообщать только отправителю задания о лимите или сбое без подробностей. До 50 уведомлений за запуск. Уведомление закрывает задание без ответа."
                        )
                    )
                if state["provider"] == "gemini":
                    summary.append(
                        tr(
                            "Передавать в Google прямые текстовые задания через Gemini CLI? Клиент добавляет дату, ОС и путь к временной папке. Вложения останутся в очереди."
                        )
                    )
                elif state["provider"] != "local":
                    summary.append(
                        tr(
                            "Задания и принятые вложения могут быть отправлены провайдеру модели."
                        )
                    )
                    if state["provider"] == "codex":
                        summary.append(tr(codex_profile.BILLING))
            if not pages.askyesno(
                tr("Проверьте параметры связи"),
                "\n".join(summary),
                default="no",
                parent=window,
            ):
                return
        request(
            "start",
            network=kind,
            count=count,
            gemini_text=bool(count and state["provider"] == "gemini"),
            presence="yes" if presence.get() else "no",
            share_slot=share,
            report_stops=report,
            revision=state["revision"],
            expected=state["policy_state"],
        )

    def configure_models():
        if busy or not state:
            return
        if not codex_profile.enabled(maintenance.BASE):
            notice.set(tr(codex_profile.SIGN_IN))
            return
        blender_panel.dialog(window, state, request, "build", start=True)

    starts = [
        button(network, label, lambda n=kind: start_network(n))
        for label, kind in [
            (tr("Локально"), "local"),
            (tr("Локально + интернет"), "mixed"),
            (tr("Интернет"), "internet"),
        ]
    ]
    stop = button(network, tr("Остановить"), lambda: request("stop"))
    button(network, tr("Параметры связи"), options)
    auto_bar = flow(config)
    toolbars.append(auto_bar)
    model_start = button(auto_bar, tr("Только Blender…"), configure_models)
    stop_generation = button(auto_bar, tr("Остановить автоответы"), lambda: request("stop_auto"))
    button(auto_bar, tr("Остановить все связи"), lambda: request("stop_all"))
    button(auto_bar, tr("Обновить"), lambda: request("status"))
    ttk.Label(config, textvariable=auto_summary, style="Muted.TLabel", wraplength=560).pack(anchor="w", pady=(0, 6))
    ttk.Label(team_config, text=tr("Проект и профиль"), style="Strong.TLabel").pack(anchor="w", pady=(0, 6))

    def select_update():
        try:
            subprocess.Popen(
                [sys.executable, "-IB", "-X", "utf8", ENTRY, "update-window"],
                stdin=subprocess.DEVNULL,
            )
        except OSError as exc:
            pages.showerror(tr("Обновление"), safe_error(exc), parent=window)

    def show_card():
        selected = team.selection()
        if not state or not selected:
            notice.set(tr("Выберите агента"))
            return
        key = selected[0]
        if key not in state["team"]:
            notice.set(tr("Связь только с главами"))
            return
        popup = pages.Page(window)
        popup.title(tr("Агент · ") + state["team"][key]["name"])
        body = ScrolledText(popup, width=68, height=21, wrap="word", padx=12, pady=12)
        body.pack(fill="both", expand=True)
        body.insert("1.0", card(state, key))
        body.configure(state="disabled")
        controls = ttk.Frame(popup)
        controls.pack(pady=8)
        ttk.Button(
            controls, text=tr("Копировать открытый ключ"), command=lambda: copy(key)
        ).pack(side="left", padx=4)
        if can_sync(state, key):
            profile, revision = state["public_id"], state["revision"]
            ttk.Button(
                controls, text=tr("Синхронизировать"),
                command=lambda: request("preview_participation", parent=popup, decision="sync",
                                        profile=profile, revision=revision, peer=key),
            ).pack(side="left", padx=4)
        if contact_access.available(state, key):
            def edit_contact(snapshot=state):
                popup.destroy()
                contact_access.editor(window, snapshot, key, request)

            ttk.Button(controls, text=tr("Права участника"), command=edit_contact).pack(side="left", padx=4)
        if state.get("connection") and not state.get("paused"):
            change = state["participation"].get("profile_change")
            if (change and key in (change["target"], change["peer"])) or (
                    not change and project_profiles.available(state["invite"], state["public_id"], key)):
                def edit_profile(snapshot=state):
                    popup.destroy()
                    if change:
                        profile_dialogs.show(window, snapshot, request)
                    else:
                        member_editor.editor(window, snapshot, request, key)

                ttk.Button(popup, text=tr(profile_dialogs.REVIEW if change else profile_dialogs.EDIT),
                           command=edit_profile).pack(pady=(0, 10))

    def copy(value):
        window.clipboard_clear()
        window.clipboard_append(value)
        notice.set(tr("Скопировано в буфер обмена"))

    def show_link(value):
        import time

        popup = pages.Page(window)
        is_invite = value.startswith(invites.PREFIX)
        popup.title(tr("Приглашение") if is_invite else tr("Заявка участника"))
        if is_invite:
            expiry = time.strftime(
                "%d.%m %H:%M", time.localtime(int(value.rsplit("/", 1)[1]))
            )
            hint = (
                tr("Одна заявка до ")
                + str(expiry)
                + tr(". Передайте ключ владельца отдельно.")
            )
        else:
            hint = tr(
                "Верните заявку владельцу. Передайте свой открытый ключ отдельно."
            )
        ttk.Label(popup, text=hint, wraplength=390).pack(padx=18, pady=12)
        try:
            image = tk.PhotoImage(data=invites.qr_png(value))
            label = ttk.Label(popup, image=image)
            label.image = image
            label.pack()
        except ImportError:
            ttk.Label(popup, text=tr("Для QR обновите комплект с Python")).pack()
        ttk.Button(popup, text=tr("Копировать"), command=lambda: copy(value)).pack(
            pady=8
        )
        if not is_invite:
            return

        def approve():
            reply = pages.askstring(
                tr("Заявка"), tr("Вставьте teamwork://request/…"), parent=popup
            )
            if not reply:
                return
            key = pages.askstring(
                tr("Сверка"),
                tr("Открытый ключ участника из другого канала"),
                parent=popup,
            )
            if not key:
                return
            name = pages.askstring(
                tr("Участник"), tr("Имя исполнителя (a–z, 0–9, _ и -)"), parent=popup
            )
            if name and governance.modern(state["invite"]):
                request(
                    "preview_settings",
                    parent=popup,
                    revision=state["revision"],
                    data={
                        "decision": "application",
                        "link": value,
                        "reply": reply.strip(),
                        "key": key.strip(),
                        "name": name.strip(),
                        "revision": state["revision"],
                    },
                )
                return
            if name and pages.askyesno(
                tr("Подтверждение"),
                (
                    str(state["project"])
                    + "\n"
                    + str(key.strip())
                    + tr("\nДобавить ")
                    + str(name)
                    + tr(
                        " как worker без ограничения областей под руководством владельца? Ссылка будет погашена."
                    )
                ),
                parent=popup,
                default="no",
            ):
                popup.destroy()
                request(
                    "approve_link",
                    link=value,
                    reply=reply.strip(),
                    key=key.strip(),
                    name=name.strip(),
                    revision=state["revision"],
                    consent=True,
                )

        def cancel():
            popup.destroy()
            request("cancel_link", link=value)

        ttk.Button(popup, text=tr("Принять заявку…"), command=approve).pack(pady=4)
        ttk.Button(popup, text=tr("Отозвать ссылку"), command=cancel).pack(pady=6)

    def invitation():
        import time

        if busy or not state:
            return
        if state.get("connection"):
            project_dialogs.quick_invite(window, state, request, copy)
            return
        if governance.own_resources(state["invite"], state["public_id"]):
            active = state.get("active_link")
            if active and int(active.rsplit("/", 1)[1]) > time.time():
                show_link(active)
                return
            minutes = pages.askinteger(
                tr("Одноразовое приглашение"),
                tr("Срок в минутах. Изменение состава погасит ссылку."),
                initialvalue=30,
                minvalue=1,
                maxvalue=1440,
                parent=window,
            )
            if minutes:
                request("issue_link", minutes=minutes, revision=state["revision"])
        elif not state["revision"]:
            link = pages.askstring(
                tr("Вступление"), tr("Вставьте teamwork://invite/…"),
                parent=window,
            )
            if link:
                owner = pages.askstring(
                    tr("Сверка"), tr("Ключ владельца из другого канала"),
                    parent=window,
                )
                if owner:
                    request("reply_link", link=link.strip(), owner=owner.strip())
        else:
            notice.set(tr("Приглашения создаёт владелец проекта"))

    def join():
        if busy:
            return
        path = filedialog.askopenfilename(filetypes=[(tr("Приглашение"), "*.json")])
        if not path:
            return
        try:
            if not Path(path).is_file():
                raise ValueError(tr("Выберите обычный файл"))
            with Path(path).open("rb") as f:
                data = f.read(512 * 1024 + 1)
            if len(data) > 512 * 1024:
                raise ValueError(tr("Приглашение больше 512 КиБ"))
            invite = data.decode("utf-8-sig")
        except (ValueError, OSError) as exc:
            notice.set(safe_error(exc))
            return
        accept_invite(invite)

    def paste_invite():
        if busy:
            return
        try:
            invite = window.clipboard_get()
        except tk.TclError:
            notice.set(tr("Скопируйте текст приглашения"))
            return
        if len(invite.encode()) > 512 * 1024:
            notice.set(tr("Приглашение больше 512 КиБ"))
            return
        accept_invite(invite)

    def accept_invite(invite):
        if team_controls.read_invite(window, state, request, invite):
            return
        owner = pages.askstring(
            tr("Проверка владельца"),
            tr("Вставьте открытый ключ владельца, полученный отдельно"),
            parent=window,
        )
        if owner:
            request("preview_join", invite=invite, owner=owner.strip())

    def change_member(remove=False):
        if busy:
            return
        if not state["revision"]:
            project_dialogs.connect(window, state, request, copy)
            return
        if state.get("connection") and not remove:
            if state["participation"].get("profile_change"):
                profile_dialogs.show(window, state, request)
                return
            selected = team.selection()
            if not selected or not project_profiles.available(state["invite"], state["public_id"], selected[0]):
                notice.set(tr("Выберите исполнителя или свой профиль"))
                return
            member_editor.editor(window, state, request, selected[0])
            return
        if remove:
            selected = team.selection()
            if not selected:
                notice.set(tr("Выберите участника"))
                return
            key = selected[0]
            if state.get("connection"):
                project_dialogs.manage(window, state, key, "remove", request)
                return
            name = state["team"][key]["name"]
            if governance.modern(state["invite"]):
                request(
                    "preview_settings",
                    revision=state["revision"],
                    data={"decision": "remove", "key": key},
                )
                return
            if key != state["public_id"] and pages.askyesno(
                tr("Исключить участника"),
                (
                    tr("Исключить ")
                    + str(name)
                    + tr(" из ")
                    + str(state["project"])
                    + "?\n"
                    + str(key)
                    + tr("\nПереданные копии файлов могут остаться у участника.")
                ),
                parent=window,
            ):
                request("remove", key=key, revision=state["revision"])
            return
        key = pages.askstring(
            tr("Добавить или изменить"),
            tr("Открытый ключ участника"),
            initialvalue=team.selection()[0] if team.selection() else "",
            parent=window,
        )
        if key and key.strip():
            if key.strip() in state["team"] and not governance.can_edit(
                state["invite"], state["public_id"], key.strip()
            ):
                notice.set(
                    tr("В равноправной команде можно менять только свой профиль")
                )
                return
            member_editor.editor(window, state, request, key.strip())

    def add_neighbor():
        if busy:
            return
        if state.get("connection"):
            project_dialogs.invite(window, state, request, copy, local=True)
            return
        choices = state.get("neighbors", [])
        if not choices:
            notice.set(
                tr(
                    "Откройте эту же папку в другом профиле через «Я участник», затем вернитесь к владельцу."
                )
            )
            return
        chooser = pages.Page(window)
        chooser.title(tr("Подключить профиль этого компьютера"))
        options = ttk.Combobox(
            chooser,
            state="readonly",
            width=48,
            values=[item["provider"] + " · " + item["id"][:16] for item in choices],
        )
        options.pack(padx=18, pady=12)
        options.current(0)
        ttk.Label(chooser, text=tr("Имя нового участника")).pack()
        name = ttk.Entry(chooser, width=36)
        name.pack(pady=8)
        ttk.Label(chooser, text=tr("Области через запятую")).pack()
        areas = ttk.Entry(chooser, width=36)
        areas.pack(pady=8)

        def confirm():
            other = choices[options.current()]
            fields = {
                "neighbor": other["id"],
                "name": name.get().strip(),
                "role": "worker",
                "manager": state["public_id"],
                "areas": [a.strip() for a in areas.get().split(",") if a.strip()],
                "revision": state["revision"],
            }
            if fields["name"] and governance.modern(state["invite"]):
                chooser.destroy()
                request("lookup_neighbor", **fields)
                return
            if fields["name"] and pages.askyesno(
                tr("Добавить исполнителя"),
                (
                    str(state["project"])
                    + "\n"
                    + str(other["provider"])
                    + " · "
                    + str(other["id"])
                    + "\n"
                    + str(fields["name"])
                    + " · worker · "
                    + str(", ".join(fields["areas"]) or tr("все области"))
                    + tr("\nПередать подписанный состав команды этому профилю?")
                ),
                parent=chooser,
            ):
                if not pages.askyesno(
                    tr("Согласие пользователя второго профиля"),
                    (
                        tr(
                            "Проект неравноправный. Глава может менять роль, руководителя и области агента "
                        )
                        + str(fields["name"])
                        + ".\n"
                        + str(state["public_id"])
                        + tr("\nЕсли вы управляете профилем ")
                        + str(other["provider"])
                        + tr(
                            ", разрешить эти изменения? Иначе передайте пользователю приглашение."
                        )
                    ),
                    parent=chooser,
                    default="no",
                ):
                    return
                chooser.destroy()
                request("local_join", consent_owner=state["public_id"], **fields)

        ttk.Button(chooser, text=tr("Добавить исполнителя…"), command=confirm).pack(
            pady=10
        )

    def isolate():
        selection = team.selection()
        if busy or not selection or selection[0] == state["public_id"]:
            notice.set(tr("Выберите другого участника"))
            return
        key = selection[0]
        enabled = key not in state["isolated"]
        if state.get("connection"):
            project_dialogs.manage(window, state, key, "hold" if enabled else "release", request)
            return
        if governance.modern(state["invite"]):
            request(
                "preview_settings",
                revision=state["revision"],
                data={"decision": "hold" if enabled else "release", "key": key},
            )
            return
        action = (
            tr("Приостановить обмен и очередь")
            if enabled
            else tr("Возобновить обмен, включая старую очередь")
        )
        if pages.askyesno(
            tr("Карантин в проекте"),
            (
                str(state["project"])
                + "\n"
                + str(state["team"][key]["name"])
                + " · "
                + str(key)
                + "\n"
                + str(action)
                + tr(
                    "?\nСвязь этого профиля остановится. Запустите её заново, чтобы передать решение участникам. На другом устройстве оно вступит в силу после получения."
                )
            ),
            default="no",
            parent=window,
        ):
            request("quarantine", key=key, enabled=enabled, revision=state["revision"])

    def edit_permissions(*, files=False):
        if not busy and state and state["revision"]:
            dialogs.permissions(window, state, request, show_files=files)

    def reference():
        if not busy and state:
            dialogs.reference(window, state, request)

    def new_git_task():
        if not busy and state:
            git_dialogs.create(window, state, request)

    def update_results(*_):
        selected = tables["edits"].selection()
        rows = [e for e in (state or {}).get("edits", ()) if e["id"] in selected]
        one = rows[0] if len(rows) == 1 else {}
        legacy = [r for r in rows if not r.get("incoming") and r.get("task", {}).get("scope", "edit") == "edit"]
        open_git.configure(state="normal" if one else "disabled")
        compare_git.master.show(compare_git, bool(one) and (bool(one.get("task")) or not one.get("incoming")))
        free_git.master.show(free_git, bool(one and legacy and not one.get("task")))
        combine_git.master.show(combine_git, len(legacy) == len(rows) and len(rows) >= 2)

    def show_result(key=None):
        if busy or not state:
            return
        if key is None:
            choice = tables["board"].selection()
            if not choice:
                notice.set(tr("Выберите задание."))
                return
            key = choice[0]
        table = tables["edits"]
        if table.exists(key):
            shell.select("edits")
            table.selection_set(key)
            table.see(key)
            manage_git()
            return
        answer = next((r["id"] for r in state.get("conversations", ())
                       if r["kind"] == "answer" and r["parent"] == key), None)
        if answer:
            request("read", args={"id": answer})
        else:
            notice.set(tr("Результат ещё не получен"))

    def manage_git(*, compare=False):
        if busy or not state:
            return
        selected = tables["edits"].selection()
        row = next((e for e in state["edits"] if e["id"] in selected), None)
        if not row or len(selected) != 1:
            notice.set(tr("Выберите одну правку"))
            return
        if row.get("task"):
            git_dialogs.manage(window, state, request, row["task"], compare=compare, receipt=row.get("incoming"))
        elif row.get("incoming"):
            git_dialogs.incoming(window, state, request, row, owner=screens.overview(state).owner)
        elif compare:
            request("review", args={"id": row["id"]})
        else:
            notice.set(tr("Действия Git станут доступны после получения коммита."))

    def assemble():
        if busy or not state:
            return
        selected = tables["edits"].selection()
        if not 2 <= len(selected) <= 20:
            notice.set(tr("Выберите от 2 до 20 разных правок"))
            return
        if any(e.get("task", {}).get("scope", "edit") != "edit"
               for e in state["edits"] if e["id"] in selected):
            notice.set(tr("Сборка доступна для однофайловых правок. Задачи проверяйте по отдельности."))
            return
        request("preview_assemble", ids=list(selected), revision=state["revision"])

    def release():
        if busy or not state:
            return
        selected = tables["edits"].selection()
        row = next((e for e in state["edits"] if e["id"] in selected), None)
        if not row or len(selected) != 1:
            notice.set(tr("Выберите одну правку"))
            return
        if row.get("task"):
            if row["task"]["state"] in ("opening", "working", "review"):
                git_dialogs.ask(request, state, "cancel", id=row["id"])
            else:
                notice.set(tr("Резерв снят"))
            return
        if pages.askyesno(
            tr("Освободить файл"),
            (
                str(state["project"])
                + "\n"
                + str(row["path"])
                + "\n"
                + str(row["id"])
                + tr("\nПрекратить ожидание правки? Локальные коммиты сохранятся.")
            ),
            default="no",
            parent=window,
        ):
            request(
                "release",
                id=row["id"],
                revision=state["revision"],
                expected=[row["path"], row["state"], row["base"]],
            )

    manage_actions = flow(team_config)
    legacy = flow(team_config)
    project_actions = [
        button(manage_actions, tr("Права"), edit_permissions),
        button(manage_actions, tr("Управление…"), lambda: team_controls.show(window, state, request, copy)),
        button(manage_actions, tr("Мой пресет"), preset),
        button(manage_actions, tr("Мой ключ"), lambda: copy(state["public_id"])),
        button(manage_actions, tr("Скрыть"), forget),
    ]
    owner_actions = [button(legacy, tr("С этого компьютера"), add_neighbor)]
    member_button = button(legacy, tr("Участник…"), change_member)
    owner_actions.append(button(legacy, tr("Исключить"), lambda: change_member(True)))
    quarantine_button = button(legacy, tr("Карантин"), isolate)
    join_file = button(legacy, tr("Файл…"), join)
    join_json = button(legacy, tr("Вставить JSON"), paste_invite)
    copy_settings_button = button(legacy, tr("Копировать JSON"), lambda: copy(json.dumps(state["invite"], ensure_ascii=False)))
    ttk.Label(app_config, textvariable=identity, style="Strong.TLabel").pack(anchor="w", pady=(0, 6))
    footer = flow(app_config)
    toolbars.append(footer)
    button(footer, tr("Автоответы Codex…"), manage_codex)
    button(footer, tr("Чаты…"), chats)
    button(footer, tr("Обновить плагин…"), select_update)
    ttk.Label(team_config, textvariable=stats, style="Muted.TLabel", wraplength=530).pack(anchor="w")
    ttk.Label(app_config, text="Agent Teamwork " + __version__, style="Muted.TLabel").pack(anchor="w", pady=6)

    def preferred():
        if not state:
            return None
        selected = team.selection()
        if selected and selected[0] != state["public_id"]:
            return selected[0]
        others = [key for key in state["team"] if key != state["public_id"]]
        return others[0] if len(others) == 1 else None

    def change_access(key=None):
        if not state or busy:
            return
        key = key or preferred()
        if not key:
            notice.set(tr("Выберите участника в списке команды."))
        elif contact_access.available(state, key):
            contact_access.quick(window, state, key, request)
        else:
            edit_permissions()

    def update_contact(*_):
        if not state:
            return
        key = preferred()
        hint.set(contact_access.guidance(state, key))
        enabled = key is not None and contact_access.available(state, key)
        access_button.configure(state="normal" if enabled else "disabled")
        targets = [key] if key else state["team"]
        can_assign = any(permissions.available(state, k, "out", "task") for k in targets)
        assign_button.configure(state="normal" if can_assign else "disabled")

    team_actions = flow(roster)
    invite_button = button(team_actions, tr("Пригласить участника"), invitation, primary=True)
    assign_button = button(team_actions, tr("Поручить задание"), lambda: compose("delegate", preferred()))
    access_button = button(team_actions, tr("Права участника"), change_access)
    button(team_actions, tr("Карточка"), show_card)
    hint = tk.StringVar(window)
    tip = ttk.Label(roster, textvariable=hint, style="Highlight.TLabel", wraplength=540)
    tip.pack(fill="x", pady=(1, 8))
    tip.bind("<Configure>", lambda e: tip.configure(wraplength=max(200, e.width - 30)))
    filters = ttk.Frame(roster)
    filters.pack(fill="x", pady=(0, 8))
    search = tk.StringVar()
    ttk.Label(filters, text=tr("Поиск по команде")).pack(side="left")
    ttk.Entry(filters, textvariable=search, width=1).pack(side="left", fill="x", expand=True, padx=8)
    button(filters, tr("Сбросить"), lambda: search.set(""))
    button(filters, tr("Обновить"), lambda: request("status"))
    columns = (
        tr("Глава"),
        tr("Статус"),
        tr("Роль"),
        tr("Области"),
        tr("Контакт"),
        tr("Задач"),
        tr("Текущая задача"),
        tr("Права"),
    )
    ttk.Style(window).configure("Roster.Treeview", rowheight=30)
    team = ttk.Treeview(
        roster,
        columns=columns,
        show="tree headings",
        selectmode="browse",
        style="Roster.Treeview",
    )
    team.heading("#0", text=tr("Участник"), anchor="w")
    team.column("#0", width=148, minwidth=115)
    team.bind("<Double-1>", lambda event: show_card())
    search.trace_add("write", render_agents)
    team.bind("<<TreeviewSelect>>", update_contact)
    horizontal = ttk.Scrollbar(roster, orient="horizontal", command=team.xview)
    horizontal.pack(side="bottom", fill="x")
    team.configure(xscrollcommand=horizontal.set)
    scrollbar = ttk.Scrollbar(roster, command=team.yview)
    scrollbar.pack(side="right", fill="y")
    team.configure(yscrollcommand=scrollbar.set)
    for col, width in zip(columns, (78, 162, 133, 119, 179, 72, 220, 128), strict=True):
        team.heading(col, text=col, anchor="w")
        team.column(col, width=width, minwidth=55)
    team.pack(fill="both", expand=True)
    team.configure(displaycolumns=(2, 7, 4, 1, 3, 5, 6, 0), height=3)

    def compose(op, recipient=None):
        if busy or not state:
            return
        kind = {"delegate": "task", "direct": "message", "send": "message"}.get(op)
        if kind and not any(permissions.available(state, k, "out", kind) for k in state["team"]):
            shell.select("team")
            key = preferred()
            if key and contact_access.available(state, key):
                change_access(key)
            else:
                notice.set(tr("Сначала пригласите участника и разрешите ему обмен в разделе «Команда»."))
            return
        incoming = None
        if op == "answer":
            selection = tables["board"].selection()
            incoming = next(
                (
                    item
                    for item in state["board"]
                    if item["side"] == "in"
                    and item["id"] in selection
                    and not item.get("redacted")
                ),
                None,
            )
            if not incoming:
                notice.set(tr("Выберите входящее задание"))
                return
        dialogs.compose(window, state, request, op, incoming, recipient=recipient)

    def inspect(key):
        if key == "edits":
            return manage_git()
        selected = tables[key].selection()
        if selected:
            request("read", args={"id": selected[0]})

    def reassign(*, cancel=False):
        if busy or not state:
            return
        selected = tables["board"].selection()
        item = next((row for row in state["board"] if row["id"] in selected), None)
        if (
            not item
            or item["side"] != "out"
            or item["status"] not in (("queued", "delivered", "waiting") if cancel else ("queued", "delivered"))
            or (not cancel and item.get("redacted"))
        ):
            notice.set(tr("Выберите незавершённое исходящее задание"))
            return
        if cancel:
            request("preview_cancel_task", id=item["id"], revision=state["revision"])
        else:
            dialogs.reassign(window, state, request, item)

    def send_prompt(draft):
        if busy:
            notice.set(tr("Подождите…"))
            return
        if not state:
            return
        try:
            fields = draft.fields(state)
        except ValueError as exc:
            notice.set(tr(safe_error(exc)))
            return
        request("preview_dispatch", chat_draft=draft, **fields)

    def reply_to(item):
        if state and not busy:
            dialogs.compose(window, state, request, "answer", item)

    tabs = ttk.Notebook(shell.panes["chat"])
    tabs.pack(fill="both", expand=True)
    chat = ui_chat.Chat(tabs, send_prompt, lambda key: request("read", args={"id": key}),
                        reply_to, change_access, show_result)
    shell.chat = chat
    group_chat = ttk.Frame(tabs, padding=8)
    tabs.add(chat.frame, text=tr("Промпты и ответы"))
    tabs.add(group_chat, text=tr("Общий чат"))
    tables = {}
    for key in ("chat", "board", "history", "edits", "files"):
        page = group_chat if key == "chat" else shell.panes[key]
        controls = flow(page)
        toolbars.append(controls)
        if key != "edits":
            button(controls, tr("Прочитать"), lambda k=key: inspect(k))
        if key == "edits":
            open_git = button(controls, tr("Открыть результат"), manage_git, primary=True)
            compare_git = button(controls, tr("Сравнить"), lambda: manage_git(compare=True))
            setup_git = button(controls, tr("Настроить Git…"), reference)
            queue_edit = button(controls, tr("Поручить правку"), lambda: compose("edit"))
            git_start = button(controls, tr("Новая задача Git…"), new_git_task)
            free_git = button(controls, tr("Освободить"), release)
            combine_git = button(controls, tr("Собрать правки…"), assemble)
            owner_actions.extend((setup_git, git_start, free_git, combine_git, compare_git))
            git_summary = tk.StringVar(window)
            git_hint = ttk.Label(page, textvariable=git_summary, style="Highlight.TLabel", wraplength=520)
            git_hint.pack(fill="x", pady=(0, 8))
            git_hint.bind("<Configure>", lambda e: git_hint.configure(wraplength=max(200, e.width - 30)))
        elif key == "chat":
            button(controls, tr("Написать всем"), lambda: compose("send"))
            button(controls, tr("Личное сообщение"), lambda: compose("direct"))
        elif key == "files":
            button(controls, tr("Права на файлы"), lambda: edit_permissions(files=True))
            button(controls, tr("Отправить вложение"), lambda: compose("direct"))
            button(controls, tr("Результаты Git"), lambda: shell.select("edits"))
            ttk.Label(page, text=tr("Текстовые вложения · до 64 КиБ. Файлы ответов и правки доступны в Git."),
                      wraplength=540, style="Muted.TLabel").pack(anchor="w", pady=(0, 8))
        elif key == "board":
            button(controls, tr("Поручить"), lambda: compose("delegate"))
            button(controls, tr("Результат"), show_result)
            button(controls, tr("Ответить"), lambda: compose("answer"))
            owner_actions.append(button(controls, tr("Переназначить…"), reassign))
            owner_actions.append(button(controls, tr("Отменить задание…"), lambda: reassign(cancel=True)))
            project_actions.extend(
                [
                    button(
                        controls,
                        tr("Разделить…"),
                        lambda: planning.compose(window, state, request),
                    ),
                    button(
                        controls,
                        tr("Группы…"),
                        lambda: planning.groups(window, state, request),
                    ),
                ]
            )
        elif key == "history":
            button(controls, tr("Личное сообщение"), lambda: compose("direct"))
            project_actions.append(
                button(controls, tr("Журнал…"), lambda: request("audit"))
            )
            project_actions.append(
                button(
                    controls,
                    tr("Запросы MCP"),
                    lambda: dialogs.review_requests(window, state, request),
                )
            )
        columns = (
            (tr("Файлы"), tr("Состояние"), tr("Участник"), tr("Тесты"), tr("Коммит"))
            if key == "edits"
            else (tr("Участник"), tr("Тип"), tr("Состояние"), tr("Текст"))
        )
        if key == "files":
            columns = (tr("Участник"), tr("Файл"), tr("Состояние"), tr("Текст"))
        table = ttk.Treeview(
            page,
            columns=columns,
            show="headings",
            selectmode="extended" if key == "edits" else "browse",
        )
        for col in columns:
            table.heading(col, text=col, anchor="w" if key == "edits" else "center")
            table.column(col, width=360 if col == tr("Текст") else 120)
        if key == "edits":
            from tkinter import font

            normal = font.nametofont("TkDefaultFont", root=window)
            heading = font.nametofont("TkHeadingFont", root=window)
            for col, example in zip(columns, ("", tr("На проверке"), "", "", "8" * 12), strict=True):
                width = max(heading.measure(col) + 32, normal.measure(example) + 18)
                flexible = col == columns[0]
                table.column(col, width=360 if flexible else width, minwidth=150 if flexible else width,
                             stretch=flexible)
        horizontal = ttk.Scrollbar(page, orient="horizontal", command=table.xview)
        horizontal.pack(side="bottom", fill="x")
        table.configure(xscrollcommand=horizontal.set, height=3)
        scroll = ttk.Scrollbar(page, command=table.yview)
        scroll.pack(side="right", fill="y")
        table.configure(yscrollcommand=scroll.set)
        table.pack(fill="both", expand=True)
        tables[key] = table
        if key == "edits":
            table.bind("<<TreeviewSelect>>", update_results)
            table.bind("<Return>", lambda _: manage_git())
        table.bind("<Double-1>", lambda _, k=key: inspect(k))

    def refresh():
        if (
            state
            and not busy
            and (window.state() == "normal" or settings.alerts.get())
            and not nav.current
        ):
            request("status")
        settings.update()
        window.after(3000 if state and state["running"] else 10000, refresh)

    def redraw():
        if settings:
            settings.menu.add_separator()
            settings.menu.add_command(label=tr("Дополнительные действия"), command=advanced)
        if not agent:
            identity.set("Codex")
        notice.set(
            tr("Проект · ") + state["project"]
            if state
            else tr("Выберите папку проекта")
            if agent
            else tr("Связь выключена")
        )
        theme = settings.theme.get() if settings else "light"
        shell.apply(theme, connect_model, chats)
        chat.apply(theme)
        render()

    settings = appearance.Appearance(
        window,
        shell.header,
        notice,
        workspace,
        lambda: request("stop_all"),
        redraw,
        move,
        manage_codex,
    )
    shell.profile.pack(side="right", padx=(4, 0))
    redraw()
    window.after(3000, refresh)

    def check_update():
        if maintenance.stopping():
            settings.destroy()
            window.destroy()
        else:
            window.after(300, check_update)

    window.after(300, check_update)
    window.protocol("WM_DELETE_WINDOW", close)
    try:
        window.mainloop()
    finally:
        executor.shutdown()
        workspace.close()
        language.select("ru")
