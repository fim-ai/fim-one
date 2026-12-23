"""Administration of organization tokens (``web/org_tokens.py``).

Members holding ``org_tokens.manage`` (owners and administrators by default)
manage their organization's tokens; platform administrators manage any.
Only a signed-in session may: neither an API key nor a token can.

A token names agents shared in its organization, and may be placed in one
of its departments; an agent limited to departments must reach that
department. Creating a token creates the account it acts through; deleting
the token deletes the account and its conversations. The secret is shown
in the response that creates or rotates the token, and never again.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, delete, false, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core import org_permissions as perms
from fim_one.core.assembly.org_units import resource_scope_clause
from fim_one.core.audit import actions
from fim_one.core.audit import writer as audit
from fim_one.core.audit.redact import diff_changes
from fim_one.core.usage.ledger import used_by_users_since
from fim_one.db import get_session
from fim_one.db.models import Agent, User
from fim_one.db.models.org_token import OrgToken
from fim_one.db.models.organization import (
    UNIT_DEPARTMENT,
    Organization,
    OrgMembership,
    OrgUnit,
)
from fim_one.db.models.resource_subscription import ResourceSubscription
from fim_one.web.api.oauth import _require_session_user
from fim_one.web.auth import require_org_permission
from fim_one.web.exceptions import AppError
from fim_one.web.org_tokens import (
    MAX_AGENTS,
    instance_limits,
    new_org_token_secret,
    org_token_routes,
)
from fim_one.web.schemas.common import ApiResponse
from fim_one.web.services.default_plan import get_default_plan_id
from fim_one.web.services.quota_backend import ORG_TOKEN_ACCOUNT_KEY
from fim_one.web.services.user_deletion import purge_user_data

router = APIRouter(prefix="/api/org-tokens", tags=["org-tokens"])

_SUBSCRIPTION_SOURCE = "org_token"
_ADDRESS_DOMAIN = "org-token.invalid"


class OrgTokenCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    org_id: str = Field(min_length=1, max_length=36)
    name: str = Field(min_length=1, max_length=100)
    agent_ids: list[str] = Field(min_length=1, max_length=MAX_AGENTS)
    unit_id: str | None = Field(default=None, max_length=36)
    rate_limit_per_minute: int | None = Field(default=None, ge=1)
    max_concurrent: int | None = Field(default=None, ge=1)
    is_active: bool = True


class OrgTokenUpdate(BaseModel):
    """Fields left out stay as they are; ``unit_id``, ``rate_limit_per_minute``
    and ``max_concurrent`` sent as ``null`` are cleared."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=100)
    agent_ids: list[str] | None = Field(default=None, min_length=1, max_length=MAX_AGENTS)
    unit_id: str | None = Field(default=None, max_length=36)
    rate_limit_per_minute: int | None = Field(default=None, ge=1)
    max_concurrent: int | None = Field(default=None, ge=1)
    is_active: bool | None = None


async def _authorize(org_id: str, user: User, db: AsyncSession) -> None:
    if user.is_admin:
        return
    await require_org_permission(org_id, user, db, perms.ORG_TOKENS_MANAGE)


class ManagerReach:
    """What the acting manager may hand a token.

    A platform administrator, the organization's owner and a member with the
    built-in admin role hand out any of the organization's agents and
    departments. Anyone else holding ``org_tokens.manage`` only what they see
    themselves: agents whose department limits reach them, and their own
    department or one below it (or no department).
    """

    def __init__(self, actor_id: str | None, unit: OrgUnit | None) -> None:
        # ``None``: unrestricted.
        self.actor_id = actor_id
        self.unit = unit

    @property
    def restricted(self) -> bool:
        return self.actor_id is not None

    def agent_clause(self) -> Any:
        if self.actor_id is None:
            return true()
        return resource_scope_clause(Agent, "agent", self.actor_id)

    def unit_clause(self) -> Any:
        if self.actor_id is None:
            return true()
        if self.unit is None:
            return false()
        return OrgUnit.path.like(self.unit.path + "%")

    def allows_unit(self, unit: OrgUnit) -> bool:
        if self.actor_id is None:
            return True
        return self.unit is not None and unit.path.startswith(self.unit.path)


