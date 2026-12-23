"""The published API: agents and workflows as stable HTTP endpoints.

Each agent and workflow the caller can use (owned, subscribed or shared to
them, published and switched on, as in the portal) is reachable at:

- ``POST /api/v1/agents/{id}/invoke``: runs one turn and answers with the
  result (JSON).
- ``POST /api/v1/agents/{id}/invoke/stream``: the same turn as server-sent
  events, the chat stream's own.
- ``POST /api/v1/agents/{id}/invoke/async``: admits the turn, answers
  ``202`` with its run id; the turn runs without the connection
  (``keep_running``) and ``GET /api/v1/runs/{run_id}`` reports it.

The same three exist for workflows (``/api/v1/workflows/{id}/invoke``...),
with ``inputs`` for the workflow's Start step. ``POST
/api/v1/runs/{run_id}/cancel`` stops a run.

Authentication is an API key (``Authorization: Bearer fim_...``); a key
with scopes needs ``agents:invoke``. A signed-in session works as well.
Usage is recorded as the key owner's, with the entry ``api``.

The owner's switches for the MCP endpoint, and the embed keys an agent is
offered through, are under ``/api/publishing`` (portal sessions).
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncGenerator
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core.audit import actions
from fim_one.core.audit import writer as audit
from fim_one.db import get_session
from fim_one.db.models import Agent, User
from fim_one.db.models.workflow import Workflow
from fim_one.web.auth import get_current_user
from fim_one.web.exceptions import AppError
from fim_one.web.schemas.common import ApiResponse
from fim_one.web.services import published_runs as runs
from fim_one.web.services.feature_flags import require_workflows_enabled

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["published"])
settings_router = APIRouter(prefix="/api/publishing", tags=["publishing"])
# Every route that starts a workflow run is declared on this router: with
# the Workflows module switched off they answer 404 ``module_disabled``,
# like the portal's workflow routes (the same dependency).
workflow_router = APIRouter(
    prefix="/workflows", dependencies=[Depends(require_workflows_enabled)]
)

ENTRY = "api"


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class AgentInvokeRequest(BaseModel):
    """One message to an agent."""

    input: str = Field(min_length=1, max_length=runs.MAX_INPUT_CHARS)
    conversation_id: str | None = Field(
        default=None,
        description=(
            "Continue this conversation (one of the caller's, with the same agent). "
            "Without it a new conversation is started."
        ),
    )


class WorkflowInvokeRequest(BaseModel):
    """The inputs of a workflow's Start step."""

    inputs: dict[str, Any] = Field(default_factory=dict)


class AgentInvokeResponse(BaseModel):
    run_id: str | None
    kind: Literal["agent"] = "agent"
    conversation_id: str
    status: str
    answer: str | None = None
    error_code: str | None = None
    usage: dict[str, Any] | None = None


class WorkflowInvokeResponse(BaseModel):
    run_id: str
    kind: Literal["workflow"] = "workflow"
    status: str
    outputs: dict[str, Any] | None = None
    error_code: str | None = None
    duration_ms: int | None = None


class AsyncSubmitResponse(BaseModel):
    run_id: str
    kind: Literal["agent", "workflow"]
    status: str
    conversation_id: str | None = None
    status_url: str


class RunStatusResponse(BaseModel):
    run_id: str
    kind: Literal["agent", "workflow"]
    status: str
    conversation_id: str | None = None
    workflow_id: str | None = None
    answer: str | None = None
    outputs: dict[str, Any] | None = None
    error_code: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    duration_ms: int | None = None


_STREAM_HEADERS = {"X-Accel-Buffering": "no", "Cache-Control": "no-cache, no-store"}


