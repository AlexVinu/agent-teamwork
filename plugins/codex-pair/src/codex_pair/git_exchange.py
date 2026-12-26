"""Manual snapshot and patch exchange. The queue contains no Git payloads or bearer links."""

import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

from . import changes, git_archive, git_data as data, git_stream as stream, git_tasks as tasks
from . import git_bundle, git_full, governance, maintenance, permissions, synchronization as sync
from .files import CODE, MAX_WIRE, MSG_ID, check
from .membership import eligible, encode, private_file
from .privacy import secret_check

REMOTE = "git-in/"
OPS = ("git-send", "git-receive", "git-return", "git-collect")
LIMITS = {"patch": MAX_WIRE, "snapshot": git_archive.MAX_ARCHIVE, "model": git_bundle.MAX_BUNDLE,
          "history": git_bundle.MAX_BUNDLE, "result": git_bundle.MAX_BUNDLE}
STALE = "Изменились задача, права или участник. Проверьте заново"


def cache(p, kind, digest):
    check(kind in LIMITS and CODE.fullmatch(digest), "Неверная запись передачи")
    suffix = {"patch": ".patch", "snapshot": ".tar", "model": ".model.bundle"}.get(kind, ".bundle")
    return p.state / ("git-" + digest + suffix)


def retain(p, kind, header, raw):
    path = cache(p, kind, header["sha256"])
    check(len(raw) == header["size"] and data.digest(raw) == header["sha256"], "Неполный пакет")
    # A short write or a full disk must never occupy a content-addressed cache slot.
    with tempfile.TemporaryDirectory(dir=p.state, prefix="git-receive-") as work:
        stage = Path(work) / "packet"
        private_file(stage, raw)
        check(stage.stat().st_size == len(raw), "Неполная запись пакета")
        try:
            if os.name == "nt":
                stage.rename(path)  # On Windows rename never replaces an existing path.
            else:
                os.link(stage, path)
        except FileExistsError:
            check(load(p, kind, header) == raw, "Проверьте сохранённую копию")


@contextmanager
def new_copy(p, directory):
    """Keep Git's partial checkout private until the complete receipt is ready."""
    with tempfile.TemporaryDirectory(dir=directory.parent, prefix=".teamwork-") as work:
        folder = Path(work).resolve(strict=True) / "copy"
        yield folder
        check(tasks.directory(p, directory) == directory, STALE)
        folder.rename(directory)


def load(p, kind, header):
    limit = LIMITS[kind]
    raw = data.read_packet(cache(p, kind, header["sha256"]), limit)
    check(len(raw) == header["size"] and data.digest(raw) == header["sha256"],
          "Сохранённая копия изменилась")
    return raw


def worker_rights(p, peer, names, area=None):
    """The one-task approval covers only the external received copy, never p.root."""
    tasks.check_area(area)
    check(governance.own_resources(p.doc, peer) and eligible(p.team, peer, p.code, area),
          "Участник не может выдавать задания")
    check(permissions.allowed(p.policy, peer, "in", "task")
          and permissions.allowed(p.policy, peer, "out", "answer"), "Проверьте права исполнителя")
    for name in names:
        allowed = p.policy.get("file_peers", {}).get(name)
        check(allowed is None or peer in allowed, "Персональное ограничение на файл")


def remote_task(p, key, required=True):
    check(isinstance(key, str) and MSG_ID.fullmatch(key), "Неверный ID")
    task = p.get(REMOTE + key)
    if task or required:
        check(not task or not task.get("closed"), "Участник закрыл задачу")
        check(task and task["id"] == key and task["profile"] == p.code
              and task["project"] == str(p.root) and task["epoch"] == p.grant_epoch()
              and task["revision"] == p.doc["revision"], STALE)
    return task


def incoming(p, key=None):
    with p.transaction():
        if key is not None:
            task = remote_task(p, key)
            guard(p, dict(task, op="git-return", roster=sync.digest(p.doc), full=task["scope"] == "history"))
            return task
        rows = p.db.execute("SELECT v FROM state WHERE k GLOB 'git-in/*' ORDER BY rowid DESC LIMIT 100")
        result = []
        for (raw,) in rows:
            task = json.loads(raw)
            if task["profile"] == p.code:
                row = {k: task.get(k) for k in ("id", "peer", "closed", "sent")}
                if task.get("overlap") and not task.get("closed"):
                    try:
                        approved = remote_task(p, task["id"])
                        worker_rights(p, approved["peer"], approved["files"], approved.get("area"))
                    except ValueError:
                        pass
                    else:
                        row["overlap"] = task["overlap"]
                result.append(row)
        return result


