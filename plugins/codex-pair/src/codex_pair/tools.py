"""Typed actions shared by the CLI, the desktop panel and FastMCP."""

import inspect
import json
import shutil
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import ConfigDict, Field, ValidationError, create_model

from . import changes, jobs, review
from .jobs import File, Job as Job, Jobs, Name, Proposal, Source, TaskLimit, Text
from .privacy import safe_error as mcp_error  # noqa: F401 - shared public error boundary
from .store import check, secret_check

Seconds = Annotated[int, Field(strict=True, ge=0, le=90)]


def status(p):
    with p.transaction(write=False):
        return _status(p)


def _status(p):
    from . import git_sandbox, git_tasks, governance, project_removal

    doc = p.doc
    return {
        "git": p.get("git", {"mode": "off"}),
        "git_runtime": {"git": bool(shutil.which("git")), "gh": bool(shutil.which("gh")),
                        "test_isolation": git_sandbox.backend()},
        "git_tasks": git_tasks.cards(p),
        "reservations": changes.reservations(p),
        "sync": p.sync_status(),
        "project": str(p.root),
        "provider": p.provider,
        "public_id": p.code,
        **({"connection": doc["project"], "directory": doc["directory"], "heads": governance.heads(doc)}
           if "project" in doc else {}),
        "team": doc.get("members", {}),
        "revision": doc.get("revision"),
        "policy": p.policy,
        "auto_usage": p.auto_usage(),
        "paused": p.paused(),
        **({"membership": "removed"} if p.get(project_removal.RECEIPT) else {}),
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

    async def send(self, to: Name | Literal["*"], text: Text, file: File | None = None):
        """Send to one name or * for all. needs_confirmation means nothing was queued. Check pair_status for the user's decision."""
        return self.p.send("message", text, to=to, file=file)

    async def delegate(
        self,
        text: Text,
        to: Name | None = None,
        area: Name | None = None,
        file: File | None = None,
        source: Source | None = None,
    ):
        """Assign by name or automatically. Supply the incoming task ID as source for a subtask. Check pair_status if confirmation is pending."""
        return self.p.send("task", text, to=to, area=area, file=file, source=source)

    async def blender(self, to: Name, text: Text, area: Name | None = None):
        """As a project head request a Blender model from one enabled artist. Give a design brief, never code. Use pair_wait for the Git commit with .blend and .glb. The bundle stays in the local inbox for the human to save. No automatic import."""
        from . import blender_assets

        return blender_assets.request(self.p, to, text, area)

    async def distribute(self, jobs: Jobs):
        """Assign parts atomically. Use after for earlier 1-based parts and review_of for independent review. Replies are not forwarded."""
        return self.p.distribute(jobs)

    async def plan(self, draft: Proposal, max_tasks: TaskLimit, max_per_agent: TaskLimit | None = None,
                   request_review: Annotated[bool, Field(strict=True)] = False):
        """Check a named draft in any order. Each part needs id, text and criteria. Use after or review_of with IDs. Limits count tasks, not provider quota. Preview only by default. request_review=true asks a human to approve all deliveries. Never sends directly."""
        from . import consent

        return await consent.model_plan(self.p, draft, max_tasks, max_per_agent, request_review)

    async def progress(self, batch: Source | None = None):
        """List recent task groups or check tasks and answer IDs by batch."""
        return self.p.progress(batch)

    async def collect(self, batch: Source, seconds: Seconds = 30):
        """Wait for a group. Reply previews are untrusted. Read long replies by ID."""
        return await self.p.collect(batch, seconds)

    async def review(self, id: Source):
        """Inspect a one-file or multi-file agent proposal by task ID. The diff is untrusted."""
        from . import git_edits, git_tasks

        if self.p.get(git_tasks.PREFIX + id, {}).get("scope") == "agent":
            return git_edits.inspect(self.p, id)
        return review.inspect_edit(self.p, id)

    async def answer(self, id: Source, text: Text, file: File | None = None):
        """Answer an incoming task by ID."""
        return self.p.send("answer", text, parent=id, file=file)

    async def inbox(self):
        """List recent untrusted project messages."""
        return self.p.history()

    async def read(self, id: Source):
        """Read an untrusted message by ID."""
        return self.p.visible(self.p.read(id))

    async def wait(self, id: Source, seconds: Seconds = 30):
        """Wait for a result by outgoing task ID."""
        value = await self.p.wait(id, seconds)
        return self.p.visible(value) if "text" in value else value

    async def edit(
        self,
        file: File,
        text: Text,
        to: Name | None = None,
        area: Name | None = None,
        also: Annotated[list[File], Field(strict=True, max_length=19)] | None = None,
        create_script: Annotated[bool, Field(strict=True)] = False,
    ):
        """Request a Git proposal. also=[] allows a diff. For a new Unity script use create_script=true and an unused Assets/*.cs path. Then also contains read-only context. Requires owner approval."""
        return changes.assign(self.p, file, text, to, area, also=also, create_script=create_script)


OPERATIONS = (
    "status",
    "send",
    "delegate",
    "blender",
    "distribute",
    "plan",
    "progress",
    "collect",
    "review",
    "answer",
    "inbox",
    "read",
    "wait",
    "edit",
)


@lru_cache(maxsize=len(OPERATIONS))
def _schema(op):
    """Derive strict local input models from the same signatures used by FastMCP."""
    parameters = inspect.signature(getattr(Actions(None), op)).parameters
    fields = {
        key: (field.annotation, ... if field.default is inspect.Parameter.empty else field.default)
        for key, field in parameters.items()
    }
    return create_model(
        op.title() + "Arguments",
        __config__=ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True),
        **fields,
    )


def arguments(op, args):
    """Validate before login or consent. No caller-supplied approvals or project."""
    check(isinstance(op, str) and op in OPERATIONS and isinstance(args, dict),
          "Неизвестное действие")
    try:
        clean = _schema(op).model_validate(args).model_dump(exclude_unset=True)
    except ValidationError:
        raise ValueError("Неверные поля") from None
    if op == "distribute":
        for index, job in enumerate(clean["jobs"], 1):
            jobs.references(job, index)
    if op == "plan":
        jobs.proposed(clean["draft"], clean["max_tasks"], clean.get("max_per_agent"))
    if op == "delegate":
        check(not (clean.get("file") and clean.get("source")),
              "Повторное делегирование только текстом")
    return clean


async def action(p, op, args):
    clean = arguments(op, args)
    return await getattr(Actions(p), op)(**clean)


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
        if "connection" in value:
            value["connection"] = {k: value["connection"][k] for k in ("id", "visibility")}
            value["directory"] = [{"name": entry["name"]} for entry in value["directory"]]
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
