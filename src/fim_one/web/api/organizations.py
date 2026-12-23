"""Organization management API — CRUD for orgs and member management."""

from __future__ import annotations

import math
import re
import secrets
from datetime import date, datetime
from typing import Any, cast

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from fim_one.core.audit import actions
from fim_one.core.audit import query as audit_query
from fim_one.core.audit import writer as audit
from fim_one.core.audit.redact import diff_changes
from fim_one.db import get_session
from fim_one.web.audit_events import label_of
from fim_one.web.avatars import public_avatar_value
from fim_one.web.auth import (
    get_current_admin,
    get_current_user,
    org_permissions_of,
    require_org_member,
    require_org_owner,
    require_org_permission,
)
from fim_one.core import org_permissions as perms
from fim_one.web.exceptions import AppError
from fim_one.db.models.org_token import OrgToken
from fim_one.db.models.organization import (
    UNIT_DEPARTMENT,
    OrgMembership,
    Organization,
    OrgRole,
    OrgUnit,
)
from fim_one.db.models.user import User
from fim_one.web.platform import MARKET_ORG_ID, is_market_org
from fim_one.web.api.market import reclaim_org_subscriptions
from fim_one.web.api.org_tokens import purge_org_token_accounts
from fim_one.web.org_tokens import refuse_org_token_account
from fim_one.web.schemas.common import ApiResponse, PaginatedResponse

# ---------------------------------------------------------------------------
# Routers
# ---------------------------------------------------------------------------

router = APIRouter(prefix="/api/orgs", tags=["organizations"])
admin_router = APIRouter(prefix="/api/admin/organizations", tags=["admin"])


# ---------------------------------------------------------------------------
# Pydantic schemas
# ---------------------------------------------------------------------------


class OrgCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    description: str | None = None
    icon: str | None = None
    slug: str | None = Field(None, max_length=100)


class OrgUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=200)
    description: str | None = None
    icon: str | None = None
    slug: str | None = Field(None, max_length=100)
    is_active: bool | None = None
    settings: dict[str, object] | None = None
    review_agents: bool | None = None
    review_connectors: bool | None = None
    review_kbs: bool | None = None
    review_mcp_servers: bool | None = None
    review_workflows: bool | None = None
    review_skills: bool | None = None
    # Platform administrators only (``PUT /api/admin/organizations/{id}``):
    # whether the organization's model limits apply.
    model_limits_enabled: bool | None = None

    @field_validator("model_limits_enabled", mode="before")
    @classmethod
    def _not_null(cls, value: object) -> object:
        # Absent means "leave it"; an explicit null is not a setting.
        if value is None:
            raise ValueError("model_limits_enabled must be true or false")
        return value


class MemberAdd(BaseModel):
    username: str | None = None
    email: str | None = None
    role: str = Field("member", pattern=r"^(admin|member)$")
    # A custom role of this organization; replaces ``role``.
    role_id: str | None = Field(None, max_length=36)
    # A department of this organization; none is the organization itself.
    unit_id: str | None = Field(None, max_length=36)


class MemberRoleUpdate(BaseModel):
    role: str | None = Field(None, pattern=r"^(admin|member)$")
    # A custom role of this organization; replaces ``role``.
    role_id: str | None = Field(None, max_length=36)


class OrgResponse(BaseModel):
    id: str
    name: str
    slug: str
    description: str | None = None
    icon: str | None = None
    owner_id: str
    parent_id: str | None = None
    settings: dict[str, object] | None = None
    is_active: bool
    review_agents: bool = False
    review_connectors: bool = False
    review_kbs: bool = False
    review_mcp_servers: bool = False
    review_workflows: bool = False
    review_skills: bool = False
    model_limits_enabled: bool = False
    created_at: str
    updated_at: str | None = None


class OrgWithRoleResponse(OrgResponse):
    """Org detail plus the requesting user's role in it."""
    role: str
    member_count: int = 0
    # The custom role the user holds, if any, and the points they hold.
    role_id: str | None = None
    role_name: str | None = None
    permissions: list[str] = []


