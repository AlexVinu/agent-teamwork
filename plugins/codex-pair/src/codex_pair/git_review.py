"""Independent, human-confirmed review of one Git result over the existing authenticated stream."""

import tempfile
from pathlib import Path

from . import git_data as data, git_exchange as ex, git_merge, git_stream as stream, git_tasks as tasks
from . import synchronization as sync
from .files import CODE, MSG_ID, check
from .membership import encode
from .privacy import secret_check

PREFIX = "git-review/"
ASK, READ, ANSWER, COLLECT = OPS = (
    "git-request-review", "git-receive-review", "git-answer-review", "git-collect-review",
)
STALE = "Изменились версия, права или участник ревью. Запросите проверку заново"
REQUIRED = "Для этой версии нужно одобрение назначенного проверяющего"
MAX_ANSWER = 16384


def identity(p, peer):
    return {"profile": p.code, "project": str(p.root), "roster": sync.digest(p.doc),
            "epoch": p.grant_epoch(), "peer": peer}


def digest(header):
    return stream.receipt(header).decode()


def summary(task):
    state = task.get("peer_review")
    if not state:
        return None
    header = state["request"]
    return {"reviewer": header["to"], "request": digest(header), "commit": header["commit"],
            "target": header["target"], "tree": header["tree"], "diff_sha256": header["sha256"],
            "files": header["files"], "delivered": state["delivered"], "response": state.get("response")}


def check_owner(p, task, reviewer, files):
    tasks.owner(p)
    check(task.get("delivery") != "local", "Задача разрешена только локально")
    check(task["state"] == "review" and reviewer not in (task["peer"], p.code)
          and files == sorted(task["changes"]), "Нужен другой участник и точный список изменений")
    tasks.basis(p, task)
    tasks.rights(p, reviewer, files)
    ex.recipient(p, identity(p, reviewer))


def approved(p, task, view):
    """A requested review gates this exact result on both local and GitHub paths."""
    review = summary(task)
    if not review:
        return None
    check_owner(p, task, review["reviewer"], review["files"])
    request = task["peer_review"]["request"]
    response = review["response"]
    check(request["id"] == task["id"] and request["from"] == p.code
          and request["author"] == task["peer"] and request["roster"] == sync.digest(p.doc)
          and review["commit"] == task["result"] == view["result"]
          and all(review[k] == view[k] for k in ("target", "tree", "diff_sha256"))
          and review["files"] == sorted(view["changes"]) and response
          and response["request"] == review["request"] and response["decision"] == "approve",
          REQUIRED)
    return review


def received(p, key, *, required=True):
    check(isinstance(key, str) and MSG_ID.fullmatch(key), "Неверный ID")
    record = p.get(PREFIX + key)
    if not record and not required:
        return None
    check(record and record["request"]["id"] == key and record["request"]["to"] == p.code
          and record["project"] == str(p.root) and record["epoch"] == p.grant_epoch()
          and record["request"]["roster"] == sync.digest(p.doc), STALE)
    header = record["request"]
    ex.recipient(p, identity(p, header["from"]))
    ex.worker_rights(p, header["from"], header["files"])
    return record


def show(p, key):
    with p.transaction():
        record = received(p, key)
        header = record["request"]
        return dict(record, diff=ex.load(p, "patch", header).decode())


def verdict(p, decision, note):
    check(decision in ("approve", "changes") and isinstance(note, str) and len(note) <= 3000,
          "Укажите решение и пояснение до 3000 символов")
    check(decision == "approve" or note.strip(), "Укажите, что нужно изменить")
    secret_check(note, key=p.key)
    result = encode({"decision": decision, "note": note})
    check(len(result) <= MAX_ANSWER, "Слишком длинное пояснение")
    return result


def decode(p, raw):
    row = sync.decode(raw)
    check(isinstance(row, dict) and set(row) == {"decision", "note"}
          and verdict(p, row["decision"], row["note"]) == raw, "Неверное решение")
    return row


