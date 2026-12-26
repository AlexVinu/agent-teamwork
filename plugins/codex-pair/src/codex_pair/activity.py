"""Local activity viewer. Translate trusted event codes, never message bodies."""

import re
from datetime import datetime

from .language import tr

EVENTS = {
    "queued": "В очереди",
    "waiting": "Ждёт предыдущие части",
    "running": "Выполняется",
    "answered": "Есть ответ",
    "delivered": "Доставлено",
    "received": "Получено",
    "rejected": "Отклонено",
    "cancelled": "Отменено",
    "interrupted": "Прервано",
    "blocked": "Заблокировано",
    "failed": "Ошибка",
    "revoked": "Доступ отозван",
    "memory": "Недостаточно памяти",
    "sensitive": "Возможный секрет",
    "duplicate": "Повторное задание",
    "budget": "Исчерпан лимит",
    "sender_budget": "Исчерпан лимит отправителя",
    "auto_stop": "Остановка автоответов",
    "model_allowed": "Передача модели разрешена",
    "desktop_read": "Задание открыто в чате",
    "policy": "Изменены права",
    "roster": "Состав команды",
    "quarantine": "Карантин",
    "settings_signed": "Настройки подписаны",
    "settings_accepted": "Настройки применены",
    "withdrawn": "Согласие отозвано",
    "heads_changed": "Состав глав изменился",
    "heads_accepted": "Состав глав подтверждён",
    "member_removed": "Участник исключён",
    "membership_ended": "Получено подтверждение исключения",
    "profile_propose": "Предложение профиля подписано",
    "profile_received": "Получено решение по профилю",
    "profile_accept": "Согласие на профиль подписано",
    "profile_decline": "Изменения профиля отклонены",
    "profile_publish": "Профиль обновлён",
    "profile_resend": "Решение по профилю отправлено повторно",
    "profile_dismiss": "Предложение убрано",
    "resume": "Обмен возобновлён",
    "roster_conflict": "Конфликт версий",
    "roster_current": "Состав подтверждён",
    "git_renewed": "Задача Git перепроверена",
    "import": "Профиль перенесён",
    "export": "Ключ экспортирован",
    "move_cancelled": "Перенос отменён",
    "move_failed": "Не удалось перенести профиль",
    "proposed": "Запрос от модели",
    "approved": "Отправка подтверждена",
    "dismissed": "Запрос отклонён",
    "reassigned": "Задача переназначена",
    "pending": "В ожидании",
    "committed": "Локальный коммит",
    "working": "В работе",
    "opening": "Создание копии",
    "review": "На проверке",
    "accepted": "Принято",
    "closed": "Закрыто",
    "released": "Резерв снят",
    "published": "Опубликовано",
    "pr_error": "Ошибка публикации",
}
KINDS = {
    "task": "Задание",
    "answer": "Ответ",
    "message": "Сообщение",
    "roster": "Состав команды",
}


def title(name):
    return tr(EVENTS.get(name, "Другое событие"))


def kind(name):
    return tr(KINDS.get(name, "—"))


def rows(records, *, files=False, search=""):
    query = search.strip().casefold()
    for entry in records:
        if files and entry["attachment"] != 1:
            continue
        key = entry["id"]
        if not isinstance(key, str) or not re.fullmatch(
            r"[a-f0-9]{16}|[a-f0-9]{32}", key
        ):
            key = "—"
        try:
            stamp = datetime.fromtimestamp(entry["timestamp"]).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
        except (OverflowError, OSError, TypeError, ValueError):
            stamp = "—"
        values = (
            stamp,
            title(entry["event"]),
            {"in": "←", "out": "→"}.get(entry["side"], "—"),
            kind(entry["kind"]),
            tr("да") if entry["attachment"] == 1 else "—",
            key,
        )
        if not query or query in " ".join(values).casefold():
            yield values


def show(window, records, request):
    import tkinter as tk
    from tkinter import ttk

    dialog = tk.Toplevel(window)
    dialog.title(tr("Журнал действий"))
    dialog.transient(window)
    dialog.grab_set()
    dialog.bind("<Escape>", lambda event: dialog.destroy())
    box = ttk.Frame(dialog, padding=14)
    box.pack(fill="both", expand=True)
    filters = ttk.Frame(box)
    filters.pack(fill="x", pady=(0, 8))
    search = tk.StringVar()
    files = tk.BooleanVar(value=False)
    ttk.Label(filters, text=tr("Поиск")).pack(side="left")
    entry = ttk.Entry(filters, width=28, textvariable=search)
    entry.pack(side="left", padx=6)
    ttk.Checkbutton(filters, text=tr("Только с вложениями"), variable=files).pack(
        side="left"
    )

    def refresh():
        dialog.destroy()
        request("audit")

    ttk.Button(filters, text=tr("Обновить"), command=refresh).pack(side="right")
    ttk.Label(
        box,
        text=tr(
            "Последние 1000 событий в местном времени. Запись о разрешении подтверждает проверку прав. Доставку отмечаем отдельно."
        ),
        wraplength=730,
    ).pack(anchor="w", pady=(0, 8))
    table = ttk.Treeview(
        box,
        show="headings",
        columns=("time", "event", "way", "kind", "file", "id"),
        selectmode="browse",
        height=14,
    )
    for code, label, width in [
        ("time", "Время", 166),
        ("event", "Событие", 245),
        ("way", "↔", 36),
        ("kind", "Тип", 128),
        ("file", "Файл", 68),
        ("id", "Идентификатор", 186),
    ]:
        table.heading(code, text=tr(label), anchor="w")
        table.column(code, width=width, minwidth=38)
    selected = tk.StringVar()
    ttk.Entry(box, state="readonly", textvariable=selected).pack(
        side="bottom", fill="x", pady=(8, 0)
    )
    scroll = ttk.Scrollbar(box, command=table.yview)
    scroll.pack(side="right", fill="y")
    table.configure(yscrollcommand=scroll.set)
    table.pack(fill="both", expand=True)

    def render(*_):
        table.delete(*table.get_children())
        selected.set("")
        for row in rows(records, files=files.get(), search=search.get()):
            table.insert("", "end", values=row)

    def select(*_):
        if table.selection():
            selected.set(table.set(table.selection()[0], "id"))

    search.trace_add("write", render)
    files.trace_add("write", render)
    table.bind("<<TreeviewSelect>>", select)
    render()
    entry.focus_set()
