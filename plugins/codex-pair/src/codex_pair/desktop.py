"""Desktop controller. Tk stays on the main thread, Workspace owns the workers."""

import asyncio
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import __version__, invites, maintenance, presets
from .dashboard import ENTRY, Workspace
from .directory import card, hierarchy
from .privacy import safe_error


def route_label(state):
    worker = state.get("worker") or {}
    mode = {
        "mixed": "Смешанный",
        "local": "Локальный",
        "internet": "Интернет",
        "direct": "Напрямую",
    }.get(worker.get("mode"), "Запуск")
    last = {
        "local": "локально",
        "direct": "напрямую",
        "relay": "через ретранслятор",
    }.get(worker.get("last_path"))
    if worker.get("reconnecting"):
        return mode + " · восстановление сети"
    return mode + (f" · последний обмен {last}" if last else "")


def messages(state, key):
    for item in state[key]:
        direction = "←" if item["side"] == "in" else "→"
        yield (
            item["id"],
            (
                direction + " " + item["peer"],
                item.get("kind", "message"),
                item["status"],
                " ".join(item["text"].splitlines()),
            ),
        )


def text_policy(state, peers, types):
    """Restrict communication without dropping local spending limits."""
    limits = {
        name: state["policy"].get(name) for name in ("daily", "per_sender", "repeats")
    }
    return dict(
        revision=state["revision"],
        peers=peers,
        types=types,
        files=[],
        auto=[],
        accept=False,
        **limits,
    )