async def manager_reach(org_id: str, user: User, db: AsyncSession) -> ManagerReach:
    if user.is_admin:
        return ManagerReach(None, None)
    membership = (
        await db.execute(
            select(OrgMembership).where(
                OrgMembership.org_id == org_id, OrgMembership.user_id == user.id
            )
        )
    ).scalar_one_or_none()
    if membership is None:
        return ManagerReach(user.id, None)
    if membership.role == "owner" or (membership.role == "admin" and not membership.role_id):
        return ManagerReach(None, None)
    unit = await db.get(OrgUnit, membership.unit_id) if membership.unit_id else None
    return ManagerReach(user.id, unit if unit is not None and unit.org_id == org_id else None)


async def agents_out_of_reach(
    db: AsyncSession, reach: ManagerReach, agent_ids: list[str] | None
) -> list[str]:
    """Those of *agent_ids* that exist and the manager behind *reach* does
    not see. An agent deleted since is nobody's to protect and is left out."""
    named = [str(a) for a in (agent_ids or [])]
    if not reach.restricted or not named:
        return []
    existing = set((await db.execute(select(Agent.id).where(Agent.id.in_(named)))).scalars())
    seen = set(
        (
            await db.execute(select(Agent.id).where(Agent.id.in_(named), reach.agent_clause()))
        ).scalars()
    )
    return [a for a in named if a in existing and a not in seen]


async def _load(token_id: str, user: User, db: AsyncSession) -> OrgToken:
    """The token *user* may manage; 404 for anyone without the permission.

    Every route that changes a token, deletes it or returns its secret
    loads it here, so each holds to what create and update hold to: a
    manager limited to a department (:class:`ManagerReach`) manages only a
    token they could have created, one whose agents they see and whose
    department is theirs or below. Any other token of the organization
    answers 403 ``org_token_out_of_reach``: they can see it in the list
    and nothing more.
    """
    token = await db.get(OrgToken, token_id)
    if token is None:
        raise AppError("org_token_not_found", status_code=404)
    if not user.is_admin:
        try:
            await require_org_permission(token.org_id, user, db, perms.ORG_TOKENS_MANAGE)
        except HTTPException:
            raise AppError("org_token_not_found", status_code=404) from None
    reach = await manager_reach(token.org_id, user, db)
    if reach.restricted:
        unit = await _unit_of(db, token)
        if (unit is not None and not reach.allows_unit(unit)) or await agents_out_of_reach(
            db, reach, list(token.agent_ids or [])
        ):
            raise AppError(
                "org_token_out_of_reach",
                status_code=403,
                detail=(
                    "This token names agents or a department outside your own; "
                    "an organization administrator can manage it"
                ),
            )
    return token


async def _membership(db: AsyncSession, token: OrgToken) -> OrgMembership | None:
    return (
        await db.execute(
            select(OrgMembership).where(
                OrgMembership.org_id == token.org_id,
                OrgMembership.user_id == token.service_user_id,
            )
        )
    ).scalar_one_or_none()


def _bindable_clause(org_id: str) -> Any:
    """Agents a token of *org_id* may name: shared there and switched on."""
    return and_(
        Agent.org_id == org_id,
        Agent.visibility == "org",
        or_(Agent.publish_status.is_(None), Agent.publish_status == "approved"),
        Agent.is_active == True,  # noqa: E712
        Agent.is_builder == False,  # noqa: E712
    )


async def _checked_agents(
    db: AsyncSession,
    org_id: str,
    service_user_id: str,
    agent_ids: list[str],
    reach: ManagerReach | None = None,
) -> list[str]:
    """*agent_ids* cleaned; 422 unless each is bindable, its department
    limits reach the token's department and, with *reach*, the manager."""
    wanted = list(dict.fromkeys(a.strip() for a in agent_ids if a.strip()))
    if not wanted:
        raise AppError("org_token_agents_invalid", status_code=422)
    found = set(
        (
            await db.execute(
                select(Agent.id).where(
                    Agent.id.in_(wanted),
                    _bindable_clause(org_id),
                    resource_scope_clause(Agent, "agent", service_user_id),
                    reach.agent_clause() if reach is not None else true(),
                )
            )
        ).scalars()
    )
    missing = [a for a in wanted if a not in found]
    if missing:
        raise AppError(
            "org_token_agents_invalid",
            status_code=422,
            detail=(
                "Only agents shared in this organization, open to the token's "
                "department and to you, can be named"
            ),
            detail_args={"agent_ids": ", ".join(missing)},
        )
    return wanted


