"""The task center: the caller's unattended runs in one list.

A read of the run records that already exist; nothing is scheduled here.

- Workflow runs (``workflow_runs``) started by a schedule, by a trigger key
  (the webhook-style trigger), through the published API, by hand or as a
  batch.
- Chat turns (``chat_turn_runs``) that run without their client
  (``keep_running``) or were asked for through the published API or the
  MCP endpoint.

A running item can be stopped; an ended one can be retried, which submits
it again: the same inputs for a workflow run, the same message (as a
background turn in the same conversation) for a chat turn.
"""

from __future__ import annotations

import math
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core.audit import writer as audit
from fim_one.db import get_session
from fim_one.db.models import Agent, ChatTurnRun, Conversation, User
from fim_one.db.models.workflow import Workflow, WorkflowRun
from fim_one.web.auth import get_current_user
from fim_one.web.exceptions import AppError
from fim_one.web.schemas.common import ApiResponse, PaginatedResponse
from fim_one.web.services import published_runs as runs

router = APIRouter(prefix="/api/tasks", tags=["tasks"])

Group = Literal["scheduled", "webhook", "async"]

# Workflow run modes shown, and the trigger each is shown as.
_WORKFLOW_TRIGGERS: dict[str, str] = {
    "schedule": "schedule",
    "trigger": "webhook",
    "api": "api",
    "mcp": "mcp",
    "interactive": "manual",
    "batch": "batch",
}
_GROUP_MODES: dict[str, tuple[str, ...]] = {
    "scheduled": ("schedule",),
    "webhook": ("trigger",),
    "async": ("api", "mcp"),
}
# Statuses of an item that is still going.
_ACTIVE = frozenset({"running", "pending", "waiting"})
# Rows read from each table for one page, at most.
_MAX_WINDOW = 1000


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


def _chat_trigger(entry: str | None) -> str:
    return entry if entry in ("api", "mcp") else "background"


def _chat_filter(user_id: str) -> list[Any]:
    shown = or_(ChatTurnRun.keep_running.is_(True), ChatTurnRun.entry.in_(("api", "mcp")))
    return [ChatTurnRun.user_id == user_id, shown]


def _workflow_filter(user_id: str, group: str | None) -> list[Any]:
    modes = _GROUP_MODES.get(group or "", tuple(_WORKFLOW_TRIGGERS))
    return [WorkflowRun.user_id == user_id, WorkflowRun.mode.in_(modes)]


