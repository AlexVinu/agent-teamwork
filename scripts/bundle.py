"""Build an offline installation directory from a standalone CPython distribution."""

import argparse
import hashlib
import os
import platform
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WINDOWS = os.name == "nt"
EXE = Path("python.exe" if WINDOWS else "bin/python")
LEGAL = runpy.run_path(str(ROOT / "scripts/license_audit.py"))


def copy_runtime(source, destination, target, lock):
    omit = LEGAL["excluded"](target)

    def ignore(folder, names):
        relative = Path(folder).relative_to(source)
        # uv adds local management markers. Do not copy those or bytecode caches.
        skipped = omit | {"BUILD", "lib/python3.13/EXTERNALLY-MANAGED"}
        return [name for name in names if name == "__pycache__"
                or (relative / name).as_posix() in skipped]

    shutil.copytree(source, destination, symlinks=True, ignore=ignore)
    LEGAL["check_runtime"](destination, target, lock)


def pinned_build_paths(wheels, pins, home):
    """Recognize only unmodified, locked wheel members that predate packaging."""
    upstream = set()
    hashes = set(re.findall(r"--hash=sha256:([a-f0-9]{64})\b", pins))
    for wheel in wheels.glob("*.whl"):
        if wheel.is_symlink() or hashlib.sha256(wheel.read_bytes()).hexdigest() not in hashes:
            raise ValueError("Unexpected wheel in the offline package")
        with zipfile.ZipFile(wheel) as archive:
            for entry in archive.infolist():
                if entry.is_dir():
                    continue
                data = archive.read(entry)
                if home in data:
                    upstream.add((entry.filename, hashlib.sha256(data).digest()))
    return upstream


def verify_paths(embedded, site_dir, upstream, home):
    for path in embedded.rglob("*"):
        if path.is_symlink():
            if not path.resolve().is_relative_to(embedded) or path.readlink().is_absolute():
                raise ValueError(f"External link in runtime: {path.name}")
        elif path.is_file():
            data = path.read_bytes()
            if home not in data:
                continue
            if path.is_relative_to(site_dir) and (
                path.relative_to(site_dir).as_posix(), hashlib.sha256(data).digest()
            ) in upstream:
                continue
            raise ValueError(f"Local home path in runtime: {path.name}")


def check_macos_load_paths(output):
    for line in output.splitlines():
        if not line.startswith("\t"):
            continue
        path = line.strip().split(" (compatibility version", 1)[0]
        if path.startswith("/") and not path.startswith(("/System/Library/", "/usr/lib/")):
            raise ValueError("Unexpected external macOS library: " + Path(path).name)


def macos_libraries(embedded, site_dir):
    # Upstream iroh embeds its builder's absolute LC_ID_DYLIB.
    for path in [*embedded.glob("lib/libpython*.dylib"), site_dir / "iroh/libiroh_ffi.dylib"]:
        if path.is_symlink():
            continue
        subprocess.run(["/usr/bin/install_name_tool", "-id", "@rpath/" + path.name, path],
                       check=True)
        subprocess.run(["/usr/bin/codesign", "--force", "-s", "-", path], check=True)
        subprocess.run(["/usr/bin/codesign", "--verify", "--strict", path], check=True)
    files = [p for p in embedded.rglob("*") if not p.is_symlink() and p.is_file()
             and (p.suffix in (".so", ".dylib") or p.name == "python3.13")]
    for start in range(0,len(files),64):
        data = subprocess.check_output(["/usr/bin/otool", "-L", *files[start:start+64]], text=True)
        check_macos_load_paths(data)