def close(p, key, *, confirmed=None):
    with p.transaction():
        check(isinstance(key, str) and MSG_ID.fullmatch(key), "Неверный ID")
        task = p.get(REMOTE + key)
        check(task and task["profile"] == p.code and task["project"] == str(p.root)
              and not task.get("closed"), "Нет открытой входящей задачи")
        plan = {k: task.get(k) for k in ("id", "profile", "peer", "project", "directory", "files", "sent")}
        if confirmed is None:
            return plan
        check(plan == confirmed, STALE)
        p.save(REMOTE + key, dict(task, closed=True))
        return {"id": key, "closed": True}


def recipient(p, plan):
    maintenance.ready()
    peer = plan["peer"]
    check(p.code == plan["profile"] and str(p.root) == plan["project"]
          and p.grant_epoch() == plan["epoch"] and sync.digest(p.doc) == plan["roster"]
          and peer in p.team and peer != p.code and p.confirmed(peer) and p.allowed(peer), STALE)
    check(permissions.allowed(p.policy, peer, "in", "file")
          and permissions.allowed(p.policy, peer, "out", "file")
          and (p.get("accept_files", False) or peer in (p.policy.get("accept_from") or [])),
          "Для обмена разрешите приём файлов от этого участника и обе стороны обмена файлами")


def matches(task, full, *, owner):
    if task.get("delivery") == "local":
        return False
    if full:
        return task["scope"] in ("worktree", "history") if owner else task["scope"] == "history"
    return task["scope"] == "snapshot"


def guard(p, plan):
    recipient(p, plan)
    peer = plan["peer"]
    if "since" in plan:
        from . import git_sync

        check(git_sync.since(p, plan, plan["since"]) == plan["common"], STALE)
    if plan["op"] in ("git-send", "git-collect"):
        task = tasks.record(p, plan["id"])
        changes.require_exchange(p, task)
        check(task["peer"] == peer and matches(task, plan["full"], owner=True)
              and task["state"] == "working" and task["files"] == plan["files"]
              and task.get("snapshot", task["base"]) == plan["snapshot"], STALE)
        tasks.basis(p, task)
        if plan["op"] == "git-send":
            busy = tasks.overlaps(changes.reservations(p), task["files"], task["id"])
            check(busy == plan.get("holders", {}) and busy.keys() <= set(plan.get("overlap", [])), STALE)
    else:
        worker_rights(p, peer, plan["files"], plan.get("area"))
        task = remote_task(p, plan["id"], required=plan["op"] == "git-return")
        if task:
            check(task["peer"] == peer and task["files"] == plan["files"]
                  and task["scope"] == ("history" if plan["full"] else "snapshot")
                  and task["directory"] == plan["directory"], STALE)
    if task:
        check(task.get("area") == plan.get("area"), STALE)
    return task


def destination(p, key, path):
    existing = remote_task(p, key, required=False)
    if existing:
        target = Path(path).expanduser().resolve(strict=True)
        check(str(target) == existing["directory"], "Задача уже получена в другой каталог")
        tasks.checkout(p, existing)
        return target
    return empty_directory(p, path)


def empty_directory(p, path):
    target = tasks.directory(p, path)
    for (raw,) in p.db.execute("SELECT v FROM state WHERE k GLOB 'git-in/*'"):
        task = json.loads(raw)
        check(not target.is_relative_to(task["directory"])
              and not any(target.is_relative_to(copy["directory"])
                          for copy in task.get("prior_copies", {}).values())
              and not (task.get("synced") and target.is_relative_to(task["synced"]["directory"])),
              "Папка внутри другой задачи")
    return target


def intent(p, plan):
    outgoing = plan["network"]["sender"]
    result = {
        "format": 1, "id": plan["id"], "kind": plan["kind"], "roster": plan["roster"],
        "selection": data.digest(encode(plan["files"])),
        "project": governance.project_id(p.doc), "from": p.code if outgoing else plan["peer"],
        "to": plan["peer"] if outgoing else p.code,
    }
    if plan.get("area"):
        result["area"] = plan["area"]
    if "since" in plan:
        result.update(since=plan["since"], common=plan["common"])
    if plan.get("overlap") and plan["op"] in ("git-send", "git-receive"):
        result["parallel"] = data.digest(encode(plan["overlap"]))
    return result


