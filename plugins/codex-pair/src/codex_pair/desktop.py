"""Desktop controller. Tk stays on the main thread, Workspace owns the workers."""

import asyncio
from concurrent.futures import ThreadPoolExecutor

from .dashboard import Workspace


def members(state):
    team = state["team"]
    for key, member in team.items():
        manager = team.get(member["manager"], {})
        yield (
            member["name"],
            member["role"],
            manager.get("name", "—"),
            ", ".join(member["areas"]),
            state["active_tasks"].get(key, 0),
        )


def launch():
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog, ttk

    window = tk.Tk()
    window.title("Agent Teamwork")
    window.geometry("960x620")
    window.minsize(800, 500)
    workspace = Workspace()
    executor = ThreadPoolExecutor(max_workers=1)
    agent = None
    state = None
    busy = False

    def request(op, **fields):
        nonlocal busy
        if op == "open":
            folders.set(state["project"] if state else "")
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
            except Exception as error:
                notice.set(str(error) or type(error).__name__)
                return
            if op == "stop_all":
                window.destroy()
                return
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

        finish()

    def render():
        team.delete(*team.get_children())
        if state:
            for row in members(state):
                team.insert("", "end", values=row)
        running = bool(state and state["running"])
        external = bool(state and state["worker"] and not running)
        connection.set(
            "Связь активна"
            if running
            else "Внешний процесс"
            if external
            else "Отключено"
        )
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
        request("stop_all")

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
    ttk.Label(network, textvariable=connection, width=19).pack(side="left")
    starts = [
        button(network, label, lambda n=kind: request("start", network=n, count=0))
        for label, kind in [("Локально", "local"), ("Интернет", "internet")]
    ]
    stop = button(network, "Остановить", lambda: request("stop"))
    button(network, "Обновить", lambda: request("status"))
    ttk.Label(network, text="Запуск без автоответов").pack(side="right")
    notice = tk.StringVar(value="Выберите профиль")
    ttk.Label(window, textvariable=notice, wraplength=750).pack(
        side="bottom", anchor="w", padx=20, pady=10
    )
    tabs = ttk.Notebook(window)
    tabs.pack(fill="both", expand=True, padx=18, pady=10)
    roster = ttk.Frame(tabs)
    tabs.add(roster, text="Команда")
    columns = ("Участник", "Роль", "Руководитель", "Области", "Задач")
    team = ttk.Treeview(roster, columns=columns, show="headings")
    for col in columns:
        team.heading(col, text=col)
        team.column(col, width=120)
    team.pack(fill="both", expand=True)

    def refresh():
        if state and not busy and window.state() == "normal":
            request("status")
        window.after(10000, refresh)

    render()
    window.after(10000, refresh)
    window.protocol("WM_DELETE_WINDOW", close)
    try:
        window.mainloop()
    finally:
        executor.shutdown()
        workspace.close()