def build(runtime, output, *, lifecycle=False):
    lock = LEGAL["check_review"](ROOT)
    target_id = LEGAL["TARGETS"][(platform.system(), platform.machine().lower())]
    runtime = runtime.resolve(strict=True)
    if not (runtime / EXE).is_file() or (runtime / "pyvenv.cfg").exists():
        raise ValueError("Expected a standalone CPython directory")
    if WINDOWS and not (runtime / "pythonw.exe").is_file():
        raise ValueError("Missing windowed Python launcher")
    output.mkdir(parents=True)
    # Copy tracked application files only. Never package a developer's workspace.
    paths = subprocess.check_output(
        ["git", "ls-files", "-z", "--", "plugins", ".agents", ".claude-plugin",
         "scripts", "gemini-extension.json", "LICENSE", "THIRD_PARTY_NOTICES.md", "requirements.txt",
         "README.md", "SECURITY.md", "ROADMAP.md", "docs", "Install.*", "Teamwork.*", "pair", "pair.cmd"],
        cwd=ROOT,
    ).decode().rstrip("\0").split("\0")
    for path in paths:
        (output / path).parent.mkdir(exist_ok=True, parents=True)
        shutil.copy2(ROOT / path, output / path)
    embedded = output / "runtime"
    LEGAL["check_review"](output)
    copy_runtime(runtime, embedded, target_id, lock)
    python = embedded / EXE
    site_dir = Path(subprocess.check_output(
        [python, "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
        text=True,
    ).strip()).resolve()
    if not site_dir.is_relative_to(embedded):
        raise ValueError("Python is not relocatable")
    intel = platform.system() == "Darwin" and platform.machine() == "x86_64"
    # Build tools belong in the temporary Intel venv, outside the installed runtime.
    with tempfile.TemporaryDirectory() as scratch:
        runtime_pins = Path(scratch) / "runtime.txt"
        runtime_pins.write_text("\n".join(
            line for line in (output / "requirements.txt").read_text().splitlines()
            if not line.startswith(("maturin==", "setuptools=="))
        ))
        wheels = Path(scratch) / "wheels"
        pip = [python, "-I", "-m", "pip", "--disable-pip-version-check"]
        locked = ["--only-binary=:all:", "--require-hashes", "--no-deps", "-r", runtime_pins]
        subprocess.run([*pip, "download", "--dest", wheels, *locked], check=True)
        home = os.fsencode(Path.home()) + os.fsencode(os.sep)
        upstream = pinned_build_paths(wheels, runtime_pins.read_text(), home)
        subprocess.run(
            [*pip, "install", "--target", site_dir, "--no-index", "--find-links", wheels, *locked],
            check=True,
        )
    if intel:
        # Intel's native libraries must be built on the build host.
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run([python, "-I", "-m", "venv", tmp], check=True)
            vpy = Path(tmp) / EXE
            subprocess.run([vpy, "-I", "-m", "pip", "install", "--require-hashes", "--no-deps", "--only-binary=:all:",
                            "-r", output / "requirements.txt"], check=True)
            # Keep developer paths out of Rust panic messages and source locations.
            flags = os.environ.get("CARGO_ENCODED_RUSTFLAGS", "").split("\x1f")
            flags = [flag for flag in flags if flag]
            flags.append(f"--remap-path-prefix={Path.home()}=/build")
            subprocess.run([vpy, "-I", ROOT / "scripts/intel.py"], check=True,
                           env=dict(os.environ, CARGO_ENCODED_RUSTFLAGS="\x1f".join(flags)))
            for site in Path(tmp).glob("lib/python*/site-packages"):
                target = embedded / site.relative_to(tmp)
                for pattern in ("iroh*", "cryptography*", "caio*"):
                    for package in site.glob(pattern):
                        if package.is_dir():
                            shutil.copytree(package, target / package.name)
                            if package.name.endswith(".dist-info"):
                                (target / package.name / "direct_url.json").unlink(missing_ok=True)
    # uv rewrites build metadata to absolute paths. Keep the image relocatable.
    for path in embedded.rglob("__pycache__"):
        if not path.is_symlink():
            shutil.rmtree(path)
    for path in embedded.glob("lib/python*/_sysconfigdata_*.py"):
        path.write_text(path.read_text().replace(str(runtime), "/usr/local"))
    for folder in ("bin", "Scripts"):
        # pip's optional CLI wrappers embed the build interpreter path.
        wrappers = site_dir / folder
        if wrappers.is_dir() and not wrappers.is_symlink():
            shutil.rmtree(wrappers)
    LEGAL["check_exclusions"](embedded, target_id)
    LEGAL["check_runtime_notices"](embedded, target_id, lock)
    bom = LEGAL["verify_inventory"](output, site_dir, target_id, lock, create=True)
    print(target_id, "verified Python distributions in CycloneDX inventory", len(bom["components"]))
    if platform.system() == "Darwin":
        macos_libraries(embedded, site_dir)
    verify_paths(embedded, site_dir, upstream, home)
    subprocess.run([python, "-IB", "-m", "pip", "check"], check=True)
    subprocess.run([python, "-IB", "-c",
                    "import iroh, cryptography, sqlite3, segno; iroh.SecretKey.generate()"], check=True)
    # Exercise relocation and the installed launcher in a fresh temporary home.
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ, HOME=tmp, USERPROFILE=tmp, PIP_NO_INDEX="1")
        subprocess.run([python, "-IB", output / "scripts/install.py", "runtime"],
                       env=env, check=True)
        base = Path(tmp) / ".local/share/codex-teamwork"
        LEGAL["check_installed"](output, base / "market/plugins/codex-pair",
                                 runtime=base / "runtime", target=target_id)
        subprocess.run([base / ("pair.cmd" if WINDOWS else "pair"), "--help"],
                       env=env, check=True, stdout=subprocess.DEVNULL)
        if lifecycle:
            # Match the installed Windows launcher even with redirected CI output.
            subprocess.run([python, "-IB", "-X", "utf8", ROOT / "tests/installed_lifecycle.py"],
                           env=env, check=True, timeout=600)


