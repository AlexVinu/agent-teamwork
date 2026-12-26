"""Owner-approved Git tasks with local copies or a separately authorized handoff."""

import json
import secrets
import tempfile
import time
from pathlib import Path

from . import changes, git_data as data, git_results, git_unity, governance, maintenance, permissions
from .files import MSG_ID, check, safe_name
from .membership import LABEL, eligible, private_file
from .privacy import secret_check

PREFIX = "git-task/"
ACTIVE = ("opening", "working", "pending", "review")
STALE = "Изменились права, состав или эталон. Согласуйте новую задачу"
OWNER = "Действие доступно владельцу локального эталона"


def owner(p):
    maintenance.ready()
    check(governance.own_resources(p.doc, p.code), OWNER)


def record(p, key):
    check(isinstance(key, str) and MSG_ID.fullmatch(key), "Неверный ID задачи Git")
    task = p.get(PREFIX + key)
    check(task and task["id"] == key and task["profile"] == p.code
          and task["project"] == str(p.root), "Нет локальной задачи Git")
    return task


def save(p, task):
    check(p.db.in_transaction, "Задача Git требует транзакции")
    if task["scope"] == "agent" and task["state"] in ("closed", "cancelled"):
        p.db.execute("UPDATE q SET status='cancelled' WHERE id=? AND side='out' "
                     "AND status IN ('queued','delivered')", (task["id"],))
    if task["scope"] == "edit" and task["state"] in ("closed", "accepted"):
        state = "released" if task["state"] == "closed" else "accepted"
        check(p.db.execute("UPDATE edits SET state=? WHERE id=? AND state IN "
                           "('committed','published','pr_error',?)", (state, task["id"], state)).rowcount,
              "Резервирование правки изменилось")
    p.save(PREFIX + task["id"], task)


def records(p):
    for (raw,) in p.db.execute("SELECT v FROM state WHERE k GLOB 'git-task/*' ORDER BY rowid DESC"):
        task = json.loads(raw)
        if task["profile"] == p.code and task["project"] == str(p.root):
            yield task


def active(p):
    return [task for task in records(p) if task["state"] in ACTIVE]


def cards(p, *, panel=False):
    """Bounded status only. Keep the text, diff, tests, local paths and peer IDs out of MCP."""
    if not governance.own_resources(p.doc, p.code):
        return []
    current, history = [], []
    revision, epoch, team = p.doc.get("revision"), p.grant_epoch(), p.team
    for task in records(p):
        live = task["epoch"] == epoch and task["revision"] == revision
        if not panel and (not live or task["peer"] not in team or
                          (task["peer"] != p.code and not p.allowed(task["peer"]))):
            continue
        card = {k: task[k] for k in ("id", "state", "scope", "agent", "base")}
        if task.get("area"):
            card["area"] = task["area"]
        card.update(
            count=len(task["files"]), delivery=task.get("delivery", "manual"),
            sent=task.get("sent", {}).get("delivered", False), received=bool(task.get("received")),
            result=task.get("result"), accepted=task.get("accepted", {}).get("commit"),
            shared=task.get("shared", {}).get("tip"), undone=bool(task.get("undone_by")),
            review=task.get("peer_review", {}).get("response", {}).get("decision"),
            tests=task.get("tests", {}).get("status"), publication=task.get("publication", {}).get("state"),
        )
        if panel:
            from . import git_renew

            if task.get("artifact"):
                card["artifact"] = task["artifact"]["kind"]
            card.update(files=task["files"], directory=task.get("directory"), live=live,
                        renewable=not live and git_renew.available(p, task),
                        interrupted=bool(task.get("decision")),
                        suite=task.get("tests", {}).get("suite", []), branch=task["branch"],
                        source=task["source"], requested=bool(task.get("peer_review")),
                        pull=task.get("publication", {}).get("url"),
                        compare=task.get("publication", {}).get("compare"))
            if task["scope"] == "agent" and task["state"] == "pending":
                card.update(context=context_files(task), reassigned=bool(task.get("reassigned")))
        if task["state"] in ACTIVE:
            current.append(card)
        elif len(history) < 100:
            history.append(card)
        if len(current) == 100:
            break
    return (current + history)[:100]


def list_tasks(p, key=None):
    owner(p)
    with p.transaction():
        rows = [record(p, key)] if key is not None else list(records(p))[:100]
        busy = changes.reservations(p)
        for task in rows:
            if task["state"] in ACTIVE:
                task["overlap"] = overlaps(busy, task["files"], task["id"])
        return rows[0] if key is not None else rows


