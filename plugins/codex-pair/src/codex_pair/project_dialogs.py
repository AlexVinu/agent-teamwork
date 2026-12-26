"""Human-only project creation, enrollment and approval in the native panel."""

import asyncio
import queue
import threading
import time
from concurrent.futures import Future

from . import governance, invites, project_connection as net, project_join as join, project_roster as roster
from . import project_leadership as leadership, roles
from .agents import DESKTOP_CLIENTS
from .language import tr
from .privacy import safe_error

INTERNET = "При подключении через интернет iroh получит сетевые адреса и идентификаторы соединения."
DIRECT = "Прямое соединение по IP без публичных ретрансляторов. Адрес устройства будет виден другой стороне."
LIMITS = "Права на задания, файлы, запуск моделей и GitHub настраиваются отдельно."
MANUAL = "Глава проверяет каждую заявку"
AUTOMATIC = "Первый получатель ссылки вступит без дополнительного одобрения"
LOCAL = "Подтвердите добавление только для двух своих профилей на этом компьютере."
COMPATIBILITY = "Для приглашения с особыми настройками профиля всем нужна beta.46 или новее. Старые версии не смогут сверить новый состав."


def dialog(window, title):
    import tkinter as tk
    from tkinter import ttk

    box = tk.Toplevel(window)
    box.transient(window)
    box.title(tr(title))
    box.grab_set()
    box.bind("<Escape>", lambda _: box.destroy())
    page = ttk.Frame(box, padding=18)
    page.pack(fill="both", expand=True)
    return box, page


def line(page, text, *, strong=False):
    from tkinter import ttk

    opts = {"font": "TkHeadingFont"} if strong else {}
    widget = ttk.Label(page, text=text, wraplength=510, justify="left", **opts)
    widget.pack(fill="x", pady=4)
    return widget


def entry(page, title, initial=""):
    from tkinter import ttk

    line(page, tr(title))
    widget = ttk.Entry(page, width=54)
    widget.insert(0, initial)
    widget.pack(fill="x", pady=(0, 6))
    return widget


def create(window, path, request):
    import tkinter as tk
    from tkinter import messagebox, ttk

    box, page = dialog(window, "Новый проект")
    line(page, str(path))
    title = entry(page, "Название проекта")
    name = entry(page, "Ваше имя в проекте · a–z, 0–9, _ и -")
    line(page, tr("Контакты участников"), strong=True)
    mode = tk.StringVar(page, value=roster.HEADS)
    for code, text in roster.VISIBILITY.items():
        ttk.Radiobutton(page, text=tr(text), value=code, variable=mode).pack(anchor="w", pady=3)
    line(page, tr("Главы видят всех участников. Видимость закрепляется при создании проекта."))
    line(page, tr(leadership.AUTHORITY))
    line(page, tr(LIMITS))

    def submit():
        try:
            label = roster.label(title.get().strip())
            user = roster.profile(name.get().strip(), [], head=True)
        except ValueError as exc:
            messagebox.showerror(box.title(), tr(safe_error(exc)), parent=box)
            return
        selected = mode.get()
        box.destroy()
        request("open", root=path, mode="owner", name=user["name"], management="managed",
                project_title=label, visibility=selected)

    ttk.Button(page, text=tr("Создать проект"), command=submit).pack(anchor="e", pady=(10, 0))
    title.focus_set()


def grant_summary(grant, *, heads=None):
    from .profile_dialogs import INSTRUCTIONS

    project, member = grant["project"], grant["member"]
    if heads is None:
        heads = grant["history"][-1]["heads"]
    details = [
        project["title"], tr("ID проекта") + " · " + project["id"],
        tr(roster.VISIBILITY[project["visibility"]]),
        tr("Приглашает") + " · " + grant["name"] + "\n" + grant["issuer"],
        tr("Участник") + " · " + member["name"],
        roles.describe(member),
        tr("Области") + " · " + (", ".join(member["areas"]) or tr("все области")),
        leadership.describe(project, heads),
    ]
    if member["instructions"]:
        details.append(tr(INSTRUCTIONS))
    if roster.customized(member):
        details.append(tr(COMPATIBILITY))
    if grant["head"]:
        details.append(tr("Новый глава получит все контакты и сможет приглашать и исключать участников."))
        details.append(tr("Открытый ключ получат все нынешние и будущие участники."))
        details.append(tr("Ключ главы останется в подписанной истории после исключения."))
    elif project["visibility"] == roster.ALL:
        details.append(tr("Открытый ключ получат все нынешние и будущие участники."))
    else:
        details.append(tr("Открытый ключ получат только нынешние и будущие главы."))
        if project["visibility"] == roster.LISTED:
            details.append(tr("Остальные участники увидят имя и роль."))
    details.append(tr("Полный профиль виден тем же участникам, что и открытый ключ."))
    details.append(tr(LIMITS))
    return "\n".join(details)