class MemberResponse(BaseModel):
    id: str  # membership id
    user_id: str
    username: str | None = None
    email: str
    display_name: str | None = None
    avatar: str | None = None
    role: str
    role_id: str | None = None
    role_name: str | None = None
    unit_id: str | None = None
    unit_name: str | None = None
    invited_by: str | None = None
    created_at: str


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _slugify(name: str) -> str:
    """Generate a URL-safe slug from a name."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug or "org"


def _org_to_response(org: Organization) -> OrgResponse:
    return OrgResponse(
        id=org.id,
        name=org.name,
        slug=org.slug,
        description=org.description,
        icon=org.icon,
        owner_id=org.owner_id,
        parent_id=org.parent_id,
        settings=org.settings,
        is_active=org.is_active,
        review_agents=getattr(org, "review_agents", False),
        review_connectors=getattr(org, "review_connectors", False),
        review_kbs=getattr(org, "review_kbs", False),
        review_mcp_servers=getattr(org, "review_mcp_servers", False),
        review_workflows=getattr(org, "review_workflows", False),
        review_skills=getattr(org, "review_skills", False),
        model_limits_enabled=bool(getattr(org, "model_limits_enabled", False)),
        created_at=org.created_at.isoformat() if org.created_at else "",
        updated_at=org.updated_at.isoformat() if org.updated_at else None,
    )


def _org_with_role(
    org: Organization,
    role: str,
    member_count: int = 0,
    *,
    permissions: frozenset[str] | None = None,
    role_id: str | None = None,
    role_name: str | None = None,
) -> OrgWithRoleResponse:
    held = permissions if permissions is not None else perms.builtin_permissions(role)
    return OrgWithRoleResponse(
        id=org.id,
        name=org.name,
        slug=org.slug,
        description=org.description,
        icon=org.icon,
        owner_id=org.owner_id,
        parent_id=org.parent_id,
        settings=org.settings,
        is_active=org.is_active,
        review_agents=getattr(org, "review_agents", False),
        review_connectors=getattr(org, "review_connectors", False),
        review_kbs=getattr(org, "review_kbs", False),
        review_mcp_servers=getattr(org, "review_mcp_servers", False),
        review_workflows=getattr(org, "review_workflows", False),
        review_skills=getattr(org, "review_skills", False),
        model_limits_enabled=bool(getattr(org, "model_limits_enabled", False)),
        created_at=org.created_at.isoformat() if org.created_at else "",
        updated_at=org.updated_at.isoformat() if org.updated_at else None,
        role=role,
        member_count=member_count,
        role_id=role_id,
        role_name=role_name,
        permissions=[p for p in perms.ALL_PERMISSIONS if p in held],
    )


async def _membership_to_response(
    membership: OrgMembership, db: AsyncSession
) -> MemberResponse:
    """Build a MemberResponse, loading the user if needed."""
    result = await db.execute(select(User).where(User.id == membership.user_id))
    user = result.scalar_one_or_none()
    role = await db.get(OrgRole, membership.role_id) if membership.role_id else None
    unit = await db.get(OrgUnit, membership.unit_id) if membership.unit_id else None
    return MemberResponse(
        id=membership.id,
        user_id=membership.user_id,
        username=user.username if user else None,
        email=user.email if user else "",
        display_name=user.display_name if user else None,
        avatar=public_avatar_value(user.id, user.avatar) if user else None,
        role=membership.role,
        role_id=membership.role_id if role is not None else None,
        role_name=role.name if role is not None else None,
        unit_id=membership.unit_id if unit is not None else None,
        unit_name=unit.name if unit is not None else None,
        invited_by=membership.invited_by,
        created_at=membership.created_at.isoformat() if membership.created_at else "",
    )


async def _org_for_member(
    org: Organization, membership: OrgMembership, member_count: int, db: AsyncSession
) -> OrgWithRoleResponse:
    """The organization as *membership* sees it: their role and their points."""
    role = await db.get(OrgRole, membership.role_id) if membership.role_id else None
    return _org_with_role(
        org,
        membership.role,
        member_count,
        permissions=await org_permissions_of(membership, db),
        role_id=role.id if role is not None and role.org_id == org.id else None,
        role_name=role.name if role is not None and role.org_id == org.id else None,
    )


async def _org_role(db: AsyncSession, org_id: str, role_id: str) -> OrgRole:
    """The custom role *role_id* of *org_id*; another organization's role is not found."""
    role = await db.get(OrgRole, role_id)
    if role is None or role.org_id != org_id:
        raise AppError("org_role_not_found", status_code=404)
    return role


async def _locked_org_role(db: AsyncSession, org_id: str, role_id: str) -> OrgRole:
    """:func:`_org_role`, read under the organization's lock, for giving it to a member.

    Deleting a role takes the same lock before it counts the role's
    holders, so the role cannot be deleted between this read and the
    membership being written.
    """
    from fim_one.web.api.org_structure import _lock_org

    await _lock_org(db, org_id)
    role = await db.get(OrgRole, role_id, populate_existing=True)
    if role is None or role.org_id != org_id:
        raise AppError("org_role_not_found", status_code=404)
    return role


async def _org_unit(db: AsyncSession, org_id: str, unit_id: str) -> OrgUnit:
    """The department *unit_id* of *org_id*; another organization's is not found."""
    unit = await db.get(OrgUnit, unit_id)
    if unit is None or unit.org_id != org_id:
        raise AppError("org_unit_not_found", status_code=404)
    if unit.unit_type != UNIT_DEPARTMENT:
        raise AppError(
            "unit_not_a_department",
            status_code=400,
            detail="A member is placed in a department; workspaces and groups list their members",
        )
    return unit