def intent(p, plan):
    fields = ex.intent(p, plan)
    if plan["kind"] == "verdict":
        fields.update(request=plan["request"])
    return fields


def guard(p, plan):
    ex.recipient(p, plan)
    op, key, peer, files = (plan[k] for k in ("op", "id", "peer", "files"))
    if op in (ASK, COLLECT):
        task = tasks.record(p, key)
        check_owner(p, task, peer, files)
        active = summary(task)
        current = active["request"] if active else None
        check(current == plan["previous"] or (op == ASK and current == digest(plan["header"])), STALE)
        check(task["result"] == plan["commit"] and tasks.ref_tip(p.root, task["branch"]) == plan["commit"]
              and tasks.ref_tip(p.root, task["source"]) == plan["target"], STALE)
        return task
    ex.worker_rights(p, peer, files)
    item = received(p, key, required=op == ANSWER)
    current = digest(item["request"]) if item else None
    check(current == plan["previous"] and (not item or item["request"]["from"] == peer), STALE)
    return item


def prepare(p, op, args):
    check(op in OPS, "Неизвестный вид ревью")
    key = args["id"]
    check(isinstance(key, str) and MSG_ID.fullmatch(key), "Неверный ID")
    net = stream.network(listen=args["listen"], remote=args.get("route"),
                         internet=args["internet"], sender=op in (ASK, ANSWER))
    plan = {"id": key, "op": op, "network": net, "kind": "review" if op in (ASK, READ) else "verdict"}
    raw = None
    if op in (ASK, COLLECT):
        task = tasks.record(p, key)
        prior = summary(task)
        if op == COLLECT:
            check(prior, "Сначала отправьте запрос ревью")
            peer = prior["reviewer"]
        else:
            peer = p.resolve(args["reviewer"])
        files = sorted(task.get("changes", {}))
        check_owner(p, task, peer, files)
        review, _ = git_merge.evaluate(p, task, preview_only=True)
        check(review["clean"] and files == sorted(review["changes"]), "Сначала разрешите конфликт")
        plan.update(identity(p, peer), files=files, previous=prior["request"] if prior else None,
                    author=task["peer"], commit=task["result"], target=review["target"], tree=review["tree"])
        raw_diff = review["diff"].encode()
        if op == ASK:
            raw = raw_diff
            header = dict(intent(p, plan), author=task["peer"], files=files,
                          commit=task["result"], target=plan["target"], tree=plan["tree"],
                          size=len(raw), sha256=data.digest(raw))
            check(not prior or prior["request"] == digest(header)
                  or (prior["reviewer"] == peer and prior["target"] != plan["target"]),
                  "У этой версии уже есть другой запрос ревью")
            plan.update(header=header, diff=review["diff"])
        else:
            check(prior["commit"] == task["result"] and prior["target"] == review["target"]
                  and prior["tree"] == review["tree"] and prior["diff_sha256"] == data.digest(raw_diff), STALE)
            plan.update(request=prior["request"])
    else:
        item = received(p, key, required=op == ANSWER)
        old = item["request"] if item else None
        peer = p.resolve(args["sender"]) if op == READ else old["from"]
        files = data.paths(args["files"]) if op == READ else old["files"]
        plan.update(identity(p, peer), files=files, previous=digest(old) if old else None)
        if op == ANSWER:
            raw = verdict(p, args["decision"], args.get("text", ""))
            plan.update(request=digest(old), commit=old["commit"], target=old["target"], tree=old["tree"],
                        diff=ex.load(p, "patch", old).decode(), response=decode(p, raw))
            plan["header"] = dict(intent(p, plan), size=len(raw), sha256=data.digest(raw))
            check(item.get("response", plan["response"]) == plan["response"], "Уже дан другой ответ")
    guard(p, plan)
    plan["agent"] = p.team[peer]["name"]
    return plan, raw