async def _checked_unit(
    db: AsyncSession, org_id: str, unit_id: str | None, reach: ManagerReach
) -> str | None:
    if not unit_id:
        return None
    unit = await db.get(OrgUnit, unit_id)
    if unit is None or unit.org_id != org_id:
        raise AppError("org_unit_not_found", status_code=404)
    # As for a member: only a department is a placement. A workspace or a
    # user group lists its members; a token's account is not one of them.
    if unit.unit_type != UNIT_DEPARTMENT:
        raise AppError(
            "unit_not_a_department",
            status_code=400,
            detail="A token is placed in a department; workspaces and groups list their members",
        )
    if not reach.allows_unit(unit):
        raise AppError(
            "org_token_unit_out_of_reach",
            status_code=422,
            detail="A token can be placed only in your own department or one below it",
        )
    return unit.id


def _checked_limits(rpm: int | None, at_once: int | None) -> None:
    limits = instance_limits()
    if rpm is not None and rpm > limits.org_rpm:
        raise AppError(
            "org_token_limit_too_high",
            status_code=422,
            detail=f"Requests per minute can be at most {limits.org_rpm}",
            detail_args={"field": "rate_limit_per_minute", "max": limits.org_rpm},
        )
    if at_once is not None and at_once > limits.org_concurrency:
        raise AppError(
            "org_token_limit_too_high",
            status_code=422,
            detail=f"Requests at once can be at most {limits.org_concurrency}",
            detail_args={"field": "max_concurrent", "max": limits.org_concurrency},
        )


async def _sync_subscriptions(
    db: AsyncSession, user_id: str, org_id: str, agent_ids: list[str]
) -> None:
    """Subscribe the token's account to exactly *agent_ids*.

    A shared agent is visible through a subscription; whether it is still
    shared, and still reaches the department, is checked again at use.
    """
    await db.execute(
        delete(ResourceSubscription).where(
            ResourceSubscription.user_id == user_id,
            ResourceSubscription.resource_type == "agent",
            ResourceSubscription.resource_id.not_in(agent_ids),
        )
    )
    have = set(
        (
            await db.execute(
                select(ResourceSubscription.resource_id).where(
                    ResourceSubscription.user_id == user_id,
                    ResourceSubscription.resource_type == "agent",
                )
            )
        ).scalars()
    )
    for agent_id in agent_ids:
        if agent_id not in have:
            db.add(
                ResourceSubscription(
                    user_id=user_id,
                    resource_type="agent",
                    resource_id=agent_id,
                    org_id=org_id,
                    source=_SUBSCRIPTION_SOURCE,
                )
            )


async def _free_username(db: AsyncSession) -> str:
    while True:
        candidate = f"orgtoken_{uuid.uuid4().hex[:10]}"
        taken = (
            await db.execute(select(User.id).where(User.username == candidate))
        ).scalar_one_or_none()
        if taken is None:
            return candidate


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _month_start(now: datetime | None = None) -> datetime:
    now = now or datetime.now(UTC)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _out(
    token: OrgToken,
    *,
    unit: OrgUnit | None = None,
    tokens_this_month: int = 0,
    out_of_reach: bool = False,
) -> dict[str, Any]:
    """A token as the API shows it. *out_of_reach*: the reader may not
    manage it (:func:`_load` would answer 403), and is shown its prefix
    and status without its name or its department's."""
    limits = instance_limits()
    return {
        "id": token.id,
        "org_id": token.org_id,
        "name": None if out_of_reach else token.name,
        "out_of_reach": out_of_reach,
        "key_prefix": token.key_prefix,
        "agent_ids": list(token.agent_ids or []),
        "unit_id": unit.id if unit is not None else None,
        "unit_name": unit.name if unit is not None and not out_of_reach else None,
        "rate_limit_per_minute": token.rate_limit_per_minute,
        "max_concurrent": token.max_concurrent,
        "effective_rate_limit_per_minute": min(
            token.rate_limit_per_minute or limits.token_rpm, limits.org_rpm
        ),
        "effective_max_concurrent": min(
            token.max_concurrent or limits.token_concurrency, limits.org_concurrency
        ),
        "is_active": token.is_active,
        "total_requests": token.total_requests,
        "tokens_this_month": tokens_this_month,
        "last_used_at": _iso(token.last_used_at),
        "rotated_at": _iso(token.rotated_at),
        "created_at": _iso(token.created_at),
    }