def local_summary(plan):
    return "\n\n".join([grant_summary(plan["grant"], heads=plan["heads"]), plan["root"],
                        plan["provider"] + " · " + plan["participant"], tr(LOCAL)])


def direct(window, *, guest, proceed):
    """Keep the one-use link and direct addresses separate. No network activity until submit."""
    from tkinter import messagebox, ttk

    box, page = dialog(window, "Напрямую по IP")
    line(page, tr(DIRECT))
    line(page, tr("Укажите свой IP и свободный порт от 1024 до 65535. Пример для одного компьютера — 127.0.0.1:45000."))
    local = entry(page, "Мой IP и порт")
    if guest:
        remote = entry(page, "IP и порт главы")
        line(page, tr("Условия будут запрошены с временным ключом. Вступление подтверждается отдельно."))
    else:
        line(page, tr("Передайте участнику ссылку и свой адрес. Сверьте ID проекта по другому каналу."))

    def close():
        box.destroy()
        window.grab_set()

    def submit():
        try:
            options = net.network(guest=guest, internet=False, listen=local.get().strip(),
                                  remote=remote.get().strip() if guest else None)
        except ValueError as exc:
            messagebox.showerror(box.title(), tr(safe_error(exc)), parent=box)
            return
        close()
        proceed(options)

    box.protocol("WM_DELETE_WINDOW", close)
    box.bind("<Escape>", lambda _: close())
    bar = ttk.Frame(page)
    bar.pack(fill="x", pady=(10, 0))
    ttk.Button(bar, text=tr("Назад"), command=close).pack(side="left")
    ttk.Button(bar, text=tr("Запросить условия" if guest else "Проверить приглашение…"),
               command=submit).pack(side="right")
    local.focus_set()


