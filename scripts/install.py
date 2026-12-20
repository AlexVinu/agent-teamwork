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
if (
    sys.version_info < (3, 11)
    or platform.system() != "Darwin"
    or platform.machine() != "arm64"
):
    sys.exit("Требуются macOS Apple Silicon и Python 3.11+ для arm64.")
codex = shutil.which("codex")
if not codex:
    sys.exit("Добавьте codex в PATH и войдите через ChatGPT.")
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
        ignore=shutil.ignore_patterns("__pycache__"),
    )
shutil.copy2(root / "pair", base / "pair")
mcp = {
    "command": str(python),
    "args": ["-IB", str(plugin / "main.py"), "mcp"],
    "env": {
        "PATH": str(Path(codex).parent)
        + ":/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
    },
    "tool_timeout_sec": 130,
}
(plugin / ".mcp.json").write_text(json.dumps({"mcpServers": {"codex_pair": mcp}}))
subprocess.run([codex, "plugin", "marketplace", "add", str(market)], check=True)
subprocess.run([codex, "plugin", "add", "codex-pair@codex-pair-local"], check=True)
print(
    "Agent Teamwork установлен. Откройте новый чат в папке проекта. Команда для терминала:",
    base / "pair",
)
