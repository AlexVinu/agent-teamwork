"""Build the two missing Intel macOS libraries with locked Rust dependencies."""

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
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


def build():
    if (
        sys.platform != "darwin"
        or os.uname().machine != "x86_64"
        or sys.prefix == sys.base_prefix
    ):
        raise SystemExit("Требуется отдельная среда Intel Mac")
    env = dict(
        os.environ,
        VIRTUAL_ENV=sys.prefix,
        PATH=sys.prefix + "/bin:" + os.environ["PATH"],
    )
    if "OPENSSL_DIR" not in env and Path("/usr/local/opt/openssl@3").is_dir():
        env["OPENSSL_DIR"] = "/usr/local/opt/openssl@3"
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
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

        shutil.copytree(
            package, Path(sysconfig.get_path("purelib")) / "iroh", dirs_exist_ok=True
        )


if __name__ == "__main__":
    build()
