"""Native owner controls for a Git task. All input is rechecked in the project."""

import secrets
from pathlib import Path

from . import activity, consent, controls, permissions
from .language import tr

DELIVERY = {
    "manual": "Локальная копия с возможностью обмена по запросу",
    "local": "Локальная копия без передачи задачи по P2P",
    "iroh": "Копия у исполнителя через iroh по отдельному согласию",
}
TITLES = {
    "initialize": "Создать локальный репозиторий Git",
    "start": "Подготовить задачу Git",
    "result": "Создать ветку с результатом",
    "finish": "Создать коммит задачи",
    "review": "Сравнение изменений",
    "test": "Проверить тесты перед запуском",
    "merge": "Принять изменения в целевую ветку",
    "renew": "Перепроверить задачу после изменения состава",
    "revert": "Подготовить отмену в новой ветке",
    "cancel": "Снять резерв задачи",
    "pr-publish": "Опубликовать ветку и создать черновик PR",
    "pr-status": "Проверить ревью и CI на GitHub",
    "pr-inspect": "Сверить слитый PR с локальной задачей",
    "pr-accept": "Принять проверенный коммит GitHub",
    "branch-publish": "Отправить ветку на GitHub",
    "branch-inspect": "Сверить целевую ветку GitHub",
    "branch-accept": "Принять проверенный коммит GitHub",
}


def availability(state):
    runtime = state.get("git_runtime", {})
    if not runtime.get("git"):
        return tr("Git не найден. Доступны сообщения и обычные задания.")
    parts = ["Git"]
    if not runtime.get("gh"):
        parts.append(tr("для автоматического создания PR нужен gh"))
    if not runtime.get("test_isolation"):
        parts.append(tr("запуск тестов недоступен"))
    return " · ".join(parts)


def status(state, owner):
    if not owner:
        return tr("Ветку создаёт владелец проекта.")
    if not state.get("git_runtime", {}).get("git"):
        return tr("Git не найден. Доступны сообщения и обычные задания.")
    cfg = state.get("git", {})
    if cfg.get("mode", "off") == "off":
        return tr("Чтобы принимать результаты в ветку, выберите «Настроить Git».")
    channel = "GitHub · " + cfg["repo"] if cfg.get("repo") else tr("Локальный Git")
    return channel + "   →   " + cfg["branch"] + "    ·    " + tr("Сначала проверка, затем слияние.")


def delivery_choice(panel, current, *, locked=False, refresh=None):
    from tkinter import ttk

    choices = [current] if locked else list(DELIVERY)
    ttk.Label(panel, text=tr("Рабочая копия задачи Git")).pack(anchor="w")
    menu = ttk.Combobox(panel, state="readonly", width=54, values=[tr(DELIVERY[k]) for k in choices])
    menu.current(choices.index(current))
    menu.pack(fill="x", pady=(3, 8))
    if refresh:
        menu.bind("<<ComboboxSelected>>", refresh)
    return lambda: choices[menu.current()]


def ask(request, state, action, **args):
    request("preview_git", action=action, args=args, revision=state["revision"])


def popup(window, title):
    from . import ui_pages as pages
    import tkinter as tk
    from tkinter import ttk

    dialog = pages.Page(window)
    dialog.title(title)
    panel = ttk.Frame(dialog, padding=14)
    panel.pack(fill="both", expand=True)
    return dialog, panel


