"""Sign the indexed application files using an offline Ed25519 key."""

import argparse
import getpass
import json
import subprocess
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key

ROOT = Path(__file__).resolve().parents[1]
PREFIX = "plugins/codex-pair/"


def build(files, previous, key):
    raw = json.dumps(
        {"format": "teamwork-app-1", "from": previous, "files": files},
        sort_keys=True,
        ensure_ascii=False,
    ).encode()
    return key.sign(raw) + raw


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("previous")
    parser.add_argument("key", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.key.resolve().is_relative_to(ROOT):
        parser.error("Keep the signing key outside the repository")

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT).decode()

    files = {
        path.removeprefix(PREFIX): git("show", ":" + path)
        for path in git("ls-files", "-z", "--", PREFIX).split("\0")
        if path and path != PREFIX + ".mcp.json"
    }
    key = load_pem_private_key(
        args.key.read_bytes(), getpass.getpass("Key password: ").encode()
    )
    if not isinstance(key, Ed25519PrivateKey):
        parser.error("Expected an encrypted Ed25519 PEM key")
    data = build(files, args.previous, key)
    with args.output.open("xb") as stream:
        stream.write(data)


if __name__ == "__main__":
    main()