def overlaps(busy, names, exclude=None):
    """Local preview includes holders. A peer can only see its own agreed path names."""
    union = {}
    for path in names:
        if path in busy:
            first = busy[path]
            others = [{k: row[k] for k in ("id", "agent", "state")}
                      for row in (first, *first.get("also", [])) if row["id"] != exclude]
            if others:
                union[path] = others
    return union


def reserved(p):
    for task in active(p):
        if task["scope"] == "edit":
            continue  # Already listed with the queue's delivery state.
        new = git_unity.paths(task["new_script"]) if task.get("new_script") else []
        if task.get("artifact"):
            new = git_results.paths(task["artifact"])
        for name in task["files"]:
            yield name, {"id": task["id"], "agent": task["agent"], "state": task["state"]}, name in new


def close_for_reference(p, *, keep=()):
    from .git_merge import applied

    for task in active(p):
        if task["id"] in keep:
            continue
        check(not applied(p, task), "Завершите запись принятого решения через git-merge " + task["id"])
        save(p, dict(task, state="closed"))


def check_area(area):
    if area is not None:
        check(isinstance(area, str) and LABEL.fullmatch(area), "Неверная область")
        secret_check(area)


def rights(p, peer, names, area=None):
    """Check all paths and both directions before reading the first file."""
    owner(p)
    check_area(area)
    team = p.team
    check(peer in team and peer != p.code and p.allowed(peer) and p.confirmed(peer),
          "Проверьте участника, карантин и синхронизацию")
    check(eligible(team, p.code, peer, area)
          and permissions.allowed(p.policy, peer, "out", "task")
          and permissions.allowed(p.policy, peer, "in", "answer"),
          "Нужны права на задание и ответ")
    cfg = p.get("git", {})
    check(cfg.get("mode") in changes.TASK_MODES, "Сначала настройте эталон Git")
    check(all(name in cfg["files"] and p.file_allowed(peer, name) for name in names),
          "Нет разрешения на все файлы для этого исполнителя")
    return cfg


def originals(p, cfg, names):
    return changes.snapshots(p, cfg, names)


def fingerprints(files):
    return {name: None if value is None else {
        "mode": value[0], "bytes": len(value[1]), "sha256": data.digest(value[1]),
    } for name, value in files.items()}


def owner_revert(p, task):
    """Local owner reversal can revoke an accepted change without involving a former peer."""
    owner(p)
    cfg = p.get("git", {})
    permitted = set(cfg.get("files", []))
    if task.get("new_script"):
        permitted = set(git_unity.paths(task["new_script"]))
        check(task["changes"].keys() == permitted, STALE)
    if task.get("artifact"):
        permitted = set(git_results.paths(task["artifact"]))
        check(task["changes"].keys() == permitted, STALE)
    check(cfg.get("mode") in changes.TASK_MODES and cfg.get("branch") == task["source"]
          and task["changes"].keys() <= permitted, STALE)
    return cfg


def basis(p, task):
    names = context_files(task)
    if task["scope"] == "revert":
        original = record(p, task["undo_of"])
        check(task["peer"] == p.code and original["state"] == "accepted"
              and task.get("artifact") == original.get("artifact"), STALE)
        cfg = owner_revert(p, task)
    else:
        cfg = rights(p, task["peer"], names, task.get("area"))
        if task["scope"] == "result":
            git_results.validate(p, task)
        if task["scope"] == "edit":
            changes.verify_queue(p, task)
        if task["scope"] == "agent":
            from . import git_edits

            git_edits.validate(p, task)
    check(task["revision"] == p.doc["revision"] and task["epoch"] == p.grant_epoch()
          and cfg.get("branch") == task["source"]
          and cfg.get("base") == task.get("reference_base", task["base"]), STALE)
    return cfg


def context_files(task):
    names = data.paths(task["files"])
    if task.get("artifact"):
        check(task["scope"] in ("result", "revert") and names == git_results.paths(task["artifact"]), STALE)
        return []  # No project input or checkout is ever granted to the author of a file reply.
    if task.get("new_script"):
        generated = git_unity.paths(task["new_script"])
        check(set(generated) <= set(names), STALE)
        return [name for name in names if name not in generated]
    return names


def inputs(p, task):
    cfg = basis(p, task)
    names = context_files(task)
    if task.get("new_script"):
        check(changes.current(p) == {k: cfg[k] for k in ("base", "branch")}, STALE)
        git_unity.check_target(p, task, cfg["base"])
    if not names:
        files = {}
    elif cfg["base"] == task["base"]:
        files = originals(p, cfg, names)
    else:
        data.check_repository(p.root)
        check(changes.current(p) == {k: cfg[k] for k in ("base", "branch")}, STALE)
        data.git(p.root, "merge-base", "--is-ancestor", task["base"], cfg["base"])
        files = data.blobs(p.root, task["base"], names, p.key)
    check(fingerprints(files) == task["original"], STALE)
    return files