def invite(window, state, request, copy, *, local=False):
    import tkinter as tk
    from tkinter import messagebox, ttk
    from . import controls, member_editor

    doc = state["invite"]
    people = state.get("neighbors", [])
    if local and not people:
        messagebox.showinfo(tr("С этого компьютера"),
                            tr("Откройте эту же папку в другом профиле через «Я участник», затем вернитесь к владельцу."),
                            parent=window)
        return
    box, page = dialog(window, "С этого компьютера" if local else "Пригласить в проект")
    line(page, doc["project"]["title"], strong=True)
    line(page, tr("ID проекта") + " · " + doc["project"]["id"])
    line(page, tr(roster.VISIBILITY[doc["project"]["visibility"]]))
    if local:
        picker = ttk.Combobox(page, state="readonly",
                              values=[item["provider"] + " · " + item["id"][:16] for item in people])
        picker.pack(fill="x", pady=4)
        picker.current(0)
    name = entry(page, "Имя участника · a–z, 0–9, _ и -")
    role = entry(page, "Роль", "Member")
    areas = entry(page, "Области через запятую")
    leader = tk.BooleanVar(page, value=False)
    automatic = tk.BooleanVar(page, value=False)
    extra = dict(routing=["assign", "work"], status="—", skills=[], instructions="")

    def values():
        return dict(name=name.get().strip(), role="Head" if leader.get() else role.get().strip(),
                    areas=[s.strip() for s in areas.get().split(",") if s.strip()], **extra)

    def edit():
        def accept(fields):
            member = roster.initial(dict(fields, version=1), leader.get())
            for widget, value in ((name, member["name"]), (role, member["role"]),
                                  (areas, ", ".join(member["areas"]))):
                if widget == role and leader.get():
                    continue
                widget.delete(0, "end")
                widget.insert(0, value)
            extra.update({key: member[key] for key in extra})
            indicate()

        member_editor.editor(box, state, request, None, initial=values(), invitation=accept, head=leader.get())

    def indicate():
        flags = extra["routing"]
        summary.configure(text=" · ".join(tr(label) for flag, label in (
            ("assign", "Выдавать задания"), ("work", "Выполнять задания")) if flag in flags)
            or tr("Без заданий"))

    settings = ttk.Frame(page)
    settings.pack(fill="x", pady=3)
    ttk.Button(settings, text=tr("Профиль и задания…"), command=edit).pack(side="left")
    summary = ttk.Label(settings)
    summary.pack(side="left", padx=8)
    indicate()

    def toggle():
        if leader.get():
            automatic.set(False)
        mode = "disabled" if leader.get() else "normal"
        role.configure(state=mode)
        if not local:
            quick.configure(state=mode)

    if doc["owner"] == state["public_id"]:
        ttk.Checkbutton(page, text=tr("Добавить главу с доступом ко всем контактам"),
                        variable=leader, command=toggle).pack(anchor="w", pady=4)
    if not local:
        line(page, tr("Вступление по одноразовой ссылке"), strong=True)
        ttk.Radiobutton(page, text=tr(MANUAL), variable=automatic, value=False).pack(anchor="w", pady=2)
        quick = ttk.Radiobutton(page, text=tr(AUTOMATIC), variable=automatic, value=True)
        quick.pack(anchor="w", pady=2)
        expires = entry(page, "Срок ссылки в минутах · от 1 до 1440", "30")
        line(page, tr(INTERNET))
    line(page, tr(LIMITS))

    def submit(network=None):
        try:
            member = roster.profile(**values(), head=leader.get())
            duration = 30 if local else int(expires.get())
            if not 1 <= duration <= 1440:
                raise ValueError(tr("Срок от 1 до 1440 минут"))
        except ValueError as exc:
            messagebox.showerror(box.title(), tr(safe_error(exc)), parent=box)
            return
        config = dict(**roster.fields(member), head=leader.get(), automatic=automatic.get(), minutes=duration)
        if local:
            target = people[picker.current()]["id"]
            box.destroy()
            request("preview_local_project", neighbor=target, grant=config, revision=state["revision"],
                    profile=state["public_id"])
        else:
            def open_session():
                box.destroy()
                Session(window, state, request, copy, grant=config, network=network)

            issuer = state["public_id"]
            grant = dict(project=doc["project"], member=member, head=config["head"],
                         issuer=issuer, name=state["team"][issuer]["name"])
            preview = "\n\n".join([
                grant_summary(grant, heads=governance.heads(doc)),
                tr("Срок ссылки в минутах") + " · " + str(duration),
                tr(AUTOMATIC if config["automatic"] else MANUAL),
                tr("Ссылка откроет название проекта, условия вступления и открытые ключи глав из подписанной истории."),
                tr("Передайте ссылку только приглашённому человеку. Сверьте ID проекта отдельно."),
                tr(INTERNET) if network is None else tr(DIRECT) + "\n" + network["listen"]])
            controls.confirm(box, box.title(), preview, open_session)

    caption = "Проверить добавление…" if local else "Открыть приглашение через интернет…"
    buttons = ttk.Frame(page)
    buttons.pack(fill="x", pady=(8, 0))
    if not local:
        ttk.Button(buttons, text=tr("Напрямую по IP…"),
                   command=lambda: direct(box, guest=False, proceed=submit)).pack(side="left")
    ttk.Button(buttons, text=tr(caption), command=submit).pack(side="right")
    name.focus_set()


def connect(window, state, request, copy):
    from tkinter import messagebox, ttk

    box, page = dialog(window, "Подключиться к проекту")
    line(page, tr("На этом компьютере"), strong=True)
    line(page, tr("Оставьте профиль открытым. У главы выберите «С этого компьютера» и укажите этот профиль."))
    if state.get("provider") in DESKTOP_CLIENTS:
        line(page, tr("Для профилей чата доступно только локальное подключение"))
        ttk.Button(page, text=tr("Закрыть"), command=box.destroy).pack(anchor="e", pady=(8, 0))
        return
    line(page, tr("С другого устройства"), strong=True)
    value = entry(page, "Вставьте ссылку teamwork://project/…")
    value.configure(show="•")
    expected = entry(page, "ID проекта из другого канала · необязательно")
    line(page, tr("Сначала вы увидите условия. Ваш открытый ключ будет отправлен после согласия."))
    line(page, tr(INTERNET))
    line(page, tr("Для приглашения в прежнюю команду закройте окно и выберите «QR / ссылка»."))

    def submit(network=None):
        link = value.get().strip()
        expected_id = expected.get().strip() or None
        try:
            net.parse(link, expected_id=expected_id)
        except ValueError as exc:
            messagebox.showerror(box.title(), tr(safe_error(exc)), parent=box)
            return
        box.destroy()
        Session(window, state, request, copy, link=link, expected_id=expected_id, network=network)

    bar = ttk.Frame(page)
    bar.pack(fill="x", pady=(10, 0))
    ttk.Button(bar, text=tr("Закрыть"), command=box.destroy).pack(side="left")
    ttk.Button(bar, text=tr("Напрямую по IP…"),
               command=lambda: direct(box, guest=True, proceed=submit)).pack(side="left", padx=8)
    ttk.Button(bar, text=tr("Проверить через интернет…"), command=submit).pack(side="right")
    value.focus_set()


