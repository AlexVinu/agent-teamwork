"""One consent-bound agent assignment, one reply and one reviewed Git branch."""

import time

from . import changes, git_data as data, git_tasks as tasks, permissions, synchronization
from .files import MAX_FILE, check
from .membership import encode

PREFIX = "[teamwork-edit-v2] "
BAD = "Проверьте файлы задания Git"
STALE = "Изменилось задание Git или разрешение на обмен"
REPLY = "Нужен JSON с изменёнными файлами задания Git"


def parts(packet):
    """Keep the original single-file envelope. Older peers reject the extended shape."""
    first = packet["file"]
    check(isinstance(first, dict) and set(first) == {"name", "content", "related"}
          and isinstance(first["related"], list) and len(first["related"]) <= 19
          and packet["kind"] == "task" and packet["text"].startswith(PREFIX)
          and not {"source", "trail", "parent"}.intersection(packet), BAD)
    files = [{"name": first["name"], "content": first["content"]}, *first["related"]]
    check(all(isinstance(f, dict) and set(f) == {"name", "content"}
              and isinstance(f["content"], str) and "\0" not in f["content"] for f in files), BAD)
    data.paths([f["name"] for f in files])
    check(sum(len(f["content"].encode()) for f in files) <= MAX_FILE,
          "Для правки агентом выберите до 64 КиБ текста суммарно")
    return files


def authorize(p, packet, peer, side):
    files = parts(packet)
    check(permissions.allowed(p.policy, peer, side, "file"), "Передача файла запрещена")
    if side == "out":
        changes.require_exchange(p)
        check(all(p.file_allowed(peer, f["name"]) for f in files), BAD)
    else:
        check(p.get("accept_files", False) or peer in (p.policy.get("accept_from") or []),
              "Передача файла запрещена")


def assign(p, file, text, to, area, also):
    """All files are checked and reserved together before any payload can be delivered."""
    with p.transaction():
        check(isinstance(also, list), BAD)
        names = data.paths([file, *also])
        tasks.owner(p)
        changes.require_exchange(p)
        check(not tasks.overlaps(changes.reservations(p), names), "Один из файлов уже занят")
        if not to:
            pool = {peer for peer in p.team if peer != p.code and p.confirmed(peer)
                    and permissions.allowed(p.policy, peer, "in", "answer")
                    and all(p.file_allowed(peer, name) for name in names)}
            to = p.team[p.choose(area, pool)]["name"]
        [(peer, packet)] = p.prepare_packets("task", text, to=to, area=area)
        cfg = tasks.rights(p, peer, names, area)
        original = tasks.originals(p, cfg, names)
        items = [{"name": name, "content": original[name][1].decode()} for name in [file, *also]]
        packet.update(text=PREFIX + text, file=dict(items[0], related=items[1:]))
        p.visible(packet)
        key = packet["id"]
        check(not p.get(tasks.PREFIX + key), BAD)
        p.insert(peer, "out", packet)
        tasks.save(p, {
            "id": key, "project": str(p.root), "profile": p.code, "revision": p.doc["revision"],
            "epoch": p.grant_epoch(), "agent": to, "peer": peer, "text": text, "area": area,
            "source": cfg["branch"], "base": cfg["base"], "branch": "teamwork/" + key,
            "scope": "agent", "delivery": cfg.get("delivery", "manual"), "state": "pending",
            "files": names, "created": int(time.time()), "original": tasks.fingerprints(original),
            "request_digest": data.digest(encode(packet)), "directory": None,
        })
        return {"id": key, "to": to, "status": "queued"}


def validate(p, task):
    changes.require_exchange(p, task)
    packet = p.visible(p.read(task["id"]))
    check(packet["sender"] == p.code and packet["to"] == task["peer"]
          and task["request_digest"] == data.digest(encode(packet))
          and {f["name"] for f in parts(packet)} == set(task["files"]), STALE)
    if task["state"] == "review":
        reply = p.visible(p.read(task["answer"]))
        check(task["answer_digest"] == data.digest(encode(reply)), STALE)


def delivery(p, packet):
    task = tasks.record(p, packet["id"])
    check(task["state"] == "pending" and task["scope"] == "agent"
          and data.digest(encode(packet)) == task["request_digest"], STALE)
    tasks.basis(p, task)


def response(original, text, key):
    """Use Git to derive and verify the exact patch from the supplied file texts."""
    answer = synchronization.decode(text.encode())
    if set(answer) == {"patch"}:
        check(isinstance(answer["patch"], str), REPLY)
        return data.checked_patch(original, answer["patch"].encode(), key, agent=True)
    check(set(answer) == {"files"} and isinstance(answer["files"], dict)
          and answer["files"] and answer["files"].keys() <= original.keys(), REPLY)
    edited = dict(original)
    for name, body in answer["files"].items():
        check(isinstance(body, str) and body.strip(), REPLY)
        raw = data.file_content(name, body.encode(), key, syntax=True)
        edited[name] = original[name][0], raw
    patch = data.patch_for(original, edited, key)
    return data.apply_patch(original, patch, key), patch


def pending(p):
    return p.db.execute(
        "SELECT a.parent,a.id,a.peer FROM q a JOIN state s ON s.k='git-task/' || a.parent "
        "WHERE a.side='in' AND a.kind='answer' AND json_extract(CAST(s.v AS TEXT),'$.state')='pending' "
        "AND a.peer NOT IN (SELECT peer FROM quarantine) ORDER BY a.rowid"
    )


def integrate(p):
    """A model answer can create a proposal only. No checkout, network, tests or merge."""
    row = next((r for r in pending(p) if p.confirmed(r[2])), None)
    if not row:
        return
    key, answer, peer = row
    task = tasks.record(p, key)
    try:
        check(task["scope"] == "agent" and task["state"] == "pending" and task["peer"] == peer, STALE)
        original = tasks.inputs(p, task)
        reply = p.visible(p.read(answer))
        check(reply["kind"] == "answer" and reply["sender"] == peer and reply["to"] == p.code
              and reply["parent"] == key and not {"outcome", "file"}.intersection(reply), REPLY)
        updates, patch = response(original, reply["text"], p.key)
        tree = data.write_tree(p.root, updates, task["base"])
        result = data.oid(data.git(p.root, "commit-tree", tree, "-p", task["base"],
                                   "-m", "Teamwork " + key, date=task["created"]))
        tasks.inputs(p, task)
        tasks.create_branch(p.root, task["branch"], result,
                            verify={task["source"]: task.get("reference_base", task["base"])})
    except (ValueError, KeyError, TypeError, OSError):
        tasks.save(p, dict(task, state="blocked"))
        return "blocked"
    tasks.save(p, dict(task, state="review", origin="queue", result=result, answer=answer,
                       answer_digest=data.digest(encode(reply)), changes=tasks.fingerprints(updates),
                       patch_sha256=data.digest(patch)))
    return "committed"


def inspect(p, key):
    view = tasks.review(p, key)
    check(view.get("scope") == "agent" and view.get("state") == "review", STALE)
    return {"paths": sorted(view["changes"]), "base": view["base"], "commit": view["result"],
            "answer": view["answer"], "diff": view["diff"]}