def directory(p, path):
    raw = Path(path).expanduser()
    check(raw.name and not raw.is_symlink() and not raw.exists(), "Нужен новый каталог")
    target = raw.parent.resolve(strict=True) / raw.name
    check(target.parent.is_dir() and not target.is_relative_to(p.root)
          and not target.is_relative_to(p.state.resolve())
          and ".git" not in {part.casefold() for part in target.parts},
          "Выберите папку вне проекта, профиля и служебных папок Git")
    for item in active(p):
        if item.get("directory"):
            check(not target.is_relative_to(item["directory"]), "Папка внутри другой задачи")
    return target


def _start(p, to, destination, files, text, full_history, parallel, key, delivery, area=None):
    names = data.paths(files)
    check(isinstance(to, str) and type(full_history) is bool and type(parallel) is bool,
          "Проверьте параметры задачи")
    check(isinstance(text, str) and text.strip() and len(text) <= 16000, "Введите текст задания")
    secret_check(text, key=p.key)
    peer = p.resolve(to)
    cfg = rights(p, peer, names, area)
    configured = cfg.get("delivery", "manual")
    if delivery is None:
        delivery = configured
    changes.check_delivery(p, delivery)
    check(configured in ("manual", delivery), "Способ передачи не совпадает с настройкой проекта")
    remote = delivery == "iroh"
    if remote:
        check(destination is None, "Для iroh папку выбирает исполнитель при получении")
        target = None
    else:
        check(destination is not None, "Укажите новый каталог для локальной копии")
        target = str(directory(p, destination))
    busy = overlaps(changes.reservations(p), names)
    check(not busy or parallel,
          "Файлы уже заняты. Проверьте git-tasks и используйте --parallel для совместного ревью")
    for path, holders in busy.items():
        for holder in holders:
            prior = p.get(PREFIX + holder["id"])
            check(prior and prior["scope"] not in ("edit", "agent")
                  and (not prior.get("sent") or path in prior["sent"].get("overlap", [])),
                  "Исполнитель не согласовал параллельную работу. Сначала завершите его задачу")
    check(isinstance(key, str) and MSG_ID.fullmatch(key) and not p.get(PREFIX + key),
          "Задача уже существует")
    plan = {
        "id": key, "project": str(p.root), "profile": p.code, "revision": p.doc["revision"],
        "epoch": p.grant_epoch(), "agent": to, "peer": peer, "text": text,
        "directory": target, "files": names, "delivery": delivery,
        "source": cfg["branch"], "base": cfg["base"], "branch": "teamwork/" + key,
        "scope": ("history" if remote else "worktree") if full_history else "snapshot",
        "parallel": parallel, "overlap": busy,
    }
    if remote:
        from . import git_exchange, synchronization

        git_exchange.recipient(p, dict(plan, roster=synchronization.digest(p.doc)))
    if area:
        plan["area"] = area
    original = originals(p, cfg, names)
    plan["original"] = fingerprints(original)
    if cfg["mode"] in changes.GITHUB_MODES:
        from . import git_hub
        plan["github"] = git_hub.reference(p)
    return plan, original


def start(p, to, destination, files, text, *, full_history=False, parallel=False, delivery=None,
          area=None, confirmed=None):
    """Reserve durably before creating files. An interrupted copy is never discarded."""
    check(confirmed is None or isinstance(confirmed, dict), "Проверьте параметры задачи")
    key = secrets.token_hex(16) if confirmed is None else confirmed.get("id")
    if confirmed is not None and "github" in confirmed:
        from . import git_hub
        with p.transaction():
            plan, _ = _start(p, to, destination, files, text, full_history, parallel, key, delivery, area)
            check(confirmed == plan, STALE)
        git_hub.verify(p, plan["github"])
    with p.transaction():
        plan, original = _start(p, to, destination, files, text, full_history, parallel, key, delivery, area)
        if confirmed is None:
            return plan
        check(plan == confirmed, "Изменились параметры задачи. Проверьте заново")
        if plan["delivery"] == "iroh":
            task = dict(plan, state="working", created=int(time.time()))
            if task["scope"] == "snapshot":
                with tempfile.TemporaryDirectory() as work:
                    task["snapshot"] = data.seed(Path(work), original)
            save(p, task)
            return task
        save(p, dict(plan, state="opening", created=int(time.time())))
    with p.transaction():
        task = record(p, key)
        check(task["state"] == "opening", "Задача уже остановлена")
        original = inputs(p, task)
        target = Path(task["directory"])
        check(target.resolve() == target, "Изменился путь рабочей копии")
        target.mkdir(mode=0o700)
        if task["scope"] == "worktree":
            branch = "teamwork/work-" + key
            data.git(p.root, "worktree", "add", "--no-track", "-b", branch, str(target), task["base"])
            task["work_branch"] = branch
        else:
            task["snapshot"] = data.seed(target, original, checkout=True)
        info = target.stat()
        task.update(state="working", folder_id=[info.st_dev, info.st_ino])
        save(p, task)
        return task


