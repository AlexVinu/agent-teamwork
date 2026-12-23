"""Run official CLIs against isolated synthetic Messages/GenerateContent endpoints."""

import asyncio
import json
import os
import sys
import tempfile
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/codex-pair/src"))
from codex_pair import account, cli_process, gemini, model_cli


def frame(kind, **kwargs):
    data = dict(type=kind, **kwargs)
    return ("event: " + kind + "\ndata: " + json.dumps(data) + "\n\n").encode()


def messages_response(text, model):
    return b"".join(
        [
            frame(
                "message_start",
                message={
                    "id": "msg_demo",
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 32, "output_tokens": 0},
                },
            ),
            frame(
                "content_block_start",
                index=0,
                content_block={"type": "text", "text": ""},
            ),
            frame(
                "content_block_delta",
                index=0,
                delta={"type": "text_delta", "text": text},
            ),
            frame("content_block_stop", index=0),
            frame(
                "message_delta",
                delta={"stop_reason": "end_turn", "stop_sequence": None},
                usage={"output_tokens": 2},
            ),
            frame("message_stop"),
        ]
    )


def generate_response(text):
    data = {
        "candidates": [
            {
                "content": {"role": "model", "parts": [{"text": text}]},
                "finishReason": "STOP",
                "index": 0,
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 32,
            "candidatesTokenCount": 2,
            "totalTokenCount": 34,
        },
        "modelVersion": "gemini-2.5-flash",
    }
    return ("data: " + json.dumps(data) + "\n\n").encode()


def validate(data, name, prompt):
    safe = json.dumps(data, ensure_ascii=False)
    assert (
        "unrelated-local-instructions-should-not-leak" not in safe
        and str(Path.home()) not in safe
    )
    assert (
        not data.get("tools")
        or name == "gemini"
        and data["tools"] == [{"functionDeclarations": []}]
    )
    assert "Workspace Directories" not in safe and "Directory Structure" not in safe
    inputs = data["messages" if name == "claude" else "contents"]
    occurrences = 0
    for row in inputs:
        if row.get("role") != "user":
            continue
        parts = row.get("parts", row.get("content", []))
        if isinstance(parts, str):
            occurrences += parts.count(prompt)
        else:
            occurrences += sum(part.get("text", "").count(prompt) for part in parts)
    assert occurrences == 1


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        path = urlsplit(self.path).path
        size = int(self.headers.get("Content-Length", 0))
        if not (0 < size < 2**20):
            self.send_error(400)
            return
        data = json.loads(self.rfile.read(size))
        claude = path == "/v1/messages"
        gem = path.endswith(":streamGenerateContent")
        if not (claude or gem):
            self.send_error(404)
            return
        assert (
            "Authorization" not in self.headers
            or self.headers["Authorization"] == "Bearer fixture"
        )
        for key in ("x-api-key", "x-goog-api-key"):
            assert self.headers.get(key) in (None, "fixture")
        self.server.payloads.append(data)
        assert claude == (self.server.provider == "claude")
        validate(data, self.server.provider, self.server.prompt)
        text = self.server.reply(self.server.prompt)
        body = (
            messages_response(text, data["model"])
            if claude
            else generate_response(text)
        )
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)


@contextmanager
def local_server(name, prompt, reply):
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        server.payloads = []
        server.provider = name
        server.prompt = prompt
        server.reply = reply
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def command(provider, port):
    executable = account.executable(provider)
    if sys.platform == "darwin":
        rules = (
            '(version 1)(allow default)(deny network-outbound (remote ip "*:*"))'
            f'(allow network-outbound (remote ip "localhost:{port}"))'
        )
        return ["/usr/bin/sandbox-exec", "-p", rules, executable]
    return [executable]


def public_inventory(plugin):
    """Only recognize documented, bundled Claude Code components."""
    known = {
        "cc-plugin-" + name
        for name in (
            "sec-default",
            "diff",
            "plan",
            "agents-md",
            "plugin-authoring",
            "telemetry",
            "you-should-know",
            "easel",
        )
    }
    if not isinstance(plugin, dict) or plugin.get("name") not in known:
        return "other"
    name = plugin["name"]
    path = plugin.get("path")
    forms = (
        "builtin",
        "<builtin>",
        "builtin:" + name,
        "builtin://" + name,
        name + "@builtin",
        "",
    )
    return {
        "name": name,
        "path": path if path in forms else "absent" if path is None else "other",
        "builtin": plugin.get("builtin") is True or plugin.get("source") == "builtin",
    }


