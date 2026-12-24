"""User-authorized, encrypted moves. No network transfer or silent permission grants."""

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path

import iroh

from . import permissions, vault
from .files import CODE, MSG_ID, check, read_file, safe_name
from .membership import unwrap, validate, wrap
from .native import check_database, private
from .privacy import secret_check

FORMAT = "teamwork-move-1"
MAX_BYTES = 2 * 1024 * 1024
REPLAY = "Этот перенос уже применён или отменён в этой установке"


def receipt(p, code, move_id):
    """Keep only an opaque one-use receipt across this installation's folders."""
    path = p.identity_folder(code) / "moves.sqlite"
    check_database(path)
    key = hashlib.sha256(move_id.encode("ascii")).digest()
    if path.exists():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            check(not db.execute("SELECT 1 FROM used WHERE digest=?", (key,)).fetchone(), REPLAY)
    return path, key


@contextmanager
def destination(p, profile, plan):
    """Reserve a new destination. Never clean an existing or committed profile."""
    code = plan["profile"]
    with p.profile_lock(code):
        receipt(p, code, plan["id"])
        path = p.state / "team.sqlite"
        check_database(path)
        check(p.db is None and not any(
            path.with_name(path.name + suffix).exists() for suffix in ("", "-journal", "-wal", "-shm")
        ), "Профиль уже существует")
        installed = vault.install_profile(p.config, profile)
        original = None
        try:
            with open(path, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) as stream:
                original = os.fstat(stream.fileno())
            yield installed
        except BaseException:
            # Only discard our empty, unpublished database after a failed import.
            if p.db:
                try:
                    empty = not p.db.execute("SELECT 1 FROM state LIMIT 1").fetchone()
                finally:
                    p.db.close()
                    p.db = None
            else:
                empty = not path.exists() or path.stat().st_size == 0
            check_database(path)
            ours = original is not None and path.exists() and os.path.samestat(original, path.stat())
            if (empty and private(p.config) and p.config.stat().st_nlink == 1
                    and json.loads(p.config.read_bytes()) == installed):
                if ours:
                    path.unlink()
                p.config.unlink()
                vault.access("delete_password", "project", installed["key_ref"])
            raise


@contextmanager
def consume_move(p, move_id):
    """Commit a receipt with the project state under the shared identity lock."""
    path, key = receipt(p, p.code, move_id)
    check(not p.db.in_transaction, "Завершите текущую операцию")
    p.db.execute("ATTACH DATABASE ? AS moves", (str(path),))
    try:
        # Multi-database atomic commit requires disk-backed rollback journals.
        for name in ("main", "moves"):
            mode = p.db.execute(f"PRAGMA {name}.journal_mode").fetchone()[0]
            check(mode in ("delete", "persist", "truncate"), "Нужен журнал отката SQLite")
        p.db.execute("CREATE TABLE IF NOT EXISTS moves.used(digest BLOB PRIMARY KEY)")
        with p.transaction():
            saved = p.db.execute("INSERT OR IGNORE INTO moves.used VALUES(?)", (key,))
            check(saved.rowcount == 1, REPLAY)
            yield
    finally:
        p.db.execute("DETACH DATABASE moves")


def read_archive(path):
    check(
        not path.is_symlink()
        and path.is_file()
        and 28 < path.stat().st_size <= MAX_BYTES,
        "Нужна зашифрованная копия до 2 МиБ",
    )
    with path.open("rb") as stream:
        blob = stream.read(MAX_BYTES + 1)
    check(28 < len(blob) <= MAX_BYTES, "Размер резервной копии")
    return blob


def digest(root, path):
    safe_name(path)
    try:
        text = read_file(root, path)
        secret_check(text)
        return hashlib.sha256(text.encode()).hexdigest()
    except (OSError, ValueError):
        return None


