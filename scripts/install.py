"""Install from the local marketplace under the current account, without sudo."""

import json
import os
import platform
import shutil
import subprocess
import sys
import venv
from pathlib import Path

root = Path(__file__).resolve().parents[1]
base = Path.home() / ".local/share/codex-teamwork"
market = base / "market"
plugin = market / "plugins/codex-pair"
python = base / "venv/bin/python"
system = platform.system()
arch = platform.machine().lower()
supported = (system == "Darwin" and arch == "arm64") or (
    system == "Linux" and arch in ("x86_64", "aarch64")
)
if sys.version_info < (3, 11) or not supported:
    sys.exit(
        "Требуются Python 3.11+ и macOS Apple Silicon или Linux x86_64/aarch64 (glibc 2.28+)."
    )
target = sys.argv[1] if len(sys.argv) > 1 else "codex"
if target not in ("codex", "claude", "gemini", "runtime") or len(sys.argv) > 2:
    sys.exit("Выберите codex, claude, gemini или runtime.")
cli = shutil.which(target) if target != "runtime" else None
if target != "runtime" and not cli:
    sys.exit(f"Добавьте {target} в PATH и войдите в клиент.")
os.umask(0o077)
base.mkdir(parents=True, exist_ok=True)
if not python.is_file():
    venv.create(base / "venv", with_pip=True)
subprocess.run(
    [
        python,
        "-m",
        "pip",
        "--disable-pip-version-check",
        "install",
        "--only-binary=:all:",
        "--require-hashes",
        "-r",
        root / "requirements.txt",
    ],
    check=True,
)
for path in [".agents/plugins", "plugins/codex-pair"]:
    shutil.copytree(
        root / path,
        market / path,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", ".mcp.json"),
    )
shutil.copy2(root / "pair", base / "pair")
shutil.copy2(root / "Teamwork.command", base / "Teamwork.command")
if target == "codex":
    mcp = {
        "command": str(python),
        "args": ["-IB", str(plugin / "main.py"), "--provider", "codex", "mcp"],
        "env": {
            "PATH": str(Path(cli).parent)
            + ":/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
        },
        "tool_timeout_sec": 130,
    }
    (plugin / ".mcp.json").write_text(json.dumps({"mcpServers": {"codex_pair": mcp}}))
    subprocess.run([cli, "plugin", "marketplace", "add", str(market)], check=True)
    subprocess.run([cli, "plugin", "add", "codex-pair@codex-pair-local"], check=True)
elif target == "claude":
    for path in [".claude-plugin", "plugins/claude"]:
        shutil.copytree(root / path, market / path, dirs_exist_ok=True)
    subprocess.run([cli, "plugin", "marketplace", "add", str(market)], check=True)
    subprocess.run(
        [cli, "plugin", "install", "agent-teamwork@agent-teamwork"], check=True
    )
elif target == "gemini":
    extension = base / "gemini"
    extension.mkdir(exist_ok=True)
    shutil.copy2(root / "gemini-extension.json", extension)
    subprocess.run([cli, "extensions", "install", str(extension)], check=True)
print("Agent Teamwork установлен. Запустите ./pair ui и выберите аккаунт.")
