"""The MCP endpoint: agents and workflows as tools of one MCP server.

``/api/mcp`` speaks the Streamable HTTP transport of the Model Context
Protocol in its stateless form: every message is one ``POST`` of a JSON-RPC
request (or notification) and every answer is a JSON body. There is no
session (no ``Mcp-Session-Id``), no server-sent stream and no
server-to-client request; ``GET`` and ``DELETE`` answer ``405``, as the
transport allows a server without a stream to.

The server implements ``initialize``, ``ping``, ``tools/list`` and
``tools/call``. The tools are the agents and workflows the caller can use
whose owner switched on ``mcp_enabled``:

- an agent takes ``input`` (a message) and answers with its reply; every
  call starts a new conversation of the caller's;
- a workflow takes its Start step's inputs (its ``input_schema``) and
  answers with its outputs as JSON text. Its run is recorded with the
  mode ``mcp``.

The MCP Python SDK is installed (the client side uses it), but its server
needs its own session manager and lifespan; the handful of messages a
stateless tool server answers are written out here instead, on the
application's own authentication. The SDK's client is what the tests
connect with.

Authentication is the published API's: an API key with ``agents:invoke``
(or no scopes), or a session. Usage is recorded with the entry ``mcp``.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import select

from fim_one.core.assembly.errors import AssemblyRefusal
from fim_one.core.assembly.principal import CallContext
from fim_one.core.assembly.visibility import ResourceKind, list_usable
from fim_one.web.exceptions import AppError
from fim_one.web.services import published_runs as runs

logger = logging.getLogger(__name__)

router = APIRouter(tags=["mcp"])

ENTRY = "mcp"
PATH = "/api/mcp"
# The protocol revisions this server answers in; the newest is offered to a
# client that asks for one it does not know.
SUPPORTED_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
# Tools one listing offers, at most.
MAX_TOOLS = 200

# JSON-RPC error codes.
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


@dataclass(frozen=True)
class Tool:
    name: str
    kind: str  # "agent" | "workflow"
    resource_id: str
    title: str
    description: str
    input_schema: dict[str, Any]

    def as_mcp(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": self.input_schema,
        }


def tool_name(kind: str, name: str, resource_id: str) -> str:
    """A tool name the protocol accepts (``[a-z0-9_]``, at most 64 characters).

    The resource's name, made safe, with the start of its id so two agents
    of the same name stay apart.
    """
    slug = re.sub(r"[^a-z0-9]+", "_", (name or "").lower()).strip("_")[:40]
    short = resource_id.replace("-", "")[:8]
    return "_".join(part for part in (kind, slug, short) if part)[:64]


def _agent_schema(description: str | None) -> dict[str, Any]:
    hint = "The message to send to the agent."
    if description:
        hint += f" The agent: {description[:500]}"
    return {
        "type": "object",
        "properties": {"input": {"type": "string", "description": hint}},
        "required": ["input"],
        "additionalProperties": False,
    }


def _workflow_schema(input_schema: Any) -> dict[str, Any]:
    if isinstance(input_schema, dict) and input_schema.get("type") == "object":
        return dict(input_schema)
    if isinstance(input_schema, dict) and isinstance(input_schema.get("properties"), dict):
        return {"type": "object", **input_schema}
    return {"type": "object", "properties": {}}


async def list_tools(caller: runs.Caller) -> list[Tool]:
    """The agents and workflows offered to *caller* as tools."""
    from fim_one.db import create_session
    from fim_one.db.models import Agent
    from fim_one.db.models.workflow import Workflow
    from fim_one.web.services.feature_flags import (
        SETTING_FEATURE_WORKFLOWS,
        is_feature_enabled,
    )

    ctx = CallContext(principal=caller.principal, binding=None, entry="mcp")
    tools: list[Tool] = []
    async with create_session() as db:
        agents = await list_usable(
            db, ctx, ResourceKind.AGENT, where=(Agent.mcp_enabled.is_(True),)
        )
        for agent in sorted(agents, key=lambda a: (a.name or "", a.id)):
            tools.append(
                Tool(
                    name=tool_name("agent", agent.name, agent.id),
                    kind="agent",
                    resource_id=agent.id,
                    title=agent.name,
                    description=agent.description or f"Ask the agent {agent.name}.",
                    input_schema=_agent_schema(agent.description),
                )
            )
        if await is_feature_enabled(db, SETTING_FEATURE_WORKFLOWS):
            workflows = await list_usable(
                db,
                ctx,
                ResourceKind.WORKFLOW,
                columns=(
                    Workflow.id,
                    Workflow.name,
                    Workflow.description,
                    Workflow.input_schema,
                ),
                where=(Workflow.mcp_enabled.is_(True),),
            )
            for wid, name, description, input_schema in sorted(
                workflows, key=lambda w: (w[1] or "", w[0])
            ):
                tools.append(
                    Tool(
                        name=tool_name("workflow", name, wid),
                        kind="workflow",
                        resource_id=wid,
                        title=name,
                        description=description or f"Run the workflow {name}.",
                        input_schema=_workflow_schema(input_schema),
                    )
                )
    return tools


def _result(message_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": message_id, "result": result}


def _error(message_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": message_id, "error": {"code": code, "message": message}}


def _text(text: str, *, is_error: bool = False, structured: Any = None) -> dict[str, Any]:
    result: dict[str, Any] = {"content": [{"type": "text", "text": text}], "isError": is_error}
    if structured is not None:
        result["structuredContent"] = structured
    return result


async def _call_agent(
    request: Request, caller: runs.Caller, tool: Tool, arguments: dict[str, Any]
) -> dict[str, Any]:
    message = arguments.get("input")
    if not isinstance(message, str) or not message.strip():
        return _text("The argument 'input' is required.", is_error=True)
    started = await runs.start_agent_turn(
        request,
        caller,
        agent_id=tool.resource_id,
        conversation_id=None,
        query=message,
        keep_running=False,
        entry=ENTRY,
    )
    result = await runs.run_turn_to_end(request, started)
    if result.status != "completed":
        return _text(
            f"The agent did not finish ({result.status}"
            + (f", {result.error_code}" if result.error_code else "")
            + ").",
            is_error=True,
            structured={"run_id": result.run_id, "status": result.status},
        )
    return _text(
        result.answer or "",
        structured={
            "run_id": result.run_id,
            "conversation_id": result.conversation_id,
            "answer": result.answer or "",
        },
    )


async def _call_workflow(
    request: Request, caller: runs.Caller, tool: Tool, arguments: dict[str, Any]
) -> dict[str, Any]:
    from fim_one.core.workflow.run_service import RunRefusedError, get_run_service
    from fim_one.db import create_session
    from fim_one.db.models.workflow import Workflow

    async with create_session() as db:
        wf = (
            await db.execute(select(Workflow).where(Workflow.id == tool.resource_id))
        ).scalar_one_or_none()
    if wf is None:
        return _text("The workflow is no longer available.", is_error=True)
    # Started once the session above has given its connection back: starting
    # a run opens sessions of its own (the quota, the run's record), and a
    # call that waited for those while holding one stalls the pool when as
    # many calls arrive together as it has connections.
    try:
        started = await get_run_service().start_run(
            wf,
            caller_id=caller.principal.user_id,
            inputs=arguments,
            mode=runs.workflow_mode(caller, mcp=True),
        )
    except RunRefusedError as exc:
        return _text(f"The run was refused ({exc.error_code}).", is_error=True)
    outcome = await runs.run_workflow_to_end(request, started)
    summary = runs.workflow_result(outcome)
    if outcome.status == "waiting":
        return _text(
            f"The run {outcome.run_id} is waiting for an approval; it goes on once it is decided.",
            structured=summary,
        )
    if outcome.status != "completed":
        return _text(
            f"The run did not finish ({outcome.status}, {summary['error_code']}).",
            is_error=True,
            structured=summary,
        )
    text = json.dumps(outcome.outputs or {}, ensure_ascii=False, default=str)
    return _text(text, structured=summary)


async def _handle(request: Request, caller: runs.Caller, message: dict[str, Any]) -> dict[str, Any] | None:
    """The answer to one JSON-RPC message; ``None`` for a notification."""
    method = message.get("method")
    message_id = message.get("id")
    is_notification = "id" not in message
    if not isinstance(method, str):
        return None if is_notification else _error(message_id, INVALID_REQUEST, "No method")
    if is_notification:
        # notifications/initialized, notifications/cancelled: nothing to answer.
        return None
    params = message.get("params") or {}
    if not isinstance(params, dict):
        return _error(message_id, INVALID_PARAMS, "params must be an object")

    if method == "initialize":
        from fim_one import __version__

        asked = params.get("protocolVersion")
        version = asked if asked in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0]
        return _result(
            message_id,
            {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "FIM One", "version": __version__},
                "instructions": (
                    "Each tool is an agent or a workflow of this FIM One instance. "
                    "Agent tools take a message in 'input' and answer with the agent's reply."
                ),
            },
        )
    if method == "ping":
        return _result(message_id, {})
    if method == "tools/list":
        # The listing is capped; a tool past the cap can still be called by name.
        tools = (await list_tools(caller))[:MAX_TOOLS]
        return _result(message_id, {"tools": [t.as_mcp() for t in tools]})
    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(name, str) or not isinstance(arguments, dict):
            return _error(message_id, INVALID_PARAMS, "name and arguments are required")
        tool = next((t for t in await list_tools(caller) if t.name == name), None)
        if tool is None:
            return _error(message_id, INVALID_PARAMS, f"Unknown tool: {name}")
        try:
            if tool.kind == "agent":
                return _result(message_id, await _call_agent(request, caller, tool, arguments))
            return _result(message_id, await _call_workflow(request, caller, tool, arguments))
        except (AppError, AssemblyRefusal) as exc:
            # A refusal of the run (quota, a turn already running, a word the
            # platform blocks): a tool result the model can read.
            return _result(message_id, _text(f"The call was refused ({exc.error_code}).", is_error=True))
    return _error(message_id, METHOD_NOT_FOUND, f"Method not found: {method}")


@router.post(PATH)
async def mcp_post(request: Request) -> Response:
    """One JSON-RPC message of the Streamable HTTP transport."""
    caller = await runs.authenticate(request)
    try:
        message = json.loads(await request.body() or b"null")
    except ValueError:
        return JSONResponse(_error(None, PARSE_ERROR, "Parse error"), status_code=400)
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        # Batches were dropped from the protocol (2025-06-18).
        return JSONResponse(_error(None, INVALID_REQUEST, "Invalid request"), status_code=400)
    if "method" not in message:
        # A response from the client: this server never asks the client anything.
        return Response(status_code=202)
    try:
        answer = await _handle(request, caller, message)
    except Exception:
        logger.exception("MCP request %s failed", message.get("method"))
        answer = _error(message.get("id"), INTERNAL_ERROR, "Internal error")
    if answer is None:
        return Response(status_code=202)
    return JSONResponse(answer)


@router.get(PATH)
async def mcp_get(request: Request) -> Response:
    """No server-sent stream: ``405``, as the transport allows."""
    await runs.authenticate(request)
    return Response(status_code=405, headers={"Allow": "POST"})


@router.delete(PATH)
async def mcp_delete(request: Request) -> Response:
    """No session to end: ``405``."""
    await runs.authenticate(request)
    return Response(status_code=405, headers={"Allow": "POST"})
