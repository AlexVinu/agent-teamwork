"""Offline release checks for the reviewed lock, notices and standalone runtimes."""

import argparse
import hashlib
import json
import re
import subprocess
from email.parser import BytesParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NOTICES = "THIRD_PARTY_NOTICES.md"
SBOM = "python-runtime.cdx.json"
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
    if not license_text.replace("\r\n", "\n").startswith("MIT License\n"):
        raise ValueError("Expected the MIT project license")
    terms = reviewed_terms(notices)
    build = {("maturin", "1.16.0"), ("setuptools", "84.2.1")}
    if any((normal(name), version) not in terms and (normal(name), version) not in build
           for name, version in re.findall(r"^([\w.-]+)==([^\s]+)", lock, re.M)):
        raise ValueError("Missing review for a locked package")
    if any(f"{name} {version} (" not in notices for name, version in build):
        raise ValueError("Missing build tool notices")
    for target in set(TARGETS.values()):
        inventory(target, expected_packages(target, lock), terms)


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


# Exact choices in the reviewed Python notice table. This is not a license
# classifier: a newly encountered expression needs another review.
CHOICES = {
    "MIT", "MIT AND CC0-1.0", "MIT AND PSF-2.0", "MIT-0", "PSF-2.0",
    "Apache-2.0", "BSD-2-Clause", "BSD-3-Clause", "ISC", "MPL-2.0", "Unlicense",
}
WINDOWS_TERMS = "Multiple, see Windows below"


def reviewed_terms(notices):
    rows = {("pip", "26.3.1"): "MIT"}
    for name, version, choice in re.findall(
        r"^\| \[([\w.-]+) ([\w.]+)\]\(https://pypi.org/project/[^)]+\) \| ([^|\r\n]+) \|\r?$",
        notices, re.M,
    ):
        key = normal(name), version
        if key in rows or not (choice in CHOICES or
                               (key == ("pywin32", "312") and choice == WINDOWS_TERMS)):
            raise ValueError(f"Unreviewed or duplicate license choice for {name}")
        rows[key] = choice
    return rows


def verify_declaration(info, name, choice):
    """Keep the original declaration distinct from a reviewed choice or additional notices."""
    declarations = info.get_all("License-Expression", []) + info.get_all("License", [])
    expected = {
        "cryptography": "Apache-2.0 OR BSD-3-Clause",
        "packaging": "Apache-2.0 OR BSD-2-Clause",
        "tuf": "Apache-2.0 OR MIT",
        "securesystemslib": "MIT", "urllib3": "MIT",
        "pyperclip": "BSD", "pywin32": "PSF",
    }.get(name, choice)
    # These audited distributions supply license files without either header.
    absent = {"exceptiongroup", "iroh", "jaraco-classes", "markdown-it-py", "mdurl", "segno"}
    if not choice or declarations != ([] if name in absent else [expected]):
        raise ValueError(f"Unreviewed package license declaration for {name}")


def expected_packages(target, lock):
    if target not in TARGETS.values():
        raise ValueError("Unknown runtime target")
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
        if normal(name) in expected:
            raise ValueError("Duplicate or ambiguous runtime pin")
        expected[normal(name)] = version
    return expected


def check_packages(site, target, lock, *, terms=None):
    # Test tools are installed in a separate directory. Also reject importable
    # copies without metadata, which the distribution check below cannot see.
    for path in site.iterdir():
        name = path.name.casefold().replace("-", "_")
        if name.startswith(("hypothesis", "_hypothesis", "sortedcontainers", "sorted_containers")):
            raise ValueError(f"Development-only package in runtime: {path.name}")
    expected = expected_packages(target, lock)
    found = {}
    for folder in site.glob("*.dist-info"):
        metadata = folder / "METADATA"
        if folder.is_symlink() or metadata.is_symlink() or not metadata.is_file():
            raise ValueError("Missing or linked package metadata")
        info = BytesParser().parsebytes(metadata.read_bytes(), headersonly=True)
        if any(len(info.get_all(field, [])) != 1 for field in ("Name", "Version")):
            raise ValueError("Missing or ambiguous package identity")
        name = normal(info["Name"])
        if name in found:
            raise ValueError(f"Duplicate distribution: {name}")
        found[name] = info["Version"]
        if terms is not None:
            verify_declaration(info, name, terms.get((name, info["Version"])))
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


