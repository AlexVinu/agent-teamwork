"""Local, opt-in diagnostics. Never serialize a packet, an identifier or raw status."""

import hashlib
import platform
import re
import time
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path

from . import __version__
from .agents import DESKTOP_CLIENTS, PROVIDERS
from .files import check
from .membership import encode

VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[a-z]+\.[0-9]+)?")
PATHS = ("direct", "relay", "local", "unknown")
MODES = ("direct", "internet", "local", "mixed")
KINDS = ("task", "answer", "message", "roster")
STATES = (
    "queued", "waiting", "delivered", "answered", "received", "running", "blocked",
    "cancelled", "rejected", "revoked", "failed", "interrupted", "sensitive",
    "memory", "budget", "sender_budget", "duplicate",
)


def build():
    """Compare normalized program sources, independent of OS, folder and account."""
    folder = Path(__file__).resolve().parent
    digest = hashlib.sha256()
    for path in [folder.parents[1] / "main.py", *sorted(folder.glob("*.py"))]:
        check(not path.is_symlink() and path.is_file(), "Проверьте установку")
        digest.update(encode([path.name, path.read_text(encoding="utf-8")]))
    return {"version": __version__, "source": digest.hexdigest()}


class Routes:
    """One running link. A rebind alone is not evidence that data was delivered."""

    def __init__(self):
        self.first = self.last = self.before = self.after = None
        self.disconnects = 0
        self.rebinding_since = self.recovery_ms = None
        self.remote = None

    def disconnected(self):
        if self.rebinding_since is None:
            self.before = self.remote
            self.after = self.recovery_ms = None
            self.rebinding_since = time.monotonic()
        self.disconnects += 1

    def delivered(self, path):
        if path not in PATHS:
            path = "unknown"
        self.first = self.first or path
        self.last = path
        if path == "local":
            return
        self.remote = path
        if self.rebinding_since is not None:
            self.after = path
            self.recovery_ms = round((time.monotonic() - self.rebinding_since) * 1000)
            self.rebinding_since = None

    def snapshot(self):
        return dict(first=self.first, last=self.last, before=self.before, after=self.after,
                    disconnects=self.disconnects, recovery_ms=self.recovery_ms)


def choice(value, options):
    return value if type(value) is str and value in options else None


def number(value):
    return value if type(value) is int and 0 <= value < 2**31 else None


def routes(status):
    # status.json is a mutable file. Even nested fields require positive selection.
    if not isinstance(status, dict):
        return None
    data = status.get("delivery")
    if not isinstance(data, dict):
        data = {}
    return {
        "mode": choice(status.get("mode"), MODES),
        **{key: choice(data.get(key), PATHS) for key in ("first", "last", "before", "after")},
        **{key: number(data.get(key)) for key in ("disconnects", "recovery_ms")},
    }


def counts(db):
    queue = {"in": {}, "out": {}}
    for side, kind, status, count in db.execute(
        "SELECT side,kind,status,count(*) FROM q GROUP BY side,kind,status"
    ):
        bucket = queue.setdefault(choice(side, ("in", "out")) or "other", {})
        states = bucket.setdefault(choice(kind, KINDS) or "other", {})
        key = choice(status, STATES) or "other"
        states[key] = states.get(key, 0) + count
    rows, first = db.execute("SELECT COUNT(*),MIN(seq) FROM audit").fetchone()
    acks, distinct = db.execute(
        "SELECT COUNT(*),COUNT(DISTINCT item) FROM audit WHERE side='out' AND event='delivered'"
    ).fetchone()
    reservations, admissions = db.execute(
        "SELECT COUNT(CASE WHEN event='running' THEN 1 END),"
        "COUNT(CASE WHEN event='model_allowed' THEN 1 END) "
        "FROM audit WHERE side='in' AND kind='task'"
    ).fetchone()
    received, attached = db.execute(
        "SELECT COUNT(DISTINCT item), COUNT(DISTINCT CASE WHEN attachment=1 THEN item END) "
        "FROM audit WHERE side='in' AND event='received'"
    ).fetchone()
    return {
        "queue": queue,
        "audit": {
            "events": rows,
            "truncated": bool(first and first > 1),
            "deliveries": acks,
            "distinct_deliveries": distinct,
            "distinct_received": received,
            "received_with_attachment": attached,
            "model_reservations": reservations,
            "model_admissions": admissions,
        },
    }


def release(value):
    return value if type(value) is str and len(value) <= 50 and VERSION.fullmatch(value) else None


def report(project, *, link=None, scope="project"):
    check(scope in ("project", "host", "guest", "synthetic"), "Неизвестный тип проверки")
    info = build()
    if link is not None:
        check(link.p is project, "Другой проект")
        status = link.delivery_status()
    else:
        try:
            status = project.worker_status(include_delivery=True)
        except (ValueError, KeyError, TypeError, OSError, AttributeError):
            status = None
    db = project.db
    # A deferred read transaction makes concurrent queue and audit snapshots agree.
    own = not db.in_transaction
    if own:
        db.execute("BEGIN")
    try:
        statistics = counts(db)
    finally:
        if own:
            db.rollback()
    return {
        "schema": 1,
        "scope": scope,
        "utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "app": release(info["version"]),
        "source": info["source"][:12],
        "os": choice(platform.system(), ("Darwin", "Linux", "Windows")),
        "arch": choice(platform.machine().lower(), ("x86_64", "arm64", "amd64", "aarch64")),
        "provider": choice(project.provider, PROVIDERS + DESKTOP_CLIENTS),
        "python": release(platform.python_version()),
        "iroh": release(version("iroh")),
        "connection": routes(status),
        **statistics,
    }
