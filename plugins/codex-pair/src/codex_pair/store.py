"""Local project authority and transactional, recipient-specific inbox/outbox."""

import asyncio
import hashlib
import hmac
import json
import secrets
import sqlite3
import time
import unicodedata
from collections import Counter
from contextlib import ExitStack, contextmanager
from pathlib import Path

import iroh

from . import (
    account,
    blender_assets,
    governance,
    maintenance,
    permissions,
    project_leadership,
    project_profiles,
    project_removal,
    project_roster,
    quarantine,
    reassignment,
    roles,
    synchronization,
    vault,
)
from .files import MAX_FILE, MAX_WIRE, MSG_ID, check, project_dir, read_file, safe_name
from .jobs import validate as validate_jobs
from .language import tr
from .membership import LABEL, eligible, encode, sign, unwrap, validate, wrap
from .native import check_database, private, status_io, worker_lock
from .privacy import secret_check

STOP_REASONS = {
    "limit": "Execution stopped. Attempt limit reached.",
    "unavailable": "Execution stopped. No result available.",
}


def task_text(value):
    """Collapse superficial variations for repeat limits, never for transmission."""
    text = unicodedata.normalize("NFKC", value)
    return " ".join("".join(c for c in text if unicodedata.category(c) != "Cf").split())


def check_payload(packet, key=None):
    secret_check(packet["text"], key=key)
    if "file" in packet:
        from . import git_edits

        files = git_edits.parts(packet) if "related" in packet["file"] else [packet["file"]]
        for file in files:
            secret_check(file["name"], key=key)
            secret_check(file["content"], key=key)


