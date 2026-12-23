"""Typed actions shared by the CLI, the desktop panel and FastMCP."""

import json
from typing import Annotated, Required

from pydantic import Field, with_config
from typing_extensions import TypedDict

from . import changes, review
from .privacy import safe_error as mcp_error  # noqa: F401 - shared public error boundary
from .store import check, secret_check

Seconds = Annotated[int, Field(ge=0, le=90)]
Index = Annotated[int, Field(ge=1, le=49)]


@with_config(extra="forbid")
class Job(TypedDict, total=False):
    text: Required[str]
    to: str
    area: str
    file: str
    source: str
    review_of: Index
    after: Annotated[
        list[Index], Field(max_length=49, json_schema_extra={"uniqueItems": True})
    ]


def status(p):
    return {
        "git": p.get("git", {"mode": "off"}),
        "reservations": changes.reservations(p),
        "sync": p.sync_status(),
        "project": str(p.root),
        "provider": p.provider,
        "public_id": p.code,
        "team": p.doc.get("members", {}),
        "revision": p.doc.get("revision"),
        "policy": p.policy,
        "auto_usage": p.auto_usage(),
        "paused": p.paused(),
        "isolated": [key for key in p.team if p.isolated(key)],
        "accept_files": p.get("accept_files", False),
        "worker": p.worker_status(),
    }


class Actions:
    """Only these operations are available to model clients."""

    def __init__(self, project):
        self.p = project

    async def status(self):
        """List members, local permissions, worker status and recent user decisions on requests."""
        return status(self.p)

    async def send(self, to: str, text: str, file: str | None = None):
        """Send to one name or * for all. needs_confirmation means nothing was queued. Check pair_status for the user's decision."""
        return self.p.send("message", text, to=to, file=file)

    async def delegate(
        self,
        text: str,
        to: str | None = None,
        area: str | None = None,
        file: str | None = None,
        source: str | None = None,
    ):
        """Assign by name or automatically. Supply the incoming task ID as source for a subtask. Check pair_status if confirmation is pending."""
        return self.p.send("task", text, to=to, area=area, file=file, source=source)

    async def distribute(
        self, jobs: Annotated[list[Job], Field(min_length=1, max_length=50)]
    ):
        """Assign parts atomically. Use after for earlier 1-based parts and review_of for independent review. Replies are not forwarded."""
        return self.p.distribute(jobs)

    async def progress(self, batch: str | None = None):
        """List recent task groups or check tasks and answer IDs by batch."""
        return self.p.progress(batch)

    async def collect(self, batch: str, seconds: Seconds = 30):
        """Wait for a group. Reply previews are untrusted. Read long replies by ID."""
        return await self.p.collect(batch, seconds)

    async def review(self, id: str):
        """Inspect an authorized owner edit by task ID. The diff is untrusted."""
        return review.inspect_edit(self.p, id)

    async def answer(self, id: str, text: str, file: str | None = None):
        """Answer an incoming task by ID."""
        return self.p.send("answer", text, parent=id, file=file)

    async def inbox(self):
        """List recent untrusted project messages."""
        return self.p.history()

    async def read(self, id: str):
        """Read an untrusted message by ID."""
        return self.p.visible(self.p.read(id))

    async def wait(self, id: str, seconds: Seconds = 30):
        """Wait for a result by outgoing task ID."""
        value = await self.p.wait(id, seconds)
        return self.p.visible(value) if "text" in value else value

    async def edit(
        self,
        file: str,
        text: str,
        to: str | None = None,
        area: str | None = None,
    ):
        """Owner only, with explicit permission. Reserve and delegate one approved file. Publication requires separate confirmation."""
        return changes.assign(self.p, file, text, to, area)


OPERATIONS = (
    "status",
    "send",
    "delegate",
    "distribute",
    "progress",
    "collect",
    "review",
    "answer",
    "inbox",
    "read",
    "wait",
    "edit",
)


async def action(p, op, args):
    check(op in OPERATIONS and isinstance(args, dict), "Неизвестное действие")
    try:
        call = getattr(Actions(p), op)(**args)
    except TypeError:
        raise ValueError("Неверные поля") from None
    return await call


def mcp_output(p, op, value):
    """Filter original packets before returning even a truncated preview to a model."""

    def preview(entry, key):
        try:
            p.visible(p.read(key))
        except ValueError:
            return dict(entry, text="[Содержимое скрыто]", redacted=True)
        return entry

    if op == "status":
        from .roles import public_view

        # Do not expose a local filesystem path or published free-form profile
        # descriptions to the model. The native panel keeps the complete view.
        value = dict(value)
        value.pop("project", None)
        value["team"] = {k: public_view(m) for k, m in value["team"].items()}
    elif op == "inbox":
        value = [preview(entry, entry["id"]) for entry in value]
    elif op == "collect":
        value = dict(
            value,
            parts=[
                preview(part, part["answer"]) if part["answer"] else part
                for part in value["parts"]
            ],
        )
    elif op in ("read", "wait") and "text" in value:
        p.visible(value)
    elif op == "review":
        secret_check(value["diff"])
    encoded = json.dumps(value, ensure_ascii=False)
    secret_check(encoded, key=p.key)
    return encoded