@router.get("", response_model=PaginatedResponse)
async def list_tasks(
    group: Group | None = Query(None),
    status: str | None = Query(None, max_length=20),
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse:
    """The caller's tasks, latest first.

    *group*: ``scheduled`` (schedule runs), ``webhook`` (trigger-key runs),
    ``async`` (runs and turns that run without a client: published-API
    runs, background and API/MCP chat turns); none for all.
    """
    window = min(page * size, _MAX_WINDOW)
    include_chat = group in (None, "async")

    wf_where = _workflow_filter(current_user.id, group)
    chat_where = _chat_filter(current_user.id)
    if status:
        wf_where.append(WorkflowRun.status == status)
        chat_where.append(ChatTurnRun.status == status)

    items: list[dict[str, Any]] = []
    total = 0
    total += (
        await db.execute(select(func.count()).select_from(WorkflowRun).where(*wf_where))
    ).scalar_one()
    wf_rows = (
        await db.execute(
            select(WorkflowRun, Workflow.name)
            .join(Workflow, Workflow.id == WorkflowRun.workflow_id)
            .where(*wf_where)
            .order_by(WorkflowRun.created_at.desc(), WorkflowRun.id.desc())
            .limit(window)
        )
    ).all()
    for run, name in wf_rows:
        started = run.started_at or run.created_at
        items.append(
            {
                "id": run.id,
                "kind": "workflow_run",
                "trigger": _WORKFLOW_TRIGGERS.get(run.mode or "", "manual"),
                "name": name,
                "workflow_id": run.workflow_id,
                "conversation_id": None,
                "status": run.status,
                "error_code": "workflow_run_failed" if run.status == "failed" else None,
                "started_at": _iso(started),
                "ended_at": _iso(run.completed_at),
                "can_stop": run.status in _ACTIVE,
                "can_retry": run.status not in _ACTIVE,
                "_sort": started,
            }
        )
    if include_chat:
        total += (
            await db.execute(select(func.count()).select_from(ChatTurnRun).where(*chat_where))
        ).scalar_one()
        chat_rows = (
            await db.execute(
                select(ChatTurnRun, Conversation.title, Agent.name)
                .join(Conversation, Conversation.id == ChatTurnRun.conversation_id)
                .outerjoin(Agent, Agent.id == Conversation.agent_id)
                .where(*chat_where)
                .order_by(ChatTurnRun.started_at.desc(), ChatTurnRun.id.desc())
                .limit(window)
            )
        ).all()
        for turn, title, agent_name in chat_rows:
            items.append(
                {
                    "id": turn.turn_id,
                    "kind": "chat_turn",
                    "trigger": _chat_trigger(turn.entry),
                    "name": agent_name or title or "",
                    "workflow_id": None,
                    "conversation_id": turn.conversation_id,
                    "status": turn.status,
                    "error_code": turn.error_code,
                    "started_at": _iso(turn.started_at),
                    "ended_at": _iso(turn.ended_at),
                    "can_stop": turn.status == "running",
                    "can_retry": turn.status != "running",
                    "_sort": turn.started_at,
                }
            )

    def _key(item: dict[str, Any]) -> tuple[str, str]:
        moment = item["_sort"]
        return (moment.isoformat() if moment is not None else "", item["id"])

    items.sort(key=_key, reverse=True)
    start = (page - 1) * size
    page_items = [
        {k: v for k, v in item.items() if k != "_sort"} for item in items[start : start + size]
    ]
    return PaginatedResponse(
        items=page_items,
        total=total,
        page=page,
        size=size,
        pages=max(1, math.ceil(total / size)) if total else 1,
    )


@router.post("/{task_id}/stop", response_model=ApiResponse)
async def stop_task(
    task_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
) -> ApiResponse:
    """Stop one of the caller's running tasks; 409 when it has ended."""
    from fim_one.web.api.published import stop_run

    await stop_run(task_id, current_user.id, audit.actor_of(current_user))
    return ApiResponse(data={"id": task_id, "stopped": True})


async def _session_caller(user: User, db: AsyncSession) -> runs.Caller:
    from fim_one.core.assembly.principal import AuthMethod, resolve_principal

    principal = await resolve_principal(db, user_id=user.id, auth=AuthMethod.SESSION, user=user)
    return runs.Caller(
        principal=principal,
        system_instructions=user.system_instructions,
        preferred_language=user.preferred_language,
        timezone=getattr(user, "timezone", None),
        label=user.username or user.email,
    )


@router.post("/{task_id}/retry", status_code=202)
async def retry_task(
    task_id: str,
    request: Request,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> JSONResponse:
    """Submit one of the caller's ended tasks again; answers with the new run's id."""
    turn = (
        await db.execute(
            select(ChatTurnRun).where(
                ChatTurnRun.turn_id == task_id, ChatTurnRun.user_id == current_user.id
            )
        )
    ).scalar_one_or_none()
    if turn is not None:
        if turn.status == "running":
            raise AppError("task_still_running", status_code=409)
        caller = await _session_caller(current_user, db)
        conversation_id = turn.conversation_id
        # What follows reads and writes on sessions of its own: this one
        # gives its connection back first.
        await db.close()
        message = await runs.user_message_of_turn(conversation_id, turn.turn_id)
        if not message:
            raise AppError(
                "task_retry_unavailable",
                status_code=409,
                detail="The turn's message is no longer stored",
            )
        started = await runs.start_agent_turn(
            request,
            caller,
            agent_id=None,
            conversation_id=conversation_id,
            query=message,
            keep_running=True,
            entry="chat",
        )
        if started.turn_id is None:
            raise AppError("invoke_unavailable", status_code=503)
        runs.detach(started)
        return JSONResponse(
            status_code=202,
            content={
                "success": True,
                "data": {
                    "id": started.turn_id,
                    "kind": "chat_turn",
                    "conversation_id": started.conversation_id,
                },
            },
        )

    run = (
        await db.execute(
            select(WorkflowRun).where(
                WorkflowRun.id == task_id, WorkflowRun.user_id == current_user.id
            )
        )
    ).scalar_one_or_none()
    if run is None:
        raise AppError("task_not_found", status_code=404)
    if run.status in _ACTIVE:
        raise AppError("task_still_running", status_code=409)

    from fim_one.core.workflow.run_service import RunMode, RunRefusedError, get_run_service
    from fim_one.web.api.workflows import _get_accessible_workflow, _refused
    from fim_one.web.services.feature_flags import require_workflows_enabled

    # Starting a run again is starting a run: not with the module switched off.
    await require_workflows_enabled(db)
    wf = await _get_accessible_workflow(run.workflow_id, current_user.id, db)
    try:
        # Starting a run opens sessions of its own (the quota, the run's
        # record): this one gives its connection back first.
        await db.close()
        started_run = await get_run_service().start_run(
            wf,
            caller_id=current_user.id,
            inputs=dict(run.inputs or {}),
            mode=RunMode.INTERACTIVE,
        )
    except RunRefusedError as exc:
        raise _refused(exc) from None
    return JSONResponse(
        status_code=202,
        content={
            "success": True,
            "data": {
                "id": started_run.run_id,
                "kind": "workflow_run",
                "workflow_id": run.workflow_id,
            },
        },
    )
