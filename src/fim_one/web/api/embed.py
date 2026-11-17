"""The embedded chat's endpoints.

- ``POST /api/embed/token``: server to server. The host's backend presents
  its embed key secret and its user's stable id; the answer is an embed
  token for that user (``web/embed.py``).
- ``GET /api/embed/frame-policy``: public. The origins that may frame the
  embedded page for a key, read by the frontend to set ``frame-ancestors``
  and to check ``postMessage`` origins.
- ``GET /api/embed/session`` and ``/api/embed/conversations…``: the
  embedded page, with the embed token. Conversations are the account's own
  with one of the key's agents; nothing else of the account is reachable.
"""

from __future__ import annotations

import asyncio
import logging
import math
import unicodedata
import weakref
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import case, delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core.assembly.principal import AuthMethod, CallContext, resolve_principal
from fim_one.core.assembly.visibility import ResourceKind, authorize_use
from fim_one.core.audit import actions
from fim_one.core.audit import writer as audit
from fim_one.core.audit.context import request_auth
from fim_one.core.audit.events import Actor
from fim_one.db import get_session
from fim_one.db.models import Agent, Conversation, Message, User
from fim_one.db.models.embed import EmbedGrant, EmbedKey
from fim_one.db.models.identity import IdentityProvider
from fim_one.db.models.organization import Organization, OrgMembership
from fim_one.db.models.resource_subscription import ResourceSubscription
from fim_one.web.auth import get_current_user
from fim_one.web.embed import (
    EMBED_TOKEN_TTL_SECONDS,
    MAX_DECLARED_TOOL_CHARS,
    MAX_DECLARED_TOOLS,
    EmbedSession,
    create_embed_token,
    grant_expiry,
    hash_embed_secret,
)
from fim_one.web.exceptions import AppError
from fim_one.web.schemas.common import ApiResponse, PaginatedResponse
from fim_one.web.schemas.conversation import normalize_business_ref
from fim_one.web.services.billing_flag import ACCESS_MODEL_PAID_ONLY, get_access_model
from fim_one.web.services.default_plan import get_default_plan_id
from fim_one.web.services.identity import find_identity, link_identity

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/embed", tags=["embed"])

# How many accounts one embed key may create in an hour, as for an identity
# provider (``web/api/sso.py``): past it a host user seen for the first time
# is refused until the hour has moved on.
SIGNUPS_PER_KEY_HOUR = 30
# How many accounts all of an organization's embed keys may have created in
# total. Past it a host user seen for the first time is refused.
EMBED_ACCOUNTS_PER_ORG = 500
# Address of an account created for a host user: never deliverable, never
# verified, so no address-based sign-in or matching can reach it.
_ADDRESS_DOMAIN = "embed.invalid"

_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


# ---------------------------------------------------------------------------
# Exchanging a host user for an embed token
# ---------------------------------------------------------------------------


class DeclaredPermissions(BaseModel):
    """What the host allows its user, narrowing what the agents offer.

    ``tools`` entries: a built-in tool name, ``connector:<id>``,
    ``connector:<id>:<action>`` or ``mcp:<id>``. An empty list allows no
    tool at all.
    """

    model_config = ConfigDict(extra="forbid")

    tools: list[str] = Field(max_length=MAX_DECLARED_TOOLS)


class TokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # The host's stable id for the user (never an address to match on).
    user_id: str = Field(min_length=1, max_length=255)
    display_name: str | None = Field(default=None, max_length=100)
    permissions: DeclaredPermissions | None = None

    @field_validator("user_id", "display_name")
    @classmethod
    def _no_control_characters(cls, value: str | None) -> str | None:
        return None if value is None else _plain(value)


# One lock per organization in this process: new accounts of one
# organization are counted and created one at a time (SQLite, and PostgreSQL
# within a worker). Across workers the organization's row is locked too.
# Held weakly: a lock goes when nobody holds or waits on it, never while one
# does.
_ORG_LOCKS: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()


def _org_lock(org_id: str) -> asyncio.Lock:
    lock = _ORG_LOCKS.get(org_id)
    if lock is None:
        lock = asyncio.Lock()
        _ORG_LOCKS[org_id] = lock
    return lock


def _plain(value: str) -> str:
    """*value*, refused when it holds a control character or a bidirectional
    override; any kind of space and joiners (an emoji sequence) are fine."""
    for ch in value:
        if unicodedata.category(ch) == "Cc" or "\u202a" <= ch <= "\u202e" or "\u2066" <= ch <= "\u2069":
            raise ValueError("must not contain control characters")
    return value


