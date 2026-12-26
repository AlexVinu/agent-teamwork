"""Blender replies belong to one explicitly requested task and one authenticated pair."""

import asyncio
import hashlib
import json
import shutil
import sqlite3

from . import blender_git, blender_process, blender_spec, governance, permissions, project_roster
from .blender_git import INVALID, envelope
from .files import CODE, MSG_ID, check
from .language import tr
from .membership import encode

READY = b"blender-git-1-ready"
DONE = "Модель готова. Коммит Git содержит model.blend и model.glb."
RIGHTS = "Проверьте главу проекта, направления заданий и ответов и права на передачу модели"
FULL = "Недостаточно места в очереди моделей. Сохраните полученные файлы и освободите место"
CAPACITY = 64 * 1024 * 1024
NO_GIT = "Для обмена моделями установите Git на обоих устройствах"


def select(p, count, name, path):
    check(shutil.which("git"), NO_GIT)
    peer = p.resolve(name)
    check(count and p.provider == "codex" and project_roster.active(p.doc)
          and peer in governance.heads(p.doc) and peer != p.code and p.allowed(peer)
          and permissions.auto(p.policy, peer) and (p.policy.get("daily") or 0) > 0
          and permissions.allowed(p.policy, peer, "out", "file"), RIGHTS)
    return peer, blender_process.Program.select(path, p.root)


def inbox(p):
    """Keep local paths, encoded files and untrusted model metadata out of the GUI snapshot."""
    records = []
    for key, peer, parent, task, size, tip in p.db.execute(
        "SELECT a.id,a.peer,a.parent,t.data,m.size,m.tip FROM models m JOIN q a ON a.id=m.answer "
        "JOIN q t ON t.id=a.parent WHERE a.side='in' ORDER BY a.rowid DESC LIMIT 100"
    ):
        preview = p.preview(json.loads(task), 120)
        records.append(dict(id=key, parent=parent, peer=p.team.get(peer, {}).get("name", tr("Бывший участник")),
                            size=size, commit=tip, **preview))
    return records


def result(packet):
    return packet.get("kind") == "answer" and "blender" in packet


def authorize(p, packet, peer, side):
    check(project_roster.active(p.doc)
          and not ({"file", "trail", "source", "outcome", "group"} & packet.keys()), RIGHTS)
    if packet["kind"] == "task":
        check(packet["blender"] == blender_spec.REQUEST and packet["sender"] in governance.heads(p.doc), RIGHTS)
        returning = "in" if side == "out" else "out"
    else:
        check(result(packet) and packet["text"] == DONE and packet["to"] in governance.heads(p.doc)
              and p.read(packet["parent"]).get("blender") == blender_spec.REQUEST, INVALID)
        envelope(packet["blender"])
        returning = side
    check(permissions.allowed(p.policy, peer, returning, "file")
          and permissions.allowed(p.policy, peer, returning, "answer"), RIGHTS)
    if returning == "in":
        check(p.get("accept_files", False) or peer in (p.policy.get("accept_from") or []), RIGHTS)


def request(p, to, text, area=None):
    """An explicit recipient only. A plain task cannot start Blender."""
    check(shutil.which("git"), NO_GIT)
    with p.transaction():
        check(to and to != "*", RIGHTS)
        [(peer, packet)] = p.prepare_packets("task", text, to=to, area=area)
        packet["blender"] = blender_spec.REQUEST
        p.authorize(p.code, peer, packet)
        p.insert(peer, "out", packet)
        return dict(id=packet["id"], to=p.team[peer]["name"], status="queued")


def available(p, size):
    total = p.db.execute("SELECT coalesce(sum(size),0) FROM models").fetchone()[0]
    if total + size > CAPACITY:
        # A temporary capacity issue must not acknowledge or discard the sender's only copy.
        raise OSError(FULL)


def store(p, packet, bundle):
    from . import git_exchange

    check(p.db.in_transaction and result(packet) and isinstance(bundle, blender_git.Bundle)
          and bundle.task == packet["parent"] and packet["blender"] == bundle.metadata(), INVALID)
    info = packet["blender"]
    available(p, info["size"])
    p.db.execute("INSERT INTO models VALUES(?,?,?,?)", (packet["id"], info["commit"], info["size"], info["sha256"]))
    p.db.execute("INSERT INTO audit(ts,event,item,side,kind,attachment) "
                 "VALUES(strftime('%s','now'),'model_stored',?,?,'answer',1)",
                 (packet["id"], "out" if packet["sender"] == p.code else "in"))
    git_exchange.retain(p, "model", info, bundle.raw)


def reply(p, item, bundle):
    check(p.db.in_transaction and isinstance(bundle, blender_git.Bundle), INVALID)
    [(peer, packet)] = p.prepare_packets("answer", DONE, parent=item["id"])
    packet["blender"] = bundle.metadata()
    p.authorize(p.code, peer, packet)
    p.insert(peer, "out", packet)
    store(p, packet, bundle)
    return [dict(id=packet["id"], to=p.team[peer]["name"], status="queued")]


def contents(p, packet):
    from . import git_exchange

    row = p.db.execute("SELECT digest FROM models WHERE answer=?", (packet["id"],)).fetchone()
    check(row and result(packet) and row[0] == packet["blender"]["sha256"], "Модель недоступна или уже удалена")
    return git_exchange.load(p, "model", envelope(packet["blender"]))