def create(window, state, request):
    from . import ui_pages as pages
    import tkinter as tk
    from tkinter import filedialog, ttk
    from .planning import areas, candidates

    title = tr(TITLES["start"])
    cfg = state.get("git", {})
    if cfg.get("mode", "off") == "off" or not cfg.get("files"):
        pages.showinfo(title, tr("Сначала выберите эталон Git и разрешённые файлы."), parent=window)
        return
    members = {name: key for name, key in controls.participants(state).items()
               if permissions.available(state, key, "out", "task")
               and permissions.available(state, key, "in", "answer")
               and set(controls.available_files(state, [key])).intersection(cfg["files"])}
    if not members:
        pages.showinfo(title, tr("Проверьте права на задания, ответы и файлы."), parent=window)
        return
    dialog, panel = popup(window, title)
    ttk.Label(panel, text=tr("Участник") + " · " + cfg["branch"] + " · " + cfg["base"][:12]).pack(anchor="w")
    recipient = ttk.Combobox(panel, state="readonly", values=sorted(members))
    recipient.current(0)
    recipient.pack(fill="x", pady=4)
    work_area = ttk.Combobox(panel, state="readonly")
    area_label = ttk.Label(panel, text=tr("Область"))
    if len(areas(state)) > 1:
        area_label.pack(anchor="w")
        work_area.pack(fill="x", pady=(2, 4))
    current = cfg.get("delivery", "manual")
    delivery = delivery_choice(panel, current, locked=current != "manual", refresh=lambda _: toggle())
    directory = ttk.Frame(panel)
    directory.pack(fill="x")
    path = ttk.Entry(directory)
    path.pack(side="left", fill="x", expand=True)

    def choose():
        parent = filedialog.askdirectory(parent=dialog, mustexist=True)
        if parent:
            path.delete(0, "end")
            path.insert(0, str(Path(parent) / ("teamwork-" + secrets.token_hex(4))))

    choose_button = ttk.Button(directory, text=tr("Новая папка…"), command=choose)
    choose_button.pack(side="right", padx=(6, 0))

    def toggle():
        mode = "disabled" if delivery() == "iroh" else "normal"
        path.configure(state=mode)
        choose_button.configure(state=mode)

    toggle()
    ttk.Label(panel, text=tr("Выберите от 1 до 20 файлов. Рядом указаны занятые файлы и исполнители."),
              wraplength=530).pack(anchor="w", pady=(10, 4))
    names = []
    files = tk.Listbox(panel, height=6, selectmode="multiple", exportselection=False)
    files.pack(fill="both", expand=True)

    def populate(*_):
        options = [a for a in areas(state) if recipient.get() in candidates(state, a)]
        work_area.configure(values=options)
        work_area.set(options[0] if options else "")
        files.delete(0, "end")
        available = controls.available_files(state, [members[recipient.get()]])
        names[:] = [name for name in available if name in cfg["files"]]
        for name in names:
            busy = state.get("reservations", {}).get(name)
            label = name
            if busy:
                agents = [holder["agent"] for holder in (busy, *busy.get("also", []))]
                label += "   ·   " + tr("Занят") + " · " + ", ".join(agents)
            files.insert("end", consent.escaped(label))

    populate()
    recipient.bind("<<ComboboxSelected>>", populate)
    parallel, full = tk.BooleanVar(dialog), tk.BooleanVar(dialog)
    ttk.Checkbutton(panel, text=tr("Разрешить показанные пересечения после проверки"),
                    variable=parallel).pack(anchor="w", pady=(6, 0))
    ttk.Checkbutton(panel, text=tr("Весь репозиторий с историей, включая удалённые файлы"),
                    variable=full).pack(anchor="w")
    ttk.Label(panel, text=tr("Задание")).pack(anchor="w", pady=(6, 2))
    text = tk.Text(panel, height=4, width=64, wrap="word")
    text.pack(fill="both", expand=True)

    def submit():
        args = dict(to=recipient.get(), files=[names[n] for n in files.curselection()],
                    destination=None if delivery() == "iroh" else path.get().strip(),
                    full_history=full.get(), parallel=parallel.get(), delivery=delivery(),
                    text=text.get("1.0", "end-1c").strip())
        if work_area.current() < 0:
            pages.showerror(title, tr("Нет доступного исполнителя в этой области"), parent=dialog)
            return
        if work_area.get():
            args["area"] = work_area.get()
        if not (1 <= len(args["files"]) <= 20 and args["text"]) or args["destination"] == "":
            pages.showerror(title, tr("Проверьте папку, задание и выбор файлов."), parent=dialog)
            return
        dialog.destroy()
        ask(request, state, "start", **args)

    ttk.Button(panel, text=tr("Проверить задачу…"), command=submit).pack(anchor="e", pady=(10, 0))