def _audited(token: OrgToken, unit_id: str | None) -> dict[str, Any]:
    return {
        "name": token.name,
        "agent_ids": sorted(token.agent_ids or []),
        "unit_id": unit_id,
        "rate_limit_per_minute": token.rate_limit_per_minute,
        "max_concurrent": token.max_concurrent,
        "is_active": token.is_active,
    }


async def _record(
    db: AsyncSession,
    actor: User,
    action: str,
    token: OrgToken,
    *,
    changes: dict[str, dict[str, Any]] | None = None,
    detail: str | None = None,
) -> None:
    await audit.record(
        action,
        actor=audit.actor_of(actor),
        org_id=token.org_id,
        target_type="org_token",
        target_id=token.id,
        target_label=token.name,
        changes=changes,
        detail=detail,
        db=db,
    )


async def _described(db: AsyncSession, token: OrgToken) -> dict[str, Any]:
    """One token as the list shows it: with its department and this
    calendar month's model tokens (UTC)."""
    used = await used_by_users_since(db, _month_start(), user_ids=[token.service_user_id])
    return _out(
        token,
        unit=await _unit_of(db, token),
        tokens_this_month=used.get(token.service_user_id, 0),
    )


async def _unit_of(db: AsyncSession, token: OrgToken) -> OrgUnit | None:
    membership = await _membership(db, token)
    if membership is None or not membership.unit_id:
        return None
    return await db.get(OrgUnit, membership.unit_id)


