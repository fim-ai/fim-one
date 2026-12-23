"""Asset reuse statistics: who subscribes to, references and calls a shared asset.

Three doors onto :mod:`fim_one.web.services.asset_usage`, one per reader:
the platform's administrators, an organization's administrators, and the
owner of an asset.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core import org_permissions as perms
from fim_one.db import get_session
from fim_one.db.models import User
from fim_one.web.auth import get_current_admin, get_current_user, require_org_permission
from fim_one.web.schemas.common import PaginatedResponse
from fim_one.web.services.asset_usage import (
    RESOURCE_TYPES,
    AssetUsage,
    UsageScope,
    list_asset_usage,
)

router = APIRouter(tags=["asset-usage"])

_TYPE_PATTERN = "^(" + "|".join(RESOURCE_TYPES) + ")$"
_PERIOD_PATTERN = "^(7d|30d|90d)$"
_PERIOD_DAYS = {"7d": 7, "30d": 30, "90d": 90}
# A NUL is in no name and no id, and PostgreSQL refuses it in a parameter.
NO_NUL_PATTERN = r"^[^\x00]*$"


def period_cutoff(period: str) -> datetime:
    """The start of *period* (``7d`` / ``30d`` / ``90d``), counted back from now."""
    return datetime.now(UTC) - timedelta(days=_PERIOD_DAYS.get(period, 30))


class OrgUsageItem(BaseModel):
    org_id: str
    org_name: str | None = None
    subscribers: int = 0
    calls: int = 0


class OtherOrgsItem(BaseModel):
    """The organizations the reader is not a member of, added up."""

    count: int = 0
    subscribers: int = 0
    calls: int = 0


class AssetUsageItem(BaseModel):
    resource_type: str
    id: str
    name: str
    owner_id: str | None = None
    owner_name: str | None = None
    visibility: str | None = None
    org_id: str | None = None
    org_name: str | None = None
    publish_status: str | None = None
    subscribers: int = 0
    references: int = 0
    # Null for a type of asset that leaves no call record (skills).
    calls: int | None = None
    users: int | None = None
    last_used_at: str | None = None
    orgs: list[OrgUsageItem] = Field(default_factory=list)
    # The owner's view only; null for administrators.
    other_orgs: OtherOrgsItem | None = None


def _item(row: AssetUsage) -> AssetUsageItem:
    return AssetUsageItem(
        resource_type=row.resource_type,
        id=row.id,
        name=row.name,
        owner_id=row.owner_id,
        owner_name=row.owner_name,
        visibility=row.visibility,
        org_id=row.org_id,
        org_name=row.org_name,
        publish_status=row.publish_status,
        subscribers=row.subscribers,
        references=row.references,
        calls=row.calls,
        users=row.users,
        last_used_at=row.last_used_at.isoformat() if row.last_used_at else None,
        orgs=[
            OrgUsageItem(
                org_id=o.org_id, org_name=o.org_name, subscribers=o.subscribers, calls=o.calls
            )
            for o in row.orgs
        ],
        other_orgs=(
            OtherOrgsItem(
                count=row.other_orgs.count,
                subscribers=row.other_orgs.subscribers,
                calls=row.other_orgs.calls,
            )
            if row.other_orgs is not None
            else None
        ),
    )


async def _page(
    db: AsyncSession,
    scope: UsageScope,
    *,
    resource_type: str,
    period: str,
    resource_id: str | None,
    q: str | None,
    page: int,
    size: int,
) -> PaginatedResponse:
    found = await list_asset_usage(
        db,
        scope=scope,
        resource_type=resource_type,
        since=period_cutoff(period),
        resource_id=resource_id or None,
        search=(q or "").strip() or None,
        offset=(page - 1) * size,
        limit=size,
    )
    return PaginatedResponse(
        items=[_item(row).model_dump() for row in found.items],
        total=found.total,
        page=page,
        size=size,
        pages=math.ceil(found.total / size) if found.total > 0 else 1,
    )


@router.get("/api/admin/asset-usage", response_model=PaginatedResponse)
async def admin_asset_usage(
    resource_type: str = Query("agent", pattern=_TYPE_PATTERN),
    period: str = Query("30d", pattern=_PERIOD_PATTERN),
    q: str | None = Query(None, max_length=200, pattern=NO_NUL_PATTERN),
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse:
    """Every asset of one type with its reuse numbers. Platform administrators only."""
    return await _page(
        db,
        UsageScope(kind="platform"),
        resource_type=resource_type,
        period=period,
        resource_id=None,
        q=q,
        page=page,
        size=size,
    )


@router.get("/api/orgs/{org_id}/asset-usage", response_model=PaginatedResponse)
async def org_asset_usage(
    org_id: str,
    resource_type: str = Query("agent", pattern=_TYPE_PATTERN),
    period: str = Query("30d", pattern=_PERIOD_PATTERN),
    q: str | None = Query(None, max_length=200, pattern=NO_NUL_PATTERN),
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse:
    """The assets published to an organization, with that organization's numbers.

    For its administrators and owner. Subscriptions made in another
    organization and calls made through another organization's agents are
    not counted. A platform administrator who is not an administrator of
    the organization reads the platform-wide list instead.
    """
    await require_org_permission(org_id, current_user, db, perms.ASSET_USAGE_READ)
    return await _page(
        db,
        UsageScope(kind="org", org_id=org_id),
        resource_type=resource_type,
        period=period,
        resource_id=None,
        q=q,
        page=page,
        size=size,
    )


@router.get("/api/asset-usage/mine", response_model=PaginatedResponse)
async def my_asset_usage(
    resource_type: str = Query("agent", pattern=_TYPE_PATTERN),
    period: str = Query("30d", pattern=_PERIOD_PATTERN),
    resource_id: str | None = Query(None, max_length=36, pattern=NO_NUL_PATTERN),
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse:
    """The caller's own assets with their reuse numbers.

    Counts only: not who the callers are, and nothing a call carried. The
    numbers are split by organization for the organizations the caller is
    a member of; the others are added up under ``other_orgs``, unnamed.
    Somebody else's asset is simply not listed.
    """
    return await _page(
        db,
        UsageScope(kind="owner", user_id=current_user.id),
        resource_type=resource_type,
        period=period,
        resource_id=resource_id,
        q=None,
        page=page,
        size=size,
    )