def prune(p):
    """Retry cleanup after a crash. Never unlink a pending bundle or a different Git cache entry."""
    if p.db.in_transaction:
        return
    try:
        for path in p.state.glob("git-*.model.bundle"):
            from . import git_exchange, git_data

            digest = path.name[4:-len(".model.bundle")]
            if not CODE.fullmatch(digest) or path != git_exchange.cache(p, "model", digest):
                continue
            with p.transaction():
                if not p.db.execute("SELECT 1 FROM models WHERE digest=?", (digest,)).fetchone():
                    if (path.is_file() and not path.is_symlink() and path.stat().st_nlink == 1
                            and git_data.digest(git_data.read_packet(path, git_exchange.LIMITS["model"])) == digest):
                        path.unlink(missing_ok=True)
    except (OSError, sqlite3.Error, ValueError):
        # The receipt is already committed. A locked cache file can be retried on next open.
        pass


def incoming(p, key):
    check(isinstance(key, str) and MSG_ID.fullmatch(key), INVALID)
    row = p.db.execute("SELECT data FROM q WHERE side='in' AND kind='answer' AND (id=? OR parent=?)",
                       (key, key)).fetchone()
    check(row, "Результат ещё не получен")
    packet = p.visible(json.loads(row[0]))
    check(result(packet), INVALID)
    return packet


def export(p, key, destination, *, repository=False):
    """Only a local human selects a NEW directory. Never run or import the files."""
    from . import git_exchange, git_tasks

    with p.transaction(write=False):
        packet = incoming(p, key)
        raw = contents(p, packet)
        path = git_tasks.directory(p, destination)
    with git_exchange.new_copy(p, path) as folder:
        blender_git.checkout(folder, packet["parent"], packet["blender"], raw, repository=repository)
        with p.transaction(write=False):
            check(incoming(p, key) == packet and contents(p, packet) == raw, INVALID)
    return dict(id=packet["id"], **packet["blender"])


def discard(p, key):
    """Free inbox space locally. Keep the receipt even if the sender retries."""
    with p.transaction():
        check(isinstance(key, str) and MSG_ID.fullmatch(key), INVALID)
        row = p.db.execute("SELECT id FROM q WHERE side='in' AND kind='answer' AND (id=? OR parent=?)",
                           (key, key)).fetchone()
        check(row and p.db.execute("DELETE FROM models WHERE answer=?", row).rowcount, INVALID)
        p.db.execute("INSERT INTO audit(ts,event,item,side,kind,attachment) "
                     "VALUES(strftime('%s','now'),'model_discarded',?,'in','answer',1)", row)
    prune(p)


def intent(packet):
    return {"model": packet["id"], "project": packet["project"], "task": packet["parent"],
            "packet": hashlib.sha256(encode(packet)).hexdigest()}


def existing(p, packet):
    row = p.db.execute("SELECT data FROM q WHERE id=?", (packet["id"],)).fetchone()
    check(not row or row[0] == encode(packet), INVALID)
    return bool(row)


def preflight(p, peer, packet, agreement):
    with p.transaction(write=False):
        check(p.doc == agreement and p.confirmed(peer) and len(encode(packet)) <= 4096
              and isinstance(packet.get("parent"), str) and MSG_ID.fullmatch(packet["parent"])
              and isinstance(packet.get("id"), str) and MSG_ID.fullmatch(packet["id"]), INVALID)
        p.authorize(peer, p.code, packet)
        if not existing(p, packet):
            available(p, envelope(packet["blender"])["size"])


async def receive(link, conn, peer, packet, agreement):
    """Reuse the bounded binary stream protocol and durable receipt from Git delivery."""
    from . import git_stream

    p = link.p
    expected = envelope(packet["blender"])
    epoch = p.grant_epoch()

    def guard():
        check(link.network_peer(peer) and p.grant_epoch() == epoch and not p.paused()
              and not p.isolated(peer) and not p.conflict(peer), RIGHTS)

    def accept(header):
        check(encode(header) == encode(expected), INVALID)
        preflight(p, peer, packet, agreement)
        return existing(p, packet)

    async def persist(header, payload):
        bundle = await asyncio.to_thread(blender_git.verify, packet["parent"], packet["blender"], payload)
        await link.verify()
        guard()
        p.receive(peer, packet, expected=agreement, model=bundle)

    await git_stream.receive(conn, intent(packet), accept, persist, guard)


async def transmit(link, conn, peer, packet, agreement):
    from . import git_stream

    p = link.p
    with p.transaction(write=False):
        check(p.doc == agreement and result(packet) and p.confirmed(peer), RIGHTS)
        p.authorize(p.code, peer, packet)
        payload = contents(p, packet)
        epoch = p.grant_epoch()
    raw = encode(packet)

    def guard():
        check(link.network_peer(peer) and p.grant_epoch() == epoch
              and not p.paused() and not p.isolated(peer) and not p.conflict(peer)
              and p.db.execute("SELECT 1 FROM q WHERE id=? AND peer=? AND side='out' "
                               "AND status='queued' AND data=?", (packet["id"], peer, raw)).fetchone(), RIGHTS)

    await git_stream.send(conn, intent(packet), envelope(packet["blender"]), payload, guard)