def stage_guest(built, target):
    """Select only portable sources and the already verified runtime from a clean build."""
    target.mkdir(mode=0o700, parents=True)
    plugin = Path("plugins/codex-pair")
    paths = [
        Path("LICENSE"),
        Path("THIRD_PARTY_NOTICES.md"),
        Path("requirements.txt"),
        Path(LEGAL["SBOM"]),
        Path("scripts/Guest.command"),
        plugin / "main.py",
    ]
    paths.extend(
        sorted(
            p.relative_to(built)
            for p in (built / plugin / "src/codex_pair").glob("*.py")
        )
    )
    if plugin / "src/codex_pair/device_check.py" not in paths:
        raise ValueError("Missing guest test client")
    for path in paths:
        original = built / path
        if (
            original.is_symlink()
            or not original.is_file()
            or original.resolve() != built.resolve() / path
        ):
            raise ValueError("Unexpected guest file")
        dest = target / ("Guest.command" if path.name == "Guest.command" else path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(original, dest)
        dest.chmod(0o700 if dest.name == "Guest.command" else 0o600)
    shutil.copytree(built / "runtime", target / "runtime", symlinks=True)


def guest_archive(runtime, output):
    if (platform.system(), platform.machine()) != ("Darwin", "arm64"):
        raise ValueError("Apple Silicon required")
    if output.suffix != ".zip" or not re.fullmatch(
        r"[a-zA-Z0-9][a-zA-Z0-9._-]*", output.stem
    ):
        raise ValueError("Specify a new zip archive")
    output.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp).resolve()
        source = base / "build" / "release"
        build(runtime, source)
        target = base / "portable" / output.stem
        stage_guest(source, target)
        subprocess.run(["/bin/sh", "-n", target / "Guest.command"], check=True)
        subprocess.run(
            [
                target / "runtime/bin/python3.13",
                "-IB",
                target / "plugins/codex-pair/main.py",
                "--version",
            ],
            check=True,
        )
        archive = base / "portable.zip"
        subprocess.run(
            ["/usr/bin/zip", "-q", "-X", "-y", "-r", archive, target.name],
            cwd=target.parent,
            check=True,
        )
        with zipfile.ZipFile(archive) as check:
            if check.testzip() is not None:
                raise ValueError("Invalid archive")
        with archive.open("rb") as src, output.open("xb") as dest:
            shutil.copyfileobj(src, dest)
        print(hashlib.sha256(output.read_bytes()).hexdigest(), output.name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("runtime", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--verify-lifecycle", action="store_true")
    formats = parser.add_mutually_exclusive_group()
    formats.add_argument("--dmg", action="store_true")
    formats.add_argument(
        "--guest",
        action="store_true",
        help="Build a portable Apple Silicon device test ZIP",
    )
    args = parser.parse_args()
    if args.guest:
        if args.verify_lifecycle:
            parser.error("Use --verify-lifecycle with a full installer")
        guest_archive(args.runtime, args.output)
        sys.exit(0)
    if args.dmg:
        sys.path.insert(0, str(ROOT / "scripts"))
        from graphical import mac_app

        args.output.mkdir(parents=True)
        build(args.runtime, mac_app(args.output.resolve(), setup=True), lifecycle=args.verify_lifecycle)
    else:
        build(args.runtime, args.output.resolve(), lifecycle=args.verify_lifecycle)
    if args.dmg:
        subprocess.run(
            [
                "hdiutil",
                "create",
                "-volname",
                "Agent Teamwork",
                "-srcfolder",
                args.output,
                # Choose the same filesystem across hosts. APFS formatting can stall
                # on the temporary image before any application files are copied.
                "-fs",
                "HFS+",
                "-format",
                "UDZO",
                str(args.output) + ".dmg",
            ],
            check=True,
        )
