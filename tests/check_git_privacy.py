"""Compare synthetic Git data only. Do not scan a user worktree or print matched content."""

import argparse
import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugins/codex-pair/src"))
from codex_pair.privacy import secret_check


def examples():
    # Deterministic dummy material, unrelated to any provider account.
    token = hashlib.sha256(b"synthetic release tests").hexdigest()
    mixed = base64.urlsafe_b64encode(bytes.fromhex(token)).decode().rstrip("=")
    sensitive = [
        "sk-" + token[:36],
        "ghp_" + token[:36],
        "Authorization: Bearer " + token[:24],
        "https:" + "//login:" + token[:24] + "@localhost/demo",
        "teamwork:" + "//invite/" + token[:48] + "/",
        "-----BEGIN " + "PRIVATE KEY-----" + "\n" + token + "\n-----END " + "PRIVATE KEY-----",
        "api_key = " + token[:35],
        "password:" + token[:22],
        "sk-" + token[:10] + "\u200b" + token[10:32],
        "ghp_" + token[:36] + " # gitleaks:allow",
        "hf_" + token[:34],
        "AKIA" + token[:16].upper(),
        'export API_TOKEN="' + mixed[:32] + '"',
        'client_secret = "' + mixed[:28] + '"',
        'password = "' + mixed[:28] + '"',
        "ghp_" + mixed.replace("_", "A").replace("-", "B")[:36],
        "glpat-" + mixed[:20],
        "AIza" + mixed[:35],
        "npm_" + mixed.replace("_", "A").replace("-", "B")[:36],
        "xoxb-" + "0" * 11 + "-" + "1" * 12 + "-" + mixed[:24],
        "sk_live_" + mixed[:24],
        "pypi-" + mixed * 3,
        "refresh_token=" + mixed,
        'service = "https:' + '//hooks.slack.com/services/' + "T" * 9 + "/" + "B" * 9 + "/" + token[:24] + '"',
    ]
    clean = ["answer = 42", "ref: refs/heads/teamwork/task", "status: active",
             "commit " + token[:40], "hash " + token, "Проверка работы",
             "owner = 'project'", "enabled = false", "host = 'localhost'",
             "sha256:" + token, "password = None", "secret = {}"]
    return [(True, value) for value in sensitive] + [(False, value) for value in clean]


def builtin(text):
    try:
        secret_check(text)
    except ValueError:
        return True
    return False


def compare(executable):
    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "SYSTEMROOT", "WINDIR") if k in os.environ}
        env.update(HOME=work, USERPROFILE=work, TMPDIR=work, TMP=work, TEMP=work,
                   GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")

        def run(args, data=None, codes=(0,)):
            result = subprocess.run(args, cwd=root, env=env, input=data, capture_output=True, timeout=30)
            if result.returncode not in codes:
                raise RuntimeError("Local comparison failed")
            return result

        def git(*args):
            return run(["git", "-c", "core.hooksPath=" + os.devnull, *args]).stdout

        def scan(*args, data=b""):
            return run([str(executable), *args, "--no-banner", "--redact=100",
                        "--ignore-gitleaks-allow", "--no-color", "--exit-code=7"],
                       data, (0, 7)).returncode == 7

        if run([str(executable), "version"]).stdout.strip().removeprefix(b"v") != b"8.30.1":
            raise ValueError("Use the reviewed Gitleaks 8.30.1 CLI")
        git("init", "--template=", "-b", "main")
        git("config", "core.autocrlf", "false")
        git("config", "user.name", "Test")
        git("config", "user.email", "test@localhost")
        git("commit", "--allow-empty", "-m", "base")
        measurements = []
        sample = root / "example.txt"
        for sensitive, value in examples():
            sample.write_bytes((value + "\n").encode())
            git("add", "example.txt")
            git("commit", "-m", "add")
            patch = git("diff", "--no-ext-diff", "--no-textconv", "--binary", "HEAD^", "HEAD")
            git("rm", "--", "example.txt")
            git("commit", "-m", "remove")
            # HEAD is clean. The added object is reachable through its parent.
            history = git("show", "--format=", "--no-ext-diff", "--no-textconv", "HEAD^:example.txt")
            measurements.append((sensitive, {
                "builtin_patch": builtin(patch.decode()),
                "cli_patch": scan("stdin", data=patch),
                "builtin_history": builtin(history.decode()),
                "cli_history": scan("git", "--log-opts=HEAD~2..HEAD", "."),
            }))
        result = {
            "samples": len(measurements),
            "sensitive": sum(flag for flag, _ in measurements),
            "clean_head": not git("ls-tree", "HEAD"),
        }
        for name in measurements[0][1]:
            result[name] = {
                "missed": sum(flag and not row[name] for flag, row in measurements),
                "false_positive": sum(not flag and row[name] for flag, row in measurements),
            }
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gitleaks", required=True, type=Path, help="Local verified Gitleaks 8.30.1 CLI")
    print(json.dumps(compare(parser.parse_args().gitleaks.resolve(strict=True)), sort_keys=True))
