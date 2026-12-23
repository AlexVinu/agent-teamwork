"""Build the missing Intel macOS libraries with locked Rust dependencies."""

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REVISION = "66a8d619a4d791d458d582f312df6e0ab42bc541"


def source(folder, name, url):
    pins = (ROOT / "requirements.txt").read_text()
    expected = re.search(
        rf"^# {name}-source --hash=sha256:([a-f0-9]{{64}})$", pins, re.MULTILINE
    )[1]
    archive = folder / (name + ".tgz")
    with (
        urllib.request.urlopen(url, timeout=90) as response,
        archive.open("wb") as target,
    ):
        shutil.copyfileobj(response, target)
    if hashlib.sha256(archive.read_bytes()).hexdigest() != expected:
        raise ValueError(f"Контрольная сумма {name} не совпадает")
    with tarfile.open(archive) as tar:
        tar.extractall(folder, filter="data")


def missing_tools():
    packages = []
    rust = shutil.which("rustc")
    if rust and shutil.which("cargo"):
        version = subprocess.run([rust, "--version"], check=False, capture_output=True, text=True)
        match = re.match(r"rustc (\d+)\.(\d+)", version.stdout)
        if not match or tuple(map(int, match.groups())) < (1, 91):
            packages.append("rust")
    else:
        packages.append("rust")
    openssl = Path(os.environ.get("OPENSSL_DIR") or "/usr/local/opt/openssl@3")
    if not (openssl / "include/openssl/ssl.h").is_file():
        packages.append("openssl@3")
    return packages


def prepare_tools(allowed):
    if subprocess.run(["/usr/bin/xcode-select", "-p"], check=False, capture_output=True).returncode:
        if allowed:
            subprocess.run(["/usr/bin/xcode-select", "--install"], check=False)
        raise SystemExit("Установите инструменты Apple и повторите установку.")
    packages = missing_tools()
    if not packages:
        return
    brew = shutil.which("brew")
    if not allowed or not brew:
        raise SystemExit("Требуются Homebrew и brew install " + " ".join(packages))
    subprocess.run([brew, "install", *packages], check=True)
    if "rust" in packages:
        os.environ["PATH"] = "/usr/local/opt/rust/bin:" + os.environ["PATH"]
    if "openssl@3" in packages:
        os.environ["OPENSSL_DIR"] = "/usr/local/opt/openssl@3"
    if missing_tools():
        raise SystemExit("Не удалось подготовить Rust и OpenSSL 3")


def build_signature():
    digest = hashlib.sha256((ROOT / "requirements.txt").read_bytes())
    digest.update(Path(__file__).read_bytes())
    digest.update(sys.implementation.cache_tag.encode())
    return digest.hexdigest()


def install_iroh_metadata(repo, site):
    """Keep the native binding visible to installer and signed update checks."""
    data = tomllib.loads((repo / "Cargo.toml").read_text())["package"]
    version = data["version"]
    if data["name"] != "iroh-ffi" or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("Unexpected iroh source metadata")
    if not any(line.startswith(f"iroh=={version} ") for line in (ROOT / "requirements.txt").read_text().splitlines()):
        raise ValueError("Mismatched iroh version")
    metadata = site / f"iroh-{version}.dist-info"
    if metadata.is_symlink() or (metadata / "licenses").is_symlink():
        raise ValueError("Unexpected iroh metadata link")
    metadata.mkdir(exist_ok=True)
    licenses = metadata / "licenses"
    licenses.mkdir(exist_ok=True)
    for name in ("LICENSE-APACHE", "LICENSE-MIT"):
        shutil.copyfile(repo / name, licenses / name)
    (metadata / "METADATA").write_text(
        "Metadata-Version: 2.4\nName: iroh\n"
        f"Version: {version}\nLicense-File: LICENSE-APACHE\nLicense-File: LICENSE-MIT\n\n"
    )
    (metadata / "INSTALLER").write_text("agent-teamwork\n")


def build():
    if (
        sys.platform != "darwin"
        or os.uname().machine != "x86_64"
        or sys.prefix == sys.base_prefix
    ):
        raise SystemExit("Требуется отдельная среда Intel Mac")
    marker = Path(sys.prefix) / ".teamwork-intel"
    signature = build_signature()
    if marker.is_file() and marker.read_text() == signature:
        probe = subprocess.run([
            sys.executable, "-IB", "-c",
            ("import iroh, caio; from importlib.metadata import version; version('iroh'); "
             "from cryptography.hazmat.primitives.ciphers.aead import AESGCM; iroh.SecretKey.generate()"),
        ], check=False)
        if probe.returncode == 0:
            return
    prepare_tools("--install-tools" in sys.argv[1:])
    env = dict(
        os.environ,
        VIRTUAL_ENV=sys.prefix,
        OPENSSL_STATIC="1",
        PATH=sys.prefix + "/bin:" + os.environ["PATH"],
    )
    if "OPENSSL_DIR" not in env and Path("/usr/local/opt/openssl@3").is_dir():
        env["OPENSSL_DIR"] = "/usr/local/opt/openssl@3"
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        source(
            folder,
            "caio",
            "https://files.pythonhosted.org/packages/source/c/caio/caio-1.0.0.tar.gz",
        )
        subprocess.run(
            [Path(sys.prefix) / "bin/maturin", "build", "--release", "--locked",
             "--interpreter", sys.executable, "--out", folder / "wheels"],
            cwd=folder / "caio-1.0.0",
            check=True,
            env=env,
        )
        (wheel,) = (folder / "wheels").glob("caio-1.0.0-*.whl")
        subprocess.run(
            [sys.executable, "-I", "-m", "pip", "install", "--no-deps", "--no-index",
             "--force-reinstall", wheel],
            check=True,
            env=env,
        )
        source(
            folder,
            "cryptography",
            "https://files.pythonhosted.org/packages/source/c/cryptography/cryptography-51.0.1.tar.gz",
        )
        subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--force-reinstall",
                "--no-build-isolation",
                "--no-deps",
                "--no-index",
                folder / "cryptography-51.0.1",
            ],
            check=True,
            env=env,
        )
        source(
            folder,
            "iroh",
            f"https://codeload.github.com/n0-computer/iroh-ffi/tar.gz/{REVISION}",
        )
        repo = folder / ("iroh-ffi-" + REVISION)
        env["CARGO_TARGET_DIR"] = str(folder / "target")
        library = folder / "target/release/libiroh_ffi.dylib"
        subprocess.run(
            [
                "cargo",
                "build",
                "--locked",
                "--release",
                "--lib",
                "--bin",
                "uniffi-bindgen",
            ],
            check=True,
            cwd=repo,
            env=env,
        )
        package = folder / "iroh"
        package.mkdir()
        subprocess.run(
            [
                library.parent / "uniffi-bindgen",
                "generate",
                "--library",
                library,
                "--language",
                "python",
                "--out-dir",
                package,
                "--no-format",
            ],
            check=True,
            cwd=repo,
            env=env,
        )
        if not (package / "iroh_ffi.py").is_file():
            raise ValueError("Не удалось собрать привязки iroh")
        (package / "__init__.py").write_text("from .iroh_ffi import *\n")
        shutil.copy2(library, package)
        import sysconfig

        site = Path(sysconfig.get_path("purelib"))
        shutil.copytree(package, site / "iroh", dirs_exist_ok=True)
        install_iroh_metadata(repo, site)
    marker.write_text(signature)


if __name__ == "__main__":
    build()