def _key_secret(request: Request) -> str:
    scheme, _, credential = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not credential.strip():
        raise AppError("embed_key_invalid", status_code=401)
    return credential.strip()


async def _signups_in_the_last_hour(db: AsyncSession, provider_id: str, now: datetime) -> int:
    from datetime import timedelta

    from fim_one.db.models.identity import ExternalIdentity

    return int(
        await db.scalar(
            select(func.count())
            .select_from(ExternalIdentity)
            .join(User, User.id == ExternalIdentity.user_id)
            .where(
                ExternalIdentity.provider_id == provider_id,
                User.created_at >= now - timedelta(hours=1),
            )
        )
        or 0
    )


async def _embed_accounts_of_org(db: AsyncSession, org_id: str) -> int:
    """Accounts linked through any embed key of *org_id*."""
    from fim_one.db.models.identity import EMBED_PROVIDER_TYPE, ExternalIdentity

    return int(
        await db.scalar(
            select(func.count())
            .select_from(ExternalIdentity)
            .join(IdentityProvider, IdentityProvider.id == ExternalIdentity.provider_id)
            .where(
                IdentityProvider.org_id == org_id,
                IdentityProvider.provider_type == EMBED_PROVIDER_TYPE,
            )
        )
        or 0
    )


def _embed_actor(user: User, key: EmbedKey) -> Actor:
    return Actor(
        user_id=user.id,
        label=user.username or user.email,
        kind="user",
        auth=AuthMethod.EMBED.value,
        credential_ref=key.id,
    )


async def _free_username(db: AsyncSession) -> str:
    while True:
        candidate = f"embed_{uuid.uuid4().hex[:10]}"
        taken = (
            await db.execute(select(User.id).where(User.username == candidate))
        ).scalar_one_or_none()
        if taken is None:
            return candidate


async def _host_user(
    db: AsyncSession, key: EmbedKey, provider: IdentityProvider, body: TokenRequest, now: datetime
) -> User:
    """The account of the host's user under *key*: the linked one, or a new one.

    Never matched by address or name. A new account needs the key's sign-up
    switch (a platform administrator's) and room under the hourly limit.
    """
    subject = body.user_id.strip()
    if not subject:
        raise AppError("embed_user_invalid", status_code=422)
    link = await find_identity(db, provider.id, subject)
    if link is not None:
        user = (await db.execute(select(User).where(User.id == link.user_id))).scalar_one()
        if not user.is_active:
            raise AppError("account_disabled", status_code=403)
        if body.display_name:
            link.display_name = body.display_name[:100]
        link.last_login_at = now
        return user

    if not provider.allow_signup:
        raise AppError(
            "embed_signup_disabled",
            status_code=403,
            detail="This embed key may not create accounts; a platform administrator "
            "has to allow it",
        )
    if await get_access_model(db) == ACCESS_MODEL_PAID_ONLY:
        # A new account would have no plan, and every turn would be refused.
        raise AppError(
            "embed_signup_paid_only",
            status_code=403,
            detail="This instance sells access by plan; an embed key cannot create accounts",
        )
    # Counted and created under the organization's lock (held to the commit):
    # requests that arrive together see each other's accounts.
    await db.execute(
        # NO KEY UPDATE: inserts that reference the organization (a
        # membership) only need KEY SHARE on it.
        select(Organization.id).where(Organization.id == key.org_id).with_for_update(key_share=True)
    )
    refused: str | None = None
    if await _signups_in_the_last_hour(db, provider.id, now) >= SIGNUPS_PER_KEY_HOUR:
        refused = f"more than {SIGNUPS_PER_KEY_HOUR} accounts in an hour; host user refused"
    elif await _embed_accounts_of_org(db, key.org_id) >= EMBED_ACCOUNTS_PER_ORG:
        refused = (
            f"the organization's embed keys created {EMBED_ACCOUNTS_PER_ORG} accounts; "
            "host user refused"
        )
    if refused is not None:
        key_id, key_name, org_id = key.id, key.name, key.org_id
        await db.rollback()
        await audit.record(
            actions.AUTH_EMBED_SIGNUP_LIMITED,
            actor=audit.system_actor("embed-key"),
            org_id=org_id,
            target_type="embed_key",
            target_id=key_id,
            target_label=key_name,
            detail=refused,
            db=db,
        )
        await db.commit()
        raise AppError("embed_signup_limited", status_code=429)

    try:
        # A savepoint: a second first token for the same host user, made at
        # the same moment, loses on the unique link and takes the winner's.
        async with db.begin_nested():
            user = await _new_account(db, key, provider, body, subject, now)
    except IntegrityError:
        link = await find_identity(db, provider.id, subject)
        if link is None:
            raise
        user = (await db.execute(select(User).where(User.id == link.user_id))).scalar_one()
        if not user.is_active:
            raise AppError("account_disabled", status_code=403) from None
        return user
    await audit.record(
        actions.AUTH_EMBED_SIGNUP,
        actor=_embed_actor(user, key),
        org_id=key.org_id,
        target_type="user",
        target_id=user.id,
        target_label=user.username,
        detail=f"embed_key={key.name} ({key.id})",
        db=db,
    )
    return user


