"""Return an accepted version to the original collaborator, always into a fresh copy."""

import tempfile
from pathlib import Path

from . import changes, git_archive, git_bundle, git_data as data, git_exchange as ex
from . import git_full, git_merge, git_stream as stream, git_tasks as tasks
from . import synchronization as sync
from .files import CODE, MSG_ID, check
from .membership import encode

OPS = ("git-send-accepted", "git-receive-accepted")
MISSING = "Нет подтверждённой базы. Обе стороны могут повторить с --complete и полным просмотром"


class MissingBase(ValueError):
    pass


def common(task, full):
    return task["base"] if full and "base" in task else task["snapshot"]


def approval(p, original, key, tip):
    """Only a live acceptance on the same local reference can advance a shared copy."""
    task = original if key == original["id"] else tasks.record(p, key)
    check(task["source"] == original["source"] and task["state"] == "accepted"
          and not task.get("undone_by") and not task.get("undo_of")
          and task["epoch"] == p.grant_epoch() and task["revision"] == p.doc["revision"]
          and task["accepted"]["commit"] == tip, ex.STALE)
    return task


def guard(p, plan):
    ex.recipient(p, plan)
    peer, full = plan["peer"], plan["full"]
    if plan["network"]["sender"]:
        task = tasks.record(p, plan["id"])
        changes.require_exchange(p, task)
        check(task["state"] == "accepted" and not task.get("undone_by")
              and ex.matches(task, full, owner=True)
              and (task.get("sent", {}).get("delivered") or task.get("received"))
              and task["epoch"] == p.grant_epoch() and task["revision"] == p.doc["revision"], ex.STALE)
        cfg = tasks.rights(p, peer, plan["files"], plan.get("area"))
        check(cfg["branch"] == task["source"], ex.STALE)
        if "version" in plan:
            check(full and cfg["base"] == plan["version"] == plan["commit"], ex.STALE)
            approval(p, task, plan["approval"], plan["commit"])
        else:
            check(task["accepted"]["commit"] == plan["commit"]
                  and (not full or task.get("shared", {}).get("tip", plan["commit"]) == plan["commit"]),
                  ex.STALE)
    else:
        task = ex.remote_task(p, plan["id"])
        ex.worker_rights(p, peer, plan["files"], plan.get("area"))
        check(task["scope"] == ("history" if full else "snapshot"), ex.STALE)
    check(task["peer"] == peer and task["files"] == plan["files"] and task.get("area") == plan.get("area")
          and common(task, full) == plan["initial"], ex.STALE)
    return task


def source(p, task):
    try:
        return ex.load(p, "history", task.get("base_bundle", task["header"]))
    except (OSError, ValueError):
        raise MissingBase(MISSING) from None


def target(p, task, destination):
    prior = task.get("synced")
    if prior:
        path = Path(destination).expanduser().resolve(strict=True)
        check(str(path) == prior["directory"] and path.is_dir()
              and [path.stat().st_dev, path.stat().st_ino] == prior["folder_id"],
              "Принятая копия уже была доставлена в другой каталог")
        return path
    return ex.empty_directory(p, destination)


def intent(p, plan):
    result = dict(ex.intent(p, plan), initial=plan["initial"], complete=plan["complete"])
    if "version" in plan:
        result["version"] = plan["version"]
    return result


def outbound(p, plan, task):
    data.check_repository(p.root)
    tip = plan["commit"]
    git_merge.verify_receipt(p.root, task)
    latest = task
    if "version" in plan:
        latest = approval(p, task, plan["approval"], tip)
        git_merge.verify_receipt(p.root, latest)
        check(tasks.ref_tip(p.root, task["source"]) == tip, ex.STALE)
        data.git(p.root, "merge-base", "--is-ancestor", task["accepted"]["commit"], tip)
        if task.get("shared"):
            data.git(p.root, "merge-base", "--is-ancestor", task["shared"]["tip"], tip)
    else:
        data.git(p.root, "merge-base", "--is-ancestor", tip, "refs/heads/" + task["source"])
    if plan["full"]:
        blocked = git_full.restricted(p, task["peer"])
        plan["history"] = git_bundle.inspect(p.root, tip, p.key, restricted=blocked)
        base = None if plan["complete"] else task["base"]
        raw = git_bundle.create(p.root, tip, base=base)
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            if base:
                git_bundle.fetch(root, git_bundle.create(p.root, base), base, p.key, restricted=blocked)
            check(git_bundle.fetch(root, raw, tip, p.key, base=base, restricted=blocked) == plan["history"],
                  "История пакета изменилась")
    else:
        files = data.blobs(p.root, tip, plan["files"], p.key)
        with tempfile.TemporaryDirectory() as work:
            tip = data.seed(work, files)
        plan["contents"] = {name: raw.decode() for name, (_, raw) in files.items()}
        raw = git_archive.make(files, tip)
    plan["header"] = dict(intent(p, plan), tip=tip, size=len(raw), sha256=data.digest(raw))
    accepted = latest["accepted"]
    if (plan["full"] and (accepted.get("pull") or accepted.get("branch_verified"))
            and accepted["parents"] == [accepted["target"]]):
        plan["header"]["squash_parent"] = accepted["target"]
    return raw