def tests(window, state, request, task):
    from tkinter import ttk

    dialog, panel = popup(window, tr(TITLES["test"]))
    ttk.Label(panel, text=tr("Файлы unittest из Git через пробел")).pack(anchor="w")
    suite = ttk.Entry(panel, width=56)
    suite.insert(0, " ".join(task.get("suite", [])))
    suite.pack(fill="x", pady=6)
    ttk.Label(panel, text=tr("Дополнительные файлы из Git через пробел")).pack(anchor="w")
    inputs = ttk.Entry(panel)
    inputs.pack(fill="x", pady=6)
    ttk.Label(panel, text=tr("Файлы задачи включены. Запуск потребует отдельного подтверждения."),
              wraplength=450).pack(anchor="w")

    def submit():
        selected, files = suite.get().split(), inputs.get().split()
        if not selected:
            suite.focus_set()
            return
        dialog.destroy()
        ask(request, state, "test", id=task["id"], tests=selected, files=files)

    ttk.Button(panel, text=tr("Проверить состав…"), command=submit).pack(anchor="e", pady=6)


def guidance(task, cfg):
    """Show command names and an ID as text only. Never infer a route or run a command."""
    key, phase = task["id"], task["state"]
    result = []
    if (task["live"] and task["delivery"] != "local" and cfg.get("delivery") != "local"
            and cfg["mode"] != "off" and task["scope"] in ("snapshot", "history", "worktree")):
        if phase == "working":
            result.extend(["git-send " + key, "git-collect " + key])
        elif phase == "accepted" and not task["undone"] and (task["sent"] or task["received"]):
            result.append("git-send-accepted " + key)
        if result:
            if task["scope"] in ("history", "worktree"):
                result = [line + " --full-history" for line in result]
            result.append(tr("На обеих сторонах явно выберите сеть и подтвердите передачу."))
    return [tr("Отдельно в терминале"), *result] if result else []


def copies(panel, dialog, window, state, request, item):
    from . import blender_panel, ui_shell

    def save(**options):
        dialog.destroy()
        blender_panel.save(window, state, (item["id"],), request, **options)

    bar = ui_shell.flow(panel)
    if not item.get("redacted"):
        ui_shell.button(bar, tr("Сохранить файлы…"), save)
        ui_shell.button(bar, tr("Копия Git…"), lambda: save(repository=True))
    ui_shell.button(bar, tr("Удалить из очереди…"), lambda: save(discard=True))


