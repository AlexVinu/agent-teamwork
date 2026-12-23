"""Local device and project keys. Only native credential stores are accepted."""

import hmac
import json
import os
import re
import secrets
import sqlite3
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .files import check
from .membership import encode
from .native import check_database, private, worker_lock

UNAVAILABLE = (
    "Системное хранилище ключей недоступно. Разблокируйте Связку ключей, "
    "Диспетчер учётных данных Windows или Secret Service в Linux."
)


def backend():
    # Don't discover third-party entry points, plaintext backends or config overrides.
    if any("KEYRING_PROPERTY_" in key.upper() for key in os.environ):
        raise ValueError(UNAVAILABLE)
    if sys.platform == "darwin":
        from keyring.backends.macOS import Keyring

        return Keyring().with_properties(keychain=None)
    if sys.platform == "win32":
        from keyring.backends.Windows import WinVaultKeyring

        return WinVaultKeyring()
    if sys.platform == "linux":
        from keyring.backends.SecretService import Keyring

        return Keyring()
    raise ValueError(UNAVAILABLE)


def access(method, kind, ref, *args):
    check(
        kind in ("device", "project")
        and isinstance(ref, str)
        and re.fullmatch("[0-9a-f]{32}", ref),
        "Неверная ссылка на ключ",
    )
    # WinVault uses the service as its primary key. Isolate records by service.
    service = f"org.agent-teamwork.{kind}.{ref}"
    try:
        return getattr(backend(), method)(service, "teamwork", *args)
    except Exception:  # noqa: BLE001 - never include the backend error or credential
        raise ValueError(UNAVAILABLE) from None


def read(kind, ref):
    value = access("get_password", kind, ref)
    check(
        isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value),
        "Ключ недоступен. Проверьте системное хранилище или восстановите резервную копию.",
    )
    return bytes.fromhex(value)


@contextmanager
def new_key(kind, raw):
    check(isinstance(raw, bytes) and len(raw) == 32, "Неверный размер ключа")
    ref = secrets.token_hex(16)
    check(access("get_password", kind, ref) is None, "Конфликт ключей")
    access("set_password", kind, ref, raw.hex())
    try:
        check(hmac.compare_digest(raw, read(kind, ref)), "Проверка ключа не пройдена")
        yield ref
    except BaseException:
        try:
            access("delete_password", kind, ref)
        except ValueError:
            # An unreachable native entry is safer than publishing an unverified reference.
            pass
        raise


def device_key(base):
    path = base / "agents.sqlite"
    check_database(path)
    db = sqlite3.connect(path)
    try:
        db.execute("PRAGMA secure_delete=ON")
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS device(id INTEGER PRIMARY KEY,salt BLOB,key_ref TEXT)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS mcp_context(agent TEXT PRIMARY KEY, origin TEXT NOT NULL)"
            )
            if "key_ref" not in {
                row[1] for row in db.execute("PRAGMA table_info(device)")
            }:
                db.execute("ALTER TABLE device ADD COLUMN key_ref TEXT")
            row = db.execute("SELECT salt,key_ref FROM device WHERE id=1").fetchone()
            if row and row[1] is not None:
                check(row[0] is None, "Конфликт ключей устройства")
                return read("device", row[1])
            raw = row[0] if row else secrets.token_bytes(32)
            with new_key("device", raw) as ref:
                db.execute(
                    "INSERT OR REPLACE INTO device(id,salt,key_ref) VALUES(1,NULL,?)",
                    (ref,),
                )
                db.commit()
            return raw
    finally:
        db.close()


def profile_key(profile):
    if "secret" in profile:
        check(
            "key_ref" not in profile
            and isinstance(profile["secret"], str)
            and re.fullmatch("[0-9a-f]{64}", profile["secret"]),
            "Некорректный старый ключ",
        )
        return bytes.fromhex(profile["secret"])
    return read("project", profile.get("key_ref"))


def install_profile(config, profile, *, migrate=False):
    """Replace legacy plaintext only after account, storage and read-back checks."""
    lock_dir = config.parent / "identity"
    lock_dir.mkdir(mode=0o700, exist_ok=True)
    check(private(lock_dir), "Небезопасный каталог ключей")
    raw = profile_key(profile)
    with worker_lock(lock_dir):
        if migrate:
            check(
                private(config)
                and config.is_file()
                and config.stat().st_nlink == 1
                and json.loads(config.read_bytes()) == profile,
                "Профиль изменён",
            )
        else:
            check(
                not config.exists() and not config.is_symlink(),
                "Профиль уже существует",
            )
        metadata = {k: profile[k] for k in ("account", "provider") if k in profile}
        temp = None
        try:
            with new_key("project", raw) as ref:
                metadata["key_ref"] = ref
                with tempfile.NamedTemporaryFile(
                    dir=config.parent, delete=False
                ) as out:
                    temp = Path(out.name)
                    out.write(encode(metadata))
                    out.flush()
                    os.fsync(out.fileno())
                if migrate:
                    temp.replace(config)
                else:
                    # Exclusive creation also guards against an older client's concurrent init.
                    os.link(temp, config)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
        return metadata