def validate(p, plan, header):
    row = guard(p, plan)
    expected = intent(p, plan)
    fields = {"size", "sha256"}
    reading = plan["op"] == READ
    if reading:
        fields.update(("author", "files", "commit", "target", "tree"))
    check(isinstance(header, dict) and set(header) == set(expected) | fields
          and encode({k: header[k] for k in expected}) == encode(expected)
          and type(header["size"]) is int and 0 < header["size"] <= (data.MAX_WIRE if reading else MAX_ANSWER)
          and isinstance(header["sha256"], str) and CODE.fullmatch(header["sha256"]), STALE)
    if reading:
        check(header["files"] == plan["files"] and isinstance(header["author"], str)
              and header["author"] in p.team and header["author"] != p.code
              and all(isinstance(header[k], str) and data.OID.fullmatch(header[k])
                      for k in ("commit", "target", "tree"))
              and len({len(header[k]) for k in ("commit", "target", "tree")}) == 1, STALE)
        if row and row["request"] == header:
            ex.load(p, "patch", header)
            return True
        check(not row or (row["request"]["target"] != header["target"]
                          and row["request"]["author"] == header["author"]
                          and row["request"]["commit"] == header["commit"]), STALE)
    else:
        prior = row["peer_review"].get("response")
        if prior:
            check(header["sha256"] == prior["sha256"] and header["size"] == prior["size"], STALE)
            return True
    return False


def verify_diff(p, files, raw):
    """Ask Git to parse the diff without applying it or reading any project files."""
    data.validate_patch(raw, p.key)
    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        data.git(root, "init", "-q", "--template=", "-b", "unborn")
        summary = data.git(root, "apply", "--numstat", "-z", data=raw)
    names = [entry.split(b"\t", 2)[-1].decode() for entry in summary.split(b"\0") if entry]
    expected = [f"diff --git a/{name} b/{name}".encode() for name in files]
    check(sorted(names) == files and sorted(line for line in raw.split(b"\n")
                                           if line.startswith(b"diff --git ")) == sorted(expected),
          "Пути в diff не совпадают с заявленными файлами")


def persist(p, plan, header, raw):
    with p.transaction():
        if validate(p, plan, header):
            return
        check(len(raw) == header["size"] and data.digest(raw) == header["sha256"], STALE)
        if plan["op"] == READ:
            verify_diff(p, plan["files"], raw)
            ex.retain(p, "patch", header, raw)
            p.save(PREFIX + plan["id"], {"request": header, "epoch": p.grant_epoch(), "project": str(p.root)})
        else:
            task = tasks.record(p, plan["id"])
            decision = dict(decode(p, raw), request=header["request"], size=len(raw), sha256=header["sha256"])
            tasks.save(p, dict(task, peer_review=dict(task["peer_review"], delivered=True, response=decision)))


def note(p, plan, delivered):
    with p.transaction():
        item = guard(p, plan)
        if plan["op"] == ASK:
            info = item.get("peer_review", {})
            if info.get("request") != plan["header"]:
                info = {"request": plan["header"], "delivered": False}
            tasks.save(p, dict(item, peer_review=dict(info, delivered=delivered or info["delivered"])))
        else:
            check(item.get("response", plan["response"]) == plan["response"], STALE)
            p.save(PREFIX + plan["id"], dict(item, response=plan["response"],
                                              delivered=delivered or item.get("delivered", False)))


async def transfer(p, op, args, *, confirmed=None):
    plan, info = await stream.delivery(
        p, op, args, confirmed, prepare=prepare, intent=intent, guard=guard, validate=validate,
        persist=persist, note=note,
    )
    if info is None:
        return plan
    if op == COLLECT:
        with p.transaction():
            info["review"] = summary(guard(p, plan))
    return dict(info, id=plan["id"], operation=op, agent=plan["agent"])
