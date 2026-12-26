"""Local FastMCP endpoint. No HTTP listener, user configuration or tool telemetry."""

import asyncio
import json
import logging
import os
from functools import wraps

from . import __version__, consent, maintenance
from .agents import DESKTOP_CLIENTS, Agent
from .files import check
from .store import Project
from .tools import OPERATIONS, Actions, action, arguments, mcp_error, mcp_output


def endpoint(name):
    # FastMCP reads settings on first import. The project directory can be untrusted.
    os.environ.update(
        FASTMCP_ENV_FILE=os.devnull,
        FASTMCP_TELEMETRY_MODE="off",
        FASTMCP_LOG_ENABLED="false",
        FASTMCP_LOG_LEVEL="CRITICAL",
    )
    from fastmcp import FastMCP
    from fastmcp.exceptions import NotFoundError, ToolError, ValidationError
    from fastmcp.server.middleware import Middleware

    class SafeErrors(Middleware):
        async def on_call_tool(self, context, call_next):
            try:
                return await call_next(context)
            except (NotFoundError, ValidationError):
                # Validation errors include original input, even with mask_error_details.
                raise ToolError(
                    "Неизвестный инструмент или неверные аргументы"
                ) from None

    return FastMCP(
        name,
        version=__version__,
        middleware=[SafeErrors()],
        strict_input_validation=True,
        mask_error_details=True,
        tasks=False,
    )


def create_server(root, provider="codex", expected=None):
    check(provider not in DESKTOP_CLIENTS, "Используйте расширение для чата")
    server = endpoint("codex-pair")
    from fastmcp.exceptions import ToolError

    agent = None
    connecting = asyncio.Lock()

    def register(op):
        # Expose only the bound method's typed arguments. The real project is
        # opened after validation and is never supplied by an MCP client.
        @wraps(getattr(Actions(None), op))
        async def invoke(**kwargs):
            nonlocal agent
            project = None
            try:
                kwargs = arguments(op, kwargs)
                with maintenance.session(f"mcp-{id(asyncio.current_task())}"):
                    async with connecting:
                        if agent is None:
                            agent = await Agent.connect(provider)
                        check(not expected or expected == agent.id, "Сменился аккаунт")
                    project = Project(root, agent=agent)
                    await project.verify()
                    maintenance.ready()
                    if op in consent.WRITES or op == "plan":
                        with project.transaction():
                            if op == "plan":
                                result = await action(project, op, kwargs)
                            else:
                                result = await consent.submit(project, op, kwargs)
                            return mcp_output(project, op, result)
                    if op == "status":
                        consent.expire(project)
                        with project.transaction(write=False):
                            result = await action(project, op, kwargs)
                            result["requests"] = consent.receipts(project, prune=False)
                    else:
                        result = await action(project, op, kwargs)
                    output = mcp_output(project, op, result)
                    consent.remember(project, op, json.loads(output))
                    return output
            except (ValueError, RuntimeError) as exc:
                raise ToolError(mcp_error(exc)) from None
            except Exception:  # noqa: BLE001 - prevent SDK tracebacks with private data
                raise ToolError(
                    "Не удалось выполнить действие. Проверьте проект и вход в клиент."
                ) from None
            finally:
                if project is not None and project.db is not None:
                    project.db.close()

        server.tool(name="pair_" + op, output_schema=None)(invoke)

    for name in OPERATIONS:
        register(name)
    return server


async def serve(root, provider="codex", expected=None):
    # This process is dedicated to stdio. Never echo SDK validation data to stderr.
    logging.disable(logging.CRITICAL)
    server = create_server(root, provider, expected)
    await maintenance.serve_stdio(server, "stdio-" + provider)
