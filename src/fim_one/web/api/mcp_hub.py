"""The MCP hub: every MCP server with its owner, reach, state and call numbers."""

from __future__ import annotations

import math
from dataclasses import asdict

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.db import get_session
from fim_one.db.models import User
from fim_one.web.api.asset_usage import NO_NUL_PATTERN, period_cutoff
from fim_one.core import org_permissions as perms
from fim_one.web.auth import get_current_admin, get_current_user, require_org_permission
from fim_one.web.schemas.common import PaginatedResponse
from fim_one.web.services.mcp_hub import McpHubPage, list_mcp_hub

router = APIRouter(tags=["mcp-hub"])

_PERIOD_PATTERN = "^(7d|30d|90d)$"


class McpHubItem(BaseModel):
    id: str
    name: str
    description: str | None = None
    transport: str
    owner_id: str | None = None
    owner_name: str | None = None
    visibility: str
    org_id: str | None = None
    org_name: str | None = None
    publish_status: str | None = None
    is_active: bool
    tool_count: int = 0
    # healthy / failing / unknown / disabled / blocked
    health: str
    health_code: str | None = None
    calls: int = 0
    failures: int = 0
    failure_rate: float | None = None
    avg_response_time_ms: float | None = None
    last_call_at: str | None = None
    last_call_ok: bool | None = None
    last_error: str | None = None


def _response(found: McpHubPage, page: int, size: int) -> PaginatedResponse:
    items = []
    for row in found.items:
        data = asdict(row)
        data["last_call_at"] = row.last_call_at.isoformat() if row.last_call_at else None
        items.append(McpHubItem(**data).model_dump())
    return PaginatedResponse(
        items=items,
        total=found.total,
        page=page,
        size=size,
        pages=math.ceil(found.total / size) if found.total > 0 else 1,
    )


@router.get("/api/admin/mcp-hub", response_model=PaginatedResponse)
async def admin_mcp_hub(
    period: str = Query("30d", pattern=_PERIOD_PATTERN),
    q: str | None = Query(None, max_length=200, pattern=NO_NUL_PATTERN),
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse:
    """Every MCP server on the platform. Platform administrators only.

    The state is derived, not probed: switched off, a stdio server that is
    never started, or what the latest recorded call did.
    """
    found = await list_mcp_hub(
        db,
        since=period_cutoff(period),
        search=(q or "").strip() or None,
        offset=(page - 1) * size,
        limit=size,
    )
    return _response(found, page, size)


@router.get("/api/orgs/{org_id}/mcp-hub", response_model=PaginatedResponse)
async def org_mcp_hub(
    org_id: str,
    period: str = Query("30d", pattern=_PERIOD_PATTERN),
    q: str | None = Query(None, max_length=200, pattern=NO_NUL_PATTERN),
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse:
    """The MCP servers published to an organization, for its administrators and owner.

    Only the calls made through the organization's agents and workflows are
    counted, and no error text is returned.
    """
    await require_org_permission(org_id, current_user, db, perms.MCP_HUB_READ)
    found = await list_mcp_hub(
        db,
        since=period_cutoff(period),
        org_id=org_id,
        search=(q or "").strip() or None,
        offset=(page - 1) * size,
        limit=size,
    )
    return _response(found, page, size)
