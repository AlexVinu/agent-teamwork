"""Local human consent to resume work after project leadership changes."""

from . import governance, permissions, project_roster
from .files import check
from .language import tr

PENDING = "project_leadership_review"
AUTHORITY = (
    "Проект неравноправный. Главы видят все контакты, приглашают и исключают исполнителей, "
    "могут приостановить их участие и предложить изменения профиля. Для изменений нужно согласие участника. "
    "Только создатель меняет состав глав."
)
CONSENT = "Если состав глав изменится, для продолжения работы потребуется ваше подтверждение."
REVIEW = "Изменился состав глав. Откройте «Управление…»."
NOT_READY = "Подтверждение глав недоступно. Проверьте проект и статус участия."


def describe(project, heads):
    return "\n".join([tr(AUTHORITY), tr("Создатель проекта") + " · " + project["creator"],
                      tr("Действующие главы"), *heads, tr(CONSENT)])


def needs_review(data):
    return bool(data.get("leadership")
                and not any(data.get(k) for k in ("withdrawn", "held", "forks", "departed")))


def observe(p, before, doc):
    """Keep the original point of consent through missed updates, restarts and forks."""
    if not project_roster.active(before) or p.code == doc["owner"]:
        return
    leaders = governance.heads(before)
    # Check every missed transition, even if a temporary head already left.
    old, new = before["proof"], doc["proof"]
    start = next((i for i, (a, b) in enumerate(zip(old, new)) if a != b), min(len(old), len(new)))
    pending = p.get(PENDING)
    if pending:
        if start < pending["start"]:
            p.save(PENDING, dict(pending, start=start))
        return
    if not any(item["heads"] != leaders for item in new[start:]):
        return
    p.stop_auto()
    p.db.execute("DELETE FROM approvals")
    p.save(PENDING, dict(heads=leaders, revision=before["revision"], start=start,
                         fingerprint=governance.fingerprint(before)))
    p.db.execute("INSERT INTO audit(ts,event) VALUES(strftime('%s','now'),'heads_changed')")


def review(p):
    from . import synchronization

    p.ensure_active()
    doc, pending = p.doc, p.get(PENDING)
    check(project_roster.active(doc) and pending and not p.get("withdrawn")
          and not p.get("owner_hold") and not p.get("settings_forks") and not p.get("departed"),
          NOT_READY)
    leaders = governance.heads(doc)
    changes, previous = [], pending["heads"]
    for entry in doc["proof"][pending["start"]:]:
        if entry["heads"] != previous:
            changes.append(dict(revision=entry["revision"], heads=entry["heads"]))
            previous = entry["heads"]
    inbox = synchronization.pending_work(p)
    policy = p.policy_state()
    waiting = {peer for _, peer in inbox
               if peer in doc["members"] and permissions.any_exchange(policy["policy"], peer)}
    targets = sorted(key for key in set(leaders) | waiting
                     if key != p.code and not p.isolated(key) and not p.conflict(key))
    return dict(project=doc["project"], root=str(p.root), profile=p.code, prior=pending,
                revision=doc["revision"], digest=governance.fingerprint(doc), changes=changes,
                leaders={key: doc["members"][key]["name"] for key in leaders},
                targets=targets, permissions=policy, inbox=dict(inbox))


def summary(plan):
    lines = [plan["project"]["title"], tr("ID проекта") + " · " + plan["project"]["id"],
             plan["root"], tr("Мой ключ") + " · " + plan["profile"],
             tr("Состав · версия ") + str(plan["revision"]), plan["digest"], "",
             tr("Ранее подтверждённые главы"), *plan["prior"]["heads"]]
    for event in plan["changes"]:
        lines += [tr("Состав · версия ") + str(event["revision"]), *event["heads"]]
    lines += ["", tr(AUTHORITY), tr("Действующие главы")]
    for key, name in plan["leaders"].items():
        label = "Создатель проекта" if key == plan["project"]["creator"] else "Глава"
        lines.append(tr(label) + " · " + name + " · " + key)
    lines += ["", tr("После согласия состав будет сверен с этими контактами"), *plan["targets"], "",
              tr("Главы уже получили доступ к открытым ключам. Личные разрешения не расширятся. Автоответы останутся выключены."),
              tr("Ожидающие задания и сообщения продолжат обработку после сверки и проверки прав."),
              tr("Отмена оставит работу на паузе.")]
    if plan["permissions"]["outbox"]:
        lines += ["", tr("Ожидают отправки"), *plan["permissions"]["outbox"]]
    if plan["inbox"]:
        lines += ["", tr("Входящие задания и ответы"), *plan["inbox"]]
    return "\n".join(lines)


def accept(p, confirmed):
    from . import synchronization

    with p.transaction():
        plan = review(p)
        check(plan == confirmed, project_roster.STALE)
        p.stop_auto()
        p.save(PENDING, None)
        p.db.execute("INSERT INTO audit(ts,event,item) VALUES(strftime('%s','now'),'heads_accepted',?)",
                     (plan["digest"][:16],))
        synchronization.invalidate(p)
        for key in plan["targets"]:
            synchronization.request(p, key)
