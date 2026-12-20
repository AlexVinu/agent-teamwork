"""Find supported CLI entry points without running them or reading credentials."""

import os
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


def find_client(name, *, home=None, system=None):
    if name not in CLIENTS:
        raise ValueError("Неизвестный клиент")
    system = system or sys.platform
    for folder in folders(home or Path.home(), system):
        if not folder.is_absolute():
            continue
        for ext in (".exe", ".cmd") if system == "win32" else ("",):
            file = folder / (name + ext)
            if file.is_file() and (system == "win32" or os.access(file, os.X_OK)):
                return str(file)
    return None