def export_plan(p, path):
    check(p.doc and p.code in p.team, "Сначала войдите в команду")
    check(not p.paused(), "Владелец приостановил обмен и выполнение задач")
    check(not any(p.conflict(key) for key in p.team),"Сначала согласуйте состав команды")
    path = Path(path)
    target = path.resolve()
    check(
        not path.is_symlink()
        and not target.exists()
        and target.parent.is_dir()
        and not target.is_relative_to(p.root)
        and not target.is_relative_to(p.state),
        "Укажите новый файл вне проекта и профиля",
    )
    pending = p.db.execute(
        "SELECT count(*) FROM q WHERE kind!='roster' AND (status IN ('queued','waiting','running') "
        "OR (kind='task' AND status IN ('received','delivered')))"
    ).fetchone()[0]
    check(not pending, "Завершите ожидающие задачи и отправки перед переносом")
    policy = p.policy
    paths = sorted(set(policy["files"]) | set(policy.get("file_peers", {})))
    return {
        "project": str(p.root),
        "destination": str(target),
        "epoch": p.grant_epoch(),
        "profile": p.code,
        "provider": p.provider,
        "contents": {
            "format": FORMAT,
            "roster": p.doc,
            "policy": policy,
            "accept_files": p.get("accept_files", False),
            "quarantine": sorted(k for k in p.team if p.isolated(k)),
            "digests": {path: digest(p.root, path) for path in paths},
            "attempts": p.recent_attempts(),
        },
    }


def export(p, path, password, approved):
    """Suspend before publishing the archive. Keep the original data for explicit recovery."""
    from .invites import ACTIVE

    with p.connection_lock():
        with p.db:
            p.db.execute("BEGIN IMMEDIATE")
            plan = export_plan(p, path)
            check(plan == approved, "Параметры переноса изменились")
            profile = {
                "account": p.profile["account"],
                "provider": p.provider,
                "secret": p.key.to_bytes().hex(),
            }
            move_id = secrets.token_hex(16)
            sealed = wrap(profile, dict(plan["contents"], id=move_id), password)
            check(len(sealed) <= MAX_BYTES, "Копия слишком большая")
            destination = Path(plan["destination"])
            invitation = p.get(ACTIVE)
            p.save(ACTIVE, None)
            p.save("moved", move_id)
            p.db.execute(
                "INSERT INTO audit(ts,event) VALUES(strftime('%s','now'),'export')"
            )
        published = False
        try:
            with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
                staged = Path(tmp) / "transfer"
                with open(
                    staged, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)
                ) as stream:
                    stream.write(sealed)
                    stream.flush()
                    os.fsync(stream.fileno())
                # Exclusive publication on the same volume. Never replace another file.
                os.link(staged, destination)
                published = True
        except BaseException:
            if not published:
                with p.db:
                    p.db.execute("BEGIN IMMEDIATE")
                    p.save("moved", None)
                    p.save(ACTIVE, invitation)
                    p.db.execute(
                        "INSERT INTO audit(ts,event) VALUES(strftime('%s','now'),'move_failed')"
                    )
            raise
        return move_id


def validate_grants(policy, keys, accept):
    check(
        isinstance(policy, dict)
        and set(policy)
        <= {
            "types",
            "directions",
            "daily",
            "repeats",
            "per_sender",
            "files",
            "file_peers",
            "accept_from",
            "auto",
            "fallback",
            "peers",
        }
        and type(accept) is bool,
        "Неверные разрешения",
    )
    check(
        isinstance(policy["types"], list)
        and set(policy["types"]) <= {"message", "task", "answer"},
        "Неверные типы сообщений",
    )
    for field in ("daily", "repeats", "per_sender"):
        value = policy.get(field)
        check(
            value is None or type(value) is int and 0 <= value <= 10000,
            "Неверный лимит",
        )
    if "directions" in policy:
        permissions.validate(policy["directions"], keys)
    peers = policy.get("peers")
    check(
        peers is None or isinstance(peers, list) and set(peers) <= keys,
        "Неверные контакты",
    )
    allowed = keys if peers is None else set(peers)
    check(
        isinstance(policy["files"], list)
        and isinstance(policy.get("file_peers", {}), dict)
        and not set(policy["files"]) & set(policy.get("file_peers", {})),
        "Неверные файлы",
    )
    check(not accept or not policy.get("accept_from"), "Конфликт приёма файлов")
    for group in (
        policy["auto"],
        policy.get("fallback", []),
        policy.get("accept_from") or [],
        *policy.get("file_peers", {}).values(),
    ):
        check(isinstance(group, list) and set(group) <= allowed, "Неверный получатель")
    for path in (*policy["files"], *policy.get("file_peers", {})):
        secret_check(safe_name(path))


