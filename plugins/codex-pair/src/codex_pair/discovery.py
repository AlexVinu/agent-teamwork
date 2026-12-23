"""Find supported CLI entry points without running them or reading credentials."""

import os
import re
import subprocess
import sys
from pathlib import Path

CLIENTS = ("codex", "claude", "gemini")


def folders(home, system):
    for entry in os.get_exec_path():
        if entry and os.path.isabs(entry):
            yield Path(entry)
    yield home / ".local/bin"
    yield home / ".volta/bin"
    yield home / ".bun/bin"
    yield home / ".npm-global/bin"
    if system == "win32":
        local = Path(os.environ.get("LOCALAPPDATA") or home / "AppData/Local")
        roaming = Path(os.environ.get("APPDATA") or home / "AppData/Roaming")
        yield roaming / "npm"
        yield local / "Microsoft/WindowsApps"
        yield local / "Microsoft/WinGet/Links"
        yield local / "Programs/Codex/resources"
        yield local / "Programs/Claude/resources"
        yield home / "scoop/shims"
        yield Path(os.environ.get("ProgramFiles") or "C:/Program Files") / "nodejs"
        return
    yield Path("/usr/local/bin")
    yield Path("/usr/bin")
    if system == "darwin":
        yield Path("/opt/homebrew/bin")
        for place in (Path("/Applications"), home / "Applications", home / "Desktop"):
            yield place / "Codex.app/Contents/Resources"
            yield (
                place
                / "ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS"
            )
    else:
        yield Path("/snap/bin")
        yield home / ".local/share/pnpm"
    locations = home / ".nvm/versions/node"
    if locations.is_dir():
        yield from sorted(locations.glob("v*/bin"), reverse=True)


def desktop_claude(home):
    """Some Macs have an Anthropic-signed Claude Code only inside Claude Desktop."""
    root = home.resolve() / "Library/Application Support/Claude/claude-code"
    try:
        if root.resolve(strict=True) != root:
            return None
        versions = sorted(
            (
                p
                for p in root.iterdir()
                if re.fullmatch(r"[0-9]{1,5}(?:\.[0-9]{1,5}){2}", p.name)
            ),
            key=lambda path: tuple(map(int, path.name.split("."))),
            reverse=True,
        )
    except (OSError, RuntimeError):
        return None
    for version in versions:
        binary = version / "claude.app/Contents/MacOS/claude"
        try:
            if (
                binary.resolve(strict=True) != binary
                or not binary.is_file()
                or not os.access(binary, os.X_OK)
            ):
                continue
            check = subprocess.run(
                [
                    "/usr/bin/codesign",
                    "--verify",
                    "--strict",
                    "-R",
                    (
                        '=anchor apple generic and certificate leaf[subject.OU] = "Q6L2SF6YDW" '
                        'and identifier "com.anthropic.claude-code"'
                    ),
                    str(binary),
                ],
                check=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
            if check.returncode == 0:
                return str(binary)
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            continue
    return None


def find_client(name, *, home=None, system=None):
    if name not in CLIENTS:
        raise ValueError("Неизвестный клиент")
    system = system or sys.platform
    home = home or Path.home()
    for folder in folders(home, system):
        if not folder.is_absolute():
            continue
        for ext in (".exe", ".cmd") if system == "win32" else ("",):
            file = folder / (name + ext)
            if file.is_file() and (system == "win32" or os.access(file, os.X_OK)):
                return str(file)
    if system == "darwin" and name == "claude":
        return desktop_claude(home)
    return None
