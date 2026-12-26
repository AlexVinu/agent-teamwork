"""An owner can recheck one unpublished result after continuously observed roster changes."""

from . import git_merge, git_review, git_tasks as tasks, governance as gov, project_roster
from .files import check

STALE = "Нет непрерывного согласования для этой задачи. Проверьте состав и права, затем создайте новую задачу"
CHANGED = "Состав, права, ответ или версия Git изменились. Проверьте заново"


def actors(task):
    peers = {task["peer"]}
    if task.get("peer_review"):
        peers.add(task["peer_review"]["request"]["to"])
    return peers


def eligible(p, task):
    if (task["scope"] == "revert" or task.get("undo_of") or task.get("decision") or task.get("accepted")
            or task.get("publication")
            or task.get("peer_review", {}).get("response", {}).get("decision") == "changes"):
        return False
    if task["state"] == "review":
        return bool(task.get("result"))
    if task["state"] == "pending" and task["scope"] == "agent":
        # No replay of a queued packet, even when it was previously offered for delivery.
        return p.db.execute(
            "SELECT 1 FROM q WHERE id=? AND peer=? AND side='out' AND kind='task' "
            "AND status IN ('delivered','answered')", (task["id"], task["peer"]),
        ).fetchone() is not None
    return False


def previous(task, doc, epoch):
    """Only a live task or the immediately preceding local observation can extend this chain."""
    if task["epoch"] == epoch and task["revision"] == doc["revision"]:
        return gov.fingerprint(doc)
    proof = task.get("renewal")
    if (proof and proof["epoch"] == epoch and proof["revision"] == doc["revision"]
            and proof["roster"] == gov.fingerprint(doc)):
        return proof["original"]


def observe(p, before, doc, epoch, retained):
    """Inside adoption, record eligibility only. Never read a file, run Git or change a grant here."""
    if (not project_roster.active(doc) or p.paused() or p.code not in retained
            or doc["project"] != before["project"] or doc["proof"][:-1] != before["proof"]
            or gov.heads(doc) != gov.heads(before) or doc["proof"][-1]["resolves"]):
        # A skipped signed snapshot may have contained a temporary suspension.
        return
    continuous = (retained & before["members"].keys()) - set(before["suspended"]) - set(doc["suspended"])
    for task in tasks.active(p):
        start = previous(task, before, epoch)
        peers = actors(task)
        if (start and eligible(p, task) and {p.code, *peers} <= continuous
                and all(p.allowed(peer) for peer in peers)):
            marker = dict(original=start, epoch=p.grant_epoch(), revision=doc["revision"],
                          roster=gov.fingerprint(doc))
            tasks.save(p, dict(task, renewal=marker))


def contact_changed(p, before, view):
    """Keep an existing observation when a newcomer gets their own local permissions."""
    from .contact_access import access

    doc = p.doc
    if not project_roster.active(doc) or p.code not in gov.heads(doc):
        return
    after, accept_all = p.policy, p.get("accept_files", False)
    for task in tasks.active(p):
        marker = task.get("renewal")
        if (not marker or marker["epoch"] != view["epoch"] or marker["roster"] != view["digest"]
                or not eligible(p, task)):
            continue
        peers = actors(task)
        if view["key"] not in peers and all(p.allowed(peer) and
                access(before, peer, accept_all) == access(after, peer, accept_all) for peer in peers):
            tasks.save(p, dict(task, renewal=dict(marker, epoch=p.grant_epoch())))


def available(p, task):
    """A marker is local, one-use and insufficient to authorize even reading a file."""
    proof = task.get("renewal")
    if not proof or proof["epoch"] != p.grant_epoch() or not eligible(p, task):
        return False
    doc = p.doc
    return (project_roster.active(doc) and task["revision"] < proof["revision"] == doc["revision"]
            and p.code in gov.heads(doc) and proof["roster"] == gov.fingerprint(doc)
            and proof["original"] == gov.digest(doc["proof"][task["revision"] - 1])
            and all(peer in doc["members"] and p.allowed(peer) for peer in actors(task)))


def pending(p, task, plan):
    """Bind the preview to the precise delivery state without sending or interpreting the answer."""
    plan["target"] = git_merge.clean_target(p, task["source"])
    check(plan["target"] == plan["reference"] and not tasks.ref_tip(p.root, task["branch"]), CHANGED)
    plan["request"] = task["request_digest"]
    plan["delivery_state"], = p.db.execute("SELECT status FROM q WHERE id=?", (task["id"],)).fetchone()
    if plan["delivery_state"] == "answered":
        row = p.db.execute("SELECT id FROM q WHERE side='in' AND peer=? AND kind='answer' AND parent=?",
                           (task["peer"], task["id"])).fetchone()
        check(row, CHANGED)
        reply = p.visible(p.read(row[0]))
        check(reply["sender"] == task["peer"] and reply["to"] == p.code and reply["parent"] == task["id"]
              and not {"outcome", "file"}.intersection(reply), CHANGED)
        plan.update(answer=row[0], answer_digest=gov.digest(reply))


def prepare(p, task):
    check(available(p, task), STALE)
    marker = task["renewal"]
    doc = p.doc
    candidate = dict(task, revision=marker["revision"], epoch=marker["epoch"])
    del candidate["renewal"]
    if task["scope"] == "edit":
        candidate.setdefault("original_epoch", task["epoch"])
    if task.get("tests"):
        candidate["tests"] = dict(task["tests"], status="stale")
    review = git_review.summary(task)
    if review:
        # Keep the gate and the exact reviewer. A new request and verdict are both mandatory.
        candidate["peer_review"] = dict(request=task["peer_review"]["request"], delivered=False, expired=True)
        git_review.check_owner(p, candidate, review["reviewer"], review["files"], review.get("area"))
    tasks.inputs(p, candidate)
    plan = {key: candidate.get(key) for key in (
        "project", "profile", "id", "state", "agent", "peer", "area", "scope", "files",
        "source", "branch", "base", "result", "revision", "epoch",
    )}
    member = doc["members"][task["peer"]]
    plan.update(project_name=doc["project"]["title"], project_id=doc["project"]["id"],
                roster=marker["roster"], previous_roster=marker["original"], previous_revision=task["revision"],
                previous_epoch=task["epoch"], agent_version=member["version"], role=member["role"],
                tests=task.get("tests", {}).get("suite", []), reviewer=review and review["reviewer"],
                reference=p.get("git")["base"], task_digest=gov.digest(task), diff="")
    if task["state"] == "pending":
        pending(p, candidate, plan)
    else:
        view, _ = git_merge.evaluate(p, candidate, preview_only=True)
        check(view["clean"], "Конфликт. Обе ветки сохранены.")
        plan.update({key: view[key] for key in ("target", "tree", "changes", "diff", "diff_sha256")})
    return candidate, plan


def renew(p, key, *, confirmed=None):
    """Rebuild the preview under the write lock. No checkout, network, tests or acceptance."""
    with p.transaction():
        tasks.owner(p)
        candidate, plan = prepare(p, tasks.record(p, key))
        if confirmed is None:
            return plan
        check(confirmed == plan, CHANGED)
        tasks.save(p, candidate)
        p.db.execute("INSERT INTO audit(ts,event,item) VALUES(strftime('%s','now'),'git_renewed',?)", (key,))
        return {k: candidate[k] for k in ("id", "state", "branch", "revision")}
