import json
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class Install(unittest.TestCase):
    def test_linux_platforms(self):
        for arch in ("x86_64", "aarch64"):
            with (
                patch("platform.system", return_value="Linux"),
                patch("platform.machine", return_value=arch),
            ):
                self.test_clients()

    def test_clients(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(Path, "home", return_value=Path(tmp)),
            patch("os.umask"),
            patch("venv.create"),
            patch("shutil.which", side_effect=lambda name: "/bin/" + name),
            patch("subprocess.run") as run,
            patch("builtins.print"),
        ):
            base = Path(tmp) / ".local/share/codex-teamwork"
            for provider in ("runtime", "codex", "claude", "gemini"):
                run.reset_mock()
                with patch("sys.argv", ["install.py", provider]):
                    runpy.run_path(str(ROOT / "scripts/install.py"))
                commands = [call.args[0] for call in run.call_args_list]
                self.assertIn("--require-hashes", commands[0])
                self.assertTrue((base / "pair").is_file())
                self.assertTrue((base / "Teamwork.command").is_file())
                self.assertTrue(
                    (
                        base
                        / "market/plugins/codex-pair/skills/teamwork-settings/SKILL.md"
                    ).is_file()
                )
                if provider == "runtime":
                    self.assertEqual(len(commands), 1)
                    continue
                self.assertEqual(commands[-1][0], "/bin/" + provider)
                manifest = (
                    base
                    / {
                        "codex": "market/plugins/codex-pair/.mcp.json",
                        "claude": "market/plugins/claude/.mcp.json",
                        "gemini": "gemini/gemini-extension.json",
                    }[provider]
                )
                info = json.loads(manifest.read_text())
                server = next(iter(info["mcpServers"].values()))
                self.assertIn(
                    "--provider " + provider + " mcp", " ".join(server["args"])
                )
                if provider == "claude":
                    catalog = json.loads(
                        (base / "market/.claude-plugin/marketplace.json").read_text()
                    )
                    self.assertEqual(
                        catalog["plugins"][0]["source"], "./plugins/claude"
                    )
            self.assertIn(
                "tool_timeout_sec",
                (base / "market/plugins/codex-pair/.mcp.json").read_text(),
            )
