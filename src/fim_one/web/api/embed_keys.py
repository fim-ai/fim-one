"""Administration of embed keys.

An organization's administrators manage its keys; platform administrators
manage every key. A key may be bound only to agents shared in its own
organization. Creating accounts for host users seen for the first time is a
platform administrator's switch (``allow_signup`` on the key's identity
provider): otherwise a key would let an organization administrator create
accounts on an instance where registration is closed. Anyone who may manage
the key may switch it off.

The secret is shown once, in the creation response.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, delete, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core import org_permissions as perms
from fim_one.core.audit import actions
from fim_one.core.audit import writer as audit
from fim_one.core.audit.redact import diff_changes
from fim_one.db import get_session
from fim_one.db.models import Agent, User
from fim_one.db.models.embed import EmbedGrant, EmbedKey
from fim_one.db.models.identity import EMBED_PROVIDER_TYPE, ExternalIdentity, IdentityProvider
from fim_one.db.models.organization import Organization, OrgUnitGrant
from fim_one.web.api.oauth import _require_session_user
from fim_one.web.api.org_tokens import ManagerReach, agents_out_of_reach, manager_reach
from fim_one.web.auth import require_org_permission
from fim_one.web.embed import MAX_AGENTS, MAX_ALLOWED_ORIGINS, new_embed_secret, normalize_origin
from fim_one.web.exceptions import AppError
from fim_one.web.schemas.common import ApiResponse

router = APIRouter(prefix="/api/embed-keys", tags=["embed-keys"])


class EmbedKeyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    org_id: str = Field(min_length=1, max_length=36)
    name: str = Field(min_length=1, max_length=100)
    agent_ids: list[str] = Field(min_length=1, max_length=MAX_AGENTS)
    allowed_origins: list[str] = Field(min_length=1, max_length=MAX_ALLOWED_ORIGINS)
    is_active: bool = True
    # Platform administrators only.
    allow_signup: bool = False


class EmbedKeyUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=100)
    agent_ids: list[str] | None = Field(default=None, min_length=1, max_length=MAX_AGENTS)
    allowed_origins: list[str] | None = Field(
        default=None, min_length=1, max_length=MAX_ALLOWED_ORIGINS
    )
    is_active: bool | None = None
    # Switching on: platform administrators only, with the fingerprint of the
    # configuration they approved (``config_fingerprint`` of the key as read).
    allow_signup: bool | None = None
    config_fingerprint: str | None = Field(default=None, max_length=64)


async def _authorize(org_id: str, user: User, db: AsyncSession) -> None:
    if user.is_admin:
        return
    await require_org_permission(org_id, user, db, perms.EMBED_KEYS_MANAGE)


async def _load(
    key_id: str, user: User, db: AsyncSession, *, for_update: bool = False
) -> tuple[EmbedKey, IdentityProvider]:
    """The key *user* may manage, with its provider; 404 for anyone without
    the permission, 403 ``embed_key_out_of_reach`` for a key bound to agents
    a department-limited manager does not see.
    With *for_update* both rows stay locked until the transaction ends
    (PostgreSQL; SQLite takes no row locks)."""
    stmt = (
        select(EmbedKey, IdentityProvider)
        .join(IdentityProvider, IdentityProvider.id == EmbedKey.provider_id)
        .where(EmbedKey.id == key_id)
    )
    if for_update:
        # FOR NO KEY UPDATE: a first token inserting rows that reference the
        # key (a grant, an identity link) takes KEY SHARE, which this does not
        # block, so the two never deadlock.
        stmt = stmt.with_for_update(key_share=True).execution_options(populate_existing=True)
    row = (await db.execute(stmt)).one_or_none()
    if row is None:
        raise AppError("embed_key_not_found", status_code=404)
    key, provider = row
    if not user.is_admin:
        try:
            await require_org_permission(key.org_id, user, db, perms.EMBED_KEYS_MANAGE)
        except HTTPException:
            # Someone with no say over the organization learns nothing.
            raise AppError("embed_key_not_found", status_code=404) from None
    # As for organization tokens (``org_tokens._load``): a manager limited to
    # a department manages only a key whose agents they see. Every route
    # that changes or deletes a key loads it here.
    reach = await manager_reach(key.org_id, user, db)
    if await agents_out_of_reach(db, reach, list(key.agent_ids or [])):
        raise AppError(
            "embed_key_out_of_reach",
            status_code=403,
            detail=(
                "This key is bound to agents outside your department; "
                "an organization administrator can manage it"
            ),
        )
    return key, provider


def _bindable_clause(org_id: str) -> Any:
    """Agents that may be bound to a key of *org_id*: shared there, switched on."""
    return and_(
        Agent.org_id == org_id,
        Agent.visibility == "org",
        or_(Agent.publish_status.is_(None), Agent.publish_status == "approved"),
        Agent.is_active == True,  # noqa: E712
        Agent.is_builder == False,  # noqa: E712
        # An agent limited to departments is not for whoever the embedding
        # system signs in; only one open to the whole organization is bound.
        ~exists().where(
            OrgUnitGrant.subject_type == "agent",
            OrgUnitGrant.subject_id == Agent.id,
            OrgUnitGrant.org_id == org_id,
        ),
    )


async def _checked_agents(
    db: AsyncSession, org_id: str, agent_ids: list[str], reach: ManagerReach
) -> list[str]:
    wanted = list(dict.fromkeys(a.strip() for a in agent_ids if a.strip()))
    if not wanted:
        raise AppError("embed_key_agents_invalid", status_code=422)
    found = set(
        (
            await db.execute(
                select(Agent.id).where(
                    Agent.id.in_(wanted), _bindable_clause(org_id), reach.agent_clause()
                )
            )
        ).scalars()
    )
    missing = [a for a in wanted if a not in found]
    if missing:
        raise AppError(
            "embed_key_agents_invalid",
            status_code=422,
            detail="Only agents shared in this organization can be bound",
            detail_args={"agent_ids": ", ".join(missing)},
        )
    return wanted


def _checked_origins(origins: list[str]) -> list[str]:
    cleaned: list[str] = []
    for raw in origins:
        try:
            cleaned.append(normalize_origin(raw))
        except ValueError as exc:
            raise AppError(
                "embed_key_origin_invalid",
                status_code=422,
                detail=f"{raw!r}: {exc}",
                detail_args={"origin": str(raw)[:200]},
            ) from exc
    return list(dict.fromkeys(cleaned))


def config_fingerprint(agent_ids: list[str] | None, origins: list[str] | None) -> str:
    """What a platform administrator approves account creation for: the
    agents and the origins of the key."""
    text = json.dumps([sorted(agent_ids or []), sorted(origins or [])])
    return hashlib.sha256(text.encode()).hexdigest()


def _out(
    key: EmbedKey,
    provider: IdentityProvider,
    *,
    org_name: str | None = None,
    linked: int = 0,
    out_of_reach: bool = False,
) -> dict[str, Any]:
    """A key as the API shows it. *out_of_reach*: the reader may not manage
    it (:func:`_load` would answer 403), and is shown its prefix and status
    without its name."""
    def _iso(value: datetime | None) -> str | None:
        return value.isoformat() if value else None

    return {
        "id": key.id,
        "org_id": key.org_id,
        "org_name": org_name,
        "name": None if out_of_reach else key.name,
        "out_of_reach": out_of_reach,
        "key_prefix": key.key_prefix,
        "agent_ids": list(key.agent_ids or []),
        "allowed_origins": list(key.allowed_origins or []),
        "is_active": key.is_active,
        "allow_signup": provider.allow_signup,
        "config_fingerprint": config_fingerprint(key.agent_ids, key.allowed_origins),
        "linked_users": linked,
        "last_used_at": _iso(key.last_used_at),
        "created_at": _iso(key.created_at),
    }


def _audited(key: EmbedKey, provider: IdentityProvider) -> dict[str, Any]:
    return {
        "name": key.name,
        "agent_ids": sorted(key.agent_ids or []),
        "allowed_origins": sorted(key.allowed_origins or []),
        "is_active": key.is_active,
        "allow_signup": provider.allow_signup,
    }


async def _record(
    db: AsyncSession,
    actor: User,
    action: str,
    key: EmbedKey,
    *,
    changes: dict[str, dict[str, Any]] | None = None,
    detail: str | None = None,
) -> None:
    await audit.record(
        action,
        actor=audit.actor_of(actor),
        org_id=key.org_id,
        target_type="embed_key",
        target_id=key.id,
        target_label=key.name,
        changes=changes,
        detail=detail,
        db=db,
    )


@router.get("", response_model=ApiResponse)
async def list_embed_keys(
    org_id: str | None = Query(None),
    current_user: User = Depends(_require_session_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """One organization's keys, or (platform administrators) every key.

    A manager limited to a department sees every key's prefix and status,
    and the name only of those they may manage.
    """
    if org_id is None:
        if not current_user.is_admin:
            raise AppError("admin_required", status_code=403, detail="Admin access required")
    else:
        await _authorize(org_id, current_user, db)
    stmt = (
        select(EmbedKey, IdentityProvider, Organization.name)
        .join(IdentityProvider, IdentityProvider.id == EmbedKey.provider_id)
        .join(Organization, Organization.id == EmbedKey.org_id)
        .order_by(EmbedKey.created_at.asc(), EmbedKey.id.asc())
    )
    if org_id is not None:
        stmt = stmt.where(EmbedKey.org_id == org_id)
    rows = (await db.execute(stmt)).all()
    counts: dict[str, int] = {}
    if rows:
        counted = await db.execute(
            select(ExternalIdentity.provider_id, func.count())
            .where(ExternalIdentity.provider_id.in_([p.id for _, p, _ in rows]))
            .group_by(ExternalIdentity.provider_id)
        )
        counts = {pid: int(n) for pid, n in counted.all()}
    # The test ``_load`` makes: a manager limited to a department manages a
    # key only when they see every agent it is bound to. Platform
    # administrators (the only readers of the list of every key) see all.
    unseen_agents: set[str] = set()
    if org_id is not None:
        reach = await manager_reach(org_id, current_user, db)
        unseen_agents = set(
            await agents_out_of_reach(
                db, reach, sorted({str(a) for k, _, _ in rows for a in (k.agent_ids or [])})
            )
        )
    return ApiResponse(
        data=[
            _out(
                k,
                p,
                org_name=name,
                linked=counts.get(p.id, 0),
                out_of_reach=any(str(a) in unseen_agents for a in (k.agent_ids or [])),
            )
            for k, p, name in rows
        ]
    )


@router.get("/agents", response_model=ApiResponse)
async def list_bindable_agents(
    org_id: str = Query(...),
    current_user: User = Depends(_require_session_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """The agents a key of *org_id* may be bound to."""
    await _authorize(org_id, current_user, db)
    reach = await manager_reach(org_id, current_user, db)
    rows = (
        await db.execute(
            select(Agent.id, Agent.name, Agent.description)
            .where(_bindable_clause(org_id), reach.agent_clause())
            .order_by(Agent.name.asc(), Agent.id.asc())
        )
    ).all()
    return ApiResponse(
        data=[{"id": r.id, "name": r.name, "description": r.description} for r in rows]
    )


@router.post("", response_model=ApiResponse)
async def create_embed_key(
    body: EmbedKeyCreate,
    current_user: User = Depends(_require_session_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Create a key; the response carries its secret, shown this once."""
    await _authorize(body.org_id, current_user, db)
    if await db.get(Organization, body.org_id) is None:
        raise AppError("org_not_found", status_code=404)
    if body.allow_signup and not current_user.is_admin:
        raise AppError("embed_key_signup_requires_admin", status_code=403)
    agent_ids = await _checked_agents(
        db, body.org_id, body.agent_ids, await manager_reach(body.org_id, current_user, db)
    )
    origins = _checked_origins(body.allowed_origins)

    provider = IdentityProvider(
        org_id=body.org_id,
        name=f"Embed: {body.name.strip()}"[:100],
        provider_type=EMBED_PROVIDER_TYPE,
        config=None,
        is_active=True,
        allow_signup=body.allow_signup,
        email_trusted=False,
        created_by=current_user.id,
    )
    db.add(provider)
    await db.flush()
    secret, prefix, digest = new_embed_secret()
    key = EmbedKey(
        org_id=body.org_id,
        name=body.name.strip(),
        key_prefix=prefix,
        key_hash=digest,
        agent_ids=agent_ids,
        allowed_origins=origins,
        is_active=body.is_active,
        provider_id=provider.id,
        created_by=current_user.id,
    )
    db.add(key)
    await db.flush()
    await _record(
        db,
        current_user,
        actions.EMBED_KEY_CREATE,
        key,
        changes=diff_changes(None, _audited(key, provider)),
    )
    await db.commit()
    await db.refresh(key)
    return ApiResponse(data={**_out(key, provider), "secret": secret})


