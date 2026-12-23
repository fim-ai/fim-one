"""Personal settings API endpoints: /api/me/

Provides CRUD for the authenticated user's API keys, sessions, credentials,
usage statistics, notification preferences, and Market subscriptions.
"""

from __future__ import annotations

import hashlib
import math
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core.audit import actions
from fim_one.core.audit import query as audit_query
from fim_one.core.audit import writer as audit
from fim_one.core.usage import ledger
from fim_one.db import get_session
from fim_one.web.api_key_scopes import check_delegation
from fim_one.web.audit_events import record_account
from fim_one.web.auth import get_current_user
from fim_one.web.exceptions import AppError
from fim_one.db.models import (
    ApiKey,
    ConnectorCredential,
    LoginHistory,
    MCPServerCredential,
    NotificationPreference,
    ResourceSubscription,
    User,
)
from fim_one.db.models.agent import Agent
from fim_one.db.models.connector import Connector
from fim_one.db.models.mcp_server import MCPServer
from fim_one.db.models.oauth_token import OAuthToken
from fim_one.web.services.quota_enforcer import get_user_quota_by_id
from fim_one.web.services import quota_backend
from fim_one.web.schemas.user_settings import (
    AgentUsage,
    ConnectorCredentialInfo,
    CredentialsResponse,
    DailyUsage,
    McpCredentialInfo,
    NotificationPrefBulkRequest,
    NotificationPrefInfo,
    NotificationPrefListResponse,
    PaginatedUserApiKeyResponse,
    SecurityEventInfo,
    SecurityEventListResponse,
    SessionInfo,
    SessionListResponse,
    SubscriptionInfo,
    SubscriptionListResponse,
    UsageResponse,
    UserApiKeyCreateRequest,
    UserApiKeyCreateResponse,
    UserApiKeyInfo,
    UserApiKeyToggleRequest,
)

router = APIRouter(prefix="/api/me", tags=["user-settings"])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _generate_api_key() -> str:
    """Generate a random API key: ``fim_`` + 44 URL-safe alphanumeric chars."""
    return "fim_" + secrets.token_urlsafe(33)[:44]


def _hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


# ---------------------------------------------------------------------------
# A) Personal API Keys
# ---------------------------------------------------------------------------


