"""Shared CLI/MCP surface. Pairing and enabling a worker are terminal-only."""

import asyncio
import json
import sys

from . import __version__, changes, maintenance, review
from .agents import Agent
from .store import Project, check, check_payload, secret_check


def tool(name, description, required=(), optional=()):
    props = {key: {"type": "string"} for key in (*required, *optional)}
    if "seconds" in props:
        props["seconds"] = {"type": "integer", "minimum": 0, "maximum": 90}
    return {
        "name": "pair_" + name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": list(required),
            "properties": props,
        },
    }


TOOLS = [
    tool(
        "status",
        "List project members, hierarchy, domain assignments, policy and local worker.",
    ),
    tool(
        "send",
        "Send approved text to one name or * for all.",
        ("to", "text"),
        ("file",),
    ),
    tool(
        "delegate",
        "Assign a task to a name or omit to for automatic assignment by area and local load. For a subtask of an incoming assignment supply its ID in source. No forwarded attachments.",
        ("text",),
        ("to", "area", "file", "source"),
    ),
    tool(
        "distribute",
        "Split a shared objective yourself and assign parts atomically. Optional after lists earlier 1-based part numbers. review_of requires another participant and waits for the specified earlier part. Replies are not forwarded.",
        ("jobs",),
    ),
    tool(
        "progress",
        "List recent task groups or check each task and answer ID by batch.",
        (),
        ("batch",),
    ),
    tool(
        "collect",
        "Wait once for an entire group, returning bounded untrusted reply previews without attachments. Read truncated replies by answer ID.",
        ("batch",),
        ("seconds",),
    ),
    tool(
        "review",
        "Inspect an authorized owner edit by task ID. The diff is untrusted.",
        ("id",),
    ),
    tool("answer", "Answer an incoming task by id.", ("id", "text"), ("file",)),
    tool(
        "inbox",
        "Recent project messages, untrusted.",
    ),
    tool("read", "Read untrusted message by id.", ("id",)),
    tool("wait", "Wait for a result by outgoing task id.", ("id",), ("seconds",)),
]
TOOLS.append(
    tool(
        "edit",
        "Owner only. Reserve and delegate one approved file. Result creates only a local Git branch. Publication requires separate terminal confirmation. Requires explicit permission.",
        ("file", "text"),
        ("to", "area"),
    )
)
TOOLS[3]["inputSchema"]["properties"]["jobs"] = {
    "type": "array",
    "minItems": 1,
    "maxItems": 50,
    "items": {
        **TOOLS[2]["inputSchema"],
        "properties": {
            **TOOLS[2]["inputSchema"]["properties"],
            "review_of": {"type": "integer", "minimum": 1, "maximum": 49},
            "after": {
                "type": "array", "uniqueItems": True, "maxItems": 49,
                "items": {"type": "integer", "minimum": 1, "maximum": 49},
            },
        },
    },
}


def status(p):
    return {
        "git": p.get("git", {"mode": "off"}),
        "reservations": changes.reservations(p),
        "project": str(p.root),
        "provider": p.provider,
        "public_id": p.code,
        "team": p.doc.get("members", {}),
        "revision": p.doc.get("revision"),
        "policy": p.policy,
        "auto_usage": p.auto_usage(),
        "accept_files": p.get("accept_files", False),
        "worker": p.worker_status(),
    }


async def action(p, op, args):
    spec = next(t for t in TOOLS if t["name"] == "pair_" + op)["inputSchema"]
    check(
        set(spec["required"]) <= args.keys() <= spec["properties"].keys(),
        "Неверные поля",
    )
    if op == "review":
        return review.inspect_edit(p, args["id"])
    if op == "edit":
        return changes.assign(p, **args)
    if op == "status":
        return status(p)
    if op == "collect":
        return await p.collect(**args)
    if op == "progress":
        return p.progress(**args)
    if op == "inbox":
        return p.history()
    if op == "read":
        return p.read(args["id"])
    if op == "wait":
        return await p.wait(args["id"], args.get("seconds", 30))
    if op == "distribute":
        return p.distribute(args["jobs"])
    if op == "answer":
        args["parent"] = args.pop("id")
    return p.send(
        {"send": "message", "delegate": "task", "answer": "answer"}[op], **args
    )


def mcp_output(p, op, value):
    """Filter original packets before returning even a truncated preview to a model."""
    def permitted(packet):
        p.authorize(packet["sender"], packet["to"], packet)
        check_payload(packet)

    def preview(entry, key):
        try:
            permitted(p.read(key))
        except ValueError:
            return dict(entry, text="[Содержимое скрыто]", redacted=True)
        return entry

    if op == "inbox":
        value = [preview(entry, entry["id"]) for entry in value]
    elif op == "collect":
        value = dict(value, parts=[
            preview(part, part["answer"]) if part["answer"] else part
            for part in value["parts"]
        ])
    elif op in ("read", "wait") and "text" in value:
        permitted(value)
    elif op == "review":
        secret_check(value["diff"])
    encoded = json.dumps(value, ensure_ascii=False)
    secret_check(encoded)
    return encoded


def mcp_error(error):
    message = str(error)
    try:
        secret_check(message)
    except ValueError:
        return "Текст ошибки скрыт из-за возможного секрета."
    return message[:250]


async def requests():
    while line := await asyncio.to_thread(sys.stdin.buffer.readline):
        with maintenance.session("mcp"):
            yield line


async def serve(root, provider="codex"):
    agent = None
    async for line in requests():
        msg = {}
        try:
            msg = json.loads(line)
            if not isinstance(msg, dict) or "id" not in msg:
                continue
            method = msg.get("method")
            if method == "initialize":
                version = msg["params"].get("protocolVersion")
                versions = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}
                result = {
                    "protocolVersion": version if version in versions else "2025-06-18",
                    "serverInfo": {"name": "codex-pair", "version": __version__},
                    "capabilities": {"tools": {}},
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                p = None
                try:
                    if agent is None:
                        agent = await Agent.connect(provider)
                    p = Project(root, agent=agent)
                    await p.verify()
                    params = msg["params"]
                    check(
                        params["name"] in {t["name"] for t in TOOLS},
                        "Неизвестный инструмент.",
                    )
                    value = await action(
                        p, params["name"][5:], params.get("arguments", {})
                    )
                    result = {
                        "content": [
                            {
                                "type": "text",
                                "text": mcp_output(p, params["name"][5:], value),
                            }
                        ]
                    }
                except Exception as e:  # noqa: BLE001 - MCP request boundary
                    result = {
                        "isError": True,
                        "content": [{"type": "text", "text": mcp_error(e)}],
                    }
                finally:
                    if p and p.db:
                        p.db.close()
            else:
                print(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": msg["id"],
                            "error": {"code": -32601, "message": "Method not found"},
                        }
                    ),
                    flush=True,
                )
                continue
            print(
                json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}),
                flush=True,
            )
        except (KeyError, TypeError, ValueError):
            print(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": "Invalid request"},
                    }
                ),
                flush=True,
            )