def _refuse_escalation(actor: frozenset[str], points: frozenset[str] | list[str]) -> None:
    """403 unless the actor holds every one of *points*."""
    if not perms.grantable(actor, points):
        raise AppError(
            "org_role_escalation",
            status_code=403,
            detail="You cannot give a role that holds permissions you do not hold",
        )


async def _ensure_unique_slug(slug: str, db: AsyncSession, exclude_id: str | None = None) -> str:
    """Return *slug* if it is unique, otherwise append a random suffix."""
    query = select(Organization.id).where(Organization.slug == slug)
    if exclude_id:
        query = query.where(Organization.id != exclude_id)
    result = await db.execute(query)
    if result.scalar_one_or_none() is None:
        return slug
    # Slug collision — append random suffix
    for _ in range(10):
        candidate = f"{slug}-{secrets.token_hex(3)}"
        result = await db.execute(
            select(Organization.id).where(Organization.slug == candidate)
        )
        if result.scalar_one_or_none() is None:
            return candidate
    # Extremely unlikely fallback
    return f"{slug}-{secrets.token_hex(6)}"


# ---------------------------------------------------------------------------
# Audit records
# ---------------------------------------------------------------------------


# Fields of an organization whose change is recorded without the value: a
# description is free text, an icon is an address that can carry a signed
# query, and the settings are a structure.
ORG_UNQUOTED_FIELDS = ("description", "icon", "settings")


async def _record_org(
    db: AsyncSession,
    actor: User,
    action: str,
    org: Organization,
    *,
    changes: dict[str, dict[str, Any]] | None = None,
    detail: str | None = None,
) -> None:
    """*actor* created, changed or deleted *org*; committed with the change."""
    await audit.record(
        action,
        actor=audit.actor_of(actor),
        org_id=org.id,
        target_type="organization",
        target_id=org.id,
        target_label=org.name,
        changes=changes,
        detail=detail,
        db=db,
    )


async def _record_member(
    db: AsyncSession,
    actor: User,
    action: str,
    org_id: str,
    member: User | None,
    *,
    user_id: str | None = None,
    role_from: str | None = None,
    role_to: str | None = None,
    custom_role_from: str | None = None,
    custom_role_to: str | None = None,
    unit_from: str | None = None,
    unit_to: str | None = None,
    detail: str | None = None,
) -> None:
    """A membership of *org_id* was added, changed or removed.

    The target is the member; the role before and after is the change, with
    the custom role's name and the department's name when either is involved.
    """
    await audit.record(
        action,
        actor=audit.actor_of(actor),
        org_id=org_id,
        target_type="user",
        target_id=member.id if member is not None else user_id,
        target_label=label_of(member) if member is not None else None,
        changes=diff_changes(
            {"role": role_from, "custom_role": custom_role_from, "department": unit_from},
            {"role": role_to, "custom_role": custom_role_to, "department": unit_to},
        ),
        detail=detail,
        db=db,
    )


# ---------------------------------------------------------------------------
# Organization CRUD
# ---------------------------------------------------------------------------