def outgoing(p, plan, task):
    extra = {}
    if plan["full"]:
        if plan["op"] == "git-send":
            payload, tip = git_full.start(p, task, plan)
            text = task["text"]
        else:
            payload, tip = git_full.reply(p, plan, task, load(p, "history", task.get("base_bundle", task["header"])))
            text = ""
        extra = {"tip": tip, "created": task["created"]}
    elif plan["op"] == "git-send":
        original = tasks.inputs(p, task)
        secret_check(task["text"], key=p.key)
        payload = git_archive.make(original, task["snapshot"])
        text = task["text"]
        plan["contents"] = {name: raw.decode() for name, (_, raw) in original.items()}
    else:
        source = load(p, "snapshot", task["header"])
        original = git_archive.read(source, task["files"], task["snapshot"], p.key)
        folder = tasks.checkout(p, task)
        edited = data.copy_files(folder, original, trusted=False, key=p.key)
        payload = data.patch_for(original, edited, p.key)
        data.apply_patch(original, payload, p.key)
        text = ""
        plan["diff"] = payload.decode()
    header = dict(intent(p, plan), files=task["files"], snapshot=plan["snapshot"], text=text,
                  size=len(payload), sha256=data.digest(payload), **extra)
    prior = task.get("sent")
    check(not prior or prior["receipt"] == stream.receipt(header).decode(),
          "Уже согласован другой результат. Нужна новая задача")
    plan["header"] = header
    return payload


def prepare(p, op, args):
    check(op in OPS, "Неизвестный вид передачи")
    key = args["id"]
    check(isinstance(key, str) and MSG_ID.fullmatch(key), "Неверный ID задачи")
    sender = op in ("git-send", "git-return")
    full = args.get("full_history", False)
    check(type(full) is bool, "Проверьте режим истории")
    sending_task = op in ("git-send", "git-receive")
    kind = ("history" if full else "snapshot") if sending_task else ("result" if full else "patch")
    net = stream.network(listen=args["listen"], remote=args.get("route"),
                         internet=args["internet"], sender=sender)
    plan = {"op": op, "id": key, "kind": kind, "full": full, "profile": p.code, "project": str(p.root),
            "epoch": p.grant_epoch(), "roster": sync.digest(p.doc), "network": net}
    if op == "git-receive":
        peer = p.resolve(args["sender"])
        names = data.paths(args["files"])
        tasks.check_area(args.get("area"))
        if args.get("area"):
            plan["area"] = args["area"]
        plan.update(directory=str(destination(p, key, args["destination"])))
    else:
        task = remote_task(p, key) if op == "git-return" else tasks.record(p, key)
        peer, names = task["peer"], task["files"]
        if task.get("area"):
            plan["area"] = task["area"]
        if op != "git-return":
            changes.require_exchange(p, task)
        check(matches(task, full, owner=op != "git-return"),
              "Проверьте режим задачи. По умолчанию разрешён только ограниченный снимок")
        plan["snapshot"] = task["snapshot"] if "snapshot" in task else task["base"]
        if op == "git-return":
            plan["directory"] = task["directory"]
        if op == "git-collect":
            check(task.get("sent"), "Сначала отправьте снимок")
    plan.update(peer=peer, agent=p.team.get(peer, {}).get("name"), files=names)
    if sending_task:
        requested = args.get("overlap")
        allowed = set(data.paths(requested)) if requested is not None else set()
        check(allowed <= set(names), "Для параллельной работы укажите только назначенные файлы")
        if op == "git-send":
            plan["holders"] = tasks.overlaps(changes.reservations(p), names, key)
            allowed.update(plan["holders"])
            allowed.update(task.get("sent", {}).get("overlap", []))
        if allowed:
            plan["overlap"] = sorted(allowed)
    task = guard(p, plan)
    if args.get("since") is not None:
        from . import git_sync

        previous = args["since"]
        plan.update(since=previous, common=git_sync.since(p, plan, previous))
        if not sender:
            try:
                git_sync.previous_bytes(p, plan)
            except git_sync.MissingBase:
                plan["need_base"] = True
    return plan, outgoing(p, plan, task) if sender else None