def import_plan(p, profile, data):
    """No plaintext key, identity proof, absolute source path or message contents on screen."""
    check(
        set(data)
        == {
            "format",
            "id",
            "roster",
            "policy",
            "accept_files",
            "quarantine",
            "digests",
            "attempts",
        }
        and data["format"] == FORMAT
        and MSG_ID.fullmatch(data["id"]),
        "Неверный файл переноса",
    )
    roster = data["roster"]
    team = validate(roster, roster["owner"])
    code = (
        iroh.SecretKey.from_bytes(vault.profile_key(profile)).public().to_bytes().hex()
    )
    check(
        code in team and profile["provider"] == p.provider,
        "Другой профиль или провайдер",
    )
    others = set(team) - {code}
    receipt(p, code, data["id"])
    check(
        isinstance(data["quarantine"], list)
        and set(data["quarantine"]) <= others
        and len(set(data["quarantine"])) == len(data["quarantine"]),
        "Неверный карантин",
    )
    policy = data["policy"]
    validate_grants(policy, others, data["accept_files"])
    check(
        set(data["digests"])
        == set(policy["files"]) | set(policy.get("file_peers", {})),
        "Неверный список файлов",
    )
    disabled = sorted(
        path
        for path, expected in data["digests"].items()
        if not expected or expected != digest(p.root, path)
    )
    policy = dict(
        policy,
        files=[name for name in policy["files"] if name not in disabled],
        file_peers={
            name: group
            for name, group in policy.get("file_peers", {}).items()
            if name not in disabled
        },
    )
    attempts = data["attempts"]
    check(
        isinstance(attempts, list)
        and all(
            type(ts) is int
            and 0 < ts <= int(time.time()) + 300
            and CODE.fullmatch(peer)
            and CODE.fullmatch(fp)
            for ts, peer, fp in attempts
        ),
        "Неверная история лимитов",
    )
    return {
        "project": str(p.root),
        "profile": code,
        "provider": p.provider,
        "id": data["id"],
        "roster": roster,
        "quarantine": data["quarantine"],
        "policy": policy,
        "accept_files": data["accept_files"],
        "disabled": disabled,
        "attempts": attempts,
    }


async def inspect_archive(p, blob, password):
    check(
        not p.config.exists() and not (p.state / "team.sqlite").exists(),
        "Профиль уже существует",
    )
    check(28 < len(blob) <= MAX_BYTES, "Размер резервной копии")
    try:
        profile, data = unwrap(blob, password)
        check(
            set(profile) == {"account", "provider", "secret"}
            and profile["provider"] == p.provider,
            "Другой профиль",
        )
        check(
            hmac.compare_digest(
                profile["account"], await p.identity(vault.profile_key(profile))
            ),
            "Другой аккаунт",
        )
        return import_plan(p, profile, data)
    except (KeyError, TypeError, AttributeError, RecursionError) as exc:
        raise ValueError("Неверный файл переноса") from exc


def resume(p, expected):
    with p.profile_lock(p.code):
        check(isinstance(expected, str) and MSG_ID.fullmatch(expected)
              and p.get("moved") == expected, "Нет такого переноса")
        with consume_move(p, expected):
            check(p.get("moved") == expected, "Нет такого переноса")
            p.save("moved", None)
            event = p.db.execute(
                "INSERT INTO audit(ts,event) VALUES(strftime('%s','now'),'move_cancelled')"
            )
            # Reactivation must never revive a proposal made before export.
            p.save("execution_epoch", event.lastrowid)
            p.db.execute("DELETE FROM approvals")