def checkout(p, task):
    check(task.get("directory"), "Рабочую копию создаёт исполнитель при получении")
    folder = Path(task["directory"])
    check(folder.resolve(strict=True) == folder and folder.is_dir(), "Путь рабочей копии изменился")
    info = folder.stat()
    check([info.st_dev, info.st_ino] == task["folder_id"], "Рабочая копия подменена")
    if task["scope"] == "worktree":
        locations = data.git(p.root, "worktree", "list", "--porcelain", "-z")
        check(any(Path(row[9:].decode()) == folder for row in locations.split(b"\0")
                  if row.startswith(b"worktree ")),
              "Рабочая копия не принадлежит проекту")
        common = data.git(folder, "rev-parse", "--path-format=absolute", "--git-common-dir")
        branch = data.git(folder, "symbolic-ref", "--short", "HEAD").decode().strip()
        check(Path(common.decode().strip()).resolve() == p.root / ".git"
              and branch == task["work_branch"], "Изменился репозиторий или ветка задачи")
        data.git(folder, "merge-base", "--is-ancestor", task["base"], "HEAD")
        extra = data.git(folder, "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                         "--name-only", "-z", task["base"], "HEAD")
        status = data.git(folder, "status", "--porcelain=v1", "--no-renames", "-z",
                          "--untracked-files=all", "--ignored=matching")
        # A Unity editor may be open on the trusted worktree. Only its ignored
        # root cache directories are disposable. No tracked/untracked edits qualify.
        generated = {b"!! " + name + b"/" for name in (
            b"Library", b"Logs", b"Temp", b"UserSettings", b"obj", b"Obj",
        )}
        entries = set(status.split(b"\0")) - {b""}
        if entries & generated:
            marker = data.git(p.root, "ls-tree", "--name-only", "-z", task["base"], "--",
                              "ProjectSettings/ProjectVersion.txt", "Assets")
            if set(marker.split(b"\0")) == {b"Assets", b"ProjectSettings/ProjectVersion.txt", b""}:
                entries -= generated
        touched = {row[3:] for row in entries}
        touched.update(row for row in extra.split(b"\0") if row)
        check(touched <= {name.encode() for name in task["files"]}, "Есть изменения за пределами задачи")
    return folder


def prepare(p, task, patch):
    if task.get("delivery") == "iroh":
        from . import git_exchange

        received = git_exchange.received(p, task["id"])
        check(patch is None or patch == received, "Патч отличается от полученного по iroh")
        patch = received
    original = inputs(p, task)
    local = patch is None
    if local:
        folder = checkout(p, task)
        worktree = task["scope"] == "worktree"
        edited = data.copy_files(folder, original, trusted=worktree, key=p.key,
                                 attributes=p.root if worktree else None)
        patch = data.patch_for(original, edited, p.key)
    result = data.apply_patch(original, patch, p.key)
    plan = {key: task[key] for key in ("id", "project", "profile", "revision", "epoch", "text",
                                       "agent", "peer", "base", "source", "branch", "scope", "files")}
    if task.get("area"):
        plan["area"] = task["area"]
    via_peer = task.get("received_patch", task.get("received", {})).get("sha256") == data.digest(patch)
    plan.update(target=task.get("reference_base", task["base"]),
                origin=task["directory"] if local else "iroh" if via_peer else "patch", bytes=len(patch),
                patch_sha256=data.digest(patch), changes=fingerprints(result), diff=patch.decode())
    if via_peer and task["received"].get("tip"):
        plan["received_commit"] = task["received"]["tip"]
    if p.get("git")["mode"] in changes.GITHUB_MODES:
        from . import git_hub
        plan["github"] = git_hub.reference(p)
    return plan, result


def ref_tip(root, branch):
    ref = "refs/heads/" + branch
    _, code = data.run(root, "symbolic-ref", "--quiet", ref, codes=(0, 1))
    check(code, "Нужна прямая ссылка на ветку")
    raw, missing = data.run(root, "rev-parse", "--verify", "--quiet", "--end-of-options", ref,
                            codes=(0, 1))
    return None if missing else data.oid(raw)


def create_branch(root, branch, commit, *, verify):
    """Compare all input refs and create the new one in one Git transaction."""
    existing = ref_tip(root, branch)
    check(existing in (None, commit), "Ветка результата уже занята")
    action = "verify" if existing else "create"
    commands = [f"verify refs/heads/{name} {tip}\n" for name, tip in verify.items()]
    commands.append(f"{action} refs/heads/{branch} {commit}\n")
    data.git(root, "update-ref", "--no-deref", "--stdin", data="".join(commands).encode())


def finish(p, key, *, patch=None, confirmed=None):
    """Recreate the reviewed patch. Only write the task ref after the second check."""
    if isinstance(confirmed, dict) and "github" in confirmed:
        from . import git_hub
        plan = finish(p, key, patch=patch)
        check(confirmed == plan, STALE)
        git_hub.verify(p, plan["github"])
    with p.transaction():
        owner(p)
        task = record(p, key)
        check(task["state"] == "working", "Задача уже остановлена или на ревью")
        plan, result = prepare(p, task, patch)
        if confirmed is None:
            return plan
        check(confirmed == plan, "Патч или получатель изменились. Проверьте заново")
        tree = data.write_tree(p.root, result, task["base"])
        commit = data.oid(data.git(p.root, "commit-tree", tree, "-p", task["base"],
                                   "-m", "Teamwork " + key, date=task["created"]))
        check(plan.get("received_commit", commit) == commit, "Изменился полученный коммит")
        inputs(p, task)
        create_branch(p.root, task["branch"], commit, verify={task["source"]: plan["target"]})
        task.update(state="review", result=commit, changes=plan["changes"], origin=plan["origin"],
                    patch_sha256=plan["patch_sha256"])
        save(p, task)
        return task


def approved_result(p, task):
    """Bind the live task ref and exact tree to the reviewed file contents."""
    data.check_repository(p.root)
    tip, base = task["result"], task["base"]
    check(ref_tip(p.root, task["branch"]) == tip, "Ветка результата изменилась")
    parents = data.git(p.root, "rev-list", "--parents", "--max-count=1", tip).decode().split()
    check(parents == [tip, base], "Изменилась база результата")
    raw = data.git(p.root, "diff", "--no-renames", "--name-only", "-z", base, tip)
    names = [name.decode() for name in raw.split(b"\0") if name]
    check(set(names) == task["changes"].keys() <= set(task["files"]), "Изменились пути результата")
    if task.get("artifact"):
        result = git_results.changeset(p.root, base, tip, task, p.key)
    elif task.get("new_script"):
        result = git_unity.changes(p.root, base, tip, task, p.key)
    else:
        result = data.blobs(p.root, tip, names, p.key, syntax=True)
    check(fingerprints(result) == task["changes"], "Изменилось содержимое результата")
    return result


def review(p, key, *, patch=None):
    with p.transaction():
        owner(p)
        task = record(p, key)
        if task["state"] == "working":
            return prepare(p, task, patch)[0]
        check(task["state"] == "review" and patch is None, "Нет результата для ревью")
        basis(p, task)
        approved_result(p, task)
        diff = git_results.diff(p.root, task["base"], task["result"], task, p.key)
        return dict(task, diff=diff.decode(), diff_sha256=data.digest(diff))


def export(p, key, destination, *, confirmed=None):
    with p.transaction():
        owner(p)
        task = record(p, key)
        check(task["state"] == "working", "Нет открытой рабочей копии")
        path = directory(p, destination)
        safe_name(path.name)
        plan = dict(prepare(p, task, None)[0], destination=str(path))
        if confirmed is None:
            return plan
        check(confirmed == plan, "Патч или адрес изменились")
        private_file(path, plan["diff"].encode())
        return {k: plan[k] for k in ("destination", "bytes", "patch_sha256")}


def cancel(p, key, *, confirmed=None):
    from .git_merge import applied

    with p.transaction():
        owner(p)
        task = record(p, key)
        check(task["state"] in ACTIVE, "Задача уже закрыта")
        check(not applied(p, task), "Завершите запись принятого решения через git-merge " + key)
        plan = {k: task.get(k) for k in ("project", "profile", "id", "agent", "peer", "state",
                                          "directory", "files", "branch", "work_branch", "result")}
        if confirmed is None:
            return plan
        check(confirmed == plan, "Состояние задачи изменилось")
        task.update(state="closed" if task["state"] == "review" else "cancelled")
        save(p, task)
        return task
