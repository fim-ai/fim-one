"""Turn traces for platform and organization administrators.

A conversation's owner reads the traces of their own turns under
``/api/conversations/{id}/turns`` (``conversations.py``), with the
previews the event log holds. Here, a platform administrator reads every
turn and an organization's owner or administrator the turns that ran
through the organization's agents; neither is shown any text the
conversation produced (:mod:`fim_one.web.services.turn_traces`).
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core.audit import query as audit_query
from fim_one.db import get_session
from fim_one.db.models import User
from fim_one.web.auth import get_current_admin, get_current_user, require_org_member
from fim_one.web.exceptions import AppError
from fim_one.web.schemas.common import ApiResponse, PaginatedResponse
from fim_one.web.services import turn_traces

admin_router = APIRouter(prefix="/api/admin/traces", tags=["admin"])
org_router = APIRouter(prefix="/api/orgs", tags=["organizations"])

# Longest list page.
_PAGE_MAX = 100
# Text filters: no NUL, which PostgreSQL cannot compare against.
_TEXT = r"^[^\x00]*$"


class TurnListResponse(PaginatedResponse):
    """A page of turns. ``total`` stops at ``COUNT_CAP``; ``total_capped`` says there are more."""

    total_capped: bool = False


def _no_nul(*values: str) -> None:
    """An id with a NUL in it names nothing: 404, as an unknown one does."""
    if any("\x00" in value for value in values):
        raise AppError("turn_not_found", status_code=404)


def _filters(
    *,
    days: int,
    user: str | None,
    agent: str | None,
    errored: bool | None,
    min_duration_ms: int | None,
    org_id: str | None = None,
) -> turn_traces.TurnFilter:
    now = datetime.now(UTC)
    return turn_traces.TurnFilter(
        since=now - timedelta(days=days),
        user=(user or "").strip() or None,
        agent=(agent or "").strip() or None,
        errored=errored,
        min_duration_ms=min_duration_ms or None,
        org_id=org_id,
    )


def _page(found: turn_traces.TurnPage, page: int, size: int) -> TurnListResponse:
    return TurnListResponse(
        items=found.items,
        total=found.total,
        page=page,
        size=size,
        pages=math.ceil(found.total / size) if found.total > 0 else 1,
        total_capped=found.capped,
    )


@admin_router.get("", response_model=TurnListResponse)
async def admin_list_turns(
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=_PAGE_MAX),
    days: int = Query(7, ge=1, le=turn_traces.LIST_MAX_DAYS),
    user: str | None = Query(None, max_length=200, pattern=_TEXT),
    agent: str | None = Query(None, max_length=200, pattern=_TEXT),
    errored: bool | None = None,
    min_duration_ms: int | None = Query(None, ge=0, le=86_400_000),
    _admin: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> TurnListResponse:
    """Every user's turns of the last *days* days, newest first. Platform administrators only."""
    found = await turn_traces.list_turns(
        db,
        _filters(
            days=days, user=user, agent=agent, errored=errored, min_duration_ms=min_duration_ms
        ),
        offset=(page - 1) * size,
        limit=size,
    )
    await turn_traces.labels(db, found.items)
    return _page(found, page, size)


@admin_router.get("/{conversation_id}/{turn_id}", response_model=ApiResponse)
async def admin_turn_trace(
    conversation_id: str,
    turn_id: str,
    _admin: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """One turn's trace without the conversation's text."""
    _no_nul(conversation_id, turn_id)
    trace = await turn_traces.load_turn_trace(db, conversation_id, turn_id, with_content=False)
    if trace is None:
        raise AppError("turn_not_found", status_code=404)
    return ApiResponse(data=trace)


async def _require_org_auditor(org_id: str, user: User, db: AsyncSession) -> None:
    membership = await require_org_member(org_id, user, db)
    if not audit_query.may_read_org_audit(membership.role):
        # The same answer ``require_org_admin`` gives.
        raise HTTPException(status_code=403, detail="Organization admin access required")


@org_router.get("/{org_id}/traces", response_model=TurnListResponse)
async def org_list_turns(
    org_id: str,
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=_PAGE_MAX),
    days: int = Query(7, ge=1, le=turn_traces.LIST_MAX_DAYS),
    user: str | None = Query(None, max_length=200, pattern=_TEXT),
    agent: str | None = Query(None, max_length=200, pattern=_TEXT),
    errored: bool | None = None,
    min_duration_ms: int | None = Query(None, ge=0, le=86_400_000),
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> TurnListResponse:
    """The turns that ran through the organization's agents, for its owner and administrators.

    The same scope as the organization's audit records: a user is named
    only when they are a member, and nothing the conversation said is shown.
    """
    _no_nul(org_id)
    await _require_org_auditor(org_id, current_user, db)
    found = await turn_traces.list_turns(
        db,
        _filters(
            days=days,
            user=user,
            agent=agent,
            errored=errored,
            min_duration_ms=min_duration_ms,
            org_id=org_id,
        ),
        offset=(page - 1) * size,
        limit=size,
    )
    await turn_traces.labels(db, found.items, org_id=org_id)
    return _page(found, page, size)


@org_router.get("/{org_id}/traces/{conversation_id}/{turn_id}", response_model=ApiResponse)
async def org_turn_trace(
    org_id: str,
    conversation_id: str,
    turn_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """One turn's trace, when it ran through the organization; without the conversation's text.

    Only the turns of the organization's members open (their list rows
    carry the conversation); a non-member's is not found.
    """
    _no_nul(org_id, conversation_id, turn_id)
    await _require_org_auditor(org_id, current_user, db)
    trace: dict[str, Any] | None = await turn_traces.load_turn_trace(
        db, conversation_id, turn_id, with_content=False, org_id=org_id
    )
    if trace is None:
        raise AppError("turn_not_found", status_code=404)
    return ApiResponse(data=trace)
