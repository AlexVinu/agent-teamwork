"""Offline release checks for the reviewed lock, notices and standalone runtimes."""

import argparse
import hashlib
import re
from email.parser import BytesParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NOTICES = "THIRD_PARTY_NOTICES.md"
REVIEW = "# reviewed-licenses --hash=sha256:"
TARGETS = {
    ("Darwin", "arm64"): "aarch64-apple-darwin",
    ("Darwin", "x86_64"): "x86_64-apple-darwin",
    ("Linux", "aarch64"): "aarch64-unknown-linux-gnu",
    ("Linux", "x86_64"): "x86_64-unknown-linux-gnu",
    ("Windows", "amd64"): "x86_64-pc-windows-msvc",
    ("Windows", "x86_64"): "x86_64-pc-windows-msvc",
}


def pinned(lock, name):
    hits = re.findall(rf"^# {re.escape(name)} --hash=sha256:([a-f0-9]{{64}})$", lock, re.M)
    if len(hits) != 1:
        raise ValueError(f"Missing or ambiguous reviewed hash for {name}")
    return hits[0]


def verify_review(lock, notices, license_text):
    """Bind the complete lock (including non-Python inputs) to reviewed notices."""
    pins = "\n".join(line for line in lock.splitlines() if not line.startswith(REVIEW))
    data = "\0".join(part.replace("\r\n", "\n") for part in (pins, notices, license_text))
    if hashlib.sha256(data.encode()).hexdigest() != pinned(lock, "reviewed-licenses"):
        raise ValueError("Dependency or notice changed. Review licenses before packaging.")


def check_review(root):
    for name in ("requirements.txt", NOTICES, "LICENSE"):
        if (root / name).is_symlink() or not (root / name).is_file():
            raise ValueError(f"Missing or linked release input: {name}")
    lock = (root / "requirements.txt").read_text(encoding="utf-8")
    verify_review(lock, (root / NOTICES).read_text(encoding="utf-8"),
                  (root / "LICENSE").read_text(encoding="utf-8"))
    return lock


def excluded(target):
    """Only omit these exact files in a distribution copy, never in the input."""
    if target.endswith("-linux-gnu"):
        arch = target.split("-")[0]
        return {f"lib/python3.13/lib-dynload/_dbm.cpython-313-{arch}-linux-gnu.so"}
    if target.endswith("-windows-msvc"):
        return {"vcruntime140.dll", "vcruntime140_1.dll"}
    return set()


def layout_digest(entries):
    """File inventory plus content digests. uv relocates the interpreter and sysconfig."""
    digest = hashlib.sha256()
    for name, value in sorted(entries):
        digest.update(name.encode("utf-8") + b"\0" + value + b"\n")
    return digest.hexdigest()


def entry_digest(name, data, link=False):
    if link:
        return b"link:" + data
    # uv adjusts load paths, code signatures and compiler paths at install time.
    if re.fullmatch(r"lib/(?:libpython3\.13\.dylib|python3\.13/_sysconfigdata__[-\w]+\.py)", name):
        return b"relocated"
    return hashlib.sha256(data).digest()


def runtime_entries(runtime):
    for file in runtime.rglob("*"):
        name = file.relative_to(runtime).as_posix()
        if file.is_symlink():
            if file.readlink().is_absolute() or not file.resolve(strict=True).is_relative_to(runtime):
                raise ValueError(f"External Python link: {name}")
            yield name, entry_digest(name, file.readlink().as_posix().encode(), True)
        elif file.is_dir():
            continue
        elif not file.is_file():
            raise ValueError(f"Unexpected Python file: {name}")
        elif file.suffix != ".pyc" or "__pycache__" not in file.parts:
            yield name, entry_digest(name, file.read_bytes())


def check_runtime(runtime, target, lock):
    """Run on a clean copy before invoking its Python or adding any wheels."""
    if layout_digest(runtime_entries(runtime)) != pinned(lock, "python-layout-" + target):
        raise ValueError(f"Unreviewed standalone Python files for {target}")


