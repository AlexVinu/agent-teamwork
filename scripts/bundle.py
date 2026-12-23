"""Build an offline installation directory from a standalone CPython distribution."""

import argparse
import hashlib
import os
import platform
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WINDOWS = os.name == "nt"
EXE = Path("python.exe" if WINDOWS else "bin/python")


def build(runtime, output):
    runtime = runtime.resolve(strict=True)
    if not (runtime / EXE).is_file() or (runtime / "pyvenv.cfg").exists():
        raise ValueError("Expected a standalone CPython directory")
    if WINDOWS and not (runtime / "pythonw.exe").is_file():
        raise ValueError("Missing windowed Python launcher")
    output.mkdir(parents=True)
    # Copy tracked application files only. Never package a developer's workspace.
    paths = subprocess.check_output(
        ["git", "ls-files", "-z", "--", "plugins", ".agents", ".claude-plugin",
         "scripts", "gemini-extension.json", "LICENSE", "requirements.txt",
         "README.md", "SECURITY.md", "ROADMAP.md", "docs", "Install.*", "Teamwork.*", "pair", "pair.cmd"],
        cwd=ROOT,
    ).decode().rstrip("\0").split("\0")
    for path in paths:
        (output / path).parent.mkdir(exist_ok=True, parents=True)
        shutil.copy2(ROOT / path, output / path)
    embedded = output / "runtime"
    shutil.copytree(runtime, embedded, symlinks=not WINDOWS)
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
        subprocess.run(
            [python, "-I", "-m", "pip", "install", "--disable-pip-version-check",
             "--target", site_dir, "--only-binary=:all:", "--require-hashes",
             *(["--no-deps"] if intel else []), "-r", runtime_pins],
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
                for pattern in ("iroh*", "cryptography*"):
                    for package in site.glob(pattern):
                        if package.is_dir():
                            shutil.copytree(package, target / package.name)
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
    if platform.system() == "Darwin":
        for path in embedded.glob("lib/libpython*.dylib"):
            subprocess.run(["install_name_tool", "-id", "@rpath/" + path.name, path],
                           check=True)
            subprocess.run(["codesign", "--force", "-s", "-", path], check=True)
    for path in embedded.rglob("*"):
        if path.is_symlink():
            if not path.resolve().is_relative_to(embedded) or path.readlink().is_absolute():
                raise ValueError(f"External link in runtime: {path.name}")
        elif path.is_file() and os.fsencode(Path.home()) + os.fsencode(os.sep) in path.read_bytes():
            # Accept only byte-identical upstream wheel files with hosted runner paths.
            if (WINDOWS or platform.system() == 'Darwin') and path.is_relative_to(site_dir):
                name = path.relative_to(site_dir).as_posix()
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                pin = f"# upstream-{name} --hash=sha256:{digest}"
                if pin in (ROOT / "requirements.txt").read_text().splitlines():
                    continue
            raise ValueError(f"Local home path in runtime: {path.name}")
    subprocess.run([python, "-IB", "-c",
                    "import iroh, cryptography, sqlite3, segno; iroh.SecretKey.generate()"], check=True)
    # Exercise relocation and the installed launcher in a fresh temporary home.
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ, HOME=tmp, USERPROFILE=tmp, PIP_NO_INDEX="1")
        subprocess.run([python, "-IB", output / "scripts/install.py", "runtime"],
                       env=env, check=True)
        base = Path(tmp) / ".local/share/codex-teamwork"
        subprocess.run([base / ("pair.cmd" if WINDOWS else "pair"), "--help"],
                       env=env, check=True, stdout=subprocess.DEVNULL)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("runtime", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--dmg", action="store_true")
    args = parser.parse_args()
    if args.dmg:
        from graphical import mac_app
        args.output.mkdir(parents=True)
        build(args.runtime, mac_app(args.output.resolve(), setup=True))
    else:
        build(args.runtime, args.output.resolve())
    if args.dmg:
        subprocess.run(["hdiutil", "create", "-volname", "Agent Teamwork",
                        "-srcfolder", args.output, "-format", "UDZO",
                        str(args.output) + ".dmg"], check=True)