def inventory(target, packages, terms):
    """CycloneDX 1.6 inventory of Python distributions, including transitive ones."""
    components = []
    for name, version in sorted(packages.items()):
        choice = terms.get((name, version))
        if (name, version, choice) == ("pywin32", "312", WINDOWS_TERMS):
            license_info = {"license": {"name": "pywin32 312 - see THIRD_PARTY_NOTICES.md"}}
        elif choice in CHOICES:
            license_info = {"expression": choice}
        else:
            raise ValueError(f"Missing reviewed license for {name}")
        components.append({
            "type": "library", "name": name, "version": version,
            "purl": f"pkg:pypi/{name}@{version}", "licenses": [license_info],
        })
    return {
        "bomFormat": "CycloneDX", "specVersion": "1.6", "version": 1,
        "metadata": {"properties": [
            {"name": "agent-teamwork:target", "value": target},
            {"name": "agent-teamwork:scope", "value": "Python distributions in the bundled interpreter"},
        ]},
        "components": components,
    }


def projection(target, lock, notices):
    return inventory(target, expected_packages(target, lock), reviewed_terms(notices))


def changes(previous, current):
    """Compare two deterministic projections, including the reviewed license choice."""
    def index(doc):
        return {part["name"]: part for part in doc["components"]}

    before, after = index(previous), index(current)
    return {
        "added": sorted(after.keys() - before.keys()),
        "removed": sorted(before.keys() - after.keys()),
        "changed": sorted(k for k in before.keys() & after.keys() if before[k] != after[k]),
    }


def compare_parent(lock, notices):
    # Read only data from the preceding version. Never import its build scripts.
    def read(name):
        return subprocess.check_output(
            ["git", "cat-file", "blob", "HEAD^:" + name], cwd=ROOT, timeout=30
        ).decode("utf-8").replace("\r\n", "\n")

    old, terms = read("requirements.txt"), read(NOTICES)
    verify_review(old, terms, read("LICENSE"))
    for target in sorted(set(TARGETS.values())):
        current = projection(target, lock, notices)
        delta = changes(projection(target, old, terms), current)
        print(target, len(current["components"]), "Python packages vs parent", json.dumps(delta))


def site_dir(runtime, target):
    return runtime / ("Lib/site-packages" if "-windows-" in target else "lib/python3.13/site-packages")


def verify_inventory(root, site, target, lock, *, create=False):
    """Bind the shipped inventory to the actual packages and the reviewed inputs."""
    terms = reviewed_terms((root / NOTICES).read_text(encoding="utf-8"))
    packages = check_packages(site, target, lock, terms=terms)
    document = inventory(target, packages, terms)
    raw = (json.dumps(document, sort_keys=True, indent=2) + "\n").encode()
    path = root / SBOM
    if create:
        with path.open("xb") as stream:
            stream.write(raw)
    if path.is_symlink() or not path.is_file() or path.stat().st_size != len(raw) or path.read_bytes() != raw:
        raise ValueError("Missing or altered Python distribution SBOM")
    return document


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
        verify_inventory(source, site_dir(runtime, target), target, lock)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compare-parent", action="store_true", help="compare reviewed distributions with HEAD^")
    parser.add_argument("--installed", type=Path, help="installed codex-pair directory")
    args = parser.parse_args()
    lock = check_review(ROOT)
    if args.compare_parent:
        compare_parent(lock, (ROOT / NOTICES).read_text(encoding="utf-8"))
    if args.installed:
        check_installed(ROOT, args.installed)
    print("Verified dependency lock and license notices.")