def validate(p, plan, header):
    task = guard(p, plan)
    expected = intent(p, plan)
    fields = {"files", "snapshot", "text", "size", "sha256"}
    if plan["full"]:
        fields.update(("tip", "created"))
    check(isinstance(header, dict) and header.keys() == expected.keys() | fields
          and encode({k: header[k] for k in expected}) == encode(expected)
          and header["files"] == plan["files"], "Неверная передача или список путей")
    patch = plan["kind"] in ("patch", "result")
    limit = LIMITS[plan["kind"]]
    check(type(header["size"]) is int and 0 < header["size"] <= limit
          and isinstance(header["sha256"], str) and CODE.fullmatch(header["sha256"])
          and isinstance(header["snapshot"], str) and (plan["full"] or len(header["snapshot"]) == 40)
          and data.OID.fullmatch(header["snapshot"]), "Неверные размер или идентификатор")
    if plan["full"]:
        check(git_bundle.algorithm(header["tip"]) == git_bundle.algorithm(header["snapshot"])
              and type(header["created"]) is int and 0 < header["created"] < 2**40
              and (header["created"] == task["created"] if patch else header["tip"] == header["snapshot"]),
              "Проверьте историю задачи")
    if patch:
        check(header["snapshot"] == plan["snapshot"] and header["text"] == "", STALE)
        old = task.get("received")
    else:
        text = header["text"]
        check(isinstance(text, str) and text.strip() and len(text) <= 16000, "Неверное задание")
        secret_check(text, key=p.key)
        old = task["header"] if task else None
    check(not old or old == header, "Этот ID уже занят другой передачей")
    if old:
        load(p, plan["kind"], old)
        if plan["kind"] == "history" and task.get("base_bundle"):
            load(p, "history", task["base_bundle"])
        if plan["kind"] == "result":
            load(p, "patch", task["received_patch"])
        if not patch:
            tasks.checkout(p, task)
        return True
    return False


def persist(p, plan, header, raw):
    with p.transaction():
        duplicate = validate(p, plan, header)
        check(data.digest(raw) == header["sha256"] and len(raw) == header["size"], "Передача повреждена")
        if duplicate:
            return
        key = plan["id"]
        if plan["kind"] in ("patch", "result"):
            task = tasks.record(p, key)
            if plan["full"]:
                patch = git_full.receive_result(p, task, header, raw)
                retain(p, "result", header, raw)
            else:
                data.apply_patch(tasks.inputs(p, task), raw, p.key)
                patch = raw
            summary = {"size": len(patch), "sha256": data.digest(patch)}
            retain(p, "patch", summary, patch)
            tasks.save(p, dict(task, received=header, received_patch=summary))
            return
        target = destination(p, key, plan["directory"])
        extra = {}
        if plan.get("overlap"):
            extra["overlap"] = plan["overlap"]
        with new_copy(p, target) as folder:
            if plan["full"]:
                canonical = git_full.install(p, plan, header, raw, folder)
                summary = {"size": len(canonical), "sha256": data.digest(canonical)}
                retain(p, "history", summary, canonical)
                extra["base_bundle"] = summary
            else:
                original = git_archive.read(raw, plan["files"], header["snapshot"], p.key)
                folder.mkdir(mode=0o700)
                check(data.seed(folder, original, checkout=True) == header["snapshot"], STALE)
            if header["sha256"] != extra.get("base_bundle", {}).get("sha256"):
                retain(p, plan["kind"], header, raw)
            guard(p, plan)
            info = folder.stat()
            p.save(REMOTE + key, {
                "id": key, "project": str(p.root), "profile": p.code, "peer": plan["peer"],
                "revision": p.doc["revision"], "epoch": p.grant_epoch(), "directory": str(target),
                "folder_id": [info.st_dev, info.st_ino], "files": plan["files"], "scope": plan["kind"],
                "created": header.get("created"), "area": plan.get("area"),
                "header": header, "snapshot": header["snapshot"], **extra,
            })


def received(p, key):
    with p.transaction():
        tasks.owner(p)
        task = tasks.record(p, key)
        header = task.get("received")
        check(header and task["state"] == "working",
              "Нет полученного патча для этой задачи")
        tasks.basis(p, task)
        return load(p, "patch", task.get("received_patch", header))


def note(p, plan, delivered):
    """Mark a reviewed outgoing transfer before I/O, including a retry after a lost ACK."""
    with p.transaction():
        task = guard(p, plan)
        receipt = stream.receipt(plan["header"]).decode()
        prior = task.get("sent")
        check(not prior or prior["receipt"] == receipt, STALE)
        info = {"receipt": receipt, "delivered": delivered or bool(prior and prior["delivered"])}
        if plan["op"] == "git-send":
            if plan.get("overlap"):
                info["overlap"] = plan["overlap"]
            tasks.save(p, dict(task, sent=info))
        else:
            p.save(REMOTE + plan["id"], dict(task, sent=info))


async def transfer(p, op, args, *, confirmed=None, via=None):
    plan, info = await stream.delivery(
        p, op, args, confirmed, prepare=prepare, intent=intent, guard=guard, validate=validate,
        persist=persist, note=note, via=via,
    )
    if info is None:
        return plan
    if op == "git-receive":
        info.update(directory=plan["directory"], text=remote_task(p, plan["id"])["header"]["text"])
    return dict(info, id=plan["id"], agent=plan["agent"], kind=plan["kind"], operation=op)