async def claude(home, server, prompt, *, legacy=False):
    env = account.child_env()
    env.pop("CODEX_HOME", None)
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        CLAUDE_CONFIG_DIR=str(home),
        TMPDIR=str(home),
        TEMP=str(home),
        TMP=str(home),
        DISABLE_AUTOUPDATER="1",
        CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
        CLAUDE_CODE_DISABLE_AUTO_MEMORY="1",
        ANTHROPIC_API_KEY="fixture",
        ANTHROPIC_BASE_URL=f"http://127.0.0.1:{server.server_port}",
    )
    args = model_cli.claude_args()
    # Only the test fixture may use --bare without --restricted. It has no
    # account, no keychain and may only reach the in-process synthetic endpoint.
    if legacy:
        args.remove("--restricted")
    args.append("--bare")
    async with cli_process.child(
        *command("claude", server.server_port), *args, cwd=home, env=env
    ) as proc:
        info = await model_cli.claude_session(proc)
        assert not info["account"].get("email")
        payload = model_cli.frame(
            {
                "type": "user",
                "message": {"role": "user", "content": prompt},
                "parent_tool_use_id": None,
                "session_id": "",
            }
        )
        output = await cli_process.exchange(proc, payload)
        # Report only field counts and known public built-in components.
        for event in model_cli.events(output):
            if event.get("type") == "system" and event.get("subtype") == "init":
                print(
                    "Claude init",
                    {
                        field: len(event[field])
                        if isinstance(event.get(field), list)
                        else "missing"
                        if field not in event
                        else "other"
                        for field in ("tools", "mcp_servers", "plugins", "skills")
                    },
                    flush=True,
                )
                print(
                    "Built-in inventory",
                    [public_inventory(p) for p in event.get("plugins", [])],
                    flush=True,
                )
        return model_cli.claude_result(output)


async def google(home, server, prompt):
    gemini.validate_host()
    cwd, env = gemini.isolated(home)
    settings = gemini.settings()
    # No Google login. Override authentication only in this test directory.
    settings["security"]["auth"].update(
        selectedType="gemini-api-key", enforcedType="gemini-api-key"
    )
    (home / ".gemini/settings.json").write_text(json.dumps(settings), encoding="utf-8")
    env.update(
        GEMINI_API_KEY="fixture",
        GOOGLE_GEMINI_BASE_URL=f"http://127.0.0.1:{server.server_port}",
        GEMINI_CLI_NO_RELAUNCH="1",
        GEMINI_TELEMETRY_ENABLED="false",
        CI="true",
    )
    async with cli_process.child(
        *command("gemini", server.server_port),
        "--admin-policy",
        "no-tools.toml",
        "--model",
        "gemini-2.5-flash",
        "--output-format",
        "json",
        "--prompt",
        "Respond only with text.",
        cwd=cwd,
        env=env,
    ) as proc:
        output = await cli_process.exchange(proc, prompt.encode())
        assert not (home / ".gemini/google_accounts.json").exists()
        return gemini.parse_response(output)


async def run(name, *, legacy=False, reply=lambda prompt: "OK", task=None):
    assert name in ("claude", "gemini")
    prompt = account.prompt_for(task or {"text": "Reply with the word OK."})
    with (
        tempfile.TemporaryDirectory(dir=None if os.name == "nt" else "/tmp") as raw,
        local_server(name, prompt, reply) as server,
    ):
        home = Path(raw).resolve()
        (home / ("CLAUDE.md" if name == "claude" else "GEMINI.md")).write_text(
            "unrelated-local-instructions-should-not-leak"
        )
        async with asyncio.timeout(65):
            result = (
                await claude(home, server, prompt, legacy=legacy)
                if name == "claude"
                else await google(home, server, prompt)
            )
        assert len(server.payloads) == 1
        print(
            name, "local fixture passed, no account, one request, no tools", flush=True
        )
        return result


if __name__ == "__main__":
    assert asyncio.run(run(sys.argv[1], legacy="--legacy" in sys.argv)) == "OK"