def prepare(p, op, args):
    check(op in OPS, "Неизвестная команда синхронизации")
    full, complete = args.get("full_history", False), args.get("complete", False)
    check(type(full) is bool and type(complete) is bool and (not complete or full), "Проверьте режим истории")
    key = args["id"]
    check(isinstance(key, str) and MSG_ID.fullmatch(key), "Неверный ID")
    sending = op == OPS[0]
    net = stream.network(listen=args["listen"], remote=args.get("route"),
                         internet=args["internet"], sender=sending)
    task = tasks.record(p, key) if sending else ex.remote_task(p, key)
    check(ex.matches(task, full, owner=sending),
          "Выберите тот же режим истории, что у исходной задачи")
    plan = {
        "op": op, "id": key, "project": str(p.root), "profile": p.code, "network": net,
        "kind": "accepted-history" if full else "accepted-snapshot", "full": full, "complete": complete,
        "roster": sync.digest(p.doc), "epoch": p.grant_epoch(), "peer": task["peer"],
        "agent": p.team.get(task["peer"], {}).get("name"), "initial": common(task, full),
        "files": task["files"],
    }
    if task.get("area"):
        plan["area"] = task["area"]
    version = args.get("version")
    if version is not None:
        check(full and git_bundle.algorithm(version) == git_bundle.algorithm(plan["initial"]),
              "Уточнить версию можно только для полной истории")
        plan["version"] = version
    if sending:
        plan["commit"] = version or task.get("accepted", {}).get("commit")
        if version:
            chosen = next((t for t in tasks.records(p)
                           if t.get("accepted", {}).get("commit") == version
                           and t["source"] == task["source"]), None)
            check(chosen, "Выберите принятый коммит текущей ветки")
            plan["approval"] = chosen["id"]
    guard(p, plan)
    if sending:
        return plan, outbound(p, plan, task)
    prior = task.get("synced")
    if prior and version and prior["header"]["tip"] != version:
        check(version not in task.get("prior_copies", {}), "Более новая версия уже получена")
        plan["previous"] = prior["header"]["tip"]
        plan["directory"] = str(ex.empty_directory(p, args["destination"]))
    else:
        plan["directory"] = str(target(p, task, args["destination"]))
    if full and not complete and (not prior or "previous" in plan):
        try:
            source(p, task)
        except MissingBase:
            plan["need_base"] = True
    return plan, None


def validate(p, plan, header):
    task = guard(p, plan)
    expected = intent(p, plan)
    fields = {"size", "sha256", "tip"}
    if plan["full"] and isinstance(header, dict) and "squash_parent" in header:
        check(git_bundle.algorithm(header["squash_parent"]) == git_bundle.algorithm(plan["initial"]),
              "Проверьте родителя принятого PR")
        fields.add("squash_parent")
    check(isinstance(header, dict) and header.keys() == expected.keys() | fields
          and encode({k: header[k] for k in expected}) == encode(expected)
          and ("version" not in plan or header["tip"] == plan["version"])
          and type(header["size"]) is int and 0 < header["size"] <= ex.LIMITS[task["scope"]]
          and isinstance(header["sha256"], str) and CODE.fullmatch(header["sha256"])
          and git_bundle.algorithm(header["tip"]) == git_bundle.algorithm(plan["initial"]),
          "Повторите сверку получателя и принятой версии")
    previous = task.get("synced")
    if "previous" in plan:
        check(previous and previous["header"]["tip"] == plan["previous"], ex.STALE)
        return False
    if previous:
        check(previous["header"] == header, "Принятая версия уже сохранена")
        target(p, task, plan["directory"])
        ex.load(p, task["scope"], previous["baseline"])
        return True
    return False