def _sse(event: str, data: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


# ---------------------------------------------------------------------------
# Agents
# ---------------------------------------------------------------------------


@router.post("/agents/{agent_id}/invoke", response_model=AgentInvokeResponse)
async def invoke_agent(
    agent_id: str, body: AgentInvokeRequest, request: Request
) -> AgentInvokeResponse:
    """Run one turn of the agent and answer with its result.

    The connection is held for the whole turn; a client that goes away
    stops it, and so does the time limit of an invoke
    (``PUBLISHED_INVOKE_MAX_SECONDS``; the answer then says ``interrupted``,
    ``time_limit``). Calls tied to their connection count against the
    caller's limit (``429`` ``too_many_concurrent_invokes`` past it). For
    long turns use ``/invoke/async``.
    """
    caller = await runs.authenticate(request)
    started = await runs.start_agent_turn(
        request,
        caller,
        agent_id=agent_id,
        conversation_id=body.conversation_id,
        query=body.input,
        keep_running=False,
        entry=ENTRY,
    )
    result = await runs.run_turn_to_end(request, started)
    return AgentInvokeResponse(**{k: v for k, v in result.as_dict().items() if k != "kind"})


@router.post("/agents/{agent_id}/invoke/stream")
async def invoke_agent_stream(
    agent_id: str, body: AgentInvokeRequest, request: Request
) -> StreamingResponse:
    """Run one turn of the agent and stream it as server-sent events.

    The events are the chat stream's (``step``, ``answer``, ``done``,
    ``end``...). ``X-Turn-Id`` is the run id, ``X-Conversation-Id`` the
    conversation the turn is kept in.
    """
    caller = await runs.authenticate(request)
    started = await runs.start_agent_turn(
        request,
        caller,
        agent_id=agent_id,
        conversation_id=body.conversation_id,
        query=body.input,
        keep_running=False,
        entry=ENTRY,
    )
    return started.response


@router.post(
    "/agents/{agent_id}/invoke/async", status_code=202, response_model=AsyncSubmitResponse
)
async def invoke_agent_async(
    agent_id: str, body: AgentInvokeRequest, request: Request
) -> JSONResponse:
    """Submit one turn of the agent; it runs without this connection.

    Answers ``202`` with the run id. Turns that run on like this count
    against the caller's limit of background turns (``429``
    ``too_many_background_turns`` past it), and stop at the background
    time limit.
    """
    caller = await runs.authenticate(request)
    started = await runs.start_agent_turn(
        request,
        caller,
        agent_id=agent_id,
        conversation_id=body.conversation_id,
        query=body.input,
        keep_running=True,
        entry=ENTRY,
    )
    if started.turn_id is None:
        raise AppError(
            "invoke_unavailable",
            status_code=503,
            detail="The run could not be recorded; try again",
        )
    runs.detach(started)
    payload = AsyncSubmitResponse(
        run_id=started.turn_id,
        kind="agent",
        status="running",
        conversation_id=started.conversation_id,
        status_url=f"/api/v1/runs/{started.turn_id}",
    )
    return JSONResponse(status_code=202, content=payload.model_dump())


# ---------------------------------------------------------------------------
# Workflows
# ---------------------------------------------------------------------------


async def _workflow_for(workflow_id: str, user_id: str, db: AsyncSession) -> Workflow:
    from fim_one.web.api.workflows import _get_accessible_workflow

    return await _get_accessible_workflow(workflow_id, user_id, db)


async def _start_workflow(
    workflow_id: str, caller: runs.Caller, inputs: dict[str, Any]
) -> Any:
    from fim_one.core.workflow.run_service import RunRefusedError, get_run_service
    from fim_one.db import create_session
    from fim_one.web.api.workflows import _refused

    async with create_session() as db:
        wf = await _workflow_for(workflow_id, caller.principal.user_id, db)
    # Started once the session above is closed: starting a run opens
    # sessions of its own, and must not wait for one while holding this one.
    try:
        return await get_run_service().start_run(
            wf,
            caller_id=caller.principal.user_id,
            inputs=inputs,
            mode=runs.workflow_mode(caller),
        )
    except RunRefusedError as exc:
        raise _refused(exc) from None


@workflow_router.post("/{workflow_id}/invoke", response_model=WorkflowInvokeResponse)
async def invoke_workflow(
    workflow_id: str, body: WorkflowInvokeRequest, request: Request
) -> WorkflowInvokeResponse:
    """Run the workflow and answer with its outputs once it ends.

    A run that stops at an approval step answers ``waiting``; it goes on
    once the decision is made, and ``GET /api/v1/runs/{run_id}`` reports it.
    The connection is held for the whole run; a client that goes away
    cancels it (no further step starts; the step under way runs to its
    end). The limits are a workflow run's: the caller's runs at once and
    per minute, and the run's time limit. The limits of an agent invoke
    (``PUBLISHED_*``) do not apply. For long runs use ``/invoke/async``.
    """
    caller = await runs.authenticate(request)
    started = await _start_workflow(workflow_id, caller, body.inputs)
    outcome = await runs.run_workflow_to_end(request, started)
    return WorkflowInvokeResponse(**runs.workflow_result(outcome))


@workflow_router.post("/{workflow_id}/invoke/stream")
async def invoke_workflow_stream(
    workflow_id: str, body: WorkflowInvokeRequest, request: Request
) -> StreamingResponse:
    """Run the workflow and stream its progress as server-sent events.

    The run goes on if the client goes away; ``/api/v1/runs/{run_id}``
    reports it, and ``/cancel`` stops it.
    """
    caller = await runs.authenticate(request)
    started = await _start_workflow(workflow_id, caller, body.inputs)
    run_id = started.run_id

    async def generate() -> AsyncGenerator[str, None]:
        yield _sse("run_started", {"run_id": run_id, "status": "running"})
        async for name, data in started.events(keepalive=15.0):
            if await request.is_disconnected():
                return
            if name == "keepalive":
                yield ": keepalive\n\n"
                continue
            yield _sse(name, data)
        yield _sse("end", {})

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={**_STREAM_HEADERS, "X-Run-Id": run_id},
    )