@router.get("/api-keys", response_model=PaginatedUserApiKeyResponse)
async def list_my_api_keys(
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedUserApiKeyResponse:
    """List the authenticated user's own API keys (paginated)."""
    base = select(ApiKey).where(ApiKey.user_id == current_user.id)
    count_q = select(func.count()).select_from(ApiKey).where(ApiKey.user_id == current_user.id)

    total = (await db.execute(count_q)).scalar() or 0
    result = await db.execute(
        base.order_by(ApiKey.created_at.desc()).offset((page - 1) * size).limit(size)
    )
    rows = result.scalars().all()

    items = [
        UserApiKeyInfo(
            id=row.id,
            name=row.name,
            key_prefix=row.key_prefix,
            scopes=row.scopes,
            is_active=row.is_active,
            expires_at=row.expires_at,
            last_used_at=row.last_used_at,
            total_requests=row.total_requests,
            created_at=row.created_at.isoformat() if row.created_at else "",
        )
        for row in rows
    ]
    return PaginatedUserApiKeyResponse(
        items=items,
        total=total,
        page=page,
        size=size,
        pages=math.ceil(total / size) if total > 0 else 1,
    )


async def _record_own_key(
    db: AsyncSession, user: User, action: str, api_key: ApiKey, *, detail: str | None = None
) -> None:
    """A user created, switched or deleted one of their own API keys.

    The same action names the platform administration endpoints use for any
    user's key. The key is named by its id and its display prefix.
    """
    await audit.record(
        action,
        actor=audit.actor_of(user),
        target_type="api_key",
        target_id=api_key.id,
        target_label=api_key.name,
        detail=", ".join(filter(None, [f"prefix={api_key.key_prefix}", detail])),
        db=db,
    )


@router.post("/api-keys", response_model=UserApiKeyCreateResponse, status_code=201)
async def create_my_api_key(
    body: UserApiKeyCreateRequest,
    request: Request,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> UserApiKeyCreateResponse:
    """Create a new personal API key. The full key is returned only once."""
    # Defence in depth: the route policy already keeps scoped keys away from
    # key management, but a key must never be able to mint a broader one
    # (omitting ``scopes`` would create an unrestricted key).
    check_delegation(getattr(request.state, "api_key_scopes", None), body.scopes)
    raw_key = _generate_api_key()
    key_prefix = raw_key[:8]
    key_hash = _hash_key(raw_key)

    api_key = ApiKey(
        name=body.name,
        user_id=current_user.id,
        key_prefix=key_prefix,
        key_hash=key_hash,
        scopes=body.scopes,
        expires_at=body.expires_at,
    )
    db.add(api_key)
    await db.flush()
    await _record_own_key(
        db, current_user, "api_key.create", api_key, detail=f"scopes={body.scopes or 'all'}"
    )
    await db.commit()
    await db.refresh(api_key)

    return UserApiKeyCreateResponse(
        id=api_key.id,
        name=api_key.name,
        key=raw_key,
        key_prefix=key_prefix,
        scopes=api_key.scopes,
        expires_at=api_key.expires_at,
        created_at=api_key.created_at.isoformat() if api_key.created_at else "",
    )


@router.patch("/api-keys/{key_id}/active", response_model=UserApiKeyInfo)
async def toggle_my_api_key_active(
    key_id: str,
    body: UserApiKeyToggleRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> UserApiKeyInfo:
    """Enable or disable one of the user's own API keys."""
    result = await db.execute(
        select(ApiKey).where(ApiKey.id == key_id, ApiKey.user_id == current_user.id)
    )
    api_key = result.scalar_one_or_none()
    if api_key is None:
        raise AppError("api_key_not_found", status_code=404)

    api_key.is_active = body.is_active
    await _record_own_key(
        db, current_user, "api_key.enable" if body.is_active else "api_key.disable", api_key
    )
    await db.commit()
    await db.refresh(api_key)

    return UserApiKeyInfo(
        id=api_key.id,
        name=api_key.name,
        key_prefix=api_key.key_prefix,
        scopes=api_key.scopes,
        is_active=api_key.is_active,
        expires_at=api_key.expires_at,
        last_used_at=api_key.last_used_at,
        total_requests=api_key.total_requests,
        created_at=api_key.created_at.isoformat() if api_key.created_at else "",
    )


@router.delete("/api-keys/{key_id}", status_code=204)
async def delete_my_api_key(
    key_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> None:
    """Permanently delete one of the user's own API keys."""
    result = await db.execute(
        select(ApiKey).where(ApiKey.id == key_id, ApiKey.user_id == current_user.id)
    )
    api_key = result.scalar_one_or_none()
    if api_key is None:
        raise AppError("api_key_not_found", status_code=404)

    await _record_own_key(db, current_user, "api_key.delete", api_key)
    await db.delete(api_key)
    await db.commit()


# ---------------------------------------------------------------------------
# B) Sessions
# ---------------------------------------------------------------------------


@router.get("/sessions", response_model=SessionListResponse)
async def list_my_sessions(
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> SessionListResponse:
    """List the user's login history (most recent first, limit 50)."""
    query = (
        select(LoginHistory)
        .where(LoginHistory.user_id == current_user.id)
        .order_by(LoginHistory.created_at.desc())
        .limit(50)
    )
    result = await db.execute(query)
    rows = result.scalars().all()

    items = [
        SessionInfo(
            id=row.id,
            ip_address=row.ip_address,
            user_agent=row.user_agent,
            success=row.success,
            failure_reason=row.failure_reason,
            method=row.method,
            outcome=audit.login_outcome(row.success, row.failure_reason),
            created_at=row.created_at.isoformat() if row.created_at else "",
        )
        for row in rows
    ]
    return SessionListResponse(items=items, total=len(items))


@router.get("/security-events", response_model=SecurityEventListResponse)
async def list_my_security_events(
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> SecurityEventListResponse:
    """The security events of the user's own account, newest first.

    Password, two-factor, email, linked sign-in providers, API keys and
    session revocation, each with the address and device it was done from.
    What a platform administrator did to the account (a password reset, a
    forced sign-out, disabling it) is listed as done by an administrator,
    without the administrator's name or address. Sign-ins are in
    ``/api/me/sessions``.
    """
    found = await audit_query.list_events(
        db, scope="self", user_id=current_user.id, offset=(page - 1) * size, limit=size
    )
    return SecurityEventListResponse(
        items=[
            SecurityEventInfo(
                id=row.id,
                created_at=row.created_at.isoformat() if row.created_at else "",
                action=row.action,
                outcome=row.outcome,
                target_label=row.target_label,
                changes=row.changes,
                detail=row.detail,
                by_administrator=row.actor_id != current_user.id,
                ip_address=row.ip_address,
                user_agent=row.user_agent,
            )
            for row in found.items
        ],
        total=found.total,
        page=page,
        size=size,
        pages=math.ceil(found.total / size) if found.total > 0 else 1,
    )


@router.post("/sessions/revoke-all")
async def revoke_all_sessions(
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> dict[str, str]:
    """Sign out every session: drop the refresh token and cut off access tokens."""
    from fim_one.web.auth import invalidate_login_sessions

    result = await db.execute(select(User).where(User.id == current_user.id))
    user = result.scalar_one()
    invalidate_login_sessions(user)
    await record_account(db, user, actions.AUTH_SESSIONS_REVOKE)
    await db.commit()
    return {"message": "All sessions revoked"}


# ---------------------------------------------------------------------------
# C) My Credentials (read-only aggregation)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _CredentialKind:
    """One kind of resource a personal credential is kept for."""

    resource: Any  # Connector or MCPServer
    visibility: str  # a ResourceKind value
    credential: Any  # ConnectorCredential or MCPServerCredential
    credential_resource: Any  # the credential's column naming the resource
    oauth_type: str  # OAuthToken.resource_type
    delete_action: str
    target_type: str


_CREDENTIAL_KINDS: dict[str, _CredentialKind] = {
    "connector": _CredentialKind(
        Connector,
        "connector",
        ConnectorCredential,
        ConnectorCredential.connector_id,
        "connector",
        actions.CONNECTOR_CREDENTIAL_DELETE,
        "connector",
    ),
    "mcp": _CredentialKind(
        MCPServer,
        "mcp_server",
        MCPServerCredential,
        MCPServerCredential.server_id,
        "mcp_server",
        actions.MCP_SERVER_CREDENTIAL_DELETE,
        "mcp_server",
    ),
}


async def _visible_names(
    db: AsyncSession, kind: _CredentialKind, user_id: str, resource_ids: set[str]
) -> dict[str, tuple[str, str | None]]:
    """``{resource id: (name, org id)}`` for those of *resource_ids* *user_id* can see."""
    from fim_one.core.assembly.visibility import ResourceKind, visible_clause_for

    if not resource_ids:
        return {}
    visible = await visible_clause_for(db, ResourceKind(kind.visibility), user_id)
    rows = await db.execute(
        select(kind.resource.id, kind.resource.name, kind.resource.org_id).where(
            kind.resource.id.in_(resource_ids), visible
        )
    )
    return {rid: (name, org_id) for rid, name, org_id in rows.all()}


async def _my_credentials(
    db: AsyncSession, kind: _CredentialKind, user_id: str, unknown: str
) -> list[dict[str, Any]]:
    """The user's credentials of *kind*: saved values and OAuth tokens, one row per resource.

    A row's id is the saved credential's when there is one, else the OAuth
    token's; deleting it removes both (``delete_my_credential``).
    """
    saved = (
        (await db.execute(select(kind.credential).where(kind.credential.user_id == user_id)))
        .scalars()
        .all()
    )
    tokens = (
        (
            await db.execute(
                select(OAuthToken).where(
                    OAuthToken.user_id == user_id,
                    OAuthToken.resource_type == kind.oauth_type,
                    # A flow that never finished holds no token.
                    or_(
                        OAuthToken.access_token.isnot(None),
                        OAuthToken.refresh_token.isnot(None),
                    ),
                )
            )
        )
        .scalars()
        .all()
    )
    by_resource: dict[str, dict[str, Any]] = {}
    for row in saved:
        rid = getattr(row, kind.credential_resource.key)
        by_resource[rid] = {"id": row.id, "resource_id": rid, "oauth": False, "row": row}
    for token in tokens:
        entry = by_resource.setdefault(
            token.resource_id, {"id": token.id, "resource_id": token.resource_id, "row": token}
        )
        entry["oauth"] = True
    names = await _visible_names(db, kind, user_id, set(by_resource))
    out = []
    for rid, entry in by_resource.items():
        row = entry["row"]
        found = names.get(rid)
        out.append(
            {
                "id": entry["id"],
                # A resource the user can no longer see is not named.
                "name": found[0] if found is not None else unknown,
                "resource_id": rid,
                "available": found is not None,
                "oauth": entry["oauth"],
                "created_at": row.created_at.isoformat() if row.created_at else None,
                "updated_at": row.updated_at.isoformat() if row.updated_at else None,
            }
        )
    return out


@router.get("/credentials", response_model=CredentialsResponse)
async def list_my_credentials(
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> CredentialsResponse:
    """List the user's connector and MCP server credentials (no secrets).

    Saved values and OAuth tokens alike. A credential can outlive the
    user's access to what it is for (the resource was unpublished, moved to
    another organization, the user left): it is still listed, so that it
    can be removed, without the name of a resource the user can no longer
    see.
    """
    connectors = await _my_credentials(
        db, _CREDENTIAL_KINDS["connector"], current_user.id, "Unknown Connector"
    )
    servers = await _my_credentials(
        db, _CREDENTIAL_KINDS["mcp"], current_user.id, "Unknown MCP Server"
    )
    return CredentialsResponse(
        connector_credentials=[ConnectorCredentialInfo(**item) for item in connectors],
        mcp_credentials=[McpCredentialInfo(**item) for item in servers],
    )


@router.delete("/credentials/{kind}/{credential_id}")
async def delete_my_credential(
    kind: str,
    credential_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> dict[str, bool]:
    """Delete one of the user's own personal credentials for a resource.

    *kind* is ``connector`` or ``mcp``; *credential_id* is a row id of
    ``GET /credentials``: a saved credential's or an OAuth token's. Both the
    saved credential and the OAuth token the user holds for that resource
    are removed. The rows are authorized by who owns them, not by whether
    the resource is still visible: a credential kept for a connector or MCP
    server the user can no longer reach must still be removable. The OAuth
    token is forgotten here, not revoked at the provider. When the resource
    is not visible to the user, the audit records carry its id only, never
    its name or organization.
    """
    spec = _CREDENTIAL_KINDS.get(kind)
    if spec is None:
        raise AppError("credential_not_found", status_code=404)
    saved = (
        await db.execute(
            select(spec.credential).where(
                spec.credential.id == credential_id,
                spec.credential.user_id == current_user.id,
            )
        )
    ).scalar_one_or_none()
    if saved is not None:
        resource_id: str = getattr(saved, spec.credential_resource.key)
    else:
        token_row = (
            await db.execute(
                select(OAuthToken).where(
                    OAuthToken.id == credential_id,
                    OAuthToken.user_id == current_user.id,
                    OAuthToken.resource_type == spec.oauth_type,
                )
            )
        ).scalar_one_or_none()
        if token_row is None:
            raise AppError("credential_not_found", status_code=404)
        resource_id = token_row.resource_id
    token = (
        await db.execute(
            select(OAuthToken).where(
                OAuthToken.user_id == current_user.id,
                OAuthToken.resource_type == spec.oauth_type,
                OAuthToken.resource_id == resource_id,
            )
        )
    ).scalar_one_or_none()

    found = (await _visible_names(db, spec, current_user.id, {resource_id})).get(resource_id)
    # Only a resource the user can still see names its organization and
    # itself in the record.
    org_id = found[1] if found is not None else None
    label = found[0] if found is not None else None
    if saved is not None:
        await db.delete(saved)
        await audit.record(
            spec.delete_action,
            actor=audit.actor_of(current_user),
            target_type=spec.target_type,
            target_id=resource_id,
            org_id=org_id,
            target_label=label,
            db=db,
        )
    if token is not None:
        had = bool(token.access_token or token.refresh_token)
        await db.delete(token)
        if had:
            await audit.record(
                actions.OAUTH_REVOKE,
                actor=audit.actor_of(current_user),
                target_type=spec.target_type,
                target_id=resource_id,
                detail="forgotten locally",
                org_id=org_id,
                target_label=label,
                db=db,
            )
    await db.commit()
    return {"deleted": True}


# ---------------------------------------------------------------------------
# D) Usage
# ---------------------------------------------------------------------------


def _parse_period(period: str) -> int:
    """Convert period string to number of days."""
    mapping = {"7d": 7, "30d": 30, "90d": 90}
    return mapping.get(period, 7)


# What usage that came through no agent is listed as on the usage card: a
# stable key, which the client translates.
_DIRECT_CHAT = "direct_chat"
_NO_AGENT_ORIGINS = {
    "workflow_run": "workflows",
    "eval_run": "evaluations",
}
_CHAT_ENTRIES = frozenset({"chat", "dag", "auto", "react", "background"})


def _origin(bucket: ledger.UsageBucket) -> str:
    """The card's key for usage that no (existing) agent accounts for."""
    if bucket.agent_id is not None:
        # Recorded through an agent that has since been deleted.
        return "deleted_agents"
    if bucket.source_type in _NO_AGENT_ORIGINS:
        return _NO_AGENT_ORIGINS[bucket.source_type]
    if bucket.source_type == "conversation" or bucket.entry in _CHAT_ENTRIES:
        return _DIRECT_CHAT
    # AI-assisted builders, KB and DB chat, document ingestion.
    return "ai_assist"


async def _usage_by_agent(db: AsyncSession, user_id: str, since: datetime) -> list[AgentUsage]:
    """The user's usage from *since* on per agent, largest first.

    Usage that came through no agent is grouped by what it was: chat with
    no agent, workflow runs, evaluations, the AI-assisted helpers.
    """
    buckets = await ledger.used_by_origin(db, user_id, since)
    agent_ids = {bucket.agent_id for bucket in buckets if bucket.agent_id}
    names: dict[str, str] = {}
    if agent_ids:
        rows = await db.execute(select(Agent.id, Agent.name).where(Agent.id.in_(agent_ids)))
        names = {agent_id: name for agent_id, name in rows.all()}

    # (agent id, agent name, origin): an agent's row, or an origin's.
    totals: dict[tuple[str | None, str | None, str | None], int] = {}
    for bucket in buckets:
        if bucket.agent_id and bucket.agent_id in names:
            key: tuple[str | None, str | None, str | None] = (
                bucket.agent_id,
                names[bucket.agent_id],
                None,
            )
        else:
            key = (None, None, _origin(bucket))
        totals[key] = totals.get(key, 0) + bucket.total_tokens
    return [
        AgentUsage(agent_id=agent_id, agent_name=name, origin=origin, tokens=tokens)
        for (agent_id, name, origin), tokens in sorted(totals.items(), key=lambda item: -item[1])
        if tokens > 0
    ]


@router.get("/usage", response_model=UsageResponse)
async def get_my_usage(
    period: str = Query("7d", pattern=r"^(7d|30d|90d|month)$"),
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> UsageResponse:
    """Get token usage statistics for the authenticated user."""
    if period == "month":
        now = datetime.now(UTC)
        since = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    else:
        days = _parse_period(period)
        since = datetime.now(UTC) - timedelta(days=days)

    # Everything below is read from the usage ledger: what was consumed on
    # this account, on the day it was consumed. It does not change when a
    # conversation, a run or an agent is deleted.
    total_tokens = await ledger.used_since(db, current_user.id, since)
    daily = [
        DailyUsage(date=day, tokens=tokens)
        for day, tokens in await ledger.used_by_day(db, current_user.id, since)
    ]
    by_agent = await _usage_by_agent(db, current_user.id, since)

    # Quota window (billing-aligned) — resolved independently of the
    # selected stats `period` above so every quota-facing surface (this
    # card, the billing tab, and chat.py's enforcement) measures usage
    # over the SAME interval: the subscription anniversary for paid
    # users, the calendar month for free. ``window_tokens`` and
    # ``reset_at`` are returned unconditionally (even for unlimited
    # users) so the billing tab can render an honest "usage this period"
    # without recomputing a different window client-side. The
    # daily/by-agent breakdowns above intentionally keep using ``since``.
    # ``window_tokens`` is the number the quota is enforced against: the
    # same function, so workflow runs billed to the user are in it too.
    window_tokens, window_reset = await quota_backend.window_usage(db, current_user.id)

    # Quota — unified precedence chain (plan tier / admin override /
    # default). ``None`` means "unlimited".
    from fim_one.web.services.quota_enforcer import is_user_unentitled

    quota = await get_user_quota_by_id(current_user.id, db)
    unentitled = await is_user_unentitled(current_user.id, db)
    quota_used_pct = None
    if not unentitled and quota is not None and quota > 0:
        quota_used_pct = round(window_tokens / quota * 100, 2)

    return UsageResponse(
        total_tokens=int(total_tokens),
        window_tokens=window_tokens,
        reset_at=window_reset.isoformat(),
        quota=None if unentitled else quota,
        quota_used_pct=quota_used_pct,
        unentitled=unentitled,
        daily=daily,
        by_agent=by_agent,
    )


# ---------------------------------------------------------------------------
# E) Notification Preferences
# ---------------------------------------------------------------------------


@router.get("/notifications", response_model=NotificationPrefListResponse)
async def list_my_notification_prefs(
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> NotificationPrefListResponse:
    """List all notification preferences for the authenticated user."""
    result = await db.execute(
        select(NotificationPreference).where(
            NotificationPreference.user_id == current_user.id
        )
    )
    rows = result.scalars().all()
    return NotificationPrefListResponse(
        items=[
            NotificationPrefInfo(
                id=r.id,
                event_type=r.event_type,
                channel=r.channel,
                enabled=r.enabled,
                config=r.config,
            )
            for r in rows
        ]
    )


@router.put("/notifications", response_model=NotificationPrefListResponse)
async def upsert_my_notification_prefs(
    body: NotificationPrefBulkRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> NotificationPrefListResponse:
    """Bulk upsert notification preferences."""
    # Load existing
    result = await db.execute(
        select(NotificationPreference).where(
            NotificationPreference.user_id == current_user.id
        )
    )
    existing = {(r.event_type, r.channel): r for r in result.scalars().all()}

    for item in body.preferences:
        key = (item.event_type, item.channel)
        if key in existing:
            pref = existing[key]
            pref.enabled = item.enabled
            pref.config = item.config
        else:
            pref = NotificationPreference(
                user_id=current_user.id,
                event_type=item.event_type,
                channel=item.channel,
                enabled=item.enabled,
                config=item.config,
            )
            db.add(pref)

    await db.commit()

    # Reload
    result = await db.execute(
        select(NotificationPreference).where(
            NotificationPreference.user_id == current_user.id
        )
    )
    rows = result.scalars().all()
    return NotificationPrefListResponse(
        items=[
            NotificationPrefInfo(
                id=r.id,
                event_type=r.event_type,
                channel=r.channel,
                enabled=r.enabled,
                config=r.config,
            )
            for r in rows
        ]
    )


# ---------------------------------------------------------------------------
# F) Subscriptions
# ---------------------------------------------------------------------------


@router.get("/subscriptions", response_model=SubscriptionListResponse)
async def list_my_subscriptions(
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> SubscriptionListResponse:
    """List the user's Market resource subscriptions.

    A subscription that no longer grants its resource (unpublished, moved
    to another organization, the user left, deleted) is listed with its id
    and type and no name: this listing is where the user removes it, the
    Market no longer shows the resource. ``total`` counts what is listed.

    Subscriptions to skills and workflows are left out while that module
    is switched off, as the module's own lists are: they are not stale and
    work again when it is switched back on.
    """
    result = await db.execute(
        select(ResourceSubscription)
        .where(ResourceSubscription.user_id == current_user.id)
        .order_by(ResourceSubscription.created_at.desc())
    )
    shelved = await _shelved_resource_types(db)
    rows = [row for row in result.scalars().all() if row.resource_type not in shelved]

    names = await _resolve_resource_names(
        db, [(row.resource_type, row.resource_id) for row in rows], current_user.id
    )
    items: list[SubscriptionInfo] = [
        SubscriptionInfo(
            id=row.id,
            resource_type=row.resource_type,
            resource_id=row.resource_id,
            resource_name=names.get((row.resource_type, row.resource_id)),
            org_id=row.org_id,
            subscribed_at=row.created_at.isoformat() if row.created_at else "",
        )
        for row in rows
    ]

    return SubscriptionListResponse(items=items, total=len(items))


async def _shelved_resource_types(db: AsyncSession) -> set[str]:
    """The resource types whose module is switched off."""
    from fim_one.web.services.feature_flags import resource_module_enabled

    return {
        resource_type
        for resource_type in ("skill", "workflow")
        if not await resource_module_enabled(db, resource_type)
    }


# Ids looked up per query: well under every database's limit of bound values.
_NAME_LOOKUP_CHUNK = 500


async def _resolve_resource_names(
    db: AsyncSession, resources: list[tuple[str, str]], user_id: str
) -> dict[tuple[str, str], str]:
    """The names of subscriptions' resources, by ``(type, id)``, while each
    subscription still grants its resource.

    A row can outlive what it gave access to (unpublished, moved to another
    organization, the user left): such a row is listed so it can be
    removed, without the name of a resource the user can no longer see. It
    has no entry here.

    What the user can see is worked out once per resource type, and the
    names of a type are read together: the number of queries follows the
    number of types, not of subscriptions.
    """
    from fim_one.core.assembly.visibility import ResourceKind, model_for, visible_clause_for

    # knowledge_base is absent: KBs are not shareable, so no KB
    # subscription rows can exist.
    wanted: dict[str, dict[str, None]] = {}
    for resource_type, resource_id in resources:
        if resource_type in ("agent", "connector", "mcp_server", "skill", "workflow"):
            wanted.setdefault(resource_type, {})[resource_id] = None

    names: dict[tuple[str, str], str] = {}
    for resource_type, unique in wanted.items():
        ids = list(unique)
        kind = ResourceKind(resource_type)
        model = model_for(kind)
        clause = await visible_clause_for(db, kind, user_id)
        for start in range(0, len(ids), _NAME_LOOKUP_CHUNK):
            chunk = ids[start : start + _NAME_LOOKUP_CHUNK]
            result = await db.execute(
                select(model.id, model.name).where(model.id.in_(chunk), clause)
            )
            for resource_id, name in result.all():
                if name is not None:
                    names[(resource_type, resource_id)] = name
    return names