async def _new_account(
    db: AsyncSession,
    key: EmbedKey,
    provider: IdentityProvider,
    body: TokenRequest,
    subject: str,
    now: datetime,
) -> User:
    user = User(
        username=await _free_username(db),
        display_name=(body.display_name or None) and body.display_name[:50],
        password_hash=None,
        email=f"embed-{uuid.uuid4().hex}@{_ADDRESS_DOMAIN}",
        email_verified=False,
        plan_id=await get_default_plan_id(db),
        # Nothing to show: the account is only ever used inside the host.
        onboarding_completed=True,
    )
    db.add(user)
    await db.flush()
    link = link_identity(
        db,
        user_id=user.id,
        provider=provider,
        subject=subject,
        source="login",
        display_name=body.display_name,
    )
    link.last_login_at = now
    db.add(OrgMembership(org_id=key.org_id, user_id=user.id, role="member"))
    await db.flush()
    return user


async def _subscribe(db: AsyncSession, user_id: str, key: EmbedKey) -> None:
    """Subscribe the account to the key's agents it is not subscribed to yet.

    Visibility of a shared agent goes through a subscription; whether the
    agent is still shared is checked again at use.
    """
    agent_ids = [str(a) for a in key.agent_ids or []]
    if not agent_ids:
        return
    have = set(
        (
            await db.execute(
                select(ResourceSubscription.resource_id).where(
                    ResourceSubscription.user_id == user_id,
                    ResourceSubscription.resource_type == "agent",
                    ResourceSubscription.resource_id.in_(agent_ids),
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
                    org_id=key.org_id,
                    source="embed",
                )
            )


def _permissions(body: TokenRequest) -> dict[str, Any] | None:
    if body.permissions is None:
        return None
    tools: list[str] = []
    for raw in body.permissions.tools:
        entry = raw.strip()
        if not entry or len(entry) > MAX_DECLARED_TOOL_CHARS:
            raise AppError("embed_permissions_invalid", status_code=422)
        tools.append(entry)
    return {"tools": sorted(set(tools))}


@router.post("/token")
async def issue_embed_token(
    request: Request,
    body: TokenRequest,
    response: Response,
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> dict[str, Any]:
    """An embed token for one host user (server to server, with the key's secret)."""
    digest = hash_embed_secret(_key_secret(request))
    key, provider = await _active_key(db, digest)
    request_auth.set((AuthMethod.EMBED.value, key.id))
    if await find_identity(db, provider.id, body.user_id.strip()) is not None:
        return await _issue(db, key, provider, body, response, datetime.now(UTC))
    # A first token may create an account: one at a time per organization.
    # The connection goes back to the pool while this request waits its turn.
    org_id = key.org_id
    await db.rollback()
    async with _org_lock(org_id):
        key, provider = await _active_key(db, digest)
        return await _issue(db, key, provider, body, response, datetime.now(UTC))


async def _active_key(db: AsyncSession, digest: str) -> tuple[EmbedKey, IdentityProvider]:
    row = (
        await db.execute(
            select(EmbedKey, IdentityProvider, Organization.is_active)
            .join(IdentityProvider, IdentityProvider.id == EmbedKey.provider_id)
            .join(Organization, Organization.id == EmbedKey.org_id)
            .where(EmbedKey.key_hash == digest)
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if row is None or not row[0].is_active or not row[1].is_active or not row[2]:
        # Unknown, switched off, or its organization switched off: told apart
        # to nobody.
        raise AppError("embed_key_invalid", status_code=401)
    return row[0], row[1]


async def _issue(
    db: AsyncSession,
    key: EmbedKey,
    provider: IdentityProvider,
    body: TokenRequest,
    response: Response,
    now: datetime,
) -> dict[str, Any]:
    # Written first: on SQLite this takes the write lock before anything is
    # read in the transaction, so two token requests wait for each other
    # instead of both reading and then failing to write ("database is locked").
    key.last_used_at = now
    await db.flush()
    user = await _host_user(db, key, provider, body, now)
    await _subscribe(db, user.id, key)
    # Expired grants of this key go as new ones are made.
    await db.execute(
        delete(EmbedGrant).where(EmbedGrant.embed_key_id == key.id, EmbedGrant.expires_at <= now)
    )
    grant = EmbedGrant(
        embed_key_id=key.id,
        user_id=user.id,
        host_subject=body.user_id.strip(),
        permissions=_permissions(body),
        expires_at=grant_expiry(now),
    )
    db.add(grant)
    await db.flush()
    token = create_embed_token(grant, key)
    expires_at = grant.expires_at
    await db.commit()
    response.headers.update(_NO_STORE)
    return {
        "token": token,
        "token_type": "bearer",
        "expires_in": EMBED_TOKEN_TTL_SECONDS,
        "expires_at": expires_at.isoformat(),
        "embed_key_id": key.id,
    }


# ---------------------------------------------------------------------------
# Who may frame the embedded page
# ---------------------------------------------------------------------------


@router.get("/frame-policy")
async def frame_policy(
    response: Response,
    key: str = Query(..., min_length=1, max_length=64),
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> dict[str, Any]:
    """The origins allowed to frame the embedded chat of *key* (a key's id).

    An unknown or switched-off key allows none. Public: the same list is in
    the page's ``Content-Security-Policy`` header.
    """
    row = (
        await db.execute(
            select(EmbedKey.allowed_origins, EmbedKey.is_active, Organization.is_active)
            .join(Organization, Organization.id == EmbedKey.org_id)
            .where(EmbedKey.id == key)
        )
    ).one_or_none()
    origins: list[str] = []
    if row is not None and row[1] and row[2]:
        origins = [str(o) for o in row[0] or []]
    response.headers["Cache-Control"] = "no-store"
    return {"origins": origins}


# ---------------------------------------------------------------------------
# The embedded page
# ---------------------------------------------------------------------------


async def get_embed_session(
    request: Request,
    current_user: User = Depends(get_current_user),  # noqa: B008
) -> tuple[User, EmbedSession]:
    """The caller of an embedded-chat route: an embed token, nothing else."""
    session: EmbedSession | None = getattr(request.state, "embed_session", None)
    if session is None or session.user_id != current_user.id:
        raise AppError("embed_token_required", status_code=403)
    return current_user, session


async def _usable_agents(db: AsyncSession, user: User, session: EmbedSession) -> list[Agent]:
    principal = await resolve_principal(
        db,
        user_id=user.id,
        auth=AuthMethod.EMBED,
        scopes=frozenset({"embed"}),
        user=user,
        host_grant=session.host_grant(),
    )
    decision = await authorize_use(
        db,
        CallContext(principal=principal, binding=None, entry="chat"),
        ResourceKind.AGENT,
        list(session.agent_ids),
    )
    return list(decision.usable)


@router.get("/session", response_model=ApiResponse)
async def embed_session_info(
    caller: tuple[User, EmbedSession] = Depends(get_embed_session),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """The agents this session can chat with, and when the token runs out."""
    user, session = caller
    agents = await _usable_agents(db, user, session)
    return ApiResponse(
        data={
            "embed_key_id": session.embed_key_id,
            "display_name": user.display_name,
            "expires_at": session.expires_at.isoformat(),
            "permissions_declared": session.tools is not None,
            "agents": [
                {
                    "id": a.id,
                    "name": a.name,
                    "description": a.description,
                    "icon": a.icon,
                }
                for a in agents
            ],
        }
    )


def _ref(raw: str | None) -> str | None:
    try:
        return normalize_business_ref(raw)
    except ValueError as exc:
        raise AppError("invalid_business_ref", status_code=422, detail=str(exc)) from exc


def _conversations(user_id: str, session: EmbedSession) -> Any:
    """The account's active conversations with one of the key's agents."""
    return select(Conversation).where(
        Conversation.user_id == user_id,
        Conversation.status == "active",
        Conversation.agent_id.in_(list(session.agent_ids)),
    )


def _conv_out(conv: Conversation) -> dict[str, Any]:
    return {
        "id": conv.id,
        "title": conv.title,
        "agent_id": conv.agent_id,
        "business_ref": conv.business_ref,
        "created_at": conv.created_at.isoformat() if conv.created_at else "",
        "updated_at": conv.updated_at.isoformat() if conv.updated_at else None,
    }


def _last_activity() -> Any:
    last_message = (
        select(func.max(Message.created_at))
        .where(Message.conversation_id == Conversation.id)
        .correlate(Conversation)
        .scalar_subquery()
    )
    return func.coalesce(last_message, Conversation.created_at)


@router.get("/conversations", response_model=PaginatedResponse)
async def list_embed_conversations(
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    business_ref: str | None = Query(None),
    caller: tuple[User, EmbedSession] = Depends(get_embed_session),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse:
    """The session's conversations, newest activity first; for one reference when given."""
    user, session = caller
    base = _conversations(user.id, session)
    ref = _ref(business_ref)
    if ref is not None:
        base = base.where(Conversation.business_ref == ref)
    total = (await db.execute(select(func.count()).select_from(base.subquery()))).scalar_one()
    rows = (
        await db.execute(
            base.order_by(_last_activity().desc(), Conversation.id.desc())
            .offset((page - 1) * size)
            .limit(size)
        )
    ).scalars().all()
    return PaginatedResponse(
        items=[_conv_out(c) for c in rows],
        total=total,
        page=page,
        size=size,
        pages=math.ceil(total / size) if total else 0,
    )


@router.get("/conversations/latest", response_model=ApiResponse)
async def latest_embed_conversation(
    business_ref: str = Query(...),
    caller: tuple[User, EmbedSession] = Depends(get_embed_session),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """The most recently active conversation for *business_ref*; ``null`` when none."""
    user, session = caller
    ref = _ref(business_ref)
    if ref is None:
        raise AppError("invalid_business_ref", status_code=422, detail="business_ref is required")
    conv = (
        await db.execute(
            _conversations(user.id, session)
            .where(Conversation.business_ref == ref)
            .order_by(_last_activity().desc(), Conversation.created_at.desc(), Conversation.id.desc())
            .limit(1)
        )
    ).scalars().first()
    return ApiResponse(data=_conv_out(conv) if conv else None)


class EmbedConversationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: str = Field(min_length=1, max_length=36)
    business_ref: str | None = None
    title: str = Field(default="", max_length=200)


@router.post("/conversations", response_model=ApiResponse)
async def create_embed_conversation(
    body: EmbedConversationCreate,
    caller: tuple[User, EmbedSession] = Depends(get_embed_session),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """A new conversation with one of the session's agents, carrying *business_ref*."""
    user, session = caller
    agents = {a.id: a for a in await _usable_agents(db, user, session)}
    agent = agents.get(body.agent_id)
    if agent is None:
        raise AppError("resource_not_found", status_code=404, detail="Agent not found")
    model_cfg = agent.model_config_json if isinstance(agent.model_config_json, dict) else {}
    conv = Conversation(
        user_id=user.id,
        title=body.title,
        mode="react",
        agent_id=agent.id,
        model_name=model_cfg.get("model_name") or model_cfg.get("model") or None,
        business_ref=_ref(body.business_ref),
    )
    db.add(conv)
    await db.commit()
    conv = (await db.execute(select(Conversation).where(Conversation.id == conv.id))).scalar_one()
    return ApiResponse(data=_conv_out(conv))


@router.get("/conversations/{conversation_id}", response_model=ApiResponse)
async def get_embed_conversation(
    conversation_id: str,
    caller: tuple[User, EmbedSession] = Depends(get_embed_session),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """One conversation of the session with its messages (text only)."""
    user, session = caller
    conv = (
        await db.execute(
            _conversations(user.id, session).where(Conversation.id == conversation_id)
        )
    ).scalar_one_or_none()
    if conv is None:
        raise AppError("conversation_not_found", status_code=404)
    messages = (
        await db.execute(
            select(Message.id, Message.role, Message.content, Message.created_at)
            .where(
                Message.conversation_id == conv.id,
                Message.role.in_(["user", "assistant"]),
            )
            # Timestamps can tie (SQLite keeps seconds): within one, a
            # question comes before its answer.
            .order_by(
                Message.created_at.asc(),
                case((Message.role == "user", 0), else_=1),
                Message.id.asc(),
            )
        )
    ).all()
    return ApiResponse(
        data={
            **_conv_out(conv),
            "messages": [
                {
                    "id": m.id,
                    "role": m.role,
                    "content": m.content or "",
                    "created_at": m.created_at.isoformat() if m.created_at else "",
                }
                for m in messages
            ],
        }
    )