@workflow_router.post(
    "/{workflow_id}/invoke/async",
    status_code=202,
    response_model=AsyncSubmitResponse,
)
async def invoke_workflow_async(
    workflow_id: str, body: WorkflowInvokeRequest, request: Request
) -> JSONResponse:
    """Submit a run of the workflow; answers ``202`` with its run id."""
    caller = await runs.authenticate(request)
    started = await _start_workflow(workflow_id, caller, body.inputs)
    payload = AsyncSubmitResponse(
        run_id=started.run_id,
        kind="workflow",
        status="running",
        status_url=f"/api/v1/runs/{started.run_id}",
    )
    return JSONResponse(status_code=202, content=payload.model_dump())


router.include_router(workflow_router)


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------


@router.get("/runs/{run_id}", response_model=RunStatusResponse)
async def get_run(run_id: str, request: Request) -> RunStatusResponse:
    """One of the caller's runs, an agent turn or a workflow run."""
    caller = await runs.authenticate(request)
    user_id = caller.principal.user_id
    found = await runs.read_turn(run_id, user_id) or await runs.read_workflow_run(
        run_id, user_id
    )
    if found is None:
        raise AppError("run_not_found", status_code=404)
    return RunStatusResponse(**found)


@router.post("/runs/{run_id}/cancel", response_model=RunStatusResponse)
async def cancel_run(run_id: str, request: Request) -> RunStatusResponse:
    """Stop one of the caller's runs; ``409`` when it has already ended."""
    caller = await runs.authenticate(request)
    user_id = caller.principal.user_id
    await stop_run(run_id, user_id, _caller_actor(caller))
    found = await runs.read_turn(run_id, user_id) or await runs.read_workflow_run(
        run_id, user_id
    )
    if found is None:
        raise AppError("run_not_found", status_code=404)
    return RunStatusResponse(**found)


def _caller_actor(caller: runs.Caller) -> Any:
    from fim_one.core.audit.context import current_request_auth

    auth = current_request_auth()
    return audit.actor_from_principal(
        caller.principal,
        label=caller.label,
        credential_ref=auth[1] if auth else None,
    )


async def stop_run(run_id: str, user_id: str, actor: Any) -> None:
    """Stop the user's agent turn or workflow run *run_id*.

    404 ``run_not_found`` when the user has no such run; 409
    ``run_already_finished`` when it has ended.
    """
    from fim_one.core.workflow.run_service import get_run_service
    from fim_one.web.services import chat_turns

    turn = await runs.read_turn(run_id, user_id)
    if turn is not None:
        if turn["status"] != "running":
            raise AppError(
                "run_already_finished",
                status_code=409,
                detail=f"The run has already ended ({turn['status']})",
                detail_args={"status": turn["status"]},
            )
        try:
            await chat_turns.stop_turn(turn["conversation_id"], user_id, actor, run_id)
        except AppError as exc:
            if exc.status_code == 404:
                raise AppError("run_already_finished", status_code=409) from None
            raise
        return
    workflow_run = await runs.read_workflow_run(run_id, user_id)
    if workflow_run is None:
        raise AppError("run_not_found", status_code=404)
    service = get_run_service()
    if service.cancel_run(run_id, by=actor) or await service.cancel_stored_run(run_id, by=actor):
        return
    raise AppError(
        "run_already_finished",
        status_code=409,
        detail=f"The run has already ended ({workflow_run['status']})",
        detail_args={"status": workflow_run["status"]},
    )


