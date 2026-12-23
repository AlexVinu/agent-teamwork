"""Create and smoke-test local installer packages. No signing or publication."""

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bundle import ROOT, build


def appimage(bundle, output):
    import hashlib
    import urllib.request

    arch = platform.machine()
    pins = (ROOT / "requirements.txt").read_text().splitlines()
    for name, repo, tag, suffix in (
        ("appimagetool", "appimagetool", "1.9.1", ".AppImage"),
        ("runtime", "type2-runtime", "20251108", ""),
    ):
        asset = f"{name}-{arch}"
        url = f"https://github.com/AppImage/{repo}/releases/download/{tag}/{asset}{suffix}"
        with urllib.request.urlopen(url, timeout=90) as response:
            data = response.read(64 * 1024 * 1024)
        if f"# {asset} --hash=sha256:{hashlib.sha256(data).hexdigest()}" not in pins:
            raise ValueError(f"Checksum mismatch: {asset}")
        (bundle.parent / name).write_bytes(data)
    tool = bundle.parent / "appimagetool"
    tool.chmod(0o700)
    app = bundle.parent / "AgentTeamwork.AppDir"
    app.mkdir()
    shutil.copytree(bundle, app / "teamwork", symlinks=True)
    shutil.copy2(bundle / "plugins/codex-pair/ui/teamwork.svg", app / "teamwork.svg")
    (app / "teamwork.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Agent Teamwork Setup\n"
        "Exec=AppRun\nIcon=teamwork\nTerminal=false\nCategories=Development;\n"
    )
    launcher = app / "AppRun"
    launcher.write_text(
        '#!/bin/sh\nset -eu\ncd "$(dirname "$0")/teamwork"\n'
        'if [ "${1-}" = --runtime ]; then exec ./pair install runtime; fi\n'
        'exec ./pair install graphical\n'
    )
    launcher.chmod(0o755)
    image = output / f"Agent-Teamwork-{arch}.AppImage"
    subprocess.run(
        [tool, "--appimage-extract-and-run", "--runtime-file",
         bundle.parent / "runtime", app, image],
        env=dict(os.environ, ARCH=arch), check=True,
    )
    env = dict(os.environ, HOME=str(bundle.parent / "app-home"), PIP_NO_INDEX="1")
    subprocess.run([image, "--appimage-extract-and-run", "--runtime"], env=env, check=True)
    subprocess.run([Path(env["HOME"]) / ".local/share/codex-teamwork/pair", "--help"],
                   env=env, check=True)


def deb(bundle, output, version):
    version = version.replace("-", "~", 1)
    arch = {"x86_64": "amd64", "aarch64": "arm64"}[platform.machine()]
    package = output / f"agent-teamwork_{version}_{arch}.deb"
    staging = bundle.parent / "deb"
    metadata = staging / "DEBIAN"
    metadata.mkdir(parents=True)
    (metadata / "control").write_text(
        f"Package: agent-teamwork-installer\nVersion: {version}\nArchitecture: {arch}\n"
        "Maintainer: Agent Teamwork\nSection: devel\nPriority: optional\n"
        "Depends: libc6 (>= 2.28), libx11-6, libxft2, libxss1, libxext6, libxrender1\nDescription: Offline Agent Teamwork setup wizard\n"
    )
    folder = staging / "opt/agent-teamwork"
    folder.parent.mkdir()
    bundle.rename(folder)
    launcher = staging / "usr/bin/agent-teamwork-install"
    launcher.parent.mkdir(parents=True)
    launcher.write_text('#!/bin/sh\nexec /opt/agent-teamwork/pair install graphical\n')
    launcher.chmod(0o755)
    entry = staging / "usr/share/applications/agent-teamwork-setup.desktop"
    entry.parent.mkdir(parents=True)
    entry.write_text("[Desktop Entry]\nType=Application\nName=Agent Teamwork Setup\n"
                     "Exec=/usr/bin/agent-teamwork-install\nTerminal=false\nCategories=Development;\n")
    subprocess.run(["dpkg-deb", "--root-owner-group", "--build", staging, package], check=True)
    unpacked = bundle.parent / "unpacked"
    subprocess.run(["dpkg-deb", "--extract", package, unpacked], check=True)
    env = dict(os.environ, HOME=str(bundle.parent / "home"), PIP_NO_INDEX="1")
    subprocess.run([unpacked / "opt/agent-teamwork/pair", "install", "runtime"],
                   env=env, check=True)
    subprocess.run([Path(env["HOME"]) / ".local/share/codex-teamwork/pair", "--help"],
                   env=env, check=True)


def exe(bundle, output, version):
    compiler = shutil.which("iscc") or str(
        Path(os.environ["ProgramFiles(x86)"]) / "Inno Setup 6/ISCC.exe"
    )
    subprocess.run(
        [compiler, "/Qp", f"/DVersion={version}", f"/DBundle={bundle}",
         f"/DOutDir={output}", ROOT / "scripts/windows.iss"], check=True,
    )
    # Exercise silent runtime-only setup in a clean, disposable profile.
    home = bundle.parent / "profile"
    home.mkdir()
    env = dict(os.environ, USERPROFILE=str(home), HOME=str(home), PIP_NO_INDEX="1")
    subprocess.run([output / "Agent-Teamwork-windows-x64.exe", "/VERYSILENT",
                    "/SUPPRESSMSGBOXES", "/NORESTART"], env=env, check=True, timeout=300)
    subprocess.run([home / ".local/share/codex-teamwork/pair.cmd", "--help"],
                   env=env, check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("runtime", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    version = json.loads((ROOT / "gemini-extension.json").read_bytes())["version"]
    package = {"Linux": deb, "Windows": exe}[platform.system()]
    args.output.mkdir(parents=True)
    with tempfile.TemporaryDirectory() as tmp:
        bundle = Path(tmp).resolve() / "bundle"
        build(args.runtime, bundle)
        if platform.system() == "Linux":
            appimage(bundle, args.output.resolve())
        package(bundle, args.output.resolve(), version)