def persist(p, plan, header, raw):
    with p.transaction():
        if validate(p, plan, header):
            return
        check(len(raw) == header["size"] and data.digest(raw) == header["sha256"], "Неполный пакет")
        task = guard(p, plan)
        directory = ex.empty_directory(p, plan["directory"])
        tip = header["tip"]
        with ex.new_copy(p, directory) as folder:
            if plan["full"]:
                blocked = git_full.restricted(p, task["peer"])
                base = None if plan["complete"] else task["snapshot"]
                with tempfile.TemporaryDirectory() as work:
                    root = Path(work)
                    if base:
                        git_bundle.fetch(root, source(p, task), base, p.key, restricted=blocked)
                    git_bundle.fetch(root, raw, tip, p.key, base=base, restricted=blocked)
                    data.git(root, "merge-base", "--is-ancestor", task["snapshot"], tip)
                    if "previous" in plan:
                        data.git(root, "merge-base", "--is-ancestor", plan["previous"], tip)
                        task.setdefault("prior_copies", {})[plan["previous"]] = task["synced"]
                    parents = data.git(root, "rev-list", "--parents", "-1", tip).decode().split()
                    if "squash_parent" in header:
                        check(parents == [tip, header["squash_parent"]], "Другой родитель принятого PR")
                    else:
                        check(len(parents) == 3, "Полученная версия не является слиянием")
                    data.git(root, "merge-base", "--is-ancestor", task["snapshot"], parents[1])
                    data.blobs(root, tip, plan["files"], p.key)
                    canonical = git_bundle.create(root, tip)
                    baseline = {"sha256": data.digest(canonical), "size": len(canonical)}
                    ex.retain(p, "history", baseline, canonical)
                    git_full.checkout(root, folder, tip, "teamwork/accepted-" + task["id"])
            else:
                files = git_archive.read(raw, plan["files"], tip, p.key)
                baseline = {"sha256": header["sha256"], "size": len(raw)}
                ex.retain(p, "snapshot", baseline, raw)
                folder.mkdir(mode=0o700)
                check(data.seed(folder, files, checkout=True) == tip, "Изменился итоговый снимок")
            guard(p, plan)
            info = folder.stat()
            task["synced"] = {"header": header, "baseline": baseline, "directory": str(directory),
                              "folder_id": [info.st_dev, info.st_ino]}
            p.save(ex.REMOTE + task["id"], task)


async def transfer(p, op, args, *, confirmed=None, via=None):
    plan, info = await stream.delivery(
        p, op, args, confirmed, prepare=prepare, intent=intent, guard=guard, validate=validate,
        persist=persist, via=via,
    )
    if info is None:
        return plan
    with p.transaction():
        task = guard(p, plan)
        if plan["network"]["sender"]:
            tip = plan["header"]["tip"]
            shared = {"tip": tip, "receipt": stream.receipt(plan["header"]).decode()}
            if "approval" in plan:
                shared["approval"] = plan["approval"]
            tasks.save(p, dict(task, shared=shared))
        else:
            tip = task["synced"]["header"]["tip"]
            info["directory"] = task["synced"]["directory"]
        return dict(info, id=task["id"], operation=op, agent=plan["agent"], tip=tip)


def since(p, plan, old_key):
    """Reuse only a previously acknowledged version with the very same peer."""
    check(plan["full"] and plan["op"] in ("git-send", "git-receive")
          and isinstance(old_key, str) and MSG_ID.fullmatch(old_key) and old_key != plan["id"],
          "Укажите предыдущую задачу с подтверждённой полной историей")
    if plan["network"]["sender"]:
        previous = tasks.record(p, old_key)
        check(ex.matches(previous, True, owner=True) and previous["state"] == "accepted"
              and previous.get("shared") and not previous.get("undone_by"), MISSING)
        tip = previous["shared"]["tip"]
        approval(p, previous, previous["shared"].get("approval", old_key), tip)
    else:
        previous = ex.remote_task(p, old_key)
        check(previous["scope"] == "history" and previous.get("synced"), MISSING)
        tip = previous["synced"]["header"]["tip"]
    check(previous["peer"] == plan["peer"] and previous["epoch"] == p.grant_epoch()
          and previous["revision"] == p.doc["revision"], ex.STALE)
    return tip


def previous_bytes(p, plan):
    old_key = plan["since"]
    check(since(p, plan, old_key) == plan["common"], ex.STALE)
    old = ex.remote_task(p, old_key)
    try:
        return ex.load(p, "history", old["synced"]["baseline"])
    except (OSError, ValueError):
        raise MissingBase("Нет общей базы. Согласуйте полную передачу без --since") from None