class Session:
    """Tk runs on the main thread. Only this visible session may run the network operation."""

    def __init__(self, window, state, request, copy, *, grant=None, link=None, expected_id=None, network=None):
        self.grant, self.link = grant, link
        self.expected_id = expected_id
        self.network = dict(internet=True) if network is None else dict(network)
        self.copy = copy
        self.events = queue.SimpleQueue()
        self.stopped = threading.Event()
        self.box, self.page = dialog(window, "Подключение к проекту")
        self.box.protocol("WM_DELETE_WINDOW", self.stop)
        self.box.bind("<Escape>", lambda _: self.stop())
        self.render(tr("Устанавливаем соединение…"))
        self.box.after(80, self.poll)
        request("project_session", session=self, profile=state["public_id"], revision=state["revision"])

    def render(self, message, *, future=None, link=None):
        import tkinter as tk
        from tkinter import ttk
        from tkinter.scrolledtext import ScrolledText

        for child in self.page.winfo_children():
            child.destroy()
        if future:
            body = ScrolledText(self.page, width=70, height=20, wrap="word")
            body.insert("1.0", message)
            body.configure(state="disabled")
            body.pack(fill="both", expand=True)
        else:
            line(self.page, message)
        if link:
            try:
                self.image = tk.PhotoImage(data=invites.qr_png(link))
                ttk.Label(self.page, image=self.image).pack(pady=5)
            except (ImportError, tk.TclError):
                pass
            project_id, _, _ = net.parse(link)
            line(self.page, tr("ID проекта") + " · " + project_id)
            if not self.network["internet"]:
                line(self.page, tr("Мой IP и порт") + " · " + self.network["listen"])
            share = ttk.Frame(self.page)
            share.pack(pady=4)
            ttk.Button(share, text=tr("Копировать ссылку"),
                       command=lambda: self.copy(link)).pack(side="left", padx=4)
            ttk.Button(share, text=tr("Копировать ID проекта"),
                       command=lambda: self.copy(project_id)).pack(side="left", padx=4)
            if not self.network["internet"]:
                ttk.Button(share, text=tr("Копировать адрес"),
                           command=lambda: self.copy(self.network["listen"])).pack(side="left", padx=4)
        controls = ttk.Frame(self.page)
        controls.pack(fill="x", pady=(12, 0))

        def answer(value):
            if not future.done():
                future.set_result(value)
            self.render(tr("Подождите…"))

        if future:
            ttk.Button(controls, text=tr("Отклонить"), command=lambda: answer(False)).pack(side="left")
            title = "Принять заявку" if self.grant else "Подтвердить вступление"
            ttk.Button(controls, text=tr(title), command=lambda: answer(True)).pack(side="right")
        else:
            ttk.Button(controls, text=tr("Отозвать ссылку" if link else "Отмена"),
                       command=self.stop).pack(side="right")

    def poll(self):
        while not self.events.empty():
            kind, data, future = self.events.get()
            if kind == "show":
                link, end = data
                self.render(tr("Одноразовое приглашение") + " · " + time.strftime("%H:%M", time.localtime(end))
                            + "\n" + tr(AUTOMATIC if self.grant["automatic"] else MANUAL)
                            + "\n" + tr("Оставьте это окно открытым до завершения подключения."), link=link)
            elif kind == "pending":
                self.render(tr("Заявка отправлена. Ожидается решение главы."))
            elif kind == "guest":
                hint = "ID проекта совпадает с указанным." if self.expected_id else (
                    "Сверьте ID проекта с главой по другому каналу.")
                offer = data["offer"]
                self.render(tr(hint) + "\n\n" + data["root"] + "\n" + tr("Мой ключ") + " · " + data["local"]
                            + "\n\n" + grant_summary(offer) + "\n\n"
                            + tr(AUTOMATIC if offer["automatic"] else MANUAL),
                            future=future)
            else:
                self.render(tr("Открытый ключ участника") + "\n" + data["application"]["code"] + "\n\n"
                            + grant_summary(data["offer"]), future=future)
        self.box.after(80, self.poll)

    def stop(self):
        self.stopped.set()
        self.render(tr("Останавливаем соединение…"))

    def close(self):
        self.stopped.set()
        if self.box.winfo_exists():
            self.box.destroy()

    async def prompt(self, kind, value):
        answer = Future()
        self.events.put((kind, value, answer))
        return await asyncio.wrap_future(answer)

    async def exchange(self, p):
        if self.grant:
            grant = join.configure(p, **self.grant)
            return await net.host(p, grant, lambda link, end: self.events.put(("show", (link, end), None)),
                                  lambda item: self.prompt("owner", item), **self.network)
        view = await net.preview(p, self.link, expected_id=self.expected_id, **self.network)
        if not await self.prompt("guest", view):
            return "declined"
        return await net.enroll(p, self.link, view, lambda: self.events.put(("pending", None, None)), **self.network)

    async def run(self, p):
        worker = asyncio.create_task(self.exchange(p))
        try:
            while not worker.done():
                if self.stopped.is_set():
                    return "stopped"
                await asyncio.sleep(.10)
            return worker.result()
        except (TimeoutError, net.iroh.IrohError, OSError):
            raise ValueError(net.OFFLINE) from None
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)