# ---------------------------------------------------------------------------
# The owner's publishing settings (portal)
# ---------------------------------------------------------------------------


class PublishingSettings(BaseModel):
    mcp_enabled: bool


class PublishingUpdate(BaseModel):
    mcp_enabled: bool


async def _owned(model: Any, resource_id: str, user_id: str, db: AsyncSession) -> Any:
    row = (
        await db.execute(select(model).where(model.id == resource_id, model.user_id == user_id))
    ).scalar_one_or_none()
    if row is None:
        raise AppError("resource_not_found", status_code=404)
    return row


async def _embed_keys_of(agent_id: str, org_ids: list[str], db: AsyncSession) -> list[dict[str, Any]]:
    """The embed keys of the user's organizations that offer *agent_id*."""
    from fim_one.db.models.embed import EmbedKey

    if not org_ids:
        return []
    keys = (
        (await db.execute(select(EmbedKey).where(EmbedKey.org_id.in_(org_ids))))
        .scalars()
        .all()
    )
    return [
        {"id": k.id, "name": k.name, "org_id": k.org_id, "is_active": bool(k.is_active)}
        for k in keys
        if agent_id in (k.agent_ids or [])
    ]


@settings_router.get("/agents/{agent_id}", response_model=ApiResponse)
async def get_agent_publishing(
    agent_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """The agent's MCP switch and the embed keys that offer it (owner only)."""
    from fim_one.web.auth import get_user_org_ids

    agent = await _owned(Agent, agent_id, current_user.id, db)
    org_ids = await get_user_org_ids(current_user.id, db)
    return ApiResponse(
        data={
            "mcp_enabled": bool(agent.mcp_enabled),
            "embed_keys": await _embed_keys_of(agent.id, org_ids, db),
        }
    )


async def _set_mcp(
    model: Any,
    action: str,
    target_type: str,
    resource_id: str,
    body: PublishingUpdate,
    user: User,
    db: AsyncSession,
) -> ApiResponse:
    row = await _owned(model, resource_id, user.id, db)
    before = bool(row.mcp_enabled)
    if before != body.mcp_enabled:
        row.mcp_enabled = body.mcp_enabled
        await audit.record(
            action,
            actor=audit.actor_of(user),
            target_type=target_type,
            target_id=row.id,
            target_label=row.name,
            changes={"mcp_enabled": {"from": before, "to": body.mcp_enabled}},
            db=db,
        )
        await db.commit()
    return ApiResponse(data={"mcp_enabled": bool(row.mcp_enabled)})


@settings_router.put("/agents/{agent_id}", response_model=ApiResponse)
async def update_agent_publishing(
    agent_id: str,
    body: PublishingUpdate,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Offer the agent on the MCP endpoint, or stop offering it (owner only)."""
    return await _set_mcp(
        Agent, actions.AGENT_UPDATE, "agent", agent_id, body, current_user, db
    )


@settings_router.get("/workflows/{workflow_id}", response_model=ApiResponse)
async def get_workflow_publishing(
    workflow_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """The workflow's MCP switch (owner only)."""
    wf = await _owned(Workflow, workflow_id, current_user.id, db)
    return ApiResponse(data={"mcp_enabled": bool(wf.mcp_enabled), "embed_keys": []})


@settings_router.put("/workflows/{workflow_id}", response_model=ApiResponse)
async def update_workflow_publishing(
    workflow_id: str,
    body: PublishingUpdate,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Offer the workflow on the MCP endpoint, or stop offering it (owner only)."""
    return await _set_mcp(
        Workflow, actions.WORKFLOW_UPDATE, "workflow", workflow_id, body, current_user, db
    )