def launch():
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog, ttk
    from tkinter.scrolledtext import ScrolledText

    window = tk.Tk()
    window.title("Agent Teamwork")
    window.geometry("1120x665")
    window.minsize(800, 500)
    workspace = Workspace()
    executor = ThreadPoolExecutor(max_workers=1)
    agent = None
    state = None
    busy = False

    def request(op, *, exit_panel=False, **fields):
        nonlocal busy
        if op == "open":
            folders.set(state["project"] if state else "")
        if busy and op == "stop_all":
            notice.set("Остановка после текущей операции…")
            window.after(100, lambda: request("stop_all", exit_panel=exit_panel))
            return
        if busy or (not state and op not in ("open", "connect", "stop_all")):
            return
        busy = True
        if op != "status":
            notice.set("Подождите…")
        data = dict(op=op, agent=agent, **fields)
        if state:
            data.setdefault("root", state["project"])
        future = executor.submit(asyncio.run, workspace.call(data))

        def finish():
            nonlocal agent, state, busy
            if not future.done():
                window.after(50, finish)
                return
            busy = False
            try:
                result = future.result()
            except Exception as error:  # noqa: BLE001 - show worker errors in the window
                notice.set(str(error) or type(error).__name__)
                return
            if op == "preview_join":
                notice.set("Вступление отменено")
                if messagebox.askyesno(
                    "Вступление в проект",
                    result["warning"] + "\n\nПринять условия и вступить?",
                    default="no",
                ):
                    request("join", token=result["token"], consent=True)
                return
            if op == "stop_all":
                if exit_panel:
                    window.destroy()
                else:
                    if state and state["running"]:
                        state["running"] = False
                        state["worker"] = None
                        render()
                    notice.set(
                        "Подключения этой панели остановлены. Внешние процессы работают независимо."
                    )
                return
            if op in ("connect", "open"):
                search.set("")
                presence.set(False)
                share_slot.set(False)
            if op == "connect":
                state = None
                agent = result["id"]
                identity.set(result["provider"] + " · " + agent[:10])
                folders.configure(values=result["folders"])
                folders.set("")
                notice.set("Выберите папку проекта")
            else:
                state = result
                folders.configure(values=state["folders"])
                folders.set(state["project"])
                notice.set("Проект · " + state["project"])
            render()
            if op in ("issue_link", "reply_link"):
                show_link(state["result"])
            elif op == "approve_link":
                notice.set("Участник добавлен. Передайте ему обновлённый JSON состава.")
            if op in ("read", "review"):
                content = state["result"]
                preview = tk.Toplevel(window)
                preview.title(
                    "Внешние данные · "
                    + (content["path"] if op == "review" else "Сообщение")
                )
                body = ScrolledText(preview, wrap="none" if op == "review" else "word")
                body.pack(fill="both", expand=True)
                body.insert(
                    "1.0", content["diff"] if op == "review" else content["text"]
                )
                body.configure(state="disabled")

        finish()

    def preset(dialog=None, expected=None, fields=None):
        nonlocal busy
        if busy or not state:
            return
        busy = True
        notice.set("Проверка профиля…")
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
                messagebox.showerror(
                    "Пресет",
                    safe_error(exc),
                    parent=dialog if dialog and dialog.winfo_exists() else window,
                )
                return
            if fields is None:
                notice.set("Локальный черновик")
                presets.editor(window, history, preset)
            else:
                if dialog.winfo_exists():
                    dialog.destroy()
                notice.set(f"Черновик сохранён · версия {history[0]['version']}")

        finish()

    def render_agents(*_):
        selected = team.selection()
        scroll = team.yview()[0]
        collapsed = {k for k in (state or {}).get("team", {})
                     if team.exists(k) and team.get_children(k) and not team.item(k, "open")}
        team.delete(*team.get_children())
        if state:
            roles = {"owner": "Владелец", "lead": "Координатор", "worker": "Исполнитель",
                     "observer": "Наблюдатель"}
            for parent, key, values in hierarchy(state, search.get()):
                name, _, role, _, areas, contact, count = values
                current = state.get("current_tasks", {}).get(key, "—")
                team.insert(parent, "end", iid=key, text=name, open=key not in collapsed,
                            values=(roles.get(role,role), areas or "—", contact, count, current))
        team.yview_moveto(scroll)
        if selected and team.exists(selected[0]):
            team.selection_set(selected[0])

    def render():
        render_agents()
        for key, table in tables.items():
            previous = table.selection()
            scroll = table.yview()[0]
            table.delete(*table.get_children())
            if not state:
                continue
            if key == "edits":
                rows = (
                    (item["id"], (item["path"], item["state"], item["sha"] or "—"))
                    for item in state[key]
                )
            else:
                rows = messages(state, key)
            for item_id, values in rows:
                table.insert("", "end", iid=item_id, values=values)
            if previous and table.exists(previous[0]):
                table.selection_set(previous[0])
                table.yview_moveto(scroll)
        owner = bool(state and state["invite"].get("owner") == state["public_id"])
        for control in owner_actions:
            control.configure(state="normal" if owner else "disabled")
        for control in project_actions:
            control.configure(state="normal" if state else "disabled")
        running = bool(state and state["running"])
        external = bool(state and state["worker"] and not running)
        connection.set(
            route_label(state)
            if running
            else "Внешний процесс"
            if external
            else "Отключено"
        )
        totals = (state or {}).get("active_tasks", {})
        usage = (state or {}).get("auto_usage", {}).get("used",0)
        stats.set(f"В команде · {len(state['team'])}     Активных задач · {sum(totals.values())}     Автопопыток за сутки · {usage}" if state else "")
        stop.configure(state="normal" if running else "disabled")
        for button in starts:
            button.configure(
                state="normal"
                if state and state["revision"] and not (running or external)
                else "disabled"
            )

    def choose(mode):
        if not agent or busy:
            notice.set("Сначала подключите профиль")
            return
        path = filedialog.askdirectory(mustexist=True)
        if path:
            name = (
                simpledialog.askstring("Новая команда", "Имя владельца")
                if mode == "owner"
                else None
            )
            if mode != "owner" or name:
                request("open", root=path, mode=mode, name=name)

    def close():
        if busy:
            window.bell()
            return
        if (
            any(panel.jobs for panel in workspace.panels.values())
            or workspace.hub.tasks
        ):
            choice = messagebox.askyesnocancel(
                "Активная связь",
                "Остановить все подключения панели и выйти?\nНет — свернуть окно и сохранить связь.",
            )
            if choice is None:
                return
            if not choice:
                window.iconify()
                return
        request("stop_all", exit_panel=True)

    def row():
        bar = ttk.Frame(window)
        bar.pack(fill="x", padx=18, pady=6)
        return bar

    def button(bar, text, command):
        widget = ttk.Button(bar, text=text, command=command)
        widget.pack(side="left", padx=3)
        return widget

    header = row()
    ttk.Label(header, text="Agent Teamwork", font=("Helvetica", 19, "bold")).pack(
        side="left", padx=(0, 22)
    )
    for provider in ("codex", "claude", "gemini"):
        button(
            header, provider.title(), lambda p=provider: request("connect", provider=p)
        )
    def connect_model():
        dialog = tk.Toplevel(window)
        dialog.title("Модель на этом устройстве")
        dialog.transient(window)
        dialog.grab_set()
        ttk.Label(dialog, text="Только 127.0.0.1 · без файлов и инструментов").pack(padx=16,pady=8)
        entries = {}
        for key, label, default in [
            ("model", "Модель из /v1/models", ""),
            ("port", "Порт", "11434"),
            ("context", "Максимум байт на входе", "16384"),
            ("timeout", "Время ответа в секундах", "120")
        ]:
            ttk.Label(dialog, text=label).pack(anchor="w",padx=16)
            field = ttk.Entry(dialog,width=36)
            field.insert(0,default)
            field.pack(padx=16,pady=4)
            entries[key]=field
        def submit():
            try:
                settings={k:v.get() if k=="model" else int(v.get()) for k,v in entries.items()}
            except ValueError:
                messagebox.showerror("Настройки", "Введите целые числа", parent=dialog)
                return
            dialog.destroy()
            request("connect", provider="local", settings=settings)
        ttk.Button(dialog,text="Проверить и подключить",command=submit).pack(pady=12)
        entries["model"].focus_set()

    button(header,"Локальная",connect_model)
    identity = tk.StringVar(value="Выберите профиль")
    ttk.Label(header, textvariable=identity).pack(side="right")
    bar = row()
    folders = ttk.Combobox(bar, state="readonly")
    folders.pack(side="left", fill="x", expand=True)
    folders.bind(
        "<<ComboboxSelected>>",
        lambda _: request("open", root=folders.get(), mode="existing"),
    )
    button(bar, "Открыть…", lambda: choose("existing"))
    button(bar, "Создать команду", lambda: choose("owner"))
    button(bar, "Я участник", lambda: choose("member"))
    network = row()
    connection = tk.StringVar()
    info = row()
    stats = tk.StringVar()
    ttk.Label(info, textvariable=connection).pack(side="left")
    ttk.Label(info, textvariable=stats).pack(side="right")
    presence = tk.BooleanVar(value=False)
    share_slot = tk.BooleanVar(value=False)
    options = ttk.Frame(window)
    options.pack(fill="x",padx=18)
    ttk.Checkbutton(options,text="Проверять доступность и маршрут",variable=presence,
                    command=lambda:share_slot.set(False) if not presence.get() else None).pack(side="left")
    ttk.Checkbutton(options,text="Сообщать о свободном месте для автоответа",variable=share_slot,
                    command=lambda:presence.set(True) if share_slot.get() else None).pack(side="left")

    def start_network(kind):
        if not state or busy:
            return
        count = 0
        senders = [state["team"][key]["name"] for key in state["policy"]["auto"]
                   if key in state["team"]]
        if senders and state.get("provider") != "gemini":
            count = simpledialog.askinteger(
                "Лимит на запуск",
                "Разрешены автоответы для " + ", ".join(senders) +
                "\nКаждая попытка расходует ресурсы модели. Введите 0 для связи без автоответов.",
                minvalue=0, maxvalue=100, initialvalue=0, parent=window)
            if count is None:
                return
        request("start", network=kind, count=count, presence="yes" if presence.get() else "no",
                share_slot=bool(count and presence.get() and share_slot.get()))

    starts = [
        button(network, label, lambda n=kind: start_network(n))
        for label, kind in [
            ("Локально", "local"),
            ("Локально + интернет", "mixed"),
            ("Интернет", "internet"),
        ]
    ]
    stop = button(network, "Остановить", lambda: request("stop"))
    button(network, "Обновить", lambda: request("status"))
    button(network, "Остановить все связи", lambda: request("stop_all"))

    notice = tk.StringVar(value="Выберите профиль")
    footer = ttk.Frame(window)
    footer.pack(side="bottom",fill="x",padx=20,pady=8)
    ttk.Label(footer,textvariable=notice,wraplength=730).pack(side="left")
    def select_update():
        try:
            subprocess.Popen([sys.executable, "-IB", "-X", "utf8", ENTRY, "update-window"],
                             stdin=subprocess.DEVNULL)
        except OSError as exc:
            messagebox.showerror("Обновление",safe_error(exc),parent=window)

    ttk.Button(footer,text="Обновить плагин…",command=select_update).pack(side="right")
    ttk.Label(footer,text=__version__).pack(side="right",padx=10)
    tabs = ttk.Notebook(window)
    tabs.pack(fill="both", expand=True, padx=18, pady=10)
    roster = ttk.Frame(tabs)
    tabs.add(roster, text="Агенты")

    def show_card():
        selected = team.selection()
        if not state or not selected:
            notice.set("Выберите агента")
            return
        key = selected[0]
        popup = tk.Toplevel(window)
        popup.title("Агент · " + state["team"][key]["name"])
        body = ScrolledText(popup, width=68, height=21, wrap="word", padx=12, pady=12)
        body.pack(fill="both", expand=True)
        body.insert("1.0", card(state, key))
        body.configure(state="disabled")
        ttk.Button(
            popup, text="Копировать открытый ключ", command=lambda: copy(key)
        ).pack(pady=8)

    def copy(value):
        window.clipboard_clear()
        window.clipboard_append(value)
        notice.set("Скопировано в буфер обмена")

    def show_link(value):
        import time

        popup = tk.Toplevel(window)
        popup.transient(window)
        popup.grab_set()
        is_invite = value.startswith(invites.PREFIX)
        popup.title("Приглашение" if is_invite else "Заявка участника")
        if is_invite:
            expiry = time.strftime("%d.%m %H:%M",time.localtime(int(value.rsplit("/",1)[1])))
            hint = f"Одна заявка до {expiry}. Передайте ключ владельца отдельно."
        else:
            hint = "Верните заявку владельцу. Передайте свой открытый ключ отдельно."
        ttk.Label(popup,text=hint,wraplength=390).pack(padx=18,pady=12)
        try:
            image = tk.PhotoImage(data=invites.qr_png(value))
            label = ttk.Label(popup,image=image)
            label.image = image
            label.pack()
        except ImportError:
            ttk.Label(popup,text="Для QR обновите комплект с Python").pack()
        ttk.Button(popup,text="Копировать",command=lambda:copy(value)).pack(pady=8)
        if not is_invite:
            return

        def approve():
            reply = simpledialog.askstring("Заявка","Вставьте teamwork://request/…", parent=popup)
            if not reply:
                return
            key = simpledialog.askstring("Сверка","Открытый ключ участника из другого канала",parent=popup)
            if not key:
                return
            name = simpledialog.askstring("Участник","Имя исполнителя (a–z, 0–9, _ и -)",parent=popup)
            if name and messagebox.askyesno("Подтверждение",
                f"{state['project']}\n{key.strip()}\nДобавить {name} как worker без ограничения областей под руководством владельца? Ссылка будет погашена.",
                parent=popup,default="no"):
                popup.destroy()
                request("approve_link",link=value,reply=reply.strip(),key=key.strip(),
                        name=name.strip(),revision=state["revision"],consent=True)

        def cancel():
            popup.destroy()
            request("cancel_link",link=value)

        ttk.Button(popup,text="Принять заявку…",command=approve).pack(pady=4)
        ttk.Button(popup,text="Отозвать ссылку",command=cancel).pack(pady=6)

    def invitation():
        import time

        if busy or not state:
            return
        if state["invite"].get("owner") == state["public_id"]:
            active = state.get("active_link")
            if active and int(active.rsplit("/",1)[1]) > time.time():
                show_link(active)
                return
            minutes = simpledialog.askinteger("Одноразовое приглашение",
                "Срок в минутах. Изменение состава погасит ссылку.",
                initialvalue=30,minvalue=1,maxvalue=1440)
            if minutes:
                request("issue_link",minutes=minutes,revision=state["revision"])
        elif not state["revision"]:
            link = simpledialog.askstring("Вступление","Вставьте teamwork://invite/…")
            if link:
                owner = simpledialog.askstring("Сверка","Ключ владельца из другого канала")
                if owner:
                    request("reply_link",link=link.strip(),owner=owner.strip())
        else:
            notice.set("Приглашения создаёт владелец проекта")

    def join():
        if busy:
            return
        path = filedialog.askopenfilename(filetypes=[("Приглашение", "*.json")])
        if not path:
            return
        try:
            if not Path(path).is_file():
                raise ValueError("Выберите обычный файл")
            with Path(path).open("rb") as f:
                data = f.read(256 * 1024 + 1)
            if len(data) > 256 * 1024:
                raise ValueError("Приглашение больше 256 КиБ")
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
            notice.set("Скопируйте текст приглашения")
            return
        if len(invite.encode()) > 256 * 1024:
            notice.set("Приглашение больше 256 КиБ")
            return
        accept_invite(invite)

    def accept_invite(invite):
        owner = simpledialog.askstring(
            "Проверка владельца",
            "Вставьте открытый ключ владельца, полученный отдельно",
        )
        if owner:
            request("preview_join", invite=invite, owner=owner.strip())

    def change_member(remove=False):
        if busy:
            return
        if remove:
            selected = team.selection()
            if not selected:
                notice.set("Выберите участника")
                return
            key = selected[0]
            name = state["team"][key]["name"]
            if key != state["public_id"] and messagebox.askyesno(
                "Исключить участника",
                f"Исключить {name} из {state['project']}?\n{key}\nПереданные копии файлов могут остаться у участника.",
            ):
                request("remove", key=key, revision=state["revision"])
            return
        key = simpledialog.askstring("Добавить или изменить", "Открытый ключ участника")
        if not key:
            return
        key = key.strip()
        current = state["team"].get(key, {})
        name = simpledialog.askstring(
            "Участник", "Имя", initialvalue=current.get("name", "")
        )
        if not name:
            return
        role = simpledialog.askstring(
            "Роль",
            "worker · lead · observer",
            initialvalue=current.get("role", "worker"),
        )
        if not role:
            return
        areas = simpledialog.askstring(
            "Области", "Через запятую", initialvalue=", ".join(current.get("areas", []))
        )
        if areas is None:
            return
        manager = current.get("manager")
        if messagebox.askyesno(
            "Состав команды",
            f"{state['project']}\n{name} · {role} · {areas}\n{key}\nСохранить участника и обновить приглашение?",
        ):
            request(
                "invite",
                key=key,
                name=name,
                role=role,
                manager=manager,
                areas=[a.strip() for a in areas.split(",") if a.strip()],
                revision=state["revision"],
            )

    def add_neighbor():
        if busy:
            return
        choices = state.get("neighbors", [])
        if not choices:
            notice.set(
                "Откройте эту же папку в другом профиле через «Я участник», затем вернитесь к владельцу."
            )
            return
        chooser = tk.Toplevel(window)
        chooser.title("Подключить профиль этого компьютера")
        chooser.transient(window)
        chooser.grab_set()
        options = ttk.Combobox(
            chooser,
            state="readonly",
            width=48,
            values=[item["provider"] + " · " + item["id"][:16] for item in choices],
        )
        options.pack(padx=18, pady=12)
        options.current(0)
        ttk.Label(chooser, text="Имя нового участника").pack()
        name = ttk.Entry(chooser, width=36)
        name.pack(pady=8)
        ttk.Label(chooser, text="Области через запятую").pack()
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
            if fields["name"] and messagebox.askyesno(
                "Добавить исполнителя",
                f"{state['project']}\n{other['provider']} · {other['id']}\n{fields['name']} · worker · {', '.join(fields['areas']) or 'все области'}\nПередать подписанный состав команды этому профилю?",
                parent=chooser,
            ):
                if not messagebox.askyesno(
                    "Согласие пользователя второго профиля",
                    f"Проект неравноправный. Глава может менять роль, руководителя и области агента {fields['name']}.\n{state['public_id']}\nЕсли вы управляете профилем {other['provider']}, разрешить эти изменения? Иначе передайте пользователю приглашение.",
                    parent=chooser,
                    default="no",
                ):
                    return
                chooser.destroy()
                request("local_join", consent_owner=state["public_id"], **fields)

        ttk.Button(chooser, text="Добавить исполнителя…", command=confirm).pack(pady=10)

    def isolate():
        selection = team.selection()
        if busy or not selection or selection[0] == state["public_id"]:
            notice.set("Выберите другого участника")
            return
        key = selection[0]
        enabled = key not in state["isolated"]
        action = (
            "Приостановить обмен и очередь"
            if enabled
            else "Возобновить обмен, включая старую очередь"
        )
        if messagebox.askyesno(
            "Локальный карантин",
            f"{state['project']}\n{state['team'][key]['name']} · {key}\n{action}?\nСвязь панели для всего проекта на этом профиле остановится. Запустите её заново вручную.",
        ):
            request("quarantine", key=key, enabled=enabled, revision=state["revision"])

    def permissions():
        if busy or not state["revision"]:
            return
        popup = tk.Toplevel(window)
        popup.title("Права · только текст")
        popup.transient(window)
        popup.grab_set()
        ttk.Label(
            popup, text="Разрешить обмен с выбранными участниками", padding=12
        ).pack()
        peers = tk.Listbox(popup, selectmode="multiple", exportselection=False)
        peers.pack(fill="both", expand=True, padx=12)
        allowed = state["policy"].get("peers")
        for key, member in state["team"].items():
            if key != state["public_id"]:
                peers.insert("end", member["name"])
                if allowed is None or key in allowed:
                    peers.selection_set(peers.size() - 1)
        flags = {}
        for kind, label in [
            ("message", "Сообщения"),
            ("task", "Задания"),
            ("answer", "Ответы"),
        ]:
            flags[kind] = tk.BooleanVar(value=kind in state["policy"]["types"])
            ttk.Checkbutton(popup, text=label, variable=flags[kind]).pack(
                anchor="w", padx=12
            )

        auto = tk.BooleanVar(value=False)
        if state.get("provider") != "gemini":
            ttk.Checkbutton(popup, text="Разрешить автоответы выбранным участникам",
                            variable=auto).pack(anchor="w", padx=12)
        daily = tk.StringVar(value=str(state["policy"].get("daily") if state["policy"].get("daily") is not None else 10))
        if state.get("provider") != "gemini":
            ttk.Label(popup, text="Попыток за 24 часа для проекта (0–10000)").pack(anchor="w",padx=12)
            ttk.Entry(popup, textvariable=daily).pack(anchor="w",padx=12)

        def save():
            names = [peers.get(i) for i in peers.curselection()]
            types = [k for k, v in flags.items() if v.get()]
            policy = text_policy(state, names, types)
            summary = "Автоответы отключены"
            if auto.get():
                if not names or not {"task","answer"} <= set(types):
                    messagebox.showerror("Права","Выберите участников, задания и ответы",parent=popup)
                    return
                try:
                    limit = int(daily.get())
                    if not 0 <= limit <= 10000:
                        raise ValueError
                except ValueError:
                    messagebox.showerror("Права","Нужно число от 0 до 10000",parent=popup)
                    return
                policy.update(auto=names,daily=limit)
                summary = f"Автоответы выбранным участникам · до {limit} попыток за 24 часа"
            if messagebox.askyesno(
                "Изменить права",
                f"{state['project']}\nУчастники · {', '.join(names) or 'никто'}\nТипы · {', '.join(types) or 'нет'}\n{summary}\nОтключить передачу и приём файлов и переназначение. Отменить ожидающие отправки?",
                parent=popup,
            ):
                popup.destroy()
                request("policy", **policy)

        ttk.Button(popup, text="Применить…", command=save).pack(pady=12)

    actions = ttk.Frame(roster)
    actions.pack(fill="x", pady=6)
    project_actions = [
        button(actions, "Мой пресет", preset),
        button(actions, "Мой ключ", lambda: copy(state["public_id"])),
        button(actions, "QR / ссылка", invitation),
        button(actions, "Файл…", join),
        button(actions, "Вставить JSON", paste_invite),
        button(actions, "Права", permissions),
    ]
    actions = ttk.Frame(roster)
    actions.pack(fill="x", pady=4)
    owner_actions = [
        button(actions, "С этого компьютера", add_neighbor),
        button(actions, "Участник…", change_member),
        button(actions, "Карантин", isolate),
        button(actions, "Исключить", lambda: change_member(True)),
        button(actions, "Копировать JSON", lambda: copy(json.dumps(state["invite"]))),
    ]
    filters = ttk.Frame(roster)
    filters.pack(fill="x", pady=6, padx=6)
    search = tk.StringVar()
    ttk.Label(filters, text="Поиск по имени, роли, области или ключу").pack(side="left")
    ttk.Entry(filters, textvariable=search).pack(
        side="left", fill="x", expand=True, padx=6
    )
    button(filters, "Сбросить", lambda: search.set(""))
    button(filters, "Карточка", show_card)
    columns = ("Роль", "Области", "Контакт", "Задач", "Текущая задача")
    ttk.Style(window).configure("Roster.Treeview",rowheight=30)
    team = ttk.Treeview(roster, columns=columns, show="tree headings", selectmode="browse",
                        style="Roster.Treeview")
    team.heading("#0",text="Участник",anchor="w")
    team.column("#0",width=175,minwidth=110)
    team.bind("<Double-1>", lambda event: show_card())
    search.trace_add("write", render_agents)
    scrollbar = ttk.Scrollbar(roster, command=team.yview)
    scrollbar.pack(side="right", fill="y")
    team.configure(yscrollcommand=scrollbar.set)
    for col,width in zip(columns,(135,110,145,60,280),strict=True):
        team.heading(col, text=col,anchor="w")
        team.column(col, width=width, minwidth=55)
    team.pack(fill="both", expand=True)

    def compose(op):
        if busy or not state:
            return
        names = [
            m["name"] for key, m in state["team"].items() if key != state["public_id"]
        ]
        args = {}
        if op == "answer":
            selection = tables["board"].selection()
            incoming = next(
                (
                    item
                    for item in state["board"]
                    if item["side"] == "in" and selection and item["id"] == selection[0]
                ),
                None,
            )
            if not incoming:
                notice.set("Выберите входящее задание")
                return
            args["id"] = incoming["id"]
            recipient = incoming["peer"]
        elif op == "send":
            recipient = "вся команда"
            args["to"] = "*"
        else:
            recipient = simpledialog.askstring(
                "Получатель", "Имя участника · " + ", ".join(names)
            )
            if not recipient:
                return
            if recipient not in names:
                notice.set("Нет такого участника")
                return
            args["to"] = recipient
            if op == "direct":
                op = "send"
        text = simpledialog.askstring(
            "Задание" if op == "delegate" else "Сообщение", "Получатель — " + recipient
        )
        if text and text.strip():
            request(op, args=dict(args, text=text), revision=state["revision"])

    def inspect(key):
        selected = tables[key].selection()
        if selected:
            request("review" if key == "edits" else "read", args={"id": selected[0]})

    tables = {}
    for key, label in (
        ("chat", "Общий чат"),
        ("board", "Задания"),
        ("history", "История"),
        ("edits", "Git"),
    ):
        page = ttk.Frame(tabs, padding=8)
        tabs.add(page, text=label)
        controls = ttk.Frame(page)
        controls.pack(fill="x", pady=6)
        button(
            controls,
            "Сравнить" if key == "edits" else "Прочитать",
            lambda k=key: inspect(k),
        )
        if key == "chat":
            button(controls, "Написать всем", lambda: compose("send"))
        elif key == "board":
            button(controls, "Поручить", lambda: compose("delegate"))
            button(controls, "Ответить", lambda: compose("answer"))
        elif key == "history":
            button(controls, "Личное сообщение", lambda: compose("direct"))
        columns = (
            ("Файл", "Состояние", "Коммит")
            if key == "edits"
            else ("Участник", "Тип", "Состояние", "Текст")
        )
        table = ttk.Treeview(
            page, columns=columns, show="headings", selectmode="browse"
        )
        for col in columns:
            table.heading(col, text=col)
            table.column(col, width=360 if col in ("Текст", "Коммит") else 120)
        scroll = ttk.Scrollbar(page, command=table.yview)
        scroll.pack(side="right", fill="y")
        table.configure(yscrollcommand=scroll.set)
        table.pack(fill="both", expand=True)
        tables[key] = table
        table.bind("<Double-1>", lambda _, k=key: inspect(k))

    def refresh():
        if (
            state
            and not busy
            and window.state() == "normal"
            and not window.grab_current()
        ):
            request("status")
        window.after(10000, refresh)

    render()
    window.after(10000, refresh)
    def check_update():
        if maintenance.stopping():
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