@router.get("", response_model=ApiResponse)
async def list_org_tokens(
    org_id: str = Query(...),
    current_user: User = Depends(_require_session_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """The organization's tokens, with this calendar month's model tokens (UTC).

    A manager limited to a department sees every token's prefix, status and
    figures, and the name and department only of those they may manage.
    """
    await _authorize(org_id, current_user, db)
    tokens = (
        (
            await db.execute(
                select(OrgToken)
                .where(OrgToken.org_id == org_id)
                .order_by(OrgToken.created_at.asc(), OrgToken.id.asc())
            )
        )
        .scalars()
        .all()
    )
    units: dict[str, OrgUnit] = {}
    if tokens:
        rows = await db.execute(
            select(OrgMembership.user_id, OrgUnit)
            .join(OrgUnit, OrgUnit.id == OrgMembership.unit_id)
            .where(
                OrgMembership.org_id == org_id,
                OrgMembership.user_id.in_([t.service_user_id for t in tokens]),
            )
        )
        units = {uid: unit for uid, unit in rows.all()}
    used = await used_by_users_since(
        db, _month_start(), user_ids=[t.service_user_id for t in tokens]
    )
    # The test ``_load`` makes: a manager limited to a department manages a
    # token whose agents they see and whose department is theirs or below.
    reach = await manager_reach(org_id, current_user, db)
    unseen_agents = set(
        await agents_out_of_reach(
            db, reach, sorted({str(a) for t in tokens for a in (t.agent_ids or [])})
        )
    )

    def out_of_reach(token: OrgToken) -> bool:
        if not reach.restricted:
            return False
        unit = units.get(token.service_user_id)
        return (unit is not None and not reach.allows_unit(unit)) or any(
            str(a) in unseen_agents for a in (token.agent_ids or [])
        )

    return ApiResponse(
        data=[
            _out(
                t,
                unit=units.get(t.service_user_id),
                tokens_this_month=used.get(t.service_user_id, 0),
                out_of_reach=out_of_reach(t),
            )
            for t in tokens
        ]
    )


@router.get("/options", response_model=ApiResponse)
async def org_token_options(
    org_id: str = Query(...),
    current_user: User = Depends(_require_session_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """What a token of *org_id* may name: agents, departments, the limits,
    and the routes a token can call."""
    await _authorize(org_id, current_user, db)
    reach = await manager_reach(org_id, current_user, db)
    agents = (
        await db.execute(
            select(Agent.id, Agent.name, Agent.description)
            .where(_bindable_clause(org_id), reach.agent_clause())
            .order_by(Agent.name.asc(), Agent.id.asc())
        )
    ).all()
    units = (
        (
            await db.execute(
                select(OrgUnit)
                .where(
                    OrgUnit.org_id == org_id,
                    OrgUnit.unit_type == UNIT_DEPARTMENT,
                    reach.unit_clause(),
                )
                .order_by(OrgUnit.path.asc())
            )
        )
        .scalars()
        .all()
    )
    limits = instance_limits()
    return ApiResponse(
        data={
            "agents": [{"id": a.id, "name": a.name, "description": a.description} for a in agents],
            "units": [{"id": u.id, "name": u.name, "depth": u.depth} for u in units],
            "limits": {
                "default_rate_limit_per_minute": limits.token_rpm,
                "default_max_concurrent": limits.token_concurrency,
                "org_rate_limit_per_minute": limits.org_rpm,
                "org_max_concurrent": limits.org_concurrency,
            },
            "routes": [{"method": m, "path": p} for m, p in org_token_routes()],
        }
    )


@router.post("", response_model=ApiResponse)
async def create_org_token(
    body: OrgTokenCreate,
    current_user: User = Depends(_require_session_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Create a token and its account; the response carries the secret, shown this once."""
    await _authorize(body.org_id, current_user, db)
    if await db.get(Organization, body.org_id) is None:
        raise AppError("org_not_found", status_code=404)
    reach = await manager_reach(body.org_id, current_user, db)
    unit_id = await _checked_unit(db, body.org_id, body.unit_id, reach)
    _checked_limits(body.rate_limit_per_minute, body.max_concurrent)
    name = body.name.strip()

    account = User(
        username=await _free_username(db),
        display_name=name[:50],
        password_hash=None,
        email=f"org-token-{uuid.uuid4().hex}@{_ADDRESS_DOMAIN}",
        email_verified=False,
        plan_id=await get_default_plan_id(db),
        onboarding_completed=True,
    )
    db.add(account)
    await db.flush()
    db.add(
        OrgMembership(
            org_id=body.org_id,
            user_id=account.id,
            role="member",
            invited_by=current_user.id,
            unit_id=unit_id,
        )
    )
    await db.flush()
    agent_ids = await _checked_agents(db, body.org_id, account.id, body.agent_ids, reach)

    secret, prefix, digest = new_org_token_secret()
    token = OrgToken(
        org_id=body.org_id,
        name=name,
        key_prefix=prefix,
        key_hash=digest,
        service_user_id=account.id,
        agent_ids=agent_ids,
        rate_limit_per_minute=body.rate_limit_per_minute,
        max_concurrent=body.max_concurrent,
        is_active=body.is_active,
        created_by=current_user.id,
    )
    db.add(token)
    await db.flush()
    await _sync_subscriptions(db, account.id, body.org_id, agent_ids)
    await _record(
        db,
        current_user,
        actions.ORG_TOKEN_CREATE,
        token,
        # The account is named here because the quota check reads it back:
        # what the token consumes counts against its creator, also once
        # the token and its account are deleted (``quota_backend``).
        changes=diff_changes(
            None, {**_audited(token, unit_id), ORG_TOKEN_ACCOUNT_KEY: account.id}
        ),
    )
    await db.commit()
    await db.refresh(token)
    return ApiResponse(data={**await _described(db, token), "secret": secret})


@router.patch("/{token_id}", response_model=ApiResponse)
async def update_org_token(
    token_id: str,
    body: OrgTokenUpdate,
    current_user: User = Depends(_require_session_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    token = await _load(token_id, current_user, db)
    reach = await manager_reach(token.org_id, current_user, db)
    membership = await _membership(db, token)
    before = _audited(token, membership.unit_id if membership else None)
    sent = body.model_fields_set

    if "unit_id" in sent:
        # A token placed in a workspace or a group before that was refused
        # keeps working as it is; an edit that sends the field has to name
        # a department, or none.
        unit_id = await _checked_unit(db, token.org_id, body.unit_id, reach)
        if membership is None:
            membership = OrgMembership(
                org_id=token.org_id, user_id=token.service_user_id, role="member"
            )
            db.add(membership)
        membership.unit_id = unit_id
        await db.flush()
    if body.name is not None:
        token.name = body.name.strip()
    # Only what is sent is checked: a ceiling lowered since leaves the
    # stored value in force, capped at the ceiling when used.
    _checked_limits(
        body.rate_limit_per_minute if "rate_limit_per_minute" in sent else None,
        body.max_concurrent if "max_concurrent" in sent else None,
    )
    if "rate_limit_per_minute" in sent:
        token.rate_limit_per_minute = body.rate_limit_per_minute
    if "max_concurrent" in sent:
        token.max_concurrent = body.max_concurrent
    if body.is_active is not None:
        token.is_active = body.is_active
    if body.agent_ids is not None or "unit_id" in sent:
        # A new department may no longer be reached by the agents named.
        agent_ids = await _checked_agents(
            db,
            token.org_id,
            token.service_user_id,
            body.agent_ids if body.agent_ids is not None else list(token.agent_ids or []),
            # Agents already named are only re-checked against the department.
            reach if body.agent_ids is not None else None,
        )
        token.agent_ids = agent_ids
        await _sync_subscriptions(db, token.service_user_id, token.org_id, agent_ids)
    await _record(
        db,
        current_user,
        actions.ORG_TOKEN_UPDATE,
        token,
        changes=diff_changes(before, _audited(token, membership.unit_id if membership else None)),
    )
    await db.commit()
    await db.refresh(token)
    return ApiResponse(data=await _described(db, token))


@router.post("/{token_id}/rotate", response_model=ApiResponse)
async def rotate_org_token(
    token_id: str,
    current_user: User = Depends(_require_session_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Replace the secret; the old one stops working now. Shown this once."""
    token = await _load(token_id, current_user, db)
    secret, prefix, digest = new_org_token_secret()
    token.key_prefix = prefix
    token.key_hash = digest
    token.rotated_at = datetime.now(UTC)
    await _record(db, current_user, actions.ORG_TOKEN_ROTATE, token, detail=f"prefix={prefix}")
    await db.commit()
    await db.refresh(token)
    return ApiResponse(data={**await _described(db, token), "secret": secret})


@router.delete("/{token_id}", response_model=ApiResponse)
async def delete_org_token(
    token_id: str,
    current_user: User = Depends(_require_session_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Delete a token, its account and the account's conversations."""
    token = await _load(token_id, current_user, db)
    await _record(db, current_user, actions.ORG_TOKEN_DELETE, token)
    purged = await purge_user_data(db, token.service_user_id)
    await db.commit()
    purged.remove_files()
    return ApiResponse(data={"deleted": token_id})


async def purge_org_token_accounts(db: AsyncSession, org_id: str) -> list[Any]:
    """Stage the removal of every token account of *org_id*.

    For deleting the organization: its tokens go by cascade, their accounts
    would not. Does not commit; the caller removes the returned
    :class:`~fim_one.web.services.user_deletion.PurgedUser` files after it has.
    """
    account_ids = (
        (await db.execute(select(OrgToken.service_user_id).where(OrgToken.org_id == org_id)))
        .scalars()
        .all()
    )
    return [await purge_user_data(db, account_id) for account_id in account_ids]