def resolution_summary(plan):
    from . import profile_dialogs

    rows = [plan["project"]["title"], plan["project"]["id"],
            tr("Обмен остановлен из-за разных версий состава."),
            tr("Проверьте итоговый список. Приостановки и исключения сохранятся."),
            tr(LIMITS), ""]
    for key, user in plan["members"].items():
        state = ("Приостановлен" if key in plan["suspended"] else "Добавить" if key in plan["added"]
                 else "Оставить")
        role = tr("Глава") if key in plan["heads"] else user["role"]
        rows.append(" · ".join((tr(state), user["name"], role, ", ".join(user["areas"]))))
        rows.append(key)
        if key in plan.get("changed", {}):
            rows.extend([tr("Сейчас"), profile_dialogs.describe(plan["changed"][key]),
                         tr("После изменения"), profile_dialogs.describe(user)])
        elif key in plan["added"] and user.get("version", 1) > 1:
            rows.append(profile_dialogs.describe(user))
    if plan.get("changed"):
        rows.append(tr(profile_dialogs.COMPATIBILITY))
    if plan["skipped"]:
        rows.extend(("", tr("Исключены или имеют занятое имя. Для входа нужно новое приглашение.")))
        for key, name in plan["skipped"].items():
            rows.append(name + " · " + key)
    rows.extend(("", tr("Подписать этот состав и передать его при следующей связи?")))
    return "\n".join(rows)


def manage(window, state, key, action, request):
    from tkinter import messagebox

    founder = state["invite"]["owner"]
    allowed = state["public_id"] == founder and key != founder and action == "remove"
    if key not in state["team"] or key in governance.heads(state["invite"]) and not allowed:
        messagebox.showinfo(tr("Проект"), tr("Выберите исполнителя проекта"), parent=window)
        return
    label = {"remove": "Исключить участника", "hold": "Приостановить обмен и очередь",
             "release": "Возобновить обмен, включая старую очередь"}[action]
    warning = tr("Ключ главы останется в подписанной истории после исключения.") + "\n" if (
        key in governance.heads(state["invite"])) else ""
    if action == "remove":
        warning += tr("При следующей сверке с главой бывший участник сможет получить подтверждение исключения. "
                      "Новые контакты и файлы ему не передаются. Уже доставленные копии сохранятся.") + "\n"
    if messagebox.askyesno(tr(label), state["team"][key]["name"] + "\n" + key + "\n\n" + warning
                           + tr("Изменения будут доставлены участникам при следующей связи."),
                           default="no", parent=window):
        request("project_manage", revision=state["revision"], consent=True, action=action,
                key=key, profile=state["public_id"])
