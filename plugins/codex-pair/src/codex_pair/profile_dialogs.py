"""Human-only views of profile proposals and their visibility in a named project."""

from . import activity, project_profiles as profiles, project_roster as roster, roles
from .language import tr

EDIT = "Изменить профиль…"
REVIEW = "Согласование профиля…"
LABELS = {
    "sent": "Ожидается решение участника",
    "received": "Глава предложил изменения профиля",
    "approved": "Участник согласен. Проверьте и примените изменения",
    "refused": "Участник отклонил изменения",
    "signed": "Согласие подписано. Ожидается новая версия состава",
    "declined": "Изменения отклонены",
}
CHOICES = {
    "propose": "Отправить предложение",
    "accept": "Подписать согласие",
    "decline": "Отклонить изменения",
    "publish": "Применить профиль",
    "dismiss": "Убрать предложение",
    "resend": "Повторить отправку",
}
COMPATIBILITY = "Для изменения профилей всем участникам нужна beta.42 или новее. Старые версии не смогут сверить новый состав."
INSTRUCTIONS = "Указания видны людям. Они не передаются модели и не запускают инструменты."


def describe(item):
    return "\n".join([item["name"] + " · v" + str(item["version"]), roles.describe(item),
                      tr("Области") + " · " + (", ".join(item["areas"]) or tr("все области"))])


def summary(plan):
    target, author, project = plan["target"], plan["author"], plan["project"]
    own = target == author
    action = plan["decision"]
    label = "publish" if own else action
    names = plan["contacts"]
    lines = [tr(CHOICES[label]), "", project["title"], tr("ID проекта") + " · " + project["id"],
             plan["root"], tr("Мой ключ") + " · " + plan["profile"],
             tr("Состав · версия ") + str(plan["revision"]), plan["base"],
             tr("Глава") + " · " + names[author] + " · " + author,
             tr("Участник") + " · " + names[target] + " · " + target,
             "", tr("Сейчас"), describe(plan["before"]), "", tr("После изменения"), describe(plan["after"])]
    if action == "dismiss":
        lines += ["", tr("Будет убрана только местная копия. Уже отправленные подписи сохраняют силу.")]
    elif action == "decline":
        lines += ["", tr("Глава получит отказ. Профиль останется прежним.")]
    else:
        if action == "propose" and not own:
            lines += ["", tr("Предложение получит только выбранный участник. Для применения нужны обе подписи.")]
        if action == "accept":
            lines += ["", tr("Глава получит ваше подписанное согласие и сможет применить именно эти изменения.")]
        if action == "resend":
            lines += ["", tr("Будет повторно передано то же подписанное решение.")]
        lines += ["", tr("После применения полный профиль увидят"), *[n + " · " + k for k, n in names.items()]]
        if own or project["visibility"] == roster.ALL:
            lines += [tr("Профиль увидят и будущие участники.")]
        else:
            lines += [tr("Профиль увидят и будущие главы.")]
            if project["visibility"] == roster.LISTED:
                lines += [tr("Остальные участники увидят имя и роль.")]
        lines += ["", tr(INSTRUCTIONS), tr("Права не расширятся. Прежние подтверждения Git потеряют силу.")]
        if plan["scope"]:
            lines += [tr("Изменятся правила выдачи или выполнения задач. Обмен с этим профилем нужно разрешить заново. "
                         "Его незавершённые отправки и задания будут отозваны, эталон Git отключится.")]
            if plan["affected"]:
                lines += [tr("Затронутые задания и сообщения на этом устройстве"), *plan["affected"]]
            lines += [tr("Зависимые задания остановятся. Доставленные копии останутся у получателей.")]
        lines += ["", tr(COMPATIBILITY)]
    return "\n".join(lines)


def request_change(request, state, window, decision, **options):
    request("preview_project_profile", parent=window, profile=state["public_id"],
            revision=state["revision"], decision=decision, fields=options)


def show(window, state, request):
    import tkinter as tk
    from tkinter import ttk

    status = state["participation"]["profile_change"]
    box = tk.Toplevel(window)
    box.transient(window)
    box.title(tr("Профиль участника"))
    box.grab_set()
    box.bind("<Escape>", lambda _: box.destroy())
    page = ttk.Frame(box, padding=16)
    page.pack(expand=True, fill="both")
    peer = status["peer"]
    rows = [state["connection"]["title"], tr(LABELS[status["stage"]]),
            state["team"][peer]["name"] + " · " + peer]
    if status["delivery"]:
        rows += [activity.title(status["delivery"])]
    rows.append(tr("Перед подтверждением вы увидите обе версии профиля и список получателей."))
    for row in rows:
        ttk.Label(page, text=row, wraplength=480).pack(anchor="w", pady=4)
    for choice in profiles.actions(status):
        ttk.Button(page, text=tr(CHOICES[choice]) + "…", command=lambda op=choice: request_change(
            request, state, box, op)).pack(fill="x", pady=3)
    ttk.Button(page, text=tr("Закрыть"), command=box.destroy).pack(anchor="e", pady=(8, 0))