class Project:
    def __init__(self, root, state=None, *, agent=None):
        self.root = Path(root).resolve(strict=True)
        self.agent = agent
        self.provider = agent.provider if agent else "codex"
        self.state = state or (
            agent.state(self.root) if agent else project_dir(self.root)
        )
        self.config = self.state / "profile.json"
        self.db = None
        self._verified_roster = None
        self._owner = None

    async def identity(self, secret):
        identify = self.agent.identity if self.agent else account.identity
        return await identify(secret)

    def identity_folder(self, code, *, create=False):
        base = self.agent.base if self.agent else self.state.parent
        leases = base / "connection-locks"
        folder = leases / hashlib.sha256(code.encode()).hexdigest()
        for path in (leases, folder):
            if create:
                path.mkdir(mode=0o700, exist_ok=True)
            if path.exists() or path.is_symlink():
                check(private(path) and path.is_dir(), "Небезопасный каталог блокировок")
        return folder

    def profile_lock(self, code):
        """Serialize connections, move imports and source recovery per identity."""
        folder = self.identity_folder(code, create=True)
        with ExitStack() as locks:
            try:
                locks.enter_context(worker_lock(folder))
                locks.enter_context(worker_lock(self.state))
            except OSError as exc:
                raise ValueError("Копия этого профиля уже работает. Сначала остановите связь") from exc
            return locks.pop_all()

    def connection_lock(self):
        with self.profile_lock(self.code) as locks:
            self.ensure_active()
            return locks.pop_all()

    def ensure_active(self):
        check(not self.get("moved"), "Профиль перенесён. Для отмены используйте возврат профиля")

    async def create(self, name=None, backup=None, password=None, *, approved=None, model=None,
                     project_title=None, visibility=None):
        project_mode = visibility is not None or project_title is not None
        check(not project_mode or (name and backup is None and model in (None, "managed")),
              "Для нового проекта нужны имя главы, название и режим контактов")
        check(
            self.root.is_dir()
            and self.root != Path.home().resolve()
            and self.root != self.root.parent,
            "Выберите папку проекта",
        )
        imported = None
        if backup is not None:
            check(not self.config.exists() and not (self.state / "team.sqlite").exists(), "Профиль уже существует")
            check(isinstance(backup, bytes) and 28 < len(backup) <= 2 * 1024 * 1024, "Размер резервной копии")
            profile, doc = unwrap(backup, password)
            check(isinstance(profile, dict) and "secret" in profile
                  and set(profile) <= {"provider", "account", "secret"}, "Неверная резервная копия")
            check(profile.get("provider", "codex") == self.provider, "Другой провайдер")
            check(
                hmac.compare_digest(
                    profile["account"],
                    await self.identity(vault.profile_key(profile)),
                ),
                "Другой аккаунт",
            )
            if isinstance(doc, dict) and doc.get("format") == "teamwork-move-1":
                from .transfer import consume_move, destination, import_plan
                imported = import_plan(self, profile, doc)
                check(imported == approved, "Проверьте права переноса заново")
                doc_for_move = doc
                doc = doc["roster"]
            else:
                check(approved is None, "Изменён формат копии")
            team = validate(doc, doc["owner"])
            code = iroh.SecretKey.from_bytes(vault.profile_key(profile)).public().to_bytes().hex()
            check(code in team, "Профиль не входит в состав")
        else:
            key = iroh.SecretKey.generate()
            profile = {
                "secret": key.to_bytes().hex(),
                "provider": self.provider,
                "account": await self.identity(key.to_bytes()),
            }
            doc = None
            if project_mode:
                doc = project_roster.start(key, name, project_title, visibility)
            elif name and model is not None:
                doc = governance.start(key,name,model)
            elif name:
                doc = sign(
                    key,
                    {
                        key.public().to_bytes().hex(): {
                            "name": name,
                            "role": "owner",
                            "areas": [],
                            "manager": None,
                        }
                    },
                    1,
                )
                validate(doc, doc["owner"])
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        check(
            private(self.state),
            "Нужна приватная папка",
        )
        with ExitStack() as locks:
            if imported:
                self.profile = locks.enter_context(destination(self, profile, imported))
            else:
                self.profile = vault.install_profile(self.config, profile)
            await self.verify()
            if imported:
                # Identity verification may have yielded while a file was changing.
                check(import_plan(self, profile, doc_for_move) == approved,
                      "Проверьте права переноса заново")
                locks.enter_context(consume_move(self, imported["id"]))
            if doc:
                self.adopt(doc, doc["owner"], imported=imported, restored=backup is not None)

    def backup(self, password):
        check(self.doc, "Сначала войдите в команду")
        check(not self.paused(), quarantine.PAUSED)
        payload = {
            "provider": self.provider, "account": self.profile["account"],
            "secret": self.key.to_bytes().hex(),
        }
        return wrap(payload, self.doc, password)

    async def verify(self, *, allow_moved=False):
        check(
            self.config.is_file() and not self.config.is_symlink(),
            "Сначала выполните init в папке проекта",
        )
        check(
            private(self.state) and private(self.config) and self.config.stat().st_nlink == 1,
            "Нужны права 700/600",
        )
        profile = json.loads(self.config.read_bytes())
        check(profile.get("provider", "codex") == self.provider, "Другой провайдер")
        raw = vault.profile_key(profile)
        check(
            hmac.compare_digest(await self.identity(raw), profile["account"]),
            "Сменился аккаунт Codex",
        )
        if "secret" in profile:
            profile = vault.install_profile(self.config, profile, migrate=True)
        if self.db:
            if not allow_moved:
                self.ensure_active()
            check(profile == self.profile and hmac.compare_digest(self.key.to_bytes(), raw), "Профиль изменён")
            return
        self.profile = profile
        self.key = iroh.SecretKey.from_bytes(raw)
        self.code = self.key.public().to_bytes().hex()
        check_database(self.state / "team.sqlite")
        self.db = sqlite3.connect(self.state / "team.sqlite", timeout=6)
        self.db.executescript("""
        PRAGMA secure_delete=ON;
        CREATE TABLE IF NOT EXISTS edits(id TEXT PRIMARY KEY,path TEXT,base TEXT,state TEXT,detail TEXT);
        CREATE TABLE IF NOT EXISTS results(id TEXT PRIMARY KEY, sha TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS state(k TEXT PRIMARY KEY, v BLOB);
        CREATE TABLE IF NOT EXISTS q(id TEXT PRIMARY KEY,peer TEXT,side TEXT,kind TEXT,status TEXT,data BLOB,parent TEXT UNIQUE);
        PRAGMA recursive_triggers=ON;
        CREATE TABLE IF NOT EXISTS dependencies(
            prerequisite TEXT, task TEXT, PRIMARY KEY(prerequisite,task)
        );
        CREATE INDEX IF NOT EXISTS by_task ON dependencies(task);
        CREATE TRIGGER IF NOT EXISTS advance_tasks AFTER UPDATE OF status ON q
        WHEN NEW.side='out' AND NEW.kind='task' AND NEW.status IN
            ('answered','rejected','cancelled','revoked','blocked')
        BEGIN
            UPDATE q SET status=CASE WHEN NEW.status='answered' THEN 'queued' ELSE 'blocked' END
            WHERE status='waiting' AND id IN (
                SELECT task FROM dependencies WHERE prerequisite=NEW.id
            ) AND (NEW.status!='answered' OR NOT EXISTS (
                SELECT 1 FROM dependencies d JOIN q p ON p.id=d.prerequisite
                WHERE d.task=q.id AND p.status!='answered'
            ));
        END;
        CREATE TABLE IF NOT EXISTS batches(batch TEXT,task TEXT UNIQUE,PRIMARY KEY(batch,task));
        CREATE TABLE IF NOT EXISTS approvals(
            id TEXT PRIMARY KEY, created INTEGER NOT NULL, op TEXT NOT NULL, data BLOB NOT NULL
        );
        CREATE TABLE IF NOT EXISTS provenance(
            item TEXT PRIMARY KEY, request TEXT NOT NULL, origins BLOB NOT NULL
        );
        CREATE INDEX IF NOT EXISTS provenance_by_request ON provenance(request);
        CREATE TABLE IF NOT EXISTS fallback(task TEXT PRIMARY KEY,original TEXT,active INTEGER);
        CREATE TABLE IF NOT EXISTS quarantine(peer TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS roster_sync(
            peer TEXT PRIMARY KEY,revision INTEGER,digest TEXT,state TEXT
        );
        CREATE TABLE IF NOT EXISTS auto_outbox(id TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS models(
            answer TEXT PRIMARY KEY, tip TEXT NOT NULL, size INTEGER NOT NULL, digest TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS release_model AFTER UPDATE OF status ON q
        WHEN OLD.side='out' AND OLD.kind='answer' AND OLD.status='queued' AND NEW.status!='queued'
        BEGIN
            DELETE FROM models WHERE answer=OLD.id;
        END;
        CREATE TRIGGER IF NOT EXISTS forget_completed_reply AFTER UPDATE OF status ON q
        WHEN OLD.status='queued' AND NEW.status!='queued' AND OLD.kind='answer'
        BEGIN
            DELETE FROM auto_outbox WHERE id=OLD.id;
        END;
        CREATE TABLE IF NOT EXISTS attempts(
            item TEXT PRIMARY KEY, ts INTEGER, fingerprint TEXT
        );
        CREATE INDEX IF NOT EXISTS recent_attempts ON attempts(ts);
        CREATE TABLE IF NOT EXISTS migrated_attempts(ts INTEGER, peer TEXT, fingerprint TEXT);
        CREATE VIEW IF NOT EXISTS all_attempts AS
            SELECT a.ts,q.peer,a.fingerprint FROM attempts a JOIN q ON a.item=q.id
            UNION ALL SELECT ts,peer,fingerprint FROM migrated_attempts;
        CREATE TABLE IF NOT EXISTS audit(
            seq INTEGER PRIMARY KEY, ts INTEGER, event TEXT, item TEXT,
            side TEXT, kind TEXT, attachment INTEGER
        );
        CREATE TRIGGER IF NOT EXISTS record_packet AFTER INSERT ON q
        BEGIN
            INSERT INTO audit VALUES(NULL,strftime('%s','now'),NEW.status,NEW.id,
                NEW.side,NEW.kind,json_type(CAST(NEW.data AS TEXT),'$.file') IS NOT NULL);
        END;
        CREATE TRIGGER IF NOT EXISTS record_status AFTER UPDATE OF status ON q
        WHEN NEW.status != OLD.status
        BEGIN
            INSERT INTO audit VALUES(NULL,strftime('%s','now'),NEW.status,NEW.id,
                NEW.side,NEW.kind,json_type(CAST(NEW.data AS TEXT),'$.file') IS NOT NULL);
        END;
        CREATE TRIGGER IF NOT EXISTS trim_audit AFTER INSERT ON audit
        BEGIN
            DELETE FROM audit WHERE seq <= NEW.seq - 10000;
        END;
        CREATE TRIGGER IF NOT EXISTS expire_proposals AFTER INSERT ON audit
        WHEN NEW.event IN ('policy','quarantine','resume','roster')
        BEGIN
            DELETE FROM approvals;
        END;
        CREATE TRIGGER IF NOT EXISTS track_execution_epoch AFTER INSERT ON audit
        WHEN NEW.event IN ('policy','quarantine','resume','roster')
        BEGIN
            INSERT OR REPLACE INTO state(k,v) VALUES('execution_epoch',CAST(NEW.seq AS TEXT));
        END;
        CREATE TRIGGER IF NOT EXISTS stop_edit AFTER UPDATE OF status ON q
        WHEN NEW.side='out' AND NEW.kind='task' AND NEW.status IN ('cancelled','revoked','rejected')
        BEGIN
            UPDATE edits SET state='cancelled',detail=NEW.status WHERE id=NEW.id AND state='pending';
        END;
        CREATE TRIGGER IF NOT EXISTS stop_git_assignment AFTER UPDATE OF status ON q
        WHEN NEW.side='out' AND NEW.kind='task' AND NEW.status IN ('cancelled','revoked','rejected','blocked')
        BEGIN
            UPDATE state SET v=CAST(json_set(CAST(v AS TEXT),'$.state','cancelled') AS BLOB)
            WHERE k='git-task/' || NEW.id AND json_extract(CAST(v AS TEXT),'$.scope')='agent'
                AND json_extract(CAST(v AS TEXT),'$.state')='pending';
        END;
        CREATE TRIGGER IF NOT EXISTS stop_delivery AFTER UPDATE OF state ON edits
        WHEN NEW.state IN ('cancelled','released')
        BEGIN
            UPDATE q SET status='cancelled' WHERE id=NEW.id AND side='out' AND status='queued';
        END;
        UPDATE q SET status='cancelled' WHERE side='out' AND status='queued'
            AND id IN (SELECT id FROM edits WHERE state IN ('cancelled','released'));
        UPDATE edits SET state='cancelled' WHERE state='pending'
            AND id IN (SELECT id FROM q WHERE status IN ('cancelled','revoked','rejected'));
        CREATE INDEX IF NOT EXISTS timeline ON q(kind);
        CREATE INDEX IF NOT EXISTS pending ON q(side,status,peer,kind);
        """)

        from .invites import migrate

        if not allow_moved:
            self.ensure_active()
        migrate(self)
        if not allow_moved:
            blender_assets.prune(self)

    def get(self, k, default=None):
        row = self.db.execute("SELECT v FROM state WHERE k=?", (k,)).fetchone()
        return json.loads(row[0]) if row else default

    def save(self, k, v):
        self.db.execute("INSERT OR REPLACE INTO state VALUES(?,?)", (k, encode(v)))

    @property
    def doc(self):
        self.ensure_active()
        row = self.db.execute("SELECT v FROM state WHERE k='roster'").fetchone()
        if not row:
            check(self._owner is None, "Состав команды отсутствует")
            return {}
        raw = row[0]
        doc = json.loads(raw)
        if raw != self._verified_roster:
            check(isinstance(doc, dict) and isinstance(doc.get("owner"), str),
                  "Некорректный состав команды")
            team = validate(doc, self._owner or doc["owner"])
            project_roster.require_view(doc, self.code)
            check(self.code in team, "Профиль отсутствует в составе")
            if self._verified_roster is not None:
                previous = json.loads(self._verified_roster)
                if doc != previous:
                    governance.linked(previous,doc)
                check(doc == previous or doc["revision"] > previous["revision"],
                      "Конфликт версий состава")
            self._owner = doc["owner"]
            self._verified_roster = raw
        return doc

    @property
    def team(self):
        return self.doc.get("members", {})

    @property
    def policy(self):
        return self.get(
            "policy", {"types": ["message", "task", "answer"], "files": [], "auto": []}
        )

    def resolve(self, name):
        for key, m in self.team.items():
            if m["name"] == name:
                return key
        raise ValueError("Участник не найден")

    def policy_state(self):
        return {
            "epoch": self.grant_epoch(),
            "public_id": self.code,
            "project": str(self.root),
            "revision": self.doc.get("revision"),
            "policy": self.policy,
            "accept_files": self.get("accept_files", False),
            "outbox_routes": dict(self.db.execute(
                "SELECT id,peer FROM q WHERE side='out' AND status IN ('queued','waiting') "
                "AND kind!='roster'"
            )),
            "outbox": [item for item, in self.db.execute(
                "SELECT id FROM q WHERE side='out' AND status IN ('queued','waiting') "
                "AND kind!='roster' ORDER BY rowid"
            )],
        }

    def grant_epoch(self):
        return self.get("execution_epoch",0)

    def configure(
        self,
        types,
        files,
        auto,
        accept_files=False,
        peers=None,
        fallback=(),
        *,
        shares=(),
        accept_from=(),
        revision=None,
        daily=None,
        repeats=None,
        per_sender=None,
        directions=None,
        expected=None,
    ):
        for value in (daily, repeats, per_sender):
            check(
                value is None or type(value) is int and 0 <= value <= 10000,
                "Лимит должен быть целым числом от 0 до 10000",
            )
        common = list(dict.fromkeys(files))
        restricted = {}
        for path, name in shares:
            check(path not in common, "Уберите персональный файл из общего списка")
            restricted.setdefault(path, []).append(name)
        files = common + list(restricted)
        check(set(types) <= {"message", "task", "answer"}, "Неверный тип")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            check(not self.get(project_removal.RECEIPT), project_removal.ENDED)
            if expected is not None:
                check(expected == self.policy_state(), "Права или очередь изменились. Обновите проект")
            check(
                set(fallback) <= set(peers) if peers is not None else True,
                "Резервный исполнитель должен быть разрешён",
            )
            check(
                revision is None or revision == self.doc.get("revision"),
                "Состав изменился. Обновите проект",
            )
            check(
                not (accept_files and accept_from),
                "Выберите общий или персональный приём",
            )

            def keys(names):
                check(
                    peers is None or set(names) <= set(peers),
                    "Разрешите контакт с выбранным участником",
                )
                return list(dict.fromkeys(self.resolve(n) for n in names))

            before = self.policy
            # A change made by an older UI or CLI must not erase local restrictions.
            scoped = {}
            if directions is not None or "directions" in before:
                scoped["directions"] = permissions.validate(
                    before["directions"] if directions is None else directions,
                    set(self.team) - {self.code},
                )
            for path in files:
                # A missing or newly sensitive file must never prevent revocation.
                if (path in before["files"] or path in restricted and
                    set(keys(restricted[path])) <= set(before.get("file_peers", {}).get(path, []))):
                    continue
                secret_check(path, key=self.key)
                secret_check(read_file(self.root, path), key=self.key)
            self.save("accept_files", bool(accept_files))
            self._apply_policy(
                {
                    **scoped,
                    "types": types,
                    "daily": daily,
                    "repeats": repeats,
                    "per_sender": per_sender,
                    "files": common,
                    "file_peers": {
                        path: keys(names) for path, names in restricted.items()
                    },
                    "accept_from": None if accept_files else keys(accept_from),
                    "auto": keys(auto),
                    "fallback": keys(fallback),
                    "peers": None
                    if peers is None
                    else [self.resolve(n) for n in peers],
                },
            )

    def _apply_policy(self, policy, *, peer=None, cancel=()):
        """Caller holds a write transaction and has validated the entire change."""
        check(self.db.in_transaction, "Сначала проверьте права")
        # A policy change expires pending approvals and the current automation epoch.
        self.db.execute("INSERT INTO audit(ts,event) VALUES(strftime('%s','now'),'policy')")
        self.db.execute("UPDATE fallback SET active=0 WHERE active=1 AND (? IS NULL OR original=?)",
                        (peer, peer))
        self.db.execute("UPDATE q SET status='interrupted' WHERE side='in' AND status='running'")
        self.save("policy", policy)
        project_profiles.cancel_delivery(self, peer)
        pending = "side='out' AND status IN ('queued','waiting') AND kind!='roster'"
        stop = "UPDATE q SET status='cancelled' WHERE " + pending
        if peer is None:
            self.db.execute(stop)
        else:
            # Only cancel roots. The dependency trigger blocks descendants,
            # including any later item assigned to this very same contact.
            self.db.executemany(stop + " AND peer=? AND id=?", [(peer, item) for item in cancel])
            check(not self.db.execute("SELECT 1 FROM q WHERE " + pending + " AND peer=?", (peer,)).fetchone(),
                  "Очередь изменилась")

    def adopt(self, doc, owner, *, invitation=None, imported=None, restored=False, publish=False):
        team = validate(doc, owner)
        project_roster.require_view(doc, self.code)
        check(self.code in team, "Вы не приглашены")
        with self.transaction():
            prev = self.doc
            check(not self.get(project_removal.RECEIPT), project_removal.ENDED)
            if invitation is not None:
                from .invites import ACTIVE, link
                check(self.code == owner and invitation == link(self), "Ссылка недействительна")
                self.save(ACTIVE, None)
            check(not prev or prev["owner"] == owner, "Другой проект")
            if prev == doc:
                return
            check(doc["revision"] > prev.get("revision", 0), "Устаревший состав")
            governance.linked(prev, doc)
            check(not governance.unresolved(self,doc),governance.CONFLICT)
            if governance.modern(doc):
                self.save("settings_forks",{})
                self.save("settings_variants",{})
                self.save("pending_settings",None)
            if not governance.modern(doc):
                roles.transition(prev.get("members",{}), team)
            for identity, member in team.items():
                roles.verify(member, identity == owner and not governance.modern(doc), key=self.key)
            check("suspended" not in prev or "suspended" in doc, "Отсутствует состояние карантина")
            previous_epoch = (self.grant_epoch() if project_roster.active(prev)
                              and self.code in governance.heads(prev) and not self.paused() else None)
            self.save("roster", doc)
            if project_roster.active(doc):
                project_removal.observe(self, prev, doc)
                project_leadership.observe(self, prev, doc)
                project_profiles.clear(self, adopted=True)
                self.save("project_invitation", None)
                self.save("project_application", None)
                self.save("project_join_receipt", None)
                self.save("project_variants", {})
            self.db.execute("UPDATE fallback SET active=0 WHERE active=1")
            policy = self.policy
            if restored:
                check(not prev, "Восстанавливать можно только в новый профиль")
                policy = {"types": [], "peers": [], "auto": [], "files": []}
                if imported is not None:
                    policy = imported["policy"]
                    self.save("accept_files", imported["accept_files"])
                    self.save("move_id", imported["id"])
                    self.db.executemany("INSERT INTO migrated_attempts VALUES(?,?,?)",
                                        imported["attempts"])
                    self.db.executemany("INSERT INTO quarantine VALUES(?)",
                                        [(key,) for key in imported["quarantine"]])
                    self.db.execute("INSERT INTO audit(ts,event) VALUES(strftime('%s','now'),'import')")
            quarantine.adopt(self, doc)
            retained = set(team) - governance.removed_since(prev,doc) if prev else set(team)
            if self.code not in retained:
                # Removal and routing changes invalidate the old identity's grants.
                retained.clear()
                self.save("accept_files",False)
                limits = ({key: policy[key] for key in ("types", "daily", "per_sender", "repeats") if key in policy}
                          if project_roster.active(doc) else {})
                policy={"types":[], "auto":[], "peers":[], "files":[], "directions":{}, **limits}
                self.save("git",{"mode":"off"})
                self.db.execute("UPDATE edits SET state='cancelled' WHERE state='pending'")
            synchronization.adopted(self, doc, retained)
            if governance.modern(doc) and "directions" not in policy:
                # The roster cannot authorize traffic with newly joined peers.
                policy["directions"] = {
                    k:list(permissions.CODES) for k in prev.get("members",{})
                    if k != self.code and k in retained
                }
            if "directions" in policy:
                mask = permissions.validate(policy["directions"], (set(team) | set(prev.get("members", {}))) - {self.code})
                policy["directions"] = {key: row for key, row in mask.items() if key in retained}
            policy["fallback"] = [k for k in policy.get("fallback", []) if k in retained]
            for path, recipients in policy.get("file_peers", {}).items():
                policy["file_peers"][path] = [k for k in recipients if k in retained]
            if policy.get("accept_from") is not None:
                policy["accept_from"] = [k for k in policy["accept_from"] if k in retained]
            policy["auto"] = [k for k in policy["auto"] if k in retained]
            if policy.get("peers") is not None:
                policy["peers"] = [k for k in policy["peers"] if k in retained]
            self.db.execute(
                "INSERT INTO audit(ts,event) VALUES(strftime('%s','now'),'roster')"
            )
            self.save("policy", policy)
            for (key,) in self.db.execute(
                "SELECT DISTINCT peer FROM q WHERE status IN ('queued','waiting','received','running','delivered')"
            ).fetchall():
                if key not in retained:
                    self.db.execute(
                        "UPDATE q SET status='revoked' WHERE peer=? AND status IN ('queued','waiting','received','running','delivered')",
                        (key,),
                    )
            self.db.execute("UPDATE q SET status='interrupted' WHERE side='in' AND status='running'")
            if previous_epoch is not None:
                from . import git_renew

                git_renew.observe(self, prev, doc, previous_epoch, retained)
            if governance.modern(doc):
                self.db.execute("DELETE FROM q WHERE kind='roster'")
            if (self.code == governance.author(doc) or publish and governance.modern(doc)) and not restored:
                self.db.execute("DELETE FROM q WHERE kind='roster'")
                check(
                    len(encode(doc)) + 256 <= MAX_WIRE, "Состав превышает размер пакета"
                )
                for target in team:
                    if target != self.code and (target not in doc.get("suspended",[]) or self.code in governance.heads(doc)):
                        self.insert(
                            target,
                            "out",
                            {"kind": "roster", "id": secrets.token_hex(16)},
                        )

    def edit(self, key, member):
        doc = self.doc
        check(not governance.modern(doc) and doc.get("owner") == self.code, "Только владелец меняет состав")
        members = doc["members"]
        if member is None:
            del members[key]
        else:
            members[key] = member
        self.adopt(self.signed_roster(members, doc["revision"]), self.code)

    def signed_roster(self, members, previous):
        doc = self.doc
        check(not governance.modern(doc) and self.code == doc.get("owner") and doc["revision"] == previous,
              "Проверьте состав команды")
        blocked = {k for (k,) in self.db.execute("SELECT peer FROM quarantine") if k in members}
        return sign(self.key, members, previous + 1,
                    suspended=blocked if blocked or "suspended" in doc else None)

    def paused(self):
        return bool(self.get(quarantine.HOLD) or self.get("withdrawn") or self.get("settings_forks")
                    or self.get(project_leadership.PENDING))

    def isolated(self, peer):
        return self.db.execute("SELECT 1 FROM quarantine WHERE peer=?", (peer,)).fetchone() is not None

    def quarantine(self, peer, enabled, revision):
        """Keep the worker stopped until the new policy is durable."""
        try:
            lock = worker_lock(self.state)
        except OSError as exc:
            raise ValueError("Сначала остановите внешний процесс связи") from exc
        with lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            doc = self.doc
            check(not governance.modern(doc) and doc.get("owner") == self.code, "Только владелец")
            check(revision == doc["revision"] and peer in self.team and peer != self.code,
                  "Проверьте состав команды")
            check(type(enabled) is bool and self.isolated(peer) != enabled,
                  "Обновите состояние карантина")
            blocked = {k for (k,) in self.db.execute("SELECT peer FROM quarantine") if k in self.team}
            if enabled:
                blocked.add(peer)
            else:
                blocked.remove(peer)
            self.adopt(sign(self.key, doc["members"], revision + 1, suspended=blocked), self.code)
            self.db.execute("INSERT INTO audit(ts,event,item) VALUES(?,?,?)",
                            (int(time.time()), "quarantine" if enabled else "resume",
                             hashlib.sha256(peer.encode()).hexdigest()[:16]))

    def conflict(self, peer):
        return self.db.execute("SELECT 1 FROM roster_sync WHERE peer=? AND state='conflict'",
                               (peer,)).fetchone() is not None

    def confirmed(self, peer):
        return synchronization.confirmed(self, peer, self.doc)

    def sync_status(self):
        doc = self.doc
        team = doc.get("members", {})
        return {
            key: {"state": state, "revision": version}
            for key, state, version in self.db.execute(
                "SELECT peer,state,revision FROM roster_sync"
            )
            if key in team and (state == "conflict" or state == "current" and synchronization.confirmed(self, key, doc))
        }

    def allowed(self, key):
        return (not self.paused() and not self.isolated(key) and not self.conflict(key)
                and permissions.any_exchange(self.policy, key))

    def authorize(self, sender, target, d):
        team = self.team
        check(
            sender in team and target in team and sender != target and self.code in (sender, target),
            "Неизвестный участник",
        )
        check(
            d["project"] == governance.project_id(self.doc)
            and d["to"] == target
            and d["sender"] == sender,
            "Неверный маршрут",
        )
        check(
            set(d)
            <= {
                "id",
                "sender",
                "to",
                "project",
                "kind",
                "text",
                "area",
                "file",
                "parent",
                "group",
                "trail",
                "source",
                "outcome",
                "blender",
            },
            "Лишние поля",
        )
        peer = target if sender == self.code else sender
        side = "out" if sender == self.code else "in"
        check(self.allowed(peer), "Обмен с участником запрещён")
        kind = d["kind"]
        if "outcome" in d:
            check(kind == "answer" and "file" not in d and isinstance(d["outcome"],str)
                  and d["outcome"] in STOP_REASONS and d.get("text") == STOP_REASONS[d["outcome"]],
                  "Неверное уведомление об остановке")
        check("group" not in d or (kind == "message" and d["group"] is True),
              "Неверная рассылка")
        check("area" not in d or (kind == "task" and isinstance(d["area"], str)
                                   and LABEL.fullmatch(d["area"])), "Неверная область")
        check(
            permissions.allowed(self.policy, peer, side, kind) and MSG_ID.fullmatch(d["id"]),
            "Тип или направление запрещены либо неверный ID",
        )
        check(
            isinstance(d["text"], str)
            and d["text"].strip()
            and len(d["text"]) <= 16000,
            "Текст от 1 до 16000 символов",
        )
        if "trail" in d or "source" in d:
            trail = d.get("trail")
            source = d.get("source")
            check(kind == "task" and isinstance(source, str) and MSG_ID.fullmatch(source)
                  and source != d["id"] and isinstance(trail, list) and 1 <= len(trail) <= 2
                  and all(isinstance(k, str) and k in team and self.allowed(k)
                          and permissions.allowed(self.policy, k, "in", "task") for k in trail)
                  and len({*trail, sender, target}) == len(trail) + 2,
                  "Недопустимая цепочка делегирования")
            if sender == self.code:
                check(trail == self.delegation_trail(source), "Изменился источник")
                check(all(project_roster.describes(self.doc, target, k) for k in trail),
                      "Адресат не должен получать ключи из цепочки делегирования")
        if side == "out" and project_roster.restricted(self.doc) and peer not in governance.heads(self.doc):
            wire = encode(d).lower()
            check(all(k.encode() not in wire for k in team.keys() - project_roster.contacts(self.doc, peer)),
                  "Адресату запрещено передавать открытый ключ другого участника")
        if kind == "task":
            check(eligible(team, sender, target, d.get("area")), "Назначение запрещено")
            if sender == self.code and "file" in d:
                # Authorization runs both before opening the file and just before delivery.
                from . import changes

                if d["text"].startswith(changes.PREFIX):
                    changes.require_exchange(self)
        if kind == "answer":
            row = self.db.execute(
                "SELECT peer,side,kind FROM q WHERE id=?", (d["parent"],)
            ).fetchone()
            expected = (
                (target, "in", "task")
                if sender == self.code
                else (sender, "out", "task")
            )
            check(row == expected, "Ответ адресован чужой задаче")
            original = self.read(d["parent"])
            check(original.get("kind") == "task", "Неверная исходная задача")
            self.visible(original)
            if target == self.code:
                state = self.db.execute(
                    "SELECT status FROM q WHERE id=?", (d["parent"],)
                ).fetchone()[0]
                if state in ("rejected","answered"):
                    stored = self.db.execute(
                        "SELECT data FROM q WHERE parent=? AND side='in'", (d["parent"],)
                    ).fetchone()
                    check(stored and stored[0] == encode(d), "Задача закрыта")
                else:
                    check(state in ("queued", "delivered"), "Задача закрыта")
        else:
            check("parent" not in d, "Лишняя ссылка")
        if "blender" in d:
            blender_assets.authorize(self, d, peer, side)
        if "file" in d:
            f = d["file"]
            from . import git_edits

            if "related" in f or d["text"].startswith(git_edits.PREFIX):
                return git_edits.authorize(self, d, peer, side)
            check(
                set(f) == {"name", "content"}
                and isinstance(f["content"], str)
                and len(f["content"].encode()) <= MAX_FILE,
                "Неверное вложение",
            )
            safe_name(f["name"])
            check(permissions.allowed(self.policy, peer, side, "file"), "Передача файла запрещена")
            check(
                self.file_allowed(target, f["name"])
                if sender == self.code
                else self.get("accept_files", False)
                or sender in (self.policy.get("accept_from") or []),
                "Передача файла запрещена",
            )

    def file_allowed(self, peer, path):
        policy = self.policy
        if not permissions.allowed(policy, peer, "out", "file"):
            return False
        recipients = policy.get("file_peers", {}).get(path)
        return path in policy["files"] if recipients is None else peer in recipients

    def insert(self, peer, side, d):
        data = encode(d)
        check(len(data) <= MAX_WIRE, "Пакет слишком велик")
        self.db.execute(
            "INSERT INTO q VALUES(?,?,?,?,?,?,?)",
            (
                d["id"],
                peer,
                side,
                d["kind"],
                "queued" if side == "out" else "received",
                data,
                d.get("parent"),
            ),
        )
        if "outcome" in d:
            if side == "in":
                self.db.execute("UPDATE q SET status='rejected' WHERE id=?", (d["parent"],))
        elif "parent" in d:
            self.db.execute("UPDATE q SET status='answered' WHERE id=?", (d["parent"],))

    def receive(self, peer, d, *, expected=None, model=None):
        check(isinstance(peer, str) and peer in self.team and peer != self.code
              and not self.isolated(peer), "Обмен запрещён")
        check(isinstance(d, dict) and isinstance(d.get("id"), str)
              and MSG_ID.fullmatch(d["id"]) and isinstance(d.get("kind"), str)
              and len(encode(d)) <= MAX_WIRE, "Неверный пакет")
        check((model is not None) == blender_assets.result(d), blender_assets.INVALID)
        if d["kind"] == "roster":
            if "profile" in d:
                with self.transaction():
                    check(expected == self.doc, "Состав изменился до получения")
                    project_profiles.receive(self, peer, d)
                return
            check(
                set(d) == {"kind", "id", "roster"} and isinstance(d["roster"], dict)
                and (peer == self.doc["owner"] or governance.modern(d["roster"])),
                "Только владелец",
            )
            with self.transaction():
                check(expected is None or self.doc == expected, "Состав изменился до получения")
                if project_roster.active(self.doc) and project_roster.for_peer(self.doc, peer) == d["roster"]:
                    return
                self.adopt(d["roster"], self.doc["owner"])
            return
        check(all(isinstance(d.get(field), str) for field in ("sender", "to", "project", "text"))
              and ("file" not in d or isinstance(d["file"], dict))
              and (d["kind"] != "answer" or isinstance(d.get("parent"), str)
                   and MSG_ID.fullmatch(d["parent"])), "Неверное сообщение")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            check(expected is None or self.doc == expected, "Состав изменился до получения")
            check(self.confirmed(peer), synchronization.UNCONFIRMED)
            self.authorize(peer, self.code, d)
            old = self.db.execute(
                "SELECT data FROM q WHERE id=?", (d["id"],)
            ).fetchone()
            if old:
                check(old[0] == encode(d), "Конфликт ID")
                return
            check(
                self.db.execute(
                    "SELECT count(*) FROM q WHERE side='in' AND peer=?", (peer,)
                ).fetchone()[0]
                < 2000,
                "Лимит входящих",
            )
            self.insert(peer, "in", d)
            if model is not None:
                blender_assets.store(self, d, model)

    def worker_status(self, *, include_delivery=False):
        try:
            info = json.loads(status_io((self.state / "status.json").read_bytes))
        except FileNotFoundError:
            return None
        now = time.time()
        if not 0 <= now - info["timestamp"] < 15:
            return None
        if not include_delivery:
            info.pop("delivery", None)
        epoch = self.grant_epoch()
        if info.get("auto") and info.get("auto_epoch") != epoch:
            info.update(auto=False, generating=False, remaining=0, reports=0,
                        model_error="stopped" if self.get("auto_stop") == epoch else "policy")
        team = self.team
        if not info.get("auto") or info.get("blender_from") not in team:
            info.pop("blender_from", None)
        info["contacts"] = {
            k: v
            for k, v in info.get("contacts", {}).items()
            if k in team and self.allowed(k) and 0 <= now - v["timestamp"] < 150
        }
        return info

    def choose(self, area, pool=None, *, file=None):
        check(not self.paused(), quarantine.PAUSED)
        team = self.team
        policy = self.policy
        candidates = [
            k
            for k in team
            if (pool is None or k in pool)
            and permissions.allowed(policy, k, "out", "task")
            and (not file or self.file_allowed(k, file))
            and not self.isolated(k)
            and not self.conflict(k)
            and eligible(team, self.code, k, area)
        ]
        check(candidates, "Нет доступного исполнителя в этой области")
        loads = dict(
            self.db.execute(
                "SELECT peer,count(*) FROM q WHERE side='out' AND kind='task' AND status IN ('queued','waiting','delivered') GROUP BY peer"
            )
        )
        contacts = (self.worker_status() or {}).get("contacts", {})
        return min(
            candidates,
            key=lambda k: (
                k not in contacts,
                not (contacts.get(k, {}).get("slot") is True and not loads.get(k)),
                not bool(team[k]["areas"]),
                loads.get(k, 0),
                k,
            ),
        )

    def delegation_trail(self, source):
        """Only an open inbound task can be the parent of a delegated text job."""
        check(isinstance(source,str) and MSG_ID.fullmatch(source),"Неверный ID источника")
        row = self.db.execute(
            "SELECT data,peer FROM q WHERE id=? AND side='in' AND kind='task' AND status='received'",
            (source,),
        ).fetchone()
        check(row, "Нужно открытое входящее задание")
        job = json.loads(row[0])
        check("blender" not in job, "Запрос модели закреплён за исполнителем")
        trail = job.get("trail", [])
        check(isinstance(trail,list) and len(trail) < 2, "Достигнут предел делегирования")
        check(job["sender"] == row[1] and job["to"] == self.code, "Изменился источник")
        self.visible(job)
        return [*trail, row[1]]

    def prepare_packets(self, kind, text, to=None, area=None, file=None, parent=None, source=None):
        secret_check(text, key=self.key)
        team = self.team
        trail = None
        if source is not None:
            check(kind == "task" and not file, "Повторное делегирование только текстом")
            trail = self.delegation_trail(source)
            # At most eight children and four grandchildren per child (40 in total).
            limit = 8 if len(trail) == 1 else 4
            previous = self.db.execute(
                "SELECT json_extract(CAST(data AS TEXT),'$.text') FROM q "
                "WHERE side='out' AND kind='task' AND json_extract(CAST(data AS TEXT),'$.source')=? "
                "LIMIT ?", (source,limit)
            ).fetchall()
            check(len(previous)<limit,"Достигнут лимит подзадач")
            normalized = task_text(text)
            check(normalized and all(task_text(old) != normalized for old, in previous),
                  "Поручение уже выдано")
        if parent:
            check(kind == "answer", "Нужен ответ")
            targets = [self.read(parent)["sender"]]
        elif to == "*":
            check(kind == "message", "Групповая рассылка только для сообщений")
            targets = [k for k in team if k != self.code and self.allowed(k)
                       and permissions.allowed(self.policy, k, "out", "message")]
        elif not to and kind == "task":
            pool = self.policy.get("file_peers", {}).get(file) if file else None
            if trail:
                pool = set(team).difference(trail)
            targets = [self.choose(area, pool, file=file)]
        else:
            targets = [self.resolve(to)]
        check(targets, "Нет адресатов")
        # Check the whole recipient set before opening any attachment.
        packets = []
        if file:
            secret_check(file, key=self.key)
        for key in targets:
            d = {
                "id": secrets.token_hex(16),
                "kind": kind,
                "text": text,
                "sender": self.code,
                "to": key,
                "project": governance.project_id(self.doc),
            }
            if trail:
                d.update(trail=trail, source=source)
            if area:
                d["area"] = area
            if parent:
                d["parent"] = parent
            if file:
                d["file"] = {"name": file, "content": ""}
            if to == "*":
                d["group"] = True
            self.authorize(self.code, key, d)
            packets.append((key, d))
        if file:
            content = read_file(self.root, file)
            secret_check(content, key=self.key)
            for key, d in packets:
                d["file"]["content"] = content
                self.authorize(self.code, key, d)
        return packets

    def dispatch_plan(self, packets):
        first = packets[0][1]
        return {
            "project": str(self.root),
            "profile": self.code,
            "revision": self.doc["revision"],
            "targets": {key: self.team[key]["name"] for key, _ in packets},
            "content": {k: v for k, v in first.items() if k not in ("id", "to", "sender")},
            "reference": self.get("git", {}) if "file" in first else None,
        }

    def enqueue(self, kind, text, to=None, area=None, file=None, parent=None, source=None):
        packets = self.prepare_packets(kind, text, to, area, file, parent, source)
        team = self.team
        result = []
        for key, d in packets:
            self.insert(key, "out", d)
            if (
                kind == "task"
                and not to
                and not file
                and not source
                and self.policy.get("fallback")
            ):
                self.db.execute("INSERT INTO fallback VALUES(?,?,1)", (d["id"], key))
            result.append({"id": d["id"], "to": team[key]["name"], "status": "queued"})
        return result

    def prepare_delivery(self, peer, item, *, expected=None):
        """Freeze destination durably before any application bytes can leave."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                "SELECT data FROM q WHERE id=? AND status='queued' AND peer=? AND side='out'",
                (item, peer),
            ).fetchone()
            if not row or self.paused() or self.isolated(peer) or self.conflict(peer):
                return None
            check(expected is None or self.doc == expected, "Состав изменился до отправки")
            try:
                data = synchronization.decode(row[0])
                check(data["id"] == item, "Изменился идентификатор пакета")
                if data["kind"] == "roster":
                    if "profile" in data:
                        if not self.confirmed(peer):
                            return None
                        return project_profiles.wire(self, peer, data)
                    check(set(data) == {"kind", "id"}, "Лишние поля состава")
                    return encode(dict(data, roster=project_roster.for_peer(self.doc, peer)))
                if not self.confirmed(peer):
                    return None
                self.authorize(self.code, peer, data)
                if "file" in data and self.db.execute(
                    "SELECT 1 FROM fallback WHERE task=? AND original!=?", (item, peer)
                ).fetchone():
                    reassignment.git_files(self, data, peer)
                if "related" in data.get("file", {}):
                    from . import git_edits

                    git_edits.delivery(self, data)
                # Recheck packets persisted before an upgrade or a filter change.
                check_payload(data, self.key)
            except (ValueError, KeyError, TypeError):
                self.db.execute("UPDATE q SET status='cancelled' WHERE id=?", (item,))
                return None
            self.db.execute("UPDATE fallback SET active=0 WHERE task=?", (item,))
            return row[0]

    def reroute(self, peer, contacts):
        """Move only untouched automatic text jobs, at most once per job."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            pool = set(self.policy.get("fallback", [])).intersection(contacts) - {peer}
            if not pool or self.paused() or self.isolated(peer):
                return 0
            rows = self.db.execute(
                """
                SELECT q.id,q.data FROM q JOIN fallback f ON q.id=f.task
                WHERE q.status='queued' AND q.side='out' AND q.kind='task'
                AND q.peer=? AND f.original=q.peer AND f.active=1
                ORDER BY q.rowid LIMIT 50
            """,
                (peer,),
            ).fetchall()
            moved = 0
            for key, raw in rows:
                task = json.loads(raw)
                if {"file", "source", "trail", "blender"}.intersection(task) or reassignment.pinned(self, key):
                    continue
                try:
                    self.visible(task)
                    dest = self.choose(task.get("area"), pool)
                    task["to"] = dest
                    self.authorize(self.code, dest, task)
                except ValueError:
                    continue
                reassignment.change_recipient(self, task, peer)
                moved += 1
            return moved

    @contextmanager
    def transaction(self, *, write=True):
        """Nested readers share one snapshot. Only writers need an immediate reservation."""
        if self.db.in_transaction:
            yield
            return
        prior = self._owner, self._verified_roster
        try:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield
        except BaseException:
            self._owner, self._verified_roster = prior
            raise

    def send(self, *args, **kw):
        with self.transaction():
            return self.enqueue(*args, **kw)

    def distribute(self, jobs, *, max_per_agent=None):
        jobs = validate_jobs(jobs)
        with self.transaction():
            result = []
            reviews = {}
            # Keep capacity for explicit recipients even when their tasks come last.
            assigned = Counter(job["to"] for job in jobs if "to" in job)
            reviewers = {}
            for job in jobs:
                if "review_of" in job and "to" in job:
                    reviewers.setdefault(job["review_of"], set()).add(self.resolve(job["to"]))
            if max_per_agent is not None:
                check(type(max_per_agent) is int and 1 <= max_per_agent <= 50
                      and all(n <= max_per_agent for n in assigned.values()),
                      "Превышен лимит заданий на исполнителя")
            for job in jobs:
                args = job
                after = args.pop("after", [])
                automatic = "to" not in args
                excluded = reviewers.get(len(result) + 1, set())
                if "review_of" in args:
                    n = args.pop("review_of")
                    author = result[n - 1]
                    author_key = self.resolve(author["to"])
                    excluded.add(author_key)
                    check(automatic or self.resolve(args["to"]) != author_key,
                          "Проверяющий должен отличаться от исполнителя")
                    # An automatic fallback must never turn review into self-review.
                    self.db.execute("UPDATE fallback SET active=0 WHERE task=?", (author["id"],))
                    if n not in after:
                        after = [*after, n]
                    reviews[str(len(result))] = n
                if automatic and max_per_agent is not None:
                    excluded.update(key for key, member in self.team.items()
                                    if assigned[member["name"]] >= max_per_agent)
                if automatic and excluded:
                    if args.get("source"):
                        excluded.update(self.delegation_trail(args["source"]))
                    key = self.choose(args.get("area"), set(self.team) - excluded, file=args.get("file"))
                    args["to"] = self.team[key]["name"]
                part, = self.enqueue("task", **args)
                if automatic and max_per_agent is not None:
                    assigned[part["to"]] += 1
                    self.db.execute("UPDATE fallback SET active=0 WHERE task=?", (part["id"],))
                if str(len(result)) in reviews:
                    part["review_of"] = reviews[str(len(result))]
                if after:
                    self.db.executemany(
                        "INSERT INTO dependencies VALUES(?,?)",
                        [(result[n - 1]["id"], part["id"]) for n in after],
                    )
                    self.db.execute(
                        "UPDATE q SET status='waiting' WHERE id=?", (part["id"],)
                    )
                    part.update(status="waiting", after=after)
                result.append(part)
            batch = result[0]["id"]
            if reviews:
                self.save("reviews:" + batch, reviews)
            self.db.executemany(
                "INSERT INTO batches VALUES(?,?)",
                [(batch, item["id"]) for item in result],
            )
            return [dict(item, batch=batch) for item in result]

    def progress(self, batch=None):
        """Keep group metadata local. Fetch full content separately by ID."""
        if batch is None:
            rows = self.db.execute("""
                WITH recent AS (SELECT batch FROM batches WHERE batch=task ORDER BY rowid DESC LIMIT 10)
                SELECT b.batch,count(*),sum(q.status='answered')
                FROM batches b JOIN q ON q.id=b.task
                WHERE b.batch IN (SELECT batch FROM recent)
                GROUP BY b.batch ORDER BY max(b.rowid) DESC LIMIT 10
            """)
            return [
                {"batch": key, "total": total, "answered": done}
                for key, total, done in rows
            ]
        check(
            isinstance(batch, str) and MSG_ID.fullmatch(batch), "Неверный номер группы"
        )
        team = self.team
        rows = self.db.execute(
            """
            SELECT q.id,q.peer,q.status,a.id,f.original FROM batches b
            JOIN q ON b.task=q.id LEFT JOIN q a ON a.parent=q.id
            LEFT JOIN fallback f ON f.task=q.id
            WHERE b.batch=? ORDER BY b.rowid
        """,
            (batch,),
        )
        parts = [
            {
                "id": key,
                "to": team.get(peer, {}).get("name", tr("Бывший участник")),
                "status": state,
                "answer": answer,
                "reassigned": bool(original and original != peer),
            }
            for key, peer, state, answer, original in rows
        ]
        check(parts, "Группа заданий не найдена")
        for part in parts:
            if part["status"] == "rejected" and part["answer"]:
                part["answer"] = None
                reason = self.stop_reason(part["id"])
                if reason:
                    part["reason"] = reason
        for index, n in self.get("reviews:" + batch, {}).items():
            parts[int(index)]["review_of"] = n
        numbers = {part["id"]: i for i, part in enumerate(parts, 1)}
        for key, prev in self.db.execute(
            "SELECT d.task,d.prerequisite FROM dependencies d "
            "JOIN batches b ON d.task=b.task WHERE b.batch=? ORDER BY d.rowid", (batch,)
        ):
            parts[numbers[key] - 1].setdefault("after", []).append(numbers[prev])
        return parts

    async def collect(self, batch, seconds=30):
        """One timeout for the whole group. Never retransmit or invoke a model."""
        check(type(seconds) is int and 0 <= seconds <= 90, "Тайм-аут 0–90")
        check(
            isinstance(batch, str) and MSG_ID.fullmatch(batch), "Неверный номер группы"
        )
        deadline = time.monotonic() + seconds
        waited = False
        while True:
            maintenance.ready()
            parts = self.progress(batch)
            pending = sum(item["status"] in ("queued", "waiting", "delivered") for item in parts)
            left = deadline - time.monotonic()
            if not pending or left <= 0:
                break
            waited = True
            await asyncio.sleep(min(0.5, left))
        if waited:
            await self.verify()
        answered = sum(bool(item["answer"]) for item in parts)
        failed = len(parts) - answered - pending
        limit = 12000 // max(answered, 1)
        for part in parts:
            if part["answer"]:
                reply = self.read(part["answer"])
                part.update(self.preview(reply, limit))
                part["truncated"] = len(reply["text"]) > limit
                part["attachment"] = "file" in reply
        return {
            "batch": batch,
            "status": "pending" if pending else "partial" if failed else "complete",
            "answered": answered,
            "pending": pending,
            "failed": failed,
            "parts": parts,
        }

    def visible(self, packet):
        self.authorize(packet["sender"], packet["to"], packet)
        if packet["to"] == self.code and packet["kind"] in ("task", "answer"):
            check(self.confirmed(packet["sender"]), synchronization.UNCONFIRMED)
        check_payload(packet, self.key)
        return packet

    def preview(self, packet, limit):
        try:
            self.visible(packet)
        except (ValueError, KeyError, TypeError):
            return {"text": "[Содержимое скрыто]", "redacted": True}
        return {"text": packet["text"][:limit]}

    def read(self, key):
        row = self.db.execute(
            "SELECT data FROM q WHERE id=? AND kind!='roster'", (key,)
        ).fetchone()
        check(row, "Нет записи")
        return json.loads(row[0])

    def audit(self, limit=100):
        check(type(limit) is int and 1 <= limit <= 1000, "Лимит 1–1000")
        fields = ("sequence", "timestamp", "event", "id", "side", "kind", "attachment")
        return [
            dict(zip(fields, row, strict=True))
            for row in self.db.execute(
                "SELECT * FROM audit ORDER BY seq DESC LIMIT ?", (limit,)
            )
        ]

    def current_tasks(self):
        """Show one recent active title per permitted peer, preferring running work."""
        rows = self.db.execute("""
            SELECT peer,data FROM q WHERE rowid IN (
                SELECT seq FROM (
                    SELECT rowid AS seq, row_number() OVER (
                        PARTITION BY peer ORDER BY status='running' DESC, rowid DESC
                    ) AS priority
                    FROM q WHERE kind='task'
                        AND status IN ('queued','waiting','received','running','delivered')
                ) WHERE priority=1
            )
        """)
        titles = {}
        for peer, data in rows:
            item = json.loads(data)
            try:
                self.visible(item)
            except ValueError:
                titles[peer] = "Скрыто"
            else:
                titles[peer] = " ".join(item["text"].split())[:100]
        return titles

    def timeline(self, kind):
        """Independent panel views. Never include private messages in group chat."""
        check(kind in ("task", "message"), "Неизвестный раздел")
        team = self.team
        query = """
            SELECT id,peer,side,status,data
            FROM q WHERE kind=?
        """
        if kind == "message":
            query += " AND json_type(CAST(data AS TEXT),'$.group')='true'"
        rows = [
            {
                "id": item,
                "peer": team.get(peer, {}).get("name", tr("Бывший участник")),
                "side": side,
                "status": status,
                **self.preview(json.loads(data), 500),
            }
            for item, peer, side, status, data in self.db.execute(
                query + " ORDER BY rowid DESC LIMIT 100", (kind,)
            )
        ]
        if kind == "task":
            for entry in rows:
                if entry["status"] != "rejected" or entry.get("redacted"):
                    continue
                reason = self.stop_reason(entry["id"])
                if reason:
                    entry["reason"] = reason
        return rows

    def stop_reason(self,task):
        response = self.db.execute(
            "SELECT data FROM q WHERE parent=? AND side='in'", (task,)
        ).fetchone()
        if response:
            try:
                return self.visible(json.loads(response[0])).get("outcome")
            except ValueError:
                return None
        return None

    def history(self):
        return [
            {
                "id": i,
                "peer": self.team.get(peer, {}).get("name", tr("Бывший участник")),
                "side": s,
                "kind": k,
                "status": t,
                **self.preview(json.loads(d), 250),
                "reassigned": bool(original and original != peer),
            }
            for i, peer, s, k, t, d, original in self.db.execute(
                "SELECT q.*,f.original FROM (SELECT id,peer,side,kind,status,data FROM q WHERE kind!='roster' ORDER BY rowid DESC LIMIT 25) q LEFT JOIN fallback f ON f.task=q.id"
            )
        ]

    def recent_attempts(self):
        return [list(row) for row in self.db.execute(
            "SELECT ts,peer,fingerprint FROM all_attempts WHERE ts>? ORDER BY ts,peer,fingerprint",
            (int(time.time()) - 86400,),
        )]

    def stop_auto(self):
        """End this launch across app processes, without stopping manual delivery."""
        with self.transaction():
            event = self.db.execute(
                "INSERT INTO audit(ts,event) VALUES(strftime('%s','now'),'auto_stop')"
            )
            self.save("execution_epoch", event.lastrowid)
            self.save("auto_stop", event.lastrowid)
            self.db.execute(
                "UPDATE q SET status='interrupted' WHERE side='in' AND kind='task' AND "
                "(status='running' OR (status='answered' AND id IN "
                "(SELECT parent FROM q JOIN auto_outbox ON q.id=auto_outbox.id "
                "WHERE side='out' AND status='queued')))"
            )
            # Completed deliveries cannot be recalled. Do not touch manual replies,
            # even to tasks on which a previous automatic attempt failed. Free the
            # unique response slot for a human. The packet keeps its original
            # parent for history, and the receiving peer also enforces uniqueness.
            self.db.execute(
                "UPDATE q SET status='cancelled',parent=NULL WHERE side='out' AND kind='answer' "
                "AND status='queued' AND id IN (SELECT id FROM auto_outbox)"
            )
        blender_assets.prune(self)

    def auto_usage(self):
        """Count attempts across restarts without exposing task content."""
        counts = dict(self.db.execute(
            "SELECT peer,count(*) FROM all_attempts WHERE ts>? GROUP BY peer",
            (int(time.time()) - 86400,),
        ))
        team = self.team
        return {
            "used": sum(counts.values()),
            "by_sender": {team[key]["name"]: n for key, n in counts.items() if key in team},
        }

    def claim_task(self, item, *, exhausted=False, epoch=None):
        """Reserve an attempt atomically. A restart cannot replenish the budget."""
        now = int(time.time())
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if epoch is not None and epoch != self.grant_epoch():
                return False
            policy = self.policy
            if "trail" in item or "source" in item:
                return False
            if not permissions.auto(policy, item["sender"]) or not self.confirmed(item["sender"]):
                return False
            try:
                self.authorize(item["sender"], self.code, item)
            except ValueError:
                return False
            try:
                check_payload(item, self.key)
            except ValueError:
                # A peer may run a different client. Never submit the suspect
                # packet to the provider or charge an automatic attempt.
                self.db.execute(
                    "UPDATE q SET status='sensitive' WHERE id=? AND side='in' "
                    "AND kind='task' AND status='received' AND data=?",
                    (item["id"], encode(item)),
                )
                return False
            fields = {key: item.get(key) for key in ("sender", "text", "area", "file")}
            legacy = hashlib.sha256(encode(fields)).hexdigest()
            fields["text"] = task_text(item["text"])
            fingerprint = hashlib.sha256(encode(fields)).hexdigest()
            self.db.execute("DELETE FROM attempts WHERE ts<=?", (now - 86400,))
            self.db.execute("DELETE FROM migrated_attempts WHERE ts<=?", (now - 86400,))
            total, same, sender_count = self.db.execute(
                "SELECT count(*),count(CASE WHEN fingerprint IN (?,?) THEN 1 END),"
                "count(CASE WHEN peer=? THEN 1 END) FROM all_attempts",
                (fingerprint, legacy, item["sender"]),
            ).fetchone()
            status = "running"
            if exhausted or (policy.get("daily") is not None and total >= policy["daily"]):
                status = "budget"
            elif policy.get("per_sender") is not None and sender_count >= policy["per_sender"]:
                status = "sender_budget"
            elif policy.get("repeats") is not None and same >= policy["repeats"]:
                status = "duplicate"
            updated = self.db.execute(
                "UPDATE q SET status=? WHERE id=? AND side='in' AND kind='task' "
                "AND status='received' AND data=?",
                (status, item["id"], encode(item)),
            )
            if not updated.rowcount or status != "running":
                return False
            self.db.execute(
                "INSERT INTO attempts VALUES(?,?,?)", (item["id"], now, fingerprint)
            )
            return True

    def report_stop(self,item,epoch):
        """Return one fixed outcome to the original sender, never a provider error."""
        with self.transaction():
            peer = item["sender"]
            if (epoch != self.grant_epoch() or not permissions.auto(self.policy, peer)
                    or "trail" in item):
                return False
            row = self.db.execute(
                "SELECT status FROM q WHERE id=? AND side='in' AND kind='task' AND data=? "
                "AND NOT EXISTS(SELECT 1 FROM q WHERE parent=?)",
                (item["id"],encode(item),item["id"]),
            ).fetchone()
            if not row or row[0] not in ("budget","sender_budget","duplicate","memory","failed"):
                return False
            reason = "unavailable" if row[0] in ("memory","failed") else "limit"
            self.visible(item)
            [(target, packet)] = self.prepare_packets("answer", STOP_REASONS[reason], parent=item["id"])
            packet["outcome"] = reason
            self.authorize(self.code, target, packet)
            self.insert(target, "out", packet)
            self.db.execute("INSERT INTO auto_outbox VALUES(?)", (packet["id"],))
            return True

    def running_task(self, item):
        return bool(
            self.db.execute(
                "SELECT 1 FROM q WHERE id=? AND side='in' AND kind='task' AND status='running' AND data=?",
                (item["id"], encode(item)),
            ).fetchone()
        )

    def auto_answer(self, item, answer, *, epoch=None):
        # The model's result and all grants must still refer to the same reserved task.
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            check(
                (epoch is None or self.grant_epoch() == epoch)
                and self.running_task(item) and permissions.auto(self.policy, item["sender"]),
                "Задание или разрешение изменилось",
            )
            self.visible(item)
            if "blender" in item:
                result = blender_assets.reply(self, item, answer)
            else:
                result = self.enqueue("answer", answer, parent=item["id"])
            self.db.execute("INSERT INTO auto_outbox VALUES(?)", (result[0]["id"],))
            return result

    def finish_delivery(self, peer, key, *, accepted):
        # A previous recipient may still be responding after a manual replacement.
        with self.db:
            model = self.db.execute("SELECT 1 FROM models WHERE answer=?", (key,)).fetchone()
            changed = self.db.execute(
                "UPDATE q SET status=? WHERE id=? AND peer=? AND side='out' AND status='queued'",
                ("delivered" if accepted else "rejected", key, peer),
            ).rowcount
        if model and changed:
            blender_assets.prune(self)
        return changed

    def change(self, key, old, new):
        with self.db:
            return self.db.execute(
                "UPDATE q SET status=? WHERE id=? AND status=?", (new, key, old)
            ).rowcount

    async def wait(self, key, seconds):
        check(type(seconds) is int and 0 <= seconds <= 90, "Тайм-аут 0–90")
        for n in range(seconds + 1):
            maintenance.ready()
            row = self.db.execute(
                "SELECT data FROM q WHERE parent=? AND side='in'", (key,)
            ).fetchone()
            if row:
                if n:
                    await self.verify()
                packet = json.loads(row[0])
                if "outcome" in packet:
                    self.visible(packet)
                    return {"status":"rejected", "id":key,"reason":packet["outcome"]}
                return self.visible(packet)
            terminal = self.db.execute(
                "SELECT status FROM q WHERE id=? AND side='out' AND kind='task' "
                "AND status IN ('rejected','cancelled','revoked','blocked')", (key,)
            ).fetchone()
            if terminal:
                if n:
                    await self.verify()
                return {"status": terminal[0], "id": key}
            if n < seconds:
                await asyncio.sleep(1)
        return {"status": "pending", "id": key}
