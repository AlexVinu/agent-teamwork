"""Inspect a real CLI request to a local fixture, without an account or API key."""

import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/codex-pair/src"))
from codex_pair import account, cli_process, codex_profile, model_cli


def response_events(reply="OK"):
    item = {
        "type": "message",
        "id": "msg_demo",
        "role": "assistant",
        "status": "completed",
        "phase": "final_answer",
        "content": [{"type": "output_text", "text": reply, "annotations": []}],
    }
    response = {
        "id": "resp_demo",
        "model": "gpt-5.4",
        "status": "in_progress",
        "output": [],
    }
    complete = dict(
        response,
        status="completed",
        output=[item],
        usage={"input_tokens": 10, "output_tokens": 1, "total_tokens": 11},
    )
    for kind, data in [
        ("response.created", {"response": response}),
        (
            "response.output_item.added",
            {"output_index": 0, "item": dict(item, content=[], status="in_progress")},
        ),
        (
            "response.output_text.delta",
            {
                "item_id": "msg_demo",
                "output_index": 0,
                "content_index": 0,
                "delta": reply,
            },
        ),
        ("response.output_item.done", {"output_index": 0, "item": item}),
        ("response.completed", {"response": complete}),
    ]:
        yield (
            "event: " + kind + "\ndata: " + json.dumps(dict(type=kind, **data)) + "\n\n"
        ).encode()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        assert self.path == "/v1/responses" and "Authorization" not in self.headers
        size = int(self.headers["Content-Length"])
        assert 0 < size < 2**20
        self.server.payloads.append(json.loads(self.rfile.read(size)))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(b"".join(response_events(getattr(self.server, "reply", "OK"))))


def fixture_args(argv, port):
    assert argv == model_cli.codex_args()
    args = argv[:-1]
    args[args.index('model_provider="openai"')] = 'model_provider="fixture"'
    args[args.index('cli_auth_credentials_store="keyring"')] = (
        'cli_auth_credentials_store="ephemeral"'
    )
    args += [
        "-c",
        'model="gpt-5.4"',
        "-c",
        'model_providers.fixture={name="fixture",base_url="http://127.0.0.1:'
        + str(port)
        + '/v1",wire_api="responses",requires_openai_auth=false,'
        "supports_websockets=false,request_max_retries=0,stream_max_retries=0}",
        "-",
    ]
    return args


def validate(server, root, canary, prompt):
    assert len(server.payloads) == 1
    data = server.payloads[0]
    text = json.dumps(data, ensure_ascii=False)
    assert canary not in text and str(root) not in text
    messages = [item for item in data["input"] if item.get("role") == "user"]
    assert len(messages) == 1
    assert [x.get("text") for x in messages[0]["content"]] == [prompt]
    for tool in data.get("tools", []):
        # Some builds list the noninteractive clarification UI unconditionally.
        # The output parser rejects any attempt to actually use it.
        assert tool.get("type") == "namespace" and tool.get("name") == "message_user"
        assert [fn.get("name") for fn in tool["tools"]] == ["request_user_input"]


async def run():
    with (
        tempfile.TemporaryDirectory() as folder,
        HTTPServer(("127.0.0.1", 0), Handler) as server,
    ):
        server.payloads = []
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        root = Path(folder).resolve()
        source = root / "regular"
        source.mkdir(mode=0o700)
        canary = "personal-settings-should-stay-local"
        (source / "AGENTS.md").write_text(canary)
        try:
            with (
                patch.dict(os.environ, {"CODEX_HOME": str(source)}),
                codex_profile.session(root, create=True) as (command, tmp, env),
            ):
                isolated = Path(env["CODEX_HOME"])
                assert isolated != source
                # A fixture skill path may never enter the prompt automatically.
                skill = isolated / "skills/fixture"
                skill.mkdir(mode=0o700, parents=True)
                (skill / "SKILL.md").write_text(
                    f"---\nname: fixture\ndescription: {canary}\n---\n{canary}\n"
                )
                # An entirely synthetic provider with no credential store or retries.
                args = fixture_args(model_cli.codex_args(), server.server_port)
                prompt = account.prompt_for({"text": "Reply with the word OK"})
                async with cli_process.child(command, *args, cwd=tmp, env=env) as proc:
                    output = await cli_process.exchange(proc, prompt.encode())
                assert model_cli.codex_result(output) == "OK"
        finally:
            server.shutdown()
            server_thread.join()
        validate(server, root, canary, prompt)
        print(
            "Codex local fixture passed, one user message, no global instructions, no account"
        )