@router.patch("/{key_id}", response_model=ApiResponse)
async def update_embed_key(
    key_id: str,
    body: EmbedKeyUpdate,
    current_user: User = Depends(_require_session_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    # Locked while the request decides (PostgreSQL): an approval and a change
    # of the agents or origins cannot interleave.
    key, provider = await _load(key_id, current_user, db, for_update=True)
    before = _audited(key, provider)
    is_admin = bool(current_user.is_admin)
    switching_on = bool(body.allow_signup) and not provider.allow_signup
    if switching_on and not is_admin:
        raise AppError("embed_key_signup_requires_admin", status_code=403)
    if switching_on and not hmac.compare_digest(
        body.config_fingerprint or "", config_fingerprint(key.agent_ids, key.allowed_origins)
    ):
        raise AppError(
            "embed_key_config_changed",
            status_code=409,
            detail="The key's agents or origins are not the ones this request was made for",
        )
    if body.name is not None:
        key.name = body.name.strip()
        provider.name = f"Embed: {key.name}"[:100]
    reconfigured = False
    if body.agent_ids is not None:
        agents = await _checked_agents(
            db, key.org_id, body.agent_ids, await manager_reach(key.org_id, current_user, db)
        )
        reconfigured |= sorted(agents) != sorted(key.agent_ids or [])
        key.agent_ids = agents
    if body.allowed_origins is not None:
        origins = _checked_origins(body.allowed_origins)
        reconfigured |= sorted(origins) != sorted(key.allowed_origins or [])
        key.allowed_origins = origins
    if body.is_active is not None:
        key.is_active = body.is_active
    if body.allow_signup is not None and (is_admin or body.allow_signup is False):
        provider.allow_signup = body.allow_signup
    if reconfigured and not is_admin:
        # What a platform administrator approved was the key as it was. Written
        # whatever this request read: an approval committed since is undone too.
        provider.allow_signup = False
        await db.flush()
        await db.execute(
            update(IdentityProvider)
            .where(IdentityProvider.id == provider.id)
            .values(allow_signup=False)
            .execution_options(synchronize_session=False)
        )
    if switching_on:
        # The approval is written first, which takes the write lock (on SQLite
        # too, where FOR UPDATE is ignored); then the key is read again. A change
        # of its agents or origins committed since the approval was read shows
        # here, and nothing is switched on.
        approved = config_fingerprint(key.agent_ids, key.allowed_origins)
        await db.flush()
        fresh = (
            await db.execute(
                select(EmbedKey.agent_ids, EmbedKey.allowed_origins).where(EmbedKey.id == key.id)
            )
        ).one()
        if not hmac.compare_digest(config_fingerprint(fresh[0], fresh[1]), approved):
            await db.rollback()
            raise AppError(
                "embed_key_config_changed",
                status_code=409,
                detail="The key's agents or origins changed while this request was made",
            )
    await _record(
        db,
        current_user,
        actions.EMBED_KEY_UPDATE,
        key,
        changes=diff_changes(before, _audited(key, provider)),
    )
    await db.commit()
    await db.refresh(key)
    await db.refresh(provider)
    return ApiResponse(data=_out(key, provider))


@router.delete("/{key_id}", response_model=ApiResponse)
async def delete_embed_key(
    key_id: str,
    current_user: User = Depends(_require_session_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Delete a key: its tokens stop working and its links to host users go.

    The accounts it created stay (with their conversations); they cannot
    sign in anywhere and an administrator may delete them.
    """
    key, provider = await _load(key_id, current_user, db)
    links = await db.scalar(
        select(func.count())
        .select_from(ExternalIdentity)
        .where(ExternalIdentity.provider_id == provider.id)
    )
    await _record(
        db,
        current_user,
        actions.EMBED_KEY_DELETE,
        key,
        detail=f"links removed: {links or 0}",
    )
    await db.execute(delete(EmbedGrant).where(EmbedGrant.embed_key_id == key.id))
    await db.execute(
        delete(ExternalIdentity)
        .where(ExternalIdentity.provider_id == provider.id)
        .execution_options(synchronize_session=False)
    )
    await db.delete(key)
    await db.flush()
    await db.delete(provider)
    await db.commit()
    return ApiResponse(data={"deleted": key_id})