def summary(plan):
    """Only public identifiers, policy and the count of recent model attempts."""
    visible = dict(plan)
    data = visible.pop("contents", visible)
    if data is not visible:
        visible.update(data)
    visible["attempts"] = len(visible["attempts"])
    visible.pop("digests", None)
    visible["roster"] = {
        key: value for key, value in visible["roster"].items() if key != "signature"
    }
    return json.dumps(visible, indent=2, ensure_ascii=False)


async def native_operation(agent, op, root, *, path=None, password=None, approved=None):
    """Deliberately independent of both MCP and the legacy HTTP control channel."""
    from .agents import DESKTOP_CLIENTS
    from .store import Project

    check(agent.provider not in DESKTOP_CLIENTS, "Профиль чата привязан к устройству")
    p = Project(root, agent=agent)
    try:
        if op == "import":
            blob = read_archive(path)
            if approved is None:
                return await inspect_archive(p, blob, password)
            await p.create(backup=blob, password=password, approved=approved)
            return p.code
        if op == "export":
            await p.verify()
            if approved is None:
                return export_plan(p, path)
            return export(p, path, password, approved)
        check(op == "resume", "Неизвестный режим")
        await p.verify(allow_moved=True)
        stamp = p.get("moved")
        check(
            isinstance(stamp, str) and MSG_ID.fullmatch(stamp), "Нет активного переноса"
        )
        current = {"id": stamp, "profile": p.code, "project": str(p.root)}
        if approved is None:
            return current
        check(current == approved, "Профиль изменён")
        resume(p, stamp)
        return p.code
    finally:
        if p.db:
            p.db.close()


def choose(window, mode, state):
    from tkinter import filedialog, messagebox, simpledialog

    from .language import tr

    values = {}
    if mode == "export":
        if not state or state["running"] or state.get("worker"):
            messagebox.showinfo(
                tr("Перенос профиля"),
                tr("Откройте проект и остановите связь."),
                parent=window,
            )
            return None
        values["root"] = state["project"]
        path = filedialog.asksaveasfilename(
            parent=window,
            defaultextension=".teamwork",
            title=tr("Новый файл вне папки проекта"),
        )
        if not path:
            return None
        values["path"] = Path(path)
    else:
        folder = filedialog.askdirectory(parent=window, mustexist=True)
        if not folder:
            return None
        values["root"] = folder
        if mode == "import":
            path = filedialog.askopenfilename(parent=window, title=tr("Файл переноса"))
            if not path:
                return None
            values["path"] = Path(path)
    if mode != "resume":

        def password(prompt):
            return simpledialog.askstring(
                tr("Перенос профиля"), tr(prompt), parent=window, show="*"
            )

        key = password("Пароль от 14 символов")
        if not key:
            return None
        if len(key) < 14 or (mode == "export" and key != password("Повторите пароль")):
            messagebox.showerror(
                tr("Перенос профиля"),
                tr("Проверьте длину и совпадение паролей."),
                parent=window,
            )
            return None
        values["password"] = key
    return values


def consent(mode, plan):
    from .language import tr

    if mode == "resume":
        return (
            tr(
                "Отключите другие копии и удалите неиспользованный архив до возврата профиля. Удалённые устройства не проверяются."
            )
            + "\n\n"
            + json.dumps(plan, ensure_ascii=False, indent=2)
        )
    if mode == "export":
        note = tr(
            "Зашифрованный файл содержит ключ профиля, состав, права, карантин и сведения о лимитах. Эта копия профиля будет приостановлена, ссылка приглашения отозвана. Файлы и сообщения остаются здесь."
        )
    else:
        note = tr(
            "Проверьте ключ и разрешения. Отсутствующие и изменённые файлы исключены. Импортируйте архив только один раз. Связь и автоматизация останутся выключены."
        )
    return note + "\n\n" + summary(plan)