@router.post("", response_model=ApiResponse)
async def create_org(
    body: OrgCreate,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Create an organization. The creator becomes the owner."""
    slug = body.slug if body.slug else _slugify(body.name)
    slug = await _ensure_unique_slug(slug, db)

    org = Organization(
        name=body.name,
        slug=slug,
        description=body.description,
        icon=body.icon,
        owner_id=current_user.id,
    )
    db.add(org)
    await db.flush()

    # Auto-add the creator as owner member
    membership = OrgMembership(
        org_id=org.id,
        user_id=current_user.id,
        role="owner",
    )
    db.add(membership)
    await _record_org(db, current_user, actions.ORG_CREATE, org)
    await db.commit()

    return ApiResponse(data=_org_with_role(org, "owner", member_count=1).model_dump())


@router.get("", response_model=ApiResponse)
async def list_my_orgs(
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """List all organizations the current user belongs to, with role."""
    result = await db.execute(
        select(OrgMembership)
        .where(OrgMembership.user_id == current_user.id)
        .order_by(OrgMembership.created_at.desc())
    )
    memberships = result.scalars().all()

    if not memberships:
        return ApiResponse(data=[])

    org_ids = [m.org_id for m in memberships]
    org_result = await db.execute(
        select(Organization).where(Organization.id.in_(org_ids))
    )
    orgs_by_id = {o.id: o for o in org_result.scalars().all()}

    # Count memberships per org in one query
    count_result = await db.execute(
        select(OrgMembership.org_id, func.count(OrgMembership.id).label("cnt"))
        .where(OrgMembership.org_id.in_(org_ids))
        .group_by(OrgMembership.org_id)
    )
    counts_by_org = {row.org_id: row.cnt for row in count_result.all()}

    items = []
    for m in memberships:
        org = orgs_by_id.get(m.org_id)
        if not org:
            continue
        # Market org is a shadow org (the global marketplace) — never show
        # it in the user's org list; it is accessed via the Marketplace tab.
        if org.id == MARKET_ORG_ID:
            continue
        count = counts_by_org.get(m.org_id, 0)
        items.append((await _org_for_member(org, m, count, db)).model_dump())

    return ApiResponse(data=items)


@router.get("/{org_id}", response_model=ApiResponse)
async def get_org(
    org_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Get organization detail. Must be a member."""
    membership = await require_org_member(org_id, current_user, db)

    result = await db.execute(
        select(Organization).where(Organization.id == org_id)
    )
    org = result.scalar_one_or_none()
    if org is None:
        raise AppError("org_not_found", status_code=404)

    # Hide member count for Market org (prevents leaking total user count)
    if org_id == MARKET_ORG_ID:
        member_count = 0
    else:
        count_result = await db.execute(
            select(func.count(OrgMembership.id)).where(OrgMembership.org_id == org_id)
        )
        member_count = count_result.scalar_one()
    return ApiResponse(data=(await _org_for_member(org, membership, member_count, db)).model_dump())


@router.put("/{org_id}", response_model=ApiResponse)
async def update_org(
    org_id: str,
    body: OrgUpdate,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Update an organization. Requires admin+ role."""
    membership = await require_org_permission(org_id, current_user, db, perms.ORG_SETTINGS)

    result = await db.execute(
        select(Organization).where(Organization.id == org_id)
    )
    org = result.scalar_one_or_none()
    if org is None:
        raise AppError("org_not_found", status_code=404)

    update_data = body.model_dump(exclude_unset=True)
    if "model_limits_enabled" in update_data:
        # A limit narrows what members can use, and anyone can create an
        # organization and add anyone to it: the platform decides.
        raise AppError(
            "model_limits_admin_only",
            status_code=403,
            detail="Only a platform administrator can switch model limits on or off",
        )

    # Market org review settings are locked — always require review
    if is_market_org(org_id):
        for key in (
            "review_agents", "review_connectors", "review_kbs",
            "review_mcp_servers", "review_workflows", "review_skills",
        ):
            update_data.pop(key, None)

    # Validate slug uniqueness if changing
    if "slug" in update_data and update_data["slug"] is not None:
        update_data["slug"] = await _ensure_unique_slug(
            update_data["slug"], db, exclude_id=org_id
        )

    before = {field: getattr(org, field) for field in update_data}
    for field, value in update_data.items():
        setattr(org, field, value)

    await _record_org(
        db, current_user, actions.ORG_UPDATE, org, changes=diff_changes(before, update_data, secret_fields=ORG_UNQUOTED_FIELDS)
    )
    await db.commit()

    # Re-fetch for fresh timestamps
    result = await db.execute(
        select(Organization).where(Organization.id == org_id)
    )
    org = result.scalar_one()
    count_result = await db.execute(
        select(func.count(OrgMembership.id)).where(OrgMembership.org_id == org_id)
    )
    member_count = count_result.scalar_one()
    return ApiResponse(data=(await _org_for_member(org, membership, member_count, db)).model_dump())


async def _dissolve_org_sharing(db: AsyncSession, org_id: str) -> None:
    """Unwind everything pointing at *org_id* before the org row is deleted.

    Two things go wrong without this.  Every resource model's ``org_id`` is a
    foreign key with no ``ON DELETE`` action, so deleting an org that anyone
    published into fails on the constraint.  And members keep the
    subscriptions they hold through this org, which is the one path where an
    org disappearing granted more lasting access than being removed from it.

    Resources are reverted to personal visibility, not deleted — the org is
    going away, their owners are not.  Child orgs are detached for the same
    foreign-key reason.  Does not commit; the caller owns the transaction.
    """
    from fim_one.db.models.agent import Agent
    from fim_one.db.models.connector import Connector
    from fim_one.db.models.knowledge_base import KnowledgeBase
    from fim_one.db.models.mcp_server import MCPServer
    from fim_one.db.models.skill import Skill
    from fim_one.db.models.workflow import Workflow

    member_ids = (
        await db.execute(
            select(OrgMembership.user_id).where(OrgMembership.org_id == org_id)
        )
    ).scalars().all()
    for member_id in member_ids:
        await reclaim_org_subscriptions(db, user_id=member_id, org_id=org_id)

    for model in (Agent, Connector, KnowledgeBase, MCPServer, Skill, Workflow):
        await db.execute(
            update(model)
            .where(model.org_id == org_id)
            .values(visibility="personal", org_id=None, publish_status=None)
        )

    await db.execute(
        update(Organization)
        .where(Organization.parent_id == org_id)
        .values(parent_id=None)
    )


async def _end_provider_access(db: AsyncSession, org_id: str) -> str:
    """End the sessions and API keys of the accounts linked to the organization's
    identity providers, which go with it; what to add to the audit entry.

    As when such a provider is deleted (``web/api/identity_providers.py``).
    To be called while the links are still there. Not committed.
    """
    from fim_one.db.models.identity import ExternalIdentity, IdentityProvider
    from fim_one.web.services.identity import end_provider_access

    linked = (
        await db.scalars(
            select(ExternalIdentity.user_id)
            .join(IdentityProvider, IdentityProvider.id == ExternalIdentity.provider_id)
            .where(IdentityProvider.org_id == org_id)
            .distinct()
        )
    ).all()
    if not linked:
        return ""
    keys = await end_provider_access(db, linked)
    return f"; accounts signed out: {len(linked)}; API keys deactivated: {keys}"


@router.delete("/{org_id}", response_model=ApiResponse)
async def delete_org(
    org_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Delete an organization. Owner only."""

    if org_id == MARKET_ORG_ID:
        raise AppError("cannot_delete_market_org", status_code=403)
    await require_org_owner(org_id, current_user, db)
    # Before the organization is loaded: the accounts' memberships go first.
    purged = await purge_org_token_accounts(db, org_id)
    signed_out = await _end_provider_access(db, org_id)

    result = await db.execute(
        select(Organization)
        .options(selectinload(Organization.memberships))
        .where(Organization.id == org_id)
    )
    org = result.scalar_one_or_none()
    if org is None:
        raise AppError("org_not_found", status_code=404)

    await _dissolve_org_sharing(db, org_id)
    await _record_org(
        db, current_user, actions.ORG_DELETE, org, detail=f"members={len(org.memberships)}{signed_out}"
    )
    await db.delete(org)
    await db.commit()
    for account in purged:
        account.remove_files()
    return ApiResponse(data={"deleted": org_id})


# ---------------------------------------------------------------------------
# Member management
# ---------------------------------------------------------------------------


@router.get("/{org_id}/members", response_model=ApiResponse)
async def list_members(
    org_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """List all members of an organization. Must be a member."""
    await require_org_member(org_id, current_user, db)

    result = await db.execute(
        select(OrgMembership)
        .where(
            OrgMembership.org_id == org_id,
            # The accounts organization tokens act through are not people.
            OrgMembership.user_id.not_in(select(OrgToken.service_user_id)),
        )
        .order_by(OrgMembership.created_at.asc())
    )
    memberships = result.scalars().all()

    items = []
    for m in memberships:
        items.append((await _membership_to_response(m, db)).model_dump())

    return ApiResponse(data=items)


@router.post("/{org_id}/members", response_model=ApiResponse)
async def add_member(
    org_id: str,
    body: MemberAdd,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Add a member by username or email. Requires admin+ role."""
    if is_market_org(org_id):
        raise AppError("cannot_add_member_to_market_org", status_code=400)

    actor_membership = await require_org_permission(
        org_id, current_user, db, perms.MEMBERS_MANAGE
    )

    # Verify the org exists
    org_result = await db.execute(
        select(Organization).where(Organization.id == org_id)
    )
    if org_result.scalar_one_or_none() is None:
        raise AppError("org_not_found", status_code=404)

    # Look up the target user
    if not body.username and not body.email:
        raise AppError(
            "username_or_email_required",
            status_code=400,
            detail="Must provide username or email",
        )

    conditions = []
    if body.username:
        conditions.append(User.username == body.username)
    if body.email:
        conditions.append(User.email == body.email)

    # Two accounts can hold one address (an unproven one is never merged with
    # a sign-in that proves it); the account whose address is proven is the
    # one an address names.
    user_result = await db.execute(
        select(User)
        .where(or_(*conditions))
        .order_by(User.email_verified.desc(), User.created_at.asc(), User.id.asc())
        .limit(1)
    )
    target_user = user_result.scalars().first()
    if target_user is None:
        raise AppError("user_not_found", status_code=404)
    # With email verification on, an address names only an account that
    # has proven it.
    if (
        not (body.username and target_user.username == body.username)
        and not target_user.email_verified
    ):
        from fim_one.core.security.address_proof import address_proof_required

        if await address_proof_required(db):
            raise AppError("user_not_found", status_code=404)

    # Check if already a member
    existing = await db.execute(
        select(OrgMembership).where(
            OrgMembership.org_id == org_id,
            OrgMembership.user_id == target_user.id,
        )
    )
    if existing.scalar_one_or_none() is not None:
        raise AppError(
            "already_member",
            status_code=409,
            detail="User is already a member of this organization",
        )

    actor_points = await org_permissions_of(actor_membership, db)
    custom_role: OrgRole | None = None
    if body.role_id:
        custom_role = await _locked_org_role(db, org_id, body.role_id)
        _refuse_escalation(actor_points, custom_role.permissions or [])
    else:
        _refuse_escalation(actor_points, perms.builtin_permissions(body.role))
    unit: OrgUnit | None = None
    if body.unit_id:
        if perms.DEPARTMENTS_MANAGE not in actor_points:
            raise HTTPException(status_code=403, detail="Organization admin access required")
        unit = await _org_unit(db, org_id, body.unit_id)

    role = "member" if custom_role is not None else body.role
    membership = OrgMembership(
        org_id=org_id,
        user_id=target_user.id,
        role=role,
        role_id=custom_role.id if custom_role is not None else None,
        unit_id=unit.id if unit is not None else None,
        invited_by=current_user.id,
    )
    db.add(membership)
    await _record_member(
        db,
        current_user,
        actions.ORG_MEMBER_ADD,
        org_id,
        target_user,
        role_to=role,
        custom_role_to=custom_role.name if custom_role is not None else None,
        unit_to=unit.name if unit is not None else None,
    )
    await db.commit()

    # Re-fetch for created_at
    result = await db.execute(
        select(OrgMembership).where(OrgMembership.id == membership.id)
    )
    membership = result.scalar_one()
    return ApiResponse(
        data=(await _membership_to_response(membership, db)).model_dump()
    )


@router.patch("/{org_id}/members/{user_id}", response_model=ApiResponse)
async def update_member_role(
    org_id: str,
    user_id: str,
    body: MemberRoleUpdate,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Update a member's role. Owner only. Cannot change own role."""
    await require_org_owner(org_id, current_user, db)
    await refuse_org_token_account(db, user_id)

    if user_id == current_user.id:
        raise AppError(
            "cannot_change_own_role",
            status_code=400,
            detail="Cannot change your own role",
        )

    result = await db.execute(
        select(OrgMembership).where(
            OrgMembership.org_id == org_id,
            OrgMembership.user_id == user_id,
        )
    )
    membership = result.scalar_one_or_none()
    if membership is None:
        raise AppError("membership_not_found", status_code=404)

    if membership.role == "owner":
        raise AppError(
            "cannot_change_owner_role",
            status_code=400,
            detail="Cannot change the owner's role. Use ownership transfer instead.",
        )

    if (body.role is None) == (body.role_id is None):
        raise AppError(
            "role_or_role_id_required",
            status_code=400,
            detail="Give either a built-in role or a custom role",
        )
    previous_role = membership.role
    previous_custom = (
        await db.get(OrgRole, membership.role_id) if membership.role_id else None
    )
    custom_role = await _locked_org_role(db, org_id, body.role_id) if body.role_id else None
    membership.role = "member" if custom_role is not None else str(body.role)
    membership.role_id = custom_role.id if custom_role is not None else None
    await _record_member(
        db,
        current_user,
        actions.ORG_MEMBER_ROLE_CHANGE,
        org_id,
        await db.get(User, user_id),
        user_id=user_id,
        role_from=previous_role,
        role_to=membership.role,
        custom_role_from=previous_custom.name if previous_custom is not None else None,
        custom_role_to=custom_role.name if custom_role is not None else None,
    )
    await db.commit()

    result = await db.execute(
        select(OrgMembership).where(OrgMembership.id == membership.id)
    )
    membership = result.scalar_one()
    return ApiResponse(
        data=(await _membership_to_response(membership, db)).model_dump()
    )


@router.delete("/{org_id}/members/{user_id}", response_model=ApiResponse)
async def remove_member(
    org_id: str,
    user_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Remove a member or self-leave.

    - Self-leave: anyone can leave (owner must transfer ownership first).
    - Remove others: admin+ can remove members (not other admins/owner).
    """
    is_self = user_id == current_user.id

    if org_id == MARKET_ORG_ID and is_self:
        raise AppError("cannot_leave_market_org", status_code=403)

    if not is_self:
        # Must be admin+ to remove others
        actor_membership = await require_org_permission(
            org_id, current_user, db, perms.MEMBERS_MANAGE
        )
        await refuse_org_token_account(db, user_id)
    else:
        # Self-leave — just need to be a member
        actor_membership = await require_org_member(org_id, current_user, db)

    # One after the other with changes of placements and listings, and with
    # a directory sync, which reads memberships to decide who it lists.
    from fim_one.web.api.org_structure import _lock_org

    await _lock_org(db, org_id)

    # Fetch the target membership
    result = await db.execute(
        select(OrgMembership).where(
            OrgMembership.org_id == org_id,
            OrgMembership.user_id == user_id,
        )
    )
    target_membership = result.scalar_one_or_none()
    if target_membership is None:
        raise AppError("membership_not_found", status_code=404)

    # Owners cannot leave without transferring ownership
    if target_membership.role == "owner" and is_self:
        raise AppError(
            "owner_cannot_leave",
            status_code=400,
            detail="Transfer ownership before leaving the organization",
        )

    # Nobody removes the owner; anyone but the owner needs every point the
    # member holds, and only the owner removes someone who manages members
    # (built-in: an admin cannot remove another admin).
    if not is_self and not perms.may_act_on(
        await org_permissions_of(actor_membership, db),
        actor_is_owner=actor_membership.role == "owner",
        target=await org_permissions_of(target_membership, db),
        target_is_owner=target_membership.role == "owner",
    ):
        raise AppError(
            "cannot_remove_admin",
            status_code=403,
            detail="Only the owner can remove admins",
        )

    # Revoke everything the user could reach only through this org: their
    # org-scoped subscriptions and the per-user credentials stored for those
    # resources (D4 — this org only; Market-published subs are left intact).
    await reclaim_org_subscriptions(db, user_id=user_id, org_id=org_id)
    # And the workspaces and groups of this organization that listed them:
    # coming back later is not coming back into them.
    from fim_one.web.services.directory_sync import drop_listings

    await drop_listings(db, org_id, user_id)

    await _record_member(
        db,
        current_user,
        actions.ORG_MEMBER_REMOVE,
        org_id,
        current_user if is_self else await db.get(User, user_id),
        user_id=user_id,
        role_from=target_membership.role,
        detail="left" if is_self else None,
    )
    await db.delete(target_membership)
    await db.commit()
    return ApiResponse(data={"removed": user_id, "org_id": org_id})


# ---------------------------------------------------------------------------
# The organization's audit records
# ---------------------------------------------------------------------------


class OrgAuditEntry(BaseModel):
    """One record as an organization's administrator is shown it.

    The model has no field for an address or a device: an organization is
    not shown where a request came from.
    """

    id: str
    # ``audit`` (events), ``review`` (the review trail) or ``call`` (call records).
    source: str
    created_at: str
    action: str
    actor_id: str | None = None
    actor_label: str | None = None
    actor_kind: str | None = None
    target_type: str | None = None
    target_id: str | None = None
    target_label: str | None = None
    outcome: str = "success"
    changes: dict[str, Any] | None = None
    detail: str | None = None
    extra: dict[str, Any] = {}


_ORG_AUDIT_SOURCES = "^(" + "|".join(audit_query.ORG_SOURCES) + ")$"


def _day(value: str | None) -> date | None:
    """``YYYY-MM-DD`` as a date; anything else is no filter."""
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return None


@router.get("/{org_id}/audit-log", response_model=PaginatedResponse)
async def list_org_audit_log(
    org_id: str,
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=200),
    source: str = Query("audit", pattern=_ORG_AUDIT_SOURCES),
    action: str | None = None,
    actor_id: str | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    outcome: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse:
    """The audit records of an organization, newest first, for its administrators.

    What carries the organization's id: events (membership and role
    changes, resources published to it, approvals decided in it), its
    review trail (``source=review``) and the calls made through its
    agents and workflows (``source=call``). No address and no device, and
    nothing a member did to their own account. A platform administrator
    who is not an administrator of the organization reads these in the
    platform's audit log instead.
    """
    await require_org_permission(org_id, current_user, db, perms.AUDIT_READ)

    found = await audit_query.list_events(
        db,
        scope="org",
        org_id=org_id,
        filters=audit_query.EventFilter(
            source=cast(audit_query.Source, source),
            action=action or None,
            actor_id=actor_id or None,
            target_type=target_type or None,
            target_id=target_id or None,
            outcome=outcome or None,
            date_from=_day(date_from),
            date_to=_day(date_to),
        ),
        offset=(page - 1) * size,
        limit=size,
    )

    # A call record names its caller by id alone. The name is filled in for
    # callers who are members of this organization, whom its administrators
    # can already see in the member list.
    unnamed = {row.actor_id for row in found.items if row.actor_id and not row.actor_label}
    names: dict[str, str] = {}
    if unnamed:
        members = await db.execute(
            select(User.id, User.username, User.email)
            .join(OrgMembership, OrgMembership.user_id == User.id)
            .where(OrgMembership.org_id == org_id, User.id.in_(unnamed))
        )
        names = {uid: username or email for uid, username, email in members.all()}

    return PaginatedResponse(
        items=[
            OrgAuditEntry(
                id=row.id,
                source=row.source,
                created_at=row.created_at.isoformat() if row.created_at else "",
                action=row.action,
                actor_id=row.actor_id,
                actor_label=row.actor_label or names.get(row.actor_id or ""),
                actor_kind=row.actor_kind,
                target_type=row.target_type,
                target_id=row.target_id,
                target_label=row.target_label,
                outcome=row.outcome,
                changes=row.changes,
                detail=row.detail,
                extra=row.extra,
            ).model_dump()
            for row in found.items
        ],
        total=found.total,
        page=page,
        size=size,
        pages=math.ceil(found.total / size) if found.total > 0 else 1,
    )


# ---------------------------------------------------------------------------
# Admin endpoints (system admins)
# ---------------------------------------------------------------------------


@admin_router.get("", response_model=PaginatedResponse)
async def admin_list_orgs(
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=100),
    search: str | None = Query(None, alias="q"),
    _admin: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse:
    """List all organizations (paginated). Admin only."""
    base = select(Organization)
    if search:
        base = base.where(
            or_(
                Organization.name.icontains(search, autoescape=True),
                Organization.slug.icontains(search, autoescape=True),
            )
        )

    count_result = await db.execute(
        select(func.count()).select_from(base.subquery())
    )
    total = count_result.scalar_one()

    result = await db.execute(
        base.order_by(Organization.created_at.desc())
        .offset((page - 1) * size)
        .limit(size)
    )
    orgs = result.scalars().all()

    if not orgs:
        return PaginatedResponse(items=[], total=total, page=page, size=size, pages=0)

    # Fetch owner info
    owner_ids = list({o.owner_id for o in orgs if o.owner_id})
    owners_by_id: dict[str, User] = {}
    if owner_ids:
        owner_result = await db.execute(
            select(User).where(User.id.in_(owner_ids))
        )
        owners_by_id = {u.id: u for u in owner_result.scalars().all()}

    # Count members per org
    org_ids = [o.id for o in orgs]
    member_counts: dict[str, int] = {}
    if org_ids:
        cnt_result = await db.execute(
            select(OrgMembership.org_id, func.count(OrgMembership.id).label("cnt"))
            .where(OrgMembership.org_id.in_(org_ids))
            .group_by(OrgMembership.org_id)
        )
        member_counts = {row.org_id: row.cnt for row in cnt_result.all()}

    items = []
    for o in orgs:
        owner = owners_by_id.get(o.owner_id)
        d = _org_to_response(o).model_dump()
        d["owner_username"] = owner.username if owner else None
        d["owner_email"] = owner.email if owner else ""
        d["member_count"] = member_counts.get(o.id, 0)
        items.append(d)

    return PaginatedResponse(
        items=items,
        total=total,
        page=page,
        size=size,
        pages=math.ceil(total / size) if total else 0,
    )


@admin_router.put("/{org_id}", response_model=ApiResponse)
async def admin_update_org(
    org_id: str,
    body: OrgUpdate,
    _admin: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Update any organization. Admin only."""
    result = await db.execute(select(Organization).where(Organization.id == org_id))
    org = result.scalar_one_or_none()
    if org is None:
        raise AppError("org_not_found", status_code=404)

    update_data = body.model_dump(exclude_unset=True)

    # Market org review settings are locked — always require review
    if is_market_org(org_id):
        for key in (
            "review_agents", "review_connectors", "review_kbs",
            "review_mcp_servers", "review_workflows", "review_skills",
        ):
            update_data.pop(key, None)

    if "slug" in update_data and update_data["slug"] is not None:
        update_data["slug"] = await _ensure_unique_slug(
            update_data["slug"], db, exclude_id=org_id
        )

    before = {field: getattr(org, field) for field in update_data}
    for field, value in update_data.items():
        setattr(org, field, value)

    await _record_org(
        db, _admin, actions.ORG_ADMIN_UPDATE, org, changes=diff_changes(before, update_data, secret_fields=ORG_UNQUOTED_FIELDS)
    )
    await db.commit()
    await db.refresh(org)

    count_result = await db.execute(
        select(func.count(OrgMembership.id)).where(OrgMembership.org_id == org_id)
    )
    member_count = count_result.scalar_one()
    d = _org_to_response(org).model_dump()
    d["member_count"] = member_count
    return ApiResponse(data=d)


@admin_router.delete("/{org_id}", response_model=ApiResponse)
async def admin_delete_org(
    org_id: str,
    _admin: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Force-delete an organization. Admin only."""

    if org_id == MARKET_ORG_ID:
        raise AppError("cannot_delete_market_org", status_code=403)
    # Before the organization is loaded: the accounts' memberships go first.
    purged = await purge_org_token_accounts(db, org_id)
    signed_out = await _end_provider_access(db, org_id)
    result = await db.execute(
        select(Organization)
        .options(selectinload(Organization.memberships))
        .where(Organization.id == org_id)
    )
    org = result.scalar_one_or_none()
    if org is None:
        raise AppError("org_not_found", status_code=404)

    await _dissolve_org_sharing(db, org_id)
    await _record_org(
        db,
        _admin,
        actions.ORG_ADMIN_DELETE,
        org,
        detail=f"owner={org.owner_id}; members={len(org.memberships)}{signed_out}",
    )
    await db.delete(org)
    await db.commit()
    for account in purged:
        account.remove_files()
    return ApiResponse(data={"deleted": org_id})