def normal(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def check_packages(site, target, lock):
    # Test tools are installed in a separate directory. Also reject importable
    # copies without metadata, which the distribution check below cannot see.
    for path in site.iterdir():
        name = path.name.casefold().replace("-", "_")
        if name.startswith(("hypothesis", "_hypothesis", "sortedcontainers", "sorted_containers")):
            raise ValueError(f"Development-only package in runtime: {path.name}")
    expected = {"pip": "26.3.1"}
    for line in lock.splitlines():
        if not line or line.startswith("#"):
            continue
        if "python_full_version <" in line:
            continue
        name, version = line.split()[0].split("==")
        if name in {"maturin", "setuptools"}:
            continue
        if name in {"pywin32", "pywin32-ctypes"} and "-windows-" not in target:
            continue
        if name in {"jeepney", "secretstorage"} and "-linux-" not in target:
            continue
        expected[name] = version
    found = {}
    for folder in site.glob("*.dist-info"):
        info = BytesParser().parsebytes((folder / "METADATA").read_bytes(), headersonly=True)
        name = normal(info["Name"])
        if name in found:
            raise ValueError(f"Duplicate distribution: {name}")
        found[name] = info["Version"]
        # The slim and full FastMCP distributions share one Apache license.
        if name == "fastmcp-slim" and info["Version"] == expected.get("fastmcp"):
            continue
        if not any(path.is_file() and not path.is_symlink() and path.stat().st_size
                   and path.name.lower().startswith(("license", "licence", "copying"))
                   for path in folder.rglob("*")):
            raise ValueError(f"Missing license for {name}")
    if found != expected:
        names = sorted(n for n in found.keys() | expected.keys() if found.get(n) != expected.get(n))
        raise ValueError("Unreviewed runtime packages: " + ", ".join(names))
    return found


def check_exclusions(runtime, target):
    for file in runtime.rglob("*"):
        if "-windows-" in target and re.fullmatch(r"(?:vcruntime|msvcp).*\.dll", file.name, re.I):
            raise ValueError("Unexpected Microsoft runtime DLL")
        if "-linux-" in target and file.name.startswith(("_dbm.", "libdb.", "libdb-")):
            raise ValueError("Unexpected Berkeley DB binary")


def notice_entries(runtime):
    """Include nested and vendored terms, even outside Python distribution metadata."""
    for path in runtime.rglob("*"):
        if not re.search(r"(^|[-.])(licen[cs]es?|copying|notice|copyright)\b", path.name, re.I):
            continue
        if path.is_symlink():
            raise ValueError("Linked third-party notice")
        if path.is_file() and path.suffix not in {".py", ".pyc"}:
            yield path.relative_to(runtime).as_posix(), hashlib.sha256(path.read_bytes()).digest()


def check_runtime_notices(runtime, target, lock):
    if layout_digest(notice_entries(runtime)) != pinned(lock, "python-notices-" + target):
        raise ValueError(f"Missing, changed or unreviewed third-party notices for {target}")


def check_installed(source, plugin, *, runtime=None, target=None):
    for name in ("LICENSE", NOTICES):
        path = plugin / name
        if not path.is_file() or path.is_symlink() or path.read_bytes() != (source / name).read_bytes():
            raise ValueError(f"Missing or altered notice: {name}")
    if runtime is not None:
        lock = check_review(source)
        check_exclusions(runtime, target)
        check_runtime_notices(runtime, target, lock)
        site = runtime / ("Lib/site-packages" if "-windows-" in target else "lib/python3.13/site-packages")
        check_packages(site, target, lock)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--installed", type=Path, help="installed codex-pair directory")
    args = parser.parse_args()
    check_review(ROOT)
    if args.installed:
        check_installed(ROOT, args.installed)
    print("Verified dependency lock and license notices.")