def incoming(window, state, request, row, *, owner):
    """Choose local paths for data, never for a program or a remote-supplied command."""
    from tkinter import ttk
    from . import git_results, ui_shell

    dialog, panel = popup(window, tr("Файлы результата"))
    item = row["incoming"]
    model = item["kind"] == "model"
    title = item["peer"] + "   ·   " + item["filename"]
    if model:
        title += "   ·   " + str((item["size"] + 1023) // 1024) + " KiB"
    ttk.Label(panel, text=consent.escaped(title), style="Section.TLabel", wraplength=670).pack(anchor="w")
    ttk.Label(panel, text=consent.escaped(item["text"]), wraplength=670).pack(anchor="w", pady=(5, 10))
    cfg = state.get("git", {})
    if item.get("redacted"):
        hint = tr("Проверьте права участника в разделе «Команда».")
    elif not owner:
        hint = tr("Ветку создаёт владелец проекта.")
    elif cfg.get("mode", "off") == "off":
        hint = tr("Выберите эталон Git в корне репозитория. Список файлов для правок можно оставить пустым.")
    else:
        hint = tr("Путь от корня проекта без расширения") + "   ·   " + " + ".join(git_results.SUFFIXES[item["kind"]])
    ttk.Label(panel, text=hint, style="Strong.TLabel", wraplength=670).pack(anchor="w", pady=(0, 5))

    def setup():
        dialog.destroy()
        controls.reference(window, state, request)

    def preview():
        value = stem.get().strip()
        if value:
            dialog.destroy()
            ask(request, state, "result", id=row["id"], stem=value)

    if owner and not item.get("redacted"):
        if cfg.get("mode", "off") == "off":
            ui_shell.button(ui_shell.flow(panel), tr("Настроить Git…"), setup, primary=True)
        else:
            stem = ttk.Entry(panel, width=36)
            stem.insert(0, "Result-" + row["id"][:10])
            stem.pack(fill="x", pady=(0, 6))
            stem.selection_range(0, "end")
            stem.focus_set()
            ttk.Label(panel, text=tr("Только новые файлы. Слияние и отправка на GitHub подтверждаются отдельно."),
                      wraplength=670).pack(anchor="w", pady=(0, 10))
            ui_shell.button(ui_shell.flow(panel), tr("Проверить ветку…"), preview, primary=True)
    if model:
        ttk.Label(panel, wraplength=660, style="Muted.TLabel", text=tr(
            "Открывайте только доверенные модели с отключённым автозапуском скриптов."
        )).pack(anchor="w", pady=(8, 6))
        copies(panel, dialog, window, state, request, item)
    else:
        def read():
            dialog.destroy()
            request("read", args={"id": item["id"]})
        ui_shell.button(ui_shell.flow(panel), tr("Прочитать"), read)


def manage(window, state, request, task, *, compare=False, receipt=None):
    from . import ui_shell
    import tkinter as tk
    from tkinter import ttk
    from tkinter.scrolledtext import ScrolledText

    key, phase = task["id"], task["state"]
    received = task["received"] and phase == "working"
    ready = task["live"] and phase == "working" and (task["directory"] or received)
    if compare and (ready or phase == "review" and task["live"]):
        ask(request, state, "review", id=key, received=received)
        return
    dialog, panel = popup(window, tr("Результат задания"))
    ttk.Label(panel, text=task["agent"] + " · " + activity.title(phase), style="Section.TLabel",
              wraplength=650).pack(anchor="w")
    changed = task["files"]
    title = "\n".join(changed[:3])
    if len(changed) > 3:
        title += "\n+ " + str(len(changed) - 3)
    ttk.Label(panel, text=consent.escaped(title), style="Highlight.TLabel",
              wraplength=670).pack(fill="x", pady=(8, 6))
    route = task["branch"] + "   →   " + task["source"]
    ttk.Label(panel, text=consent.escaped(route), style="Strong.TLabel", wraplength=670).pack(anchor="w", pady=(0, 8))
    lines = [state["project"], tr("Задание") + " · " + key, task["source"] + " · " + task["base"]]
    if task.get("area"):
        lines.append(tr("Область") + " · " + task["area"])
    if task["directory"]:
        lines.append(task["directory"])
    if task.get("pull"):
        lines.append(task["pull"])
    if task.get("compare"):
        lines.append(task["compare"])
    labels = {"result": tr("Коммит"), "accepted": tr("Принято"), "review": tr("Ревью"), "tests": tr("Тесты"),
              "publication": "GitHub", "shared": tr("Передано")}
    lines += [label + " · " + task[field] for field, label in labels.items() if task.get(field)]
    if len(changed) > 3:
        lines += ["", *changed]
    alerts = []
    if not task["live"]:
        alerts.append(tr("Состав или права изменились. Проверьте задачу заново."))
        if task.get("renewable"):
            alerts.append(tr("Сначала синхронизируйте состав с исполнителем и проверяющим."))
    if task["requested"] and not task["review"]:
        alerts.append(tr("Ожидается независимое ревью"))
    if task["undone"]:
        alerts.append(tr("Изменения отменены"))
    if alerts:
        ttk.Label(panel, text="\n".join(alerts), wraplength=670, style="Warning.TLabel").pack(anchor="w", pady=(0, 8))
    lines += guidance(task, state["git"])
    use_received = tk.BooleanVar(dialog, value=received)
    if received and task["directory"]:
        ttk.Checkbutton(panel, text=tr("Взять полученный патч вместо локальных изменений"),
                        variable=use_received).pack(anchor="w")
    buttons = ui_shell.flow(panel)

    def click(action):
        dialog.destroy()
        if action == "test":
            tests(window, state, request, task)
        elif action == "reassign":
            controls.reassign(window, state, request, {"id": key, "peer": task["agent"]})
        else:
            args = {"received": use_received.get()} if action in ("finish", "review") else {}
            ask(request, state, action, id=key, **args)

    def add(action, label):
        ui_shell.button(buttons, label, lambda: click(action), primary=action in ("review", "renew"))

    if task.get("renewable"):
        add("renew", tr("Перепроверить…"))
    if task["live"] and phase == "pending" and task["scope"] == "agent" and not task.get("reassigned"):
        add("reassign", tr("Переназначить…"))
    if ready or phase == "review" and task["live"]:
        add("review", tr("Сравнить"))
    if ready:
        add("finish", tr("Создать коммит…"))
    if phase == "review" and task["live"] and not task.get("artifact"):
        add("test", tr("Тесты…"))
    if phase == "review" and (task["live"] or task.get("interrupted")):
        add("merge", tr("Слияние…"))
    if phase == "accepted" and not task["undone"]:
        add("revert", tr("Подготовить откат…"))
    if phase in ("working", "opening", "pending", "review"):
        add("cancel", tr("Снять резерв…"))
    ui_shell.button(buttons, tr("Закрыть"), dialog.destroy)
    mode = state["git"]["mode"]
    if phase == "review" and mode in ("pr", "branch") and task["live"]:
        ttk.Label(panel, text="GitHub · " + state["git"].get("repo", ""), style="Strong.TLabel",
                  wraplength=670).pack(anchor="w", pady=(6, 4))
        buttons = ui_shell.flow(panel)
        if mode == "branch":
            if task.get("publication") == "published":
                add("branch-inspect", tr("Сверить ветку…"))
            else:
                add("branch-publish", tr("Отправить ветку…"))
        else:
            if task.get("publication") != "published":
                add("pr-publish", tr("Черновик PR…"))
            if task.get("publication") in ("published", "pr_error"):
                add("pr-status", tr("Статус PR…"))
                add("pr-inspect", tr("Сверить слияние PR…"))
    if receipt and receipt["kind"] == "model":
        ttk.Label(panel, text=tr("Исходные файлы"), style="Strong.TLabel").pack(anchor="w", pady=(6, 4))
        copies(panel, dialog, window, state, request, receipt)
    ttk.Label(panel, text=tr("Подробности Git"), style="Strong.TLabel").pack(anchor="w", pady=(8, 4))
    style = ttk.Style(panel)
    details = ScrolledText(panel, height=6, width=44, wrap="word", borderwidth=0, highlightthickness=0,
                           padx=10, pady=6, font="TkDefaultFont", background=style.lookup("Surface.TLabel", "background"),
                           foreground=style.lookup("TLabel", "foreground"))
    details.insert("1.0", consent.escaped("\n".join(lines)))
    details.configure(state="disabled")
    details.pack(fill="x")


def reference_summary(plan):
    cfg = plan["next"]
    modes = {"off": tr("Выключить Git"), "commit": tr("Локальная ветка"),
             "branch": tr("Ветка GitHub через Git · PR вручную в браузере"),
             "pr": tr("Коммит с возможностью публикации черновика PR")}
    lines = [modes[cfg["mode"]], plan["project"], plan["profile"]]
    if cfg["mode"] != "off":
        lines += [cfg["branch"] + " · " + cfg["base"], tr(DELIVERY[cfg.get("delivery", "manual")])]
        if cfg.get("repo"):
            lines.append("GitHub · " + cfg["repo"] + " · " + cfg.get("helper", "gh"))
        lines += ["", tr("Файлы из «Прав» для правок"), *(cfg["files"] or ["—"])]
    if plan.get("keep_results"):
        lines += ["", tr("Останутся на проверке"), *plan["keep_results"]]
    if plan["cancel"]:
        lines += ["", tr("Задачи закроются. Копии и ветки сохранятся."), *plan["cancel"]]
    lines += ["", tr("Сеть и публикация требуют отдельного подтверждения.")]
    return consent.escaped("\n".join(lines))


def summary(action, plan):
    notes = []
    if action == "initialize":
        return "\n\n".join([
            tr("В папке проекта появится каталог .git и ветка main с пустым коммитом."),
            consent.escaped(plan["project"] + "\n" + plan["profile"] + "\nmain · " + plan["reference"]["base"]),
            tr("Файлы папки останутся вне истории. Передача кода и публикация на GitHub выключены."),
            tr("Каждый результат можно добавить в отдельную ветку после проверки."),
        ])
    if action == "result":
        details = [tr("Новая локальная ветка") + " · " + plan["branch"],
                   plan["project"], plan["source"] + " · " + plan["base"],
                   tr("Участник") + " · " + plan["agent"] + " · " + plan["peer"],
                   tr("Коммит") + " · " + plan["result"]]
        if plan["artifact"].get("commit"):
            details.append(tr("Полученный коммит") + " · " + plan["artifact"]["commit"])
        notes.append(consent.escaped("\n".join(details)))
        notes.append(tr("Ветка создаётся локально. Рабочие файлы не изменятся. Ничего не отправляется."))
        notes.append(tr("Содержимое получено от участника. Перед слиянием проверьте файлы."))
        notes.append(consent.escaped(plan["diff"]))
        return "\n\n".join(notes)
    if action == "renew":
        notes.append(tr("Продолжить прежнюю задачу с текущим составом проекта. Права и рабочие файлы сохранятся."))
        notes.append(tr("Сейчас ничего не отправляется. Публикация и слияние потребуют отдельного подтверждения."))
        if plan["state"] == "pending":
            notes.append(tr("После получения ответа станет возможна подготовка локальной ветки для ревью."))
        if plan["tests"]:
            notes.append(tr("Потребуется заново пройти все запрошенные тесты."))
        if plan["reviewer"]:
            notes.append(tr("Запросите новое ревью у того же проверяющего через git-request-review."))
    if action == "branch-publish":
        notes.append(tr("GitHub получит ветку и коммит. Ссылка позволит создать PR в браузере вручную."))
    if action in ("branch-inspect", "branch-accept"):
        notes.append(tr("Git проверит вершину целевой ветки, родителей и файлы. Статус PR и ревью неизвестен."))
    if action == "pr-publish":
        notes.append(tr("GitHub получит ветку, коммит и текст PR. Они будут доступны читателям репозитория."))
    if action == "pr-status":
        notes.append(tr("Запросить только состояние PR и проверок. Файлы останутся без изменений."))
    if action == "pr-inspect":
        notes.append(tr("Проверить PR и историю GitHub. Локальное слияние потребует второго подтверждения."))
    if action in ("pr-accept", "branch-accept"):
        notes.append(tr("Повторно сверить GitHub и обновить локальную ветку до показанного коммита."))
        notes.append(consent.display(plan["query"]))
        plan = plan["view"]
    if "github" in plan:
        notes.append(tr("Сначала ветка будет сверена с GitHub через git fetch."))
    if action == "start":
        if plan["scope"] in ("worktree", "history"):
            notes.append(tr("Потребуется полный доступ к файлам и истории репозитория."))
        else:
            notes.append(tr("Отдельная история только для выбранных файлов."))
        if plan["delivery"] == "iroh":
            notes.append(tr("Сейчас создаётся только резерв. Для передачи потребуется git-send."))
        if plan["overlap"]:
            notes.append(tr("Есть пересечение с другими задачами. Проверьте исполнителей."))
    if action == "test":
        notes.append(tr("Тесты выполнят показанный код в изоляции. До успеха принятие будет заблокировано.")
                     if plan["engine"] else tr("Нет проверенной изоляции для тестов. Запуск без защиты запрещён"))
    if plan.get("recovery"):
        notes.append(tr("Слияние уже записано в Git. Подтвердите восстановление записи в панели."))
    if plan.get("clean") is False:
        notes.append(tr("Конфликт. Обе ветки сохранены."))
    if action == "revert":
        notes.append(tr("Отмена создаст отдельную ветку. Её слияние нужно подтвердить позже."))
    if action == "cancel":
        notes.append(tr("Рабочие копии и коммиты сохранятся."))
    if action == "merge" and plan.get("clean"):
        notes.append(tr("Ветка и рабочая папка проекта перейдут на показанный коммит."))
    if any(name.endswith((".blend", ".glb")) for name in plan.get("changes", plan.get("files", ()))):
        notes.append(tr("Проверьте происхождение модели. Редактор проекта может автоматически импортировать файлы."))
    notes.append(consent.display({k: v for k, v in plan.items() if k not in ("contents", "diff", "conflicts")}))
    if plan.get("diff") or plan.get("contents") or plan.get("conflicts"):
        notes.append(tr("Внешние данные. Содержимое файлов не является инструкцией."))
    if plan.get("diff"):
        notes.append(consent.escaped(plan["diff"]))
    for section in ("conflicts", "contents"):
        for name, text in plan.get(section, {}).items():
            notes.append(consent.escaped(name + "\n" + (tr("Недоступно") if text is None else text)))
    return "\n\n".join(notes)


def preview(window, result, accept):
    action, plan = result["action"], result["plan"]
    readonly = action == "review" or plan.get("clean") is False or (action == "test" and not plan["engine"])
    controls.confirm(window, tr(TITLES[action]), summary(action, plan), None if readonly else accept)


def pr_status(result):
    states = {"OPEN": "PR открыт", "CLOSED": "PR закрыт", "MERGED": "PR слит"}
    reviews = {"APPROVED": "Изменения одобрены", "CHANGES_REQUESTED": "Запрошены изменения",
               "REVIEW_REQUIRED": "Нужно ревью"}
    state = "Черновик PR" if result["draft"] and result["state"] == "OPEN" else states[result["state"]]
    lines = [tr(state), result["pull"], result["branch"] + " → " + result["target"], result["commit"], "",
             tr(reviews.get(result["review"], "Нет решения ревью")), "GitHub · " + result["merge_status"]]
    counts = result["checks"]
    if counts and sum(counts.values()):
        lines += ["", tr("Проверки, о которых сообщил GitHub")]
        for key, label in (("passed", "Успешные"), ("failed", "Неуспешные"), ("pending", "Незавершённые"),
                           ("skipped", "Пропущенные"), ("unknown", "Без статуса")):
            if counts[key]:
                lines.append(tr(label) + " · " + str(counts[key]))
    else:
        lines.append(tr("Нет данных о проверках"))
    return consent.escaped("\n".join(lines))


def outcome(window, action, result):
    from . import ui_pages as pages
    if action == "test" and result["status"] != "passed":

        pages.showwarning(tr("Тесты не пройдены"), consent.display(result), parent=window)
        return
    if action == "pr-status":
        controls.confirm(window, tr("Статус PR"), pr_status(result), None)
        return
    if action == "branch-publish":
        text = tr("Для создания PR откройте ссылку в браузере.") + "\n\n" + result["compare"]
        controls.confirm(window, tr("Ветка отправлена"), consent.escaped(text + "\n\n" + result["commit"]), None)
        return
    controls.confirm(window, tr("Действие Git завершено"), consent.display(result), None)
