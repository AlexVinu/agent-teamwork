"""Exercise a verified bundle in a fresh profile with no clients, accounts or real credentials."""

import asyncio
import os
import platform
import runpy
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]
BUNDLE = Path(sys.prefix).resolve().parent
if (BUNDLE / "runtime").resolve() != Path(sys.prefix).resolve():
    raise SystemExit("Use the disposable bundle interpreter")

sys.path[:0] = [str(BUNDLE / "plugins/codex-pair/src"), str(ROOT / "tests")]
from codex_pair import __version__, account, update, vault
from codex_pair.store import Project
from fake_vault import MemoryVault

AUDIT = runpy.run_path(str(BUNDLE / "scripts/license_audit.py"))
REMOVE = runpy.run_path(str(BUNDLE / "scripts/removal.py"))
SIGN = runpy.run_path(str(ROOT / "scripts/sign_update.py"))["build"]


def run(home):
    app = home / ".local/share/codex-teamwork"
    if not __debug__ or home != Path.home().resolve() or app.exists() or app.is_symlink():
        raise RuntimeError("Run with assertions enabled in a new disposable profile")
    plugin = app / "market/plugins/codex-pair"
    launcher = app / ("pair.cmd" if os.name == "nt" else "pair")
    project = home / "my workspace"
    project.mkdir()
    keep = project / "example.txt"
    keep.write_text("unchanged")
    lock = AUDIT["check_review"](BUNDLE)
    target = AUDIT["TARGETS"][(platform.system(), platform.machine().lower())]

    def version(expected):
        value = subprocess.check_output([launcher, "--version"], cwd=home, timeout=90)
        assert value.decode().strip() == "Agent Teamwork " + expected
        AUDIT["check_installed"](BUNDLE, plugin, runtime=app / "runtime", target=target)

    def install():
        subprocess.run([sys.executable, "-IB", "-X", "utf8", BUNDLE / "scripts/install.py", "runtime"],
                       cwd=home, check=True, timeout=180)
        version(__version__)

    def remove(purge):
        plan = REMOVE["plan"](app, purge)
        if plan["clients"]:
            raise RuntimeError("Unexpected client registration in disposable profile")
        REMOVE["remove"](app, plan, lambda *_: None)
        assert not launcher.exists() and not plugin.exists() and not (app / "runtime").exists()
        assert keep.read_text() == "unchanged"

    async def profile(create):
        p = Project(project, app / "projects" / ("a" * 64))
        try:
            if create:
                await p.create("owner")
            else:
                await p.verify()
            return p.code, p.policy, p.audit()
        finally:
            if p.db:
                p.db.close()

    install()
    original = asyncio.run(profile(True))
    # Simulate both interruption points without touching the invoking interpreter.
    for partial in (False, True):
        journal = app / "pending-install"
        backup = journal / "runtime/old"
        backup.parent.mkdir(parents=True)
        (app / "runtime").rename(backup)
        if partial:
            broken = app / "runtime" / ("python.exe" if os.name == "nt" else "bin/python")
            broken.parent.mkdir(parents=True)
            broken.write_bytes(b"partial")
            broken.chmod(0o700)
        version(__version__)
        assert not journal.exists()
        assert not list((app / "maintenance").glob("bootstrap*"))

    major, minor, _, *_ = update.version(__version__)
    future = f"{major}.{minor + 1}.0-beta.1"
    files = {f.relative_to(plugin).as_posix(): f.read_text(encoding="utf-8")
             for f in plugin.rglob("*") if f.is_file() and "__pycache__" not in f.parts
             and f.name not in (".mcp.json", "LICENSE", "THIRD_PARTY_NOTICES.md")}
    for name in (".codex-plugin/plugin.json", "src/codex_pair/__init__.py"):
        assert __version__ in files[name]
        files[name] = files[name].replace(__version__, future)
    key = Ed25519PrivateKey.generate()
    (app / "publisher.pub").write_bytes(key.public_key().public_bytes_raw())
    package = home / "synthetic.update"
    package.write_bytes(SIGN(files, __version__, key, lock=lock))

    real_probe = update.probe

    def fail_after_swap(folder, *args):
        if folder == plugin:
            raise OSError("fixture: failed installed probe")
        real_probe(folder, *args)

    with patch.object(update, "probe", fail_after_swap):
        try:
            update.install(app, package, __version__, lambda: True)
        except OSError as exc:
            assert str(exc) == "fixture: failed installed probe"
        else:
            raise AssertionError("Expected rollback")
    version(__version__)
    assert asyncio.run(profile(False)) == original
    assert update.install(app, package, __version__, lambda: True)
    version(future)
    assert asyncio.run(profile(False)) == original
    assert len(list(app.glob("previous-*/codex-pair"))) == 1
    remove(False)
    install()
    assert asyncio.run(profile(False)) == original
    remove(True)
    assert not (app / "projects").exists() and not (app / "folders.json").exists()


if __name__ == "__main__":
    if os.name == "nt":
        assert sys.flags.utf8_mode, "Run this check with the same -X utf8 option as pair.cmd"
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp).resolve()
        env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "SYSTEMROOT", "WINDIR", "LANG")
               if k in os.environ}
        env.update({k: str(home) for k in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
                                          "TMP", "TEMP", "TMPDIR", "XDG_DATA_HOME", "XDG_CONFIG_HOME")})
        env.update(PIP_NO_INDEX="1", FASTMCP_TELEMETRY_MODE="off", GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_CONFIG_NOSYSTEM="1")
        memory = MemoryVault()
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(vault, "backend", return_value=memory),
            patch.object(account, "identity", AsyncMock(return_value="local-fixture")),
        ):
            run(home)
        assert not memory.items
    print("Bundled recovery, rollback, update, preservation, reinstall and purge passed.")
