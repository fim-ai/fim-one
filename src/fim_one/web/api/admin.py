"""Admin-only API endpoints for system statistics and user management."""

from __future__ import annotations

from typing import Any, cast

import io
import json
import math
import os
import secrets
import shutil
import string
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, Query
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator

from fim_one.web.email import _smtp_configured
from fim_one.web.exceptions import AppError
from sqlalchemy import delete as sa_delete, func, literal_column, or_, select, text, update as sa_update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from fim_one.core.audit import query as audit_query
from fim_one.core.audit import writer as audit
from fim_one.core.usage import ledger as usage_ledger
from fim_one.web.csv_safe import safe_writer
from fim_one.db import get_session, release_session
from fim_one.web.auth import get_current_admin, hash_password, hash_password_async
from fim_one.db.models import Agent, Connector, ConnectorCallLog, Conversation, ConversationEvent, InviteCode, KnowledgeBase, MCPServer as MCPServerModel, Message, ModelConfig, Organization, SystemSetting, User
from fim_one.db.models.billing import BillingPlan, Subscription
from fim_one.db.models.review_log import ReviewLog
from fim_one.web.schemas.billing import (
    AdminBillingPlanCreate,
    AdminBillingPlanRead,
    AdminBillingPlanUpdate,
    AdminSubscriptionListResponse,
    AdminSubscriptionRead,
)
from fim_one.web.schemas.common import ApiResponse, PaginatedResponse
from fim_one.web.schemas.model_config import ModelConfigResponse
from fim_one.web.services.address_lock import lock_address
from fim_one.web.services.call_log_stats import any_database, is_mcp, kind_of, not_http
from fim_one.web.services.quota_window import calendar_month_window
from fim_one.web.services.user_deletion import is_reserved_username, purge_user_data
from fim_one.web.services.verification_codes import clear_password_failures

# ---------------------------------------------------------------------------
# Settings helpers (delegated to admin_utils, re-exported for compatibility)
# ---------------------------------------------------------------------------

from fim_one.core.audit.redact import diff_changes
from fim_one.core.audit.redact import hint as redact_hint
from fim_one.web.api.admin_utils import (  # noqa: F811,E402
    get_setting,
    set_setting,
    stage_audit,
    write_audit,
)
from fim_one.web.api.files import _load_index, _user_dir
from fim_one.web.services.billing_flag import (
    ACCESS_MODEL_OFF,
    SETTING_BILLING_ENABLED,
    activate_billing,
    deactivate_billing,
    is_billing_enabled,
    require_billing_enabled,
    set_access_model,
)
from fim_one.web.services.stripe_pricing import (
    fetch_price_details as fetch_stripe_price_details,
    format_price as format_stripe_price,
)

SETTING_REGISTRATION_ENABLED = "registration_enabled"

router = APIRouter(prefix="/api/admin", tags=["admin"])


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class ModelStat(BaseModel):
    model: str
    count: int


class AgentStat(BaseModel):
    agent_id: str
    name: str
    count: int


class DayStat(BaseModel):
    date: str
    count: int


class ConnectorCallStat(BaseModel):
    # What was called: "connector", "database" or "mcp". For "mcp",
    # ``connector_id`` and ``connector_name`` are the MCP server's.
    kind: str = "connector"
    connector_id: str
    connector_name: str
    call_count: int


class ConnectorActionStat(BaseModel):
    kind: str = "connector"
    action_name: str
    connector_name: str
    call_count: int


class ConnectorStatsResponse(BaseModel):
    total_calls: int
    today_calls: int
    success_rate: float
    avg_response_time_ms: float
    top_connectors: list[ConnectorCallStat]
    top_actions: list[ConnectorActionStat]
    recent_days: list[DayStat]


class AgentTokenStat(BaseModel):
    agent_id: str
    name: str
    total_tokens: int


class StatsResponse(BaseModel):
    total_users: int
    total_conversations: int
    total_messages: int
    total_tokens: int
    total_fast_llm_tokens: int = 0
    total_agents: int
    total_kbs: int
    total_documents: int = 0
    total_chunks: int = 0
    total_connectors: int = 0
    today_conversations: int = 0
    tokens_by_agent: list[AgentTokenStat] = []
    conversations_by_model: list[ModelStat]
    tokens_by_model: list[ModelStat] = []
    top_agents: list[AgentStat]
    recent_days: list[DayStat]


class AdminUserInfo(BaseModel):
    id: str
    username: str | None = None
    display_name: str | None
    email: str | None
    is_admin: bool
    is_active: bool
    created_at: str


class UpdateAdminRequest(BaseModel):
    is_admin: bool


class AdminCreateUserRequest(BaseModel):
    username: str | None = Field(None, min_length=2, max_length=50)
    password: str = Field(min_length=6, max_length=100)
    email: str = Field(..., max_length=255)
    display_name: str | None = None
    is_admin: bool = False

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: str) -> str:
        from fim_one.web.schemas.auth import valid_email

        return valid_email(v)


class AdminUpdateUserRequest(BaseModel):
    display_name: str | None = None
    email: str | None = None


class AdminResetPasswordRequest(BaseModel):
    new_password: str = Field(min_length=6, max_length=100)


class AdminToggleActiveRequest(BaseModel):
    is_active: bool


class AdminUserInfoExtended(BaseModel):
    id: str
    username: str | None = None
    display_name: str | None
    email: str | None
    is_admin: bool
    is_active: bool
    created_at: str
    has_active_session: bool
    monthly_tokens: int
    token_quota: int | None
    # The account an organization token acts through (no person signs in to it).
    is_org_token_account: bool = False


class SetQuotaRequest(BaseModel):
    token_quota: int | None


class AdminConversationInfo(BaseModel):
    id: str
    title: str | None
    mode: str | None
    model_name: str | None
    total_tokens: int
    message_count: int
    user_id: str
    username: str | None = None
    created_at: str


class AdminMessageInfo(BaseModel):
    id: str
    role: str
    content: str | None
    created_at: str


class UserStorageStat(BaseModel):
    user_id: str
    username: str | None = None
    file_count: int
    total_bytes: int


class StorageStatsResponse(BaseModel):
    total_bytes: int
    users: list[UserStorageStat]


class AdminFileItem(BaseModel):
    file_id: str
    filename: str
    size: int
    mime_type: str
    stored_name: str


class PaginatedFiles(BaseModel):
    items: list[AdminFileItem]
    total: int
    page: int
    size: int
    pages: int


class IntegrationHealth(BaseModel):
    key: str
    label: str
    configured: bool
    detail: str | None
    impact: str | None = None
    level: str = "optional"  # "required" | "recommended" | "optional"


class InviteCodeInfo(BaseModel):
    id: str
    code: str
    note: str | None
    max_uses: int
    use_count: int
    expires_at: str | None
    is_active: bool
    created_at: str


class CreateInviteCodeRequest(BaseModel):
    note: str | None = None
    max_uses: int = 1
    expires_at: datetime | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _user_to_info(user: User) -> AdminUserInfo:
    return AdminUserInfo(
        id=user.id,
        username=user.username,
        display_name=user.display_name,
        email=user.email,
        is_admin=user.is_admin,
        is_active=user.is_active,
        created_at=user.created_at.isoformat() if user.created_at else "",
    )


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get("/stats", response_model=StatsResponse)
async def get_stats(
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> StatsResponse:
    """Return system-wide statistics. Requires admin privileges."""
    # Consolidate all aggregate counts into a single query using scalar subqueries
    stats_stmt = select(
        select(func.count()).select_from(User).scalar_subquery().label("total_users"),
        select(func.count()).select_from(Conversation).scalar_subquery().label("total_conversations"),
        select(func.count()).select_from(Message).scalar_subquery().label("total_messages"),
        select(func.count()).select_from(Agent).scalar_subquery().label("total_agents"),
        select(func.count()).select_from(KnowledgeBase).scalar_subquery().label("total_kbs"),
    )
    stats_result = await db.execute(stats_stmt)
    stats_row = stats_result.one()
    total_users: int = stats_row.total_users
    total_conversations: int = stats_row.total_conversations
    total_messages: int = stats_row.total_messages
    total_agents: int = stats_row.total_agents
    total_kbs: int = stats_row.total_kbs

    # Conversations by model (top 10, ordered by count desc)
    # Group by LLM role: "LLM (model)" / "Fast LLM (model)" for known models
    llm_model = os.environ.get("LLM_MODEL", "")
    fast_llm_model = os.environ.get("FAST_LLM_MODEL", "")

    def _model_label(raw: str) -> str:
        if raw == "Unknown":
            return raw
        if llm_model and raw == llm_model:
            return f"LLM ({raw})"
        if fast_llm_model and raw == fast_llm_model:
            return f"Fast LLM ({raw})"
        return raw

    _model_col = func.coalesce(Conversation.model_name, literal_column("'Unknown'"))
    model_rows = await db.execute(
        select(
            _model_col.label("model"),
            func.count().label("cnt"),
        )
        .group_by(_model_col)
        .order_by(func.count().desc())
        .limit(20)
    )
    label_counts: Counter[str] = Counter()
    for r in model_rows.all():
        label_counts[_model_label(r[0])] += r[1]
    conversations_by_model = [
        ModelStat(model=label, count=count)
        for label, count in label_counts.most_common(10)
    ]

    # Tokens: everything the usage ledger holds, so deleting a conversation,
    # a run or a workflow does not take its tokens out of these figures.
    # By model: the ten models with the most tokens of the turns' own work,
    # then the fast slice, as before the ledger. The fast slice is the work
    # done after the turns (entry "background": titles, and on carried-over
    # rows the conversations' fast-model totals, which have no model).
    fast_label = f"Fast LLM ({fast_llm_model})" if fast_llm_model else "Fast LLM"
    total_tokens = 0
    total_fast_llm_tokens = 0
    token_label_counts: Counter[str] = Counter()
    for usage_slice in await usage_ledger.used_by(db, ["model", "background"]):
        total_tokens += usage_slice.total_tokens
        if usage_slice.background:
            total_fast_llm_tokens += usage_slice.total_tokens
        else:
            # Per-model slices carry the model's plain name: a turn run on
            # FAST_LLM_MODEL is not the background work, and labelling it
            # "Fast LLM (...)" gave two slices the same name.
            token_label_counts[usage_slice.model or "Unknown"] += usage_slice.total_tokens
    # A slice is negative where adjustments outweigh usage; it stays in, so
    # the slices add up to the total. Only the totals are clamped.
    tokens_by_model = [
        ModelStat(model=label, count=count)
        for label, count in token_label_counts.most_common(10)
        if count != 0
    ]
    if total_fast_llm_tokens != 0:
        tokens_by_model.append(ModelStat(model=fast_label, count=total_fast_llm_tokens))
    total_tokens = max(total_tokens, 0)
    total_fast_llm_tokens = max(total_fast_llm_tokens, 0)

    # Top agents by conversation count (top 5), joined to get agent name
    agent_rows = await db.execute(
        select(
            Conversation.agent_id,
            Agent.name,
            func.count().label("cnt"),
        )
        .join(Agent, Agent.id == Conversation.agent_id)
        .where(Conversation.agent_id.isnot(None), Agent.is_builder == False)  # noqa: E712
        .group_by(Conversation.agent_id, Agent.name)
        .order_by(func.count().desc())
        .limit(5)
    )
    top_agents = [
        AgentStat(agent_id=r[0], name=r[1], count=r[2]) for r in agent_rows.all()
    ]

    # Conversations per day for the last 14 days
    cutoff: datetime = datetime.now(timezone.utc) - timedelta(days=14)
    day_rows = await db.execute(
        select(
            func.date(Conversation.created_at).label("day"),
            func.count().label("cnt"),
        )
        .where(Conversation.created_at >= cutoff)
        .group_by(func.date(Conversation.created_at))
        .order_by(func.date(Conversation.created_at))
    )
    recent_days = [DayStat(date=str(r[0]), count=r[1]) for r in day_rows.all()]

    # KB documents & chunks
    kb_agg_result = await db.execute(
        select(
            func.coalesce(func.sum(KnowledgeBase.document_count), 0),
            func.coalesce(func.sum(KnowledgeBase.total_chunks), 0),
        ).select_from(KnowledgeBase)
    )
    kb_row = kb_agg_result.one()
    total_documents: int = kb_row[0]
    total_chunks: int = kb_row[1]

    # Total connectors
    total_connectors_result = await db.execute(
        select(func.count()).select_from(Connector)
    )
    total_connectors: int = total_connectors_result.scalar_one()

    # Today's conversations
    today = datetime.now(timezone.utc).date()
    today_conv_result = await db.execute(
        select(func.count()).select_from(Conversation).where(
            func.date(Conversation.created_at) == today
        )
    )
    today_conversations: int = today_conv_result.scalar_one()

    # Tokens by agent (top 10), from the usage ledger
    per_agent = usage_ledger.usage_per_agent_subquery()
    tokens_by_agent_rows = await db.execute(
        select(Agent.id, Agent.name, per_agent.c.total_tokens)
        .join(per_agent, per_agent.c.agent_id == Agent.id)
        .order_by(per_agent.c.total_tokens.desc(), Agent.id)
        .limit(10)
    )
    tokens_by_agent = [
        AgentTokenStat(agent_id=r[0], name=r[1], total_tokens=r[2])
        for r in tokens_by_agent_rows.all()
    ]

    return StatsResponse(
        total_users=total_users,
        total_conversations=total_conversations,
        total_messages=total_messages,
        total_tokens=total_tokens,
        total_fast_llm_tokens=total_fast_llm_tokens,
        total_agents=total_agents,
        total_kbs=total_kbs,
        total_documents=total_documents,
        total_chunks=total_chunks,
        total_connectors=total_connectors,
        today_conversations=today_conversations,
        tokens_by_agent=tokens_by_agent,
        conversations_by_model=conversations_by_model,
        tokens_by_model=tokens_by_model,
        top_agents=top_agents,
        recent_days=recent_days,
    )


@router.get("/connector-stats", response_model=ConnectorStatsResponse)
async def get_connector_stats(
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ConnectorStatsResponse:
    """Return call statistics over the call log. Requires admin privileges.

    The log holds connector, database and MCP calls; all are counted, and
    each row of the two "top" lists says which kind it is.
    """
    # Total calls
    total_result = await db.execute(
        select(func.count()).select_from(ConnectorCallLog).where(not_http())
    )
    total_calls: int = total_result.scalar_one()

    # Today's calls
    today = datetime.now(timezone.utc).date()
    today_result = await db.execute(
        select(func.count()).select_from(ConnectorCallLog).where(
            func.date(ConnectorCallLog.created_at) == today, not_http()
        )
    )
    today_calls: int = today_result.scalar_one()

    # Success rate
    if total_calls > 0:
        success_result = await db.execute(
            select(func.count()).select_from(ConnectorCallLog).where(
                ConnectorCallLog.success == True,  # noqa: E712
                not_http(),
            )
        )
        success_count: int = success_result.scalar_one()
        success_rate = success_count / total_calls
    else:
        success_rate = 0.0

    # Average response time
    avg_result = await db.execute(
        select(func.avg(ConnectorCallLog.response_time_ms)).where(
            ConnectorCallLog.response_time_ms.isnot(None), not_http()
        )
    )
    avg_response_time_ms = avg_result.scalar_one() or 0.0

    # Top connectors (top 10)
    top_conn_rows = await db.execute(
        select(
            is_mcp(),
            any_database(),
            ConnectorCallLog.connector_id,
            ConnectorCallLog.mcp_server_id,
            ConnectorCallLog.connector_name,
            func.count().label("cnt"),
        )
        .where(not_http())
        .group_by(
            is_mcp(),
            ConnectorCallLog.connector_id,
            ConnectorCallLog.mcp_server_id,
            ConnectorCallLog.connector_name,
        )
        .order_by(func.count().desc())
        .limit(10)
    )
    top_connectors = [
        ConnectorCallStat(
            kind=kind_of(r[0], r[1]),
            connector_id=r[2] or r[3] or "",
            connector_name=r[4],
            call_count=r[5],
        )
        for r in top_conn_rows.all()
    ]

    # Top actions (top 10)
    top_action_rows = await db.execute(
        select(
            is_mcp(),
            any_database(),
            ConnectorCallLog.action_name,
            ConnectorCallLog.connector_name,
            func.count().label("cnt"),
        )
        .where(not_http())
        .group_by(
            is_mcp(),
            ConnectorCallLog.action_name,
            ConnectorCallLog.connector_name,
        )
        .order_by(func.count().desc())
        .limit(10)
    )
    top_actions = [
        ConnectorActionStat(
            kind=kind_of(r[0], r[1]), action_name=r[2], connector_name=r[3], call_count=r[4]
        )
        for r in top_action_rows.all()
    ]

    # 14-day daily trend
    cutoff = datetime.now(timezone.utc) - timedelta(days=14)
    day_rows = await db.execute(
        select(
            func.date(ConnectorCallLog.created_at).label("day"),
            func.count().label("cnt"),
        )
        .where(ConnectorCallLog.created_at >= cutoff, not_http())
        .group_by(func.date(ConnectorCallLog.created_at))
        .order_by(func.date(ConnectorCallLog.created_at))
    )
    recent_days = [DayStat(date=str(r[0]), count=r[1]) for r in day_rows.all()]

    return ConnectorStatsResponse(
        total_calls=total_calls,
        today_calls=today_calls,
        success_rate=round(success_rate, 4),
        avg_response_time_ms=round(avg_response_time_ms, 1),
        top_connectors=top_connectors,
        top_actions=top_actions,
        recent_days=recent_days,
    )


@router.get("/users", response_model=PaginatedResponse)
async def list_users(
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    q: str | None = Query(None),
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse:
    """Return paginated users with optional search. Requires admin privileges."""
    query = select(User)
    count_query = select(func.count()).select_from(User)

    if q:
        filter_clause = or_(
            User.username.icontains(q, autoescape=True),
            User.email.icontains(q, autoescape=True),
        )
        query = query.where(filter_clause)
        count_query = count_query.where(filter_clause)

    total_result = await db.execute(count_query)
    total = total_result.scalar_one()

    query = query.order_by(User.created_at.asc()).offset((page - 1) * size).limit(size)
    result = await db.execute(query)
    users = result.scalars().all()

    # What each listed user consumed this calendar month, from the usage
    # ledger: it does not fall when their conversations are deleted.
    # The month in UTC, like the ledger's timestamps: a server whose clock is
    # ahead of UTC is in the previous UTC month for the first hours of its own.
    first_of_month, _ = calendar_month_window(datetime.now(timezone.utc))
    monthly_tokens_map = await usage_ledger.used_by_users_since(
        db, first_of_month, user_ids=[u.id for u in users]
    )

    from fim_one.db.models.org_token import OrgToken

    token_accounts = set(
        (
            await db.execute(
                select(OrgToken.service_user_id).where(
                    OrgToken.service_user_id.in_([u.id for u in users])
                )
            )
        ).scalars()
    )

    now = datetime.now(timezone.utc)
    items = [
        AdminUserInfoExtended(
            id=u.id,
            username=u.username,
            display_name=u.display_name,
            email=u.email,
            is_admin=u.is_admin,
            is_active=u.is_active,
            created_at=u.created_at.isoformat() if u.created_at else "",
            has_active_session=(
                u.refresh_token is not None
                and u.refresh_token_expires_at is not None
                and u.refresh_token_expires_at.replace(tzinfo=timezone.utc) > now
            ),
            monthly_tokens=monthly_tokens_map.get(u.id, 0),
            token_quota=u.token_quota,
            is_org_token_account=u.id in token_accounts,
        ).model_dump()
        for u in users
    ]

    return PaginatedResponse(
        items=items,
        total=total,
        page=page,
        size=size,
        pages=math.ceil(total / size) if total > 0 else 1,
    )


@router.post("/users", response_model=AdminUserInfo)
async def create_user(
    body: AdminCreateUserRequest,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> AdminUserInfo:
    """Create a new user. Requires admin privileges."""
    if is_reserved_username(body.username):
        raise AppError("username_reserved")
    # Check username uniqueness (only if provided)
    if body.username is not None:
        result = await db.execute(select(User).where(User.username == body.username))
        if result.scalar_one_or_none() is not None:
            raise AppError("username_taken", status_code=409)
    # Hashed before the lock below, which the other requests wait for.
    password_hash = await hash_password_async(body.password)
    # Check email uniqueness
    await lock_address(db, body.email)
    result = await db.execute(select(User).where(User.email == body.email).limit(1))
    if result.scalars().first() is not None:
        raise AppError("email_already_registered", status_code=409)

    user = User(
        username=body.username,
        password_hash=password_hash,
        email=body.email,
        display_name=body.display_name,
        # An admin typing the address in is this system asserting it, the
        # same standing as a completed OTP — not a third-party claim.
        email_verified=True,
        is_admin=body.is_admin,
    )
    db.add(user)
    await db.flush()
    await stage_audit(
        db, current_user, "user.create",
        target_type="user", target_id=user.id, target_label=user.username or user.email,
    )
    await db.commit()

    result = await db.execute(select(User).where(User.id == user.id))
    user = result.scalar_one()
    return _user_to_info(user)


@router.patch("/users/{user_id}", response_model=AdminUserInfo)
async def update_user(
    user_id: str,
    body: AdminUpdateUserRequest,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> AdminUserInfo:
    """Update a user's display_name and/or email. Requires admin privileges."""
    if body.email is not None:
        from fim_one.web.org_tokens import refuse_org_token_account

        await refuse_org_token_account(db, user_id)
    result = await db.execute(select(User).where(User.id == user_id))
    target_user = result.scalar_one_or_none()
    if target_user is None:
        raise AppError("user_not_found", status_code=404)
    before = {"email": target_user.email, "display_name": target_user.display_name}

    if body.display_name is not None:
        target_user.display_name = body.display_name or None
    if body.email is not None:
        if body.email:
            # Check email uniqueness (exclude self)
            email_result = await db.execute(
                select(User).where(User.email == body.email, User.id != user_id).limit(1)
            )
            if email_result.scalars().first() is not None:
                raise AppError("email_already_registered", status_code=409)
        target_user.email = body.email or None  # type: ignore[assignment]

    # Committed with the change: the address is what the account signs in and
    # recovers its password with.
    changes = diff_changes(
        before, {"email": target_user.email, "display_name": target_user.display_name}
    )
    if changes:
        await audit.record(
            "user.update",
            actor=audit.actor_of(current_user),
            target_type="user",
            target_id=user_id,
            target_label=target_user.username or before["email"] or target_user.email,
            changes=changes,
            db=db,
        )
    await db.commit()
    result = await db.execute(select(User).where(User.id == user_id))
    target_user = result.scalar_one()
    return _user_to_info(target_user)


@router.patch("/users/{user_id}/admin", response_model=AdminUserInfo)
async def update_user_admin(
    user_id: str,
    body: UpdateAdminRequest,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> AdminUserInfo:
    """Toggle the admin status of a user.

    An admin cannot revoke their own admin privileges through this endpoint.
    Requires admin privileges.
    """
    if current_user.id == user_id and not body.is_admin:
        raise AppError("cannot_revoke_own_admin")
    from fim_one.web.org_tokens import refuse_org_token_account

    await refuse_org_token_account(db, user_id)

    result = await db.execute(select(User).where(User.id == user_id))
    target_user = result.scalar_one_or_none()
    if target_user is None:
        raise AppError("user_not_found", status_code=404)

    target_user.is_admin = body.is_admin
    await db.flush()
    await stage_audit(
        db, current_user,
        "user.grant_admin" if body.is_admin else "user.revoke_admin",
        target_type="user", target_id=user_id, target_label=target_user.username or target_user.email,
    )
    await db.commit()

    result = await db.execute(select(User).where(User.id == user_id))
    target_user = result.scalar_one()
    return _user_to_info(target_user)


@router.post("/users/{user_id}/reset-password", response_model=AdminUserInfo)
async def reset_password(
    user_id: str,
    body: AdminResetPasswordRequest,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> AdminUserInfo:
    """Reset a user's password and invalidate their refresh token. Requires admin privileges."""
    from fim_one.web.org_tokens import refuse_org_token_account

    await refuse_org_token_account(db, user_id)
    result = await db.execute(select(User).where(User.id == user_id))
    target_user = result.scalar_one_or_none()
    if target_user is None:
        raise AppError("user_not_found", status_code=404)

    target_user.password_hash = await hash_password_async(body.new_password)
    from fim_one.web.auth import invalidate_login_sessions

    invalidate_login_sessions(target_user)
    await clear_password_failures(db, user_id=target_user.id)
    await db.flush()
    await stage_audit(
        db, current_user, "user.reset_password",
        target_type="user", target_id=user_id, target_label=target_user.username or target_user.email,
    )
    await db.commit()

    result = await db.execute(select(User).where(User.id == user_id))
    target_user = result.scalar_one()
    return _user_to_info(target_user)


@router.patch("/users/{user_id}/active", response_model=AdminUserInfo)
async def toggle_user_active(
    user_id: str,
    body: AdminToggleActiveRequest,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> AdminUserInfo:
    """Enable or disable a user account. Requires admin privileges.

    Disabling signs the account's sessions out. Enabling it again does not
    bring those tokens back.
    """
    if current_user.id == user_id and not body.is_active:
        raise AppError("cannot_disable_own_account")

    result = await db.execute(select(User).where(User.id == user_id))
    target_user = result.scalar_one_or_none()
    if target_user is None:
        raise AppError("user_not_found", status_code=404)

    target_user.is_active = body.is_active
    if not body.is_active:
        # Sign every session out. Clearing the refresh token alone left an
        # access token usable again as soon as the account was turned back on.
        from fim_one.web.auth import invalidate_login_sessions

        invalidate_login_sessions(target_user)
    await db.flush()
    await stage_audit(
        db, current_user,
        "user.enable" if body.is_active else "user.disable",
        target_type="user", target_id=user_id, target_label=target_user.username or target_user.email,
    )
    await db.commit()

    result = await db.execute(select(User).where(User.id == user_id))
    target_user = result.scalar_one()
    return _user_to_info(target_user)


# ---------------------------------------------------------------------------
# Audit log helper
# ---------------------------------------------------------------------------

SETTING_MAINTENANCE_MODE = "maintenance_mode"
SETTING_ANNOUNCEMENT_ENABLED = "announcement_enabled"
SETTING_ANNOUNCEMENT_TEXT = "announcement_text"
SETTING_REGISTRATION_MODE = "registration_mode"
SETTING_DEFAULT_TOKEN_QUOTA = "default_token_quota"
SETTING_EMAIL_VERIFICATION_ENABLED = "email_verification_enabled"
SETTING_DISABLED_BUILTIN_TOOLS = "disabled_builtin_tools"


# ---------------------------------------------------------------------------
# System settings endpoints
# ---------------------------------------------------------------------------


class SystemSettingsResponse(BaseModel):
    registration_enabled: bool
    registration_mode: str
    maintenance_mode: bool
    announcement_enabled: bool
    announcement_text: str
    default_token_quota: int
    email_verification_enabled: bool
    smtp_configured: bool
    disabled_builtin_tools: list[str] = []
    # Stripe billing pipeline feature flag — frontend reads this to
    # decide whether to render the Plan & Billing tab and the admin
    # billing nav group.
    billing_enabled: bool = False
    # Instance posture: ``off`` | ``freemium`` | ``paid_only``.
    # ``billing_enabled`` is derived (anything but ``off``).
    access_model: str = "off"
    # ``True`` when Stripe credentials are present at runtime — admin
    # UI uses this to enable / explain the toggle button in the System
    # Settings page.
    stripe_configured: bool = False
    # Soft-shelvable modules (off by default). Short keys: "skills",
    # "workflows". Admin toggles these in the Modules card; the frontend
    # hides nav + routes for disabled modules.
    modules: dict[str, bool] = {}
    # Published agents whose inline model settings name their own endpoint
    # may be used by others (their conversations go to that endpoint).
    shared_custom_model_endpoints: bool = False


class UpdateSystemSettingsRequest(BaseModel):
    registration_enabled: bool | None = None
    registration_mode: str | None = None
    maintenance_mode: bool | None = None
    announcement_enabled: bool | None = None
    announcement_text: str | None = None
    default_token_quota: int | None = None
    email_verification_enabled: bool | None = None
    disabled_builtin_tools: list[str] | None = None
    # Per-module enable flags — only the keys present are updated.
    modules: dict[str, bool] | None = None
    shared_custom_model_endpoints: bool | None = None


class BillingActivationResponse(BaseModel):
    """Response payload for the billing activation endpoint."""

    plans_seeded: int
    users_backfilled: int
    default_plan_id: int | None
    billing_enabled: bool
    access_model: str = "off"


class BillingToggleRequest(BaseModel):
    """Request body for the billing toggle / posture endpoint.

    Prefer ``access_model``. ``enabled`` is the legacy boolean: True
    enters ``freemium``, False enters ``off``.
    """

    enabled: bool | None = None
    access_model: str | None = None


async def _load_all_settings(db: AsyncSession) -> SystemSettingsResponse:
    reg = await get_setting(db, SETTING_REGISTRATION_ENABLED, default="true")
    reg_mode = await get_setting(db, SETTING_REGISTRATION_MODE, default="")
    maint = await get_setting(db, SETTING_MAINTENANCE_MODE, default="false")
    ann_en = await get_setting(db, SETTING_ANNOUNCEMENT_ENABLED, default="false")
    ann_txt = await get_setting(db, SETTING_ANNOUNCEMENT_TEXT, default="")
    quota_str = await get_setting(db, SETTING_DEFAULT_TOKEN_QUOTA, default="0")
    email_verif = await get_setting(db, SETTING_EMAIL_VERIFICATION_ENABLED, default="false")
    disabled_tools_raw = await get_setting(db, SETTING_DISABLED_BUILTIN_TOOLS, default="[]")
    try:
        disabled_tools = json.loads(disabled_tools_raw)
        if not isinstance(disabled_tools, list):
            disabled_tools = []
    except (json.JSONDecodeError, TypeError):
        disabled_tools = []
    # Derive registration_mode: prefer explicit setting, fall back to legacy boolean
    if not reg_mode:
        reg_mode = "open" if reg.lower() != "false" else "disabled"

    # Billing flag + Stripe configuration. ``stripe_configured`` is
    # surfaced so the admin UI can explain what the operator is missing
    # before flipping the switch.
    from fim_one.web.services.billing_flag import (
        _stripe_env_configured,
        get_access_model,
    )

    billing_flag = await is_billing_enabled(db)
    access_model = await get_access_model(db)
    stripe_ok, _ = _stripe_env_configured()

    from fim_one.web.services.feature_flags import are_features_enabled
    modules = await are_features_enabled(db)

    from fim_one.core.assembly.model_endpoint import shared_custom_endpoints_allowed
    shared_endpoints = await shared_custom_endpoints_allowed(db)

    return SystemSettingsResponse(
        registration_enabled=reg.lower() != "false",
        registration_mode=reg_mode,
        maintenance_mode=maint.lower() == "true",
        announcement_enabled=ann_en.lower() == "true",
        announcement_text=ann_txt,
        default_token_quota=int(quota_str) if quota_str.isdigit() else 0,
        email_verification_enabled=email_verif.lower() == "true",
        smtp_configured=_smtp_configured(),
        disabled_builtin_tools=disabled_tools,
        billing_enabled=billing_flag,
        access_model=access_model,
        stripe_configured=stripe_ok,
        modules=modules,
        shared_custom_model_endpoints=shared_endpoints,
    )


@router.get("/settings", response_model=SystemSettingsResponse)
async def get_system_settings(
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> SystemSettingsResponse:
    """Return current system settings. Requires admin privileges."""
    return await _load_all_settings(db)


@router.patch("/settings", response_model=SystemSettingsResponse)
async def update_system_settings(
    body: UpdateSystemSettingsRequest,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> SystemSettingsResponse:
    """Update one or more system settings. Requires admin privileges."""
    changed: list[str] = []
    if body.registration_enabled is not None:
        await set_setting(db, SETTING_REGISTRATION_ENABLED, "true" if body.registration_enabled else "false", commit=False)
        changed.append(f"registration_enabled={body.registration_enabled}")
    if body.registration_mode is not None:
        if body.registration_mode not in ("open", "invite", "disabled"):
            raise AppError(
                "invalid_registration_mode",
                detail=f"Invalid registration mode: {body.registration_mode}",
                detail_args={"mode": body.registration_mode},
            )
        await set_setting(db, SETTING_REGISTRATION_MODE, body.registration_mode, commit=False)
        changed.append(f"registration_mode={body.registration_mode}")
    if body.default_token_quota is not None:
        await set_setting(db, SETTING_DEFAULT_TOKEN_QUOTA, str(body.default_token_quota), commit=False)
        # Scheme A: the Free plan IS the canonical "default" for
        # unsubscribed users — keep its monthly_token_quota in sync so
        # changing this knob propagates to the Free tier without a
        # second round-trip through the billing-plans admin UI.
        await db.execute(
            sa_update(BillingPlan)
            .where(BillingPlan.slug == "free")
            .values(monthly_token_quota=int(body.default_token_quota))
        )
        changed.append(f"default_token_quota={body.default_token_quota}")
    if body.maintenance_mode is not None:
        await set_setting(db, SETTING_MAINTENANCE_MODE, "true" if body.maintenance_mode else "false", commit=False)
        changed.append(f"maintenance_mode={body.maintenance_mode}")
    if body.announcement_enabled is not None:
        await set_setting(db, SETTING_ANNOUNCEMENT_ENABLED, "true" if body.announcement_enabled else "false", commit=False)
        changed.append(f"announcement_enabled={body.announcement_enabled}")
    if body.announcement_text is not None:
        await set_setting(db, SETTING_ANNOUNCEMENT_TEXT, body.announcement_text, commit=False)
        changed.append("announcement_text updated")
    if body.email_verification_enabled is not None:
        if body.email_verification_enabled and not _smtp_configured():
            raise AppError("smtp_not_configured", detail="Cannot enable email verification without SMTP")
        await set_setting(db, SETTING_EMAIL_VERIFICATION_ENABLED, "true" if body.email_verification_enabled else "false", commit=False)
        changed.append(f"email_verification_enabled={body.email_verification_enabled}")
    if body.disabled_builtin_tools is not None:
        await set_setting(db, SETTING_DISABLED_BUILTIN_TOOLS, json.dumps(body.disabled_builtin_tools), commit=False)
        changed.append(f"disabled_builtin_tools={body.disabled_builtin_tools}")
    if body.modules is not None:
        from fim_one.web.services.feature_flags import (
            SETTING_FEATURE_SKILLS,
            SETTING_FEATURE_WORKFLOWS,
        )

        _module_keys = {
            "skills": SETTING_FEATURE_SKILLS,
            "workflows": SETTING_FEATURE_WORKFLOWS,
        }
        for _mod_name, _enabled in body.modules.items():
            _setting_key = _module_keys.get(_mod_name)
            if _setting_key is None:
                raise AppError(
                    "invalid_module",
                    detail=f"Unknown module: {_mod_name}",
                    detail_args={"module": _mod_name},
                )
            await set_setting(db, _setting_key, "true" if _enabled else "false", commit=False)
            changed.append(f"module.{_mod_name}={_enabled}")
    if body.shared_custom_model_endpoints is not None:
        from fim_one.core.assembly.model_endpoint import SETTING_SHARED_CUSTOM_MODEL_ENDPOINTS

        await set_setting(
            db,
            SETTING_SHARED_CUSTOM_MODEL_ENDPOINTS,
            "true" if body.shared_custom_model_endpoints else "false",
            commit=False,
        )
        changed.append(f"shared_custom_model_endpoints={body.shared_custom_model_endpoints}")
    if changed:
        # One commit for every setting of this save and its record: a save
        # that is refused part-way, or whose record cannot be written,
        # changes nothing.
        await stage_audit(db, current_user, "settings.update", detail="; ".join(changed))
        await db.commit()
    return await _load_all_settings(db)


# ---------------------------------------------------------------------------
# Billing feature flag — activation / deactivation
# ---------------------------------------------------------------------------
#
# Encodes the "front-loaded data, switch-only state" principle:
#
# - Activation (FALSE → TRUE) seeds plans, sets the default_plan_id
#   pointer, and backfills users.plan_id. Every step is idempotent so
#   re-activating an already-enabled install is a no-op.
# - Deactivation (TRUE → FALSE) is a pure flag flip: no rows are
#   deleted, no plan_ids cleared, no plans soft-deleted.
#
# The two are kept on separate endpoints (one POST per action) so the
# audit log records the operator's intent unambiguously.


@router.post(
    "/system/billing/activate",
    response_model=BillingActivationResponse,
)
async def activate_billing_endpoint(
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> BillingActivationResponse:
    """Run the one-time billing activation procedure.

    Verifies Stripe env vars exist (raises 400 with the missing key
    name when not), seeds Free + Pro plans, sets the default_plan_id
    pointer, backfills user plan bindings, syncs Free's quota from
    ``default_token_quota`` if present, then flips the
    ``billing_enabled`` flag on.

    Idempotent: re-running on an already-activated install is a no-op
    (returns ``plans_seeded=0`` and ``users_backfilled=0``).
    """
    summary = await activate_billing(db)
    await write_audit(
        db,
        current_user,
        "billing.activate",
        detail=(
            f"plans_seeded={summary['plans_seeded']} "
            f"users_backfilled={summary['users_backfilled']}"
        ),
    )
    return BillingActivationResponse(**summary)


@router.post("/system/billing/toggle", response_model=BillingActivationResponse)
async def toggle_billing_endpoint(
    body: BillingToggleRequest,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> BillingActivationResponse:
    """Switch billing on or off without re-seeding data.

    - ``enabled=True``  → routes through :func:`activate_billing` so
      first-time activation seeds the catalogue; subsequent calls are
      no-ops.
    - ``enabled=False`` → :func:`deactivate_billing`, a pure flag flip.

    Returns the same envelope as :func:`activate_billing_endpoint` so
    the frontend can update its local state in one round-trip; the
    seed / backfill counts are zero on the deactivate path.
    """
    target = body.access_model
    if target is None:
        if body.enabled is None:
            raise AppError("invalid_access_model", status_code=400)
        target = "freemium" if body.enabled else ACCESS_MODEL_OFF

    summary = await set_access_model(db, target)
    action = (
        "billing.disable" if target == ACCESS_MODEL_OFF else "billing.enable"
    )
    if "plans_seeded" not in summary:
        summary = {
            "plans_seeded": 0,
            "users_backfilled": 0,
            "default_plan_id": None,
            "billing_enabled": summary["billing_enabled"],
            "access_model": summary.get("access_model", target),
        }

    await write_audit(
        db,
        current_user,
        action,
        detail=(
            f"billing_enabled={summary['billing_enabled']} "
            f"access_model={summary.get('access_model', target)}"
        ),
    )
    return BillingActivationResponse(**summary)


# ---------------------------------------------------------------------------
# Delete user
# ---------------------------------------------------------------------------


@router.delete("/users/{user_id}", response_model=AdminUserInfo)
async def delete_user(
    user_id: str,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> AdminUserInfo:
    """Permanently delete a user account. Requires admin privileges."""
    if current_user.id == user_id:
        raise AppError("cannot_delete_own_account")

    result = await db.execute(select(User).where(User.id == user_id))
    target_user = result.scalar_one_or_none()
    if target_user is None:
        raise AppError("user_not_found", status_code=404)

    info = _user_to_info(target_user)

    # Unified deletion: FK-safe row removal + ORM cascade, then the files.
    # Raises cannot_delete_org_owner if the user still owns any organization.
    summary = await purge_user_data(db, user_id)
    await db.flush()
    # The record names the user as every record that outlives the account
    # does: by the deleted-user label, with the id as the target.
    await stage_audit(
        db, current_user, "user.delete",
        target_type="user", target_id=user_id, target_label=summary.label,
        detail=(
            f"deleted user {summary.label}; cleaned {summary['conversations']} conversations, "
            f"{summary['knowledge_bases']} knowledge bases, sandbox & upload dirs"
        ),
    )
    await db.commit()
    # Only now: had the commit failed, the account would still be there and
    # must still have its files.
    summary.remove_files()
    return info


# ---------------------------------------------------------------------------
# Force logout all users
# ---------------------------------------------------------------------------


@router.post("/actions/force-logout-all")
async def force_logout_all(
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> dict[str, Any]:
    """Invalidate all refresh tokens and mark a force-logout timestamp,
    causing active access tokens to also be rejected immediately."""
    from fim_one.web.auth import invalidate_login_sessions

    result = await db.execute(select(User).where(User.id != current_user.id))
    users = result.scalars().all()
    count = len(users)
    for u in users:
        invalidate_login_sessions(u)
    await db.flush()
    await stage_audit(db, current_user, "auth.force_logout_all", detail=f"invalidated {count} sessions")
    await db.commit()
    return {"invalidated": count}


# ---------------------------------------------------------------------------
# Audit log endpoint
# ---------------------------------------------------------------------------


class AuditLogEntry(BaseModel):
    id: str
    admin_id: str
    admin_username: str | None = None
    action: str
    target_type: str | None
    target_id: str | None
    target_label: str | None
    detail: str | None
    created_at: str
    # Empty on rows written before these columns existed; such a row is an
    # administrator's successful action.
    actor_kind: str | None = None
    org_id: str | None = None
    outcome: str = "success"
    changes: dict[str, Any] | None = None
    ip_address: str | None = None
    user_agent: str | None = None
    # Which table the row is from (``audit`` / ``login`` / ``review`` /
    # ``call``) and what only that table has.
    source: str = "audit"
    extra: dict[str, Any] = {}


_AUDIT_EXPORT_LIMIT = 10_000
_AUDIT_SOURCES = "^(" + "|".join(audit_query.SOURCES) + ")$"


def _parse_day(value: str | None) -> date | None:
    """``YYYY-MM-DD`` as a date; anything else is no filter."""
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return None


def _audit_filter(
    *,
    source: str = "audit",
    action: str | None = None,
    admin_id: str | None = None,
    org_id: str | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    outcome: str | None = None,
    ip_address: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> audit_query.EventFilter:
    """The filter the audit endpoints' query parameters ask for."""
    return audit_query.EventFilter(
        source=cast(audit_query.Source, source),
        action=action or None,
        actor_id=admin_id or None,
        org_id=org_id or None,
        target_type=target_type or None,
        target_id=target_id or None,
        outcome=outcome or None,
        ip_address=ip_address or None,
        date_from=_parse_day(date_from),
        date_to=_parse_day(date_to),
    )


def _audit_entry(row: audit_query.EventRow) -> dict[str, Any]:
    return AuditLogEntry(
        id=row.id,
        admin_id=row.actor_id or "",
        admin_username=row.actor_label,
        action=row.action,
        target_type=row.target_type,
        target_id=row.target_id,
        target_label=row.target_label,
        detail=row.detail,
        created_at=row.created_at.isoformat() if row.created_at else "",
        actor_kind=row.actor_kind,
        org_id=row.org_id,
        outcome=row.outcome,
        changes=row.changes,
        ip_address=row.ip_address,
        user_agent=row.user_agent,
        source=row.source,
        extra=row.extra,
    ).model_dump()


class AuditActionGroup(BaseModel):
    domain: str
    actions: list[str]


@router.get("/audit-log/actions", response_model=list[AuditActionGroup])
async def list_audit_actions(
    current_user: User = Depends(get_current_admin),  # noqa: B008
) -> list[AuditActionGroup]:
    """Every registered audit action, grouped by its domain.

    What the audit page offers in its action filter: read from the
    registry, so an action that can be recorded can be filtered for.
    """
    from fim_one.core.audit.actions import ACTIONS

    groups: dict[str, list[str]] = {}
    for name in sorted(ACTIONS):
        groups.setdefault(name.partition(".")[0], []).append(name)
    return [AuditActionGroup(domain=domain, actions=names) for domain, names in groups.items()]


@router.get("/audit-log/export")
async def export_audit_log(
    action: str | None = None,
    admin_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    org_id: str | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    outcome: str | None = None,
    ip_address: str | None = None,
    source: str = Query("audit", pattern=_AUDIT_SOURCES),
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> StreamingResponse:
    """Export filtered audit log entries as CSV: the newest 10 000 that match.

    When more match, the file ends with a line that says so and the
    response says it in ``X-Export-Truncated`` / ``X-Export-Total``.
    """
    filters = _audit_filter(
        source=source, action=action, admin_id=admin_id, org_id=org_id,
        target_type=target_type, target_id=target_id, outcome=outcome,
        ip_address=ip_address, date_from=date_from, date_to=date_to,
    )  # fmt: skip
    page = await audit_query.list_events(
        db, scope="platform", filters=filters, limit=_AUDIT_EXPORT_LIMIT
    )
    rows = page.items
    total = page.total
    truncated = total > len(rows)

    buf = io.StringIO()
    writer = safe_writer(buf)
    writer.writerow(
        [
            "timestamp", "admin", "action", "target_type", "target_label", "detail",
            "actor_kind", "org_id", "outcome", "changes", "ip_address",
        ]
    )  # fmt: skip
    for r in rows:
        writer.writerow([
            r.created_at.isoformat() if r.created_at else "",
            r.actor_label or "",
            r.action,
            r.target_type or "",
            r.target_label or "",
            r.detail or "",
            r.actor_kind or "",
            r.org_id or "",
            r.outcome,
            json.dumps(r.changes, ensure_ascii=False, sort_keys=True) if r.changes else "",
            r.ip_address or "",
        ])

    # The record is written on a session of its own: this one gives its
    # connection back first, so the request never waits for a second
    # connection while holding one.
    await release_session(db)
    # The audit log leaving the system is itself an event; it is written
    # after the rows were read, so an export does not contain its own record.
    await audit.record(
        "export.audit_log",
        actor=audit.actor_of(current_user),
        detail=f"{len(rows)} row(s)" + (f" of {total}; truncated" if truncated else ""),
    )

    if truncated:
        # Said in the file itself, where whoever reads it later will see it.
        writer.writerow(
            [
                f"# truncated: the newest {len(rows)} of {total} entries that match; "
                "narrow the date range to export the rest"
            ]
        )

    buf.seek(0)
    today = date.today().isoformat()
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="audit-log-{today}.csv"',
            "X-Export-Truncated": "true" if truncated else "false",
            "X-Export-Rows": str(len(rows)),
            "X-Export-Total": str(total),
        },
    )


async def _audit_page(
    db: AsyncSession, filters: audit_query.EventFilter, page: int, size: int
) -> PaginatedResponse:
    found = await audit_query.list_events(
        db, scope="platform", filters=filters, offset=(page - 1) * size, limit=size
    )
    return PaginatedResponse(
        items=[_audit_entry(row) for row in found.items],
        total=found.total,
        page=page,
        size=size,
        pages=math.ceil(found.total / size) if found.total > 0 else 1,
    )


@router.get("/audit-log", response_model=PaginatedResponse)
async def list_audit_log(
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=200),
    action: str | None = None,
    admin_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    org_id: str | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    outcome: str | None = None,
    ip_address: str | None = None,
    source: str = Query("audit", pattern=_AUDIT_SOURCES),
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse:
    """Return paginated audit log entries, newest first. Requires admin privileges.

    ``source`` picks the table: ``audit`` (events, the default), ``login``
    (sign-ins), ``review`` (review trails) or ``call`` (call records).
    """
    filters = _audit_filter(
        source=source, action=action, admin_id=admin_id, org_id=org_id,
        target_type=target_type, target_id=target_id, outcome=outcome,
        ip_address=ip_address, date_from=date_from, date_to=date_to,
    )  # fmt: skip
    return await _audit_page(db, filters, page, size)


@router.get("/call-log", response_model=PaginatedResponse)
async def list_call_log(
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=200),
    user_id: str | None = None,
    org_id: str | None = None,
    kind: str | None = Query(None, pattern="^(connector|database|mcp|http)$"),
    resource_id: str | None = None,
    outcome: str | None = Query(None, pattern="^(success|failed)$"),
    date_from: str | None = None,
    date_to: str | None = None,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse:
    """The calls tools made to connectors, databases and MCP servers, and the
    requests of workflow HTTP Request steps (``http``), one row each.

    Newest first. A row says who, through which organization, what was
    called, the request line (no query string), the status and how long it
    took; never the arguments.
    """
    filters = _audit_filter(
        source="call", admin_id=user_id, org_id=org_id, target_type=kind,
        target_id=resource_id, outcome=outcome, date_from=date_from, date_to=date_to,
    )  # fmt: skip
    return await _audit_page(db, filters, page, size)


# ---------------------------------------------------------------------------
# Feature 6 — Force logout single user
# ---------------------------------------------------------------------------


@router.post("/users/{user_id}/force-logout")
async def force_logout_user(
    user_id: str,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> dict[str, Any]:
    """Invalidate a single user's session. Requires admin privileges."""
    if user_id == current_user.id:
        raise AppError("cannot_force_logout_self")
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if user is None:
        raise AppError("user_not_found", status_code=404)
    from fim_one.web.auth import invalidate_login_sessions

    invalidate_login_sessions(user)
    await db.flush()
    await stage_audit(
        db, current_user, "user.force_logout",
        target_type="user", target_id=user_id, target_label=user.username or user.email,
    )
    await db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Feature 1 — Token quota
# ---------------------------------------------------------------------------


@router.patch("/users/{user_id}/quota")
async def set_user_quota(
    user_id: str,
    body: SetQuotaRequest,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> dict[str, Any]:
    """Set monthly token quota for a user. Requires admin privileges."""
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if user is None:
        raise AppError("user_not_found", status_code=404)
    user.token_quota = body.token_quota
    await db.flush()
    await stage_audit(
        db, current_user, "user.set_quota",
        target_type="user", target_id=user_id, target_label=user.username or user.email,
        detail=f"quota={body.token_quota}",
    )
    await db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Feature 2 — API health / integration status
# ---------------------------------------------------------------------------


@router.get("/system/health", response_model=list[IntegrationHealth])
async def get_system_health(
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> list[IntegrationHealth]:
    """Return configuration status for key integrations. Requires admin privileges."""
    from urllib.parse import urlparse

    def _host(url: str) -> str:
        """Extract hostname from a URL for display."""
        try:
            return urlparse(url).hostname or url
        except Exception:
            return url

    # Check DB for admin-configured models (system-level, user_id=NULL)
    from sqlalchemy import select as sa_select  # noqa: PLC0415
    from fim_one.db.models.model_config import ModelConfig as ModelConfigORM  # noqa: PLC0415

    _db_result = await db.execute(
        sa_select(ModelConfigORM.role).where(
            ModelConfigORM.user_id == None,  # noqa: E711
            ModelConfigORM.is_active == True,  # noqa: E712
            ModelConfigORM.api_key != None,  # noqa: E711
            ModelConfigORM.api_key != "",
            ModelConfigORM.role.in_(["general", "fast"]),
        )
    )
    _db_roles = {r[0] for r in _db_result.all()}
    has_db_general = "general" in _db_roles
    has_db_fast = "fast" in _db_roles

    checks: list[IntegrationHealth] = []

    # ── Infrastructure ────────────────────────────────────────────────
    db_url = os.environ.get("DATABASE_URL", "sqlite+aiosqlite:///./data/fim_one.db")
    is_postgres = "postgresql" in db_url or "asyncpg" in db_url
    db_type = "PostgreSQL" if is_postgres else "SQLite"
    try:
        if is_postgres:
            _ver_result = await db.execute(text("SELECT version()"))
            _ver = _ver_result.scalar()
            db_version = " ".join(_ver.split()[:2]) if _ver else "PostgreSQL"
        else:
            _ver_result = await db.execute(text("SELECT sqlite_version()"))
            _ver = _ver_result.scalar()
            db_version = f"SQLite {_ver}" if _ver else "SQLite"
    except Exception:
        db_version = db_type
    checks.append(IntegrationHealth(
        key="database",
        label="Database",
        configured=True,
        detail=f"{db_version} · {_host(db_url) if is_postgres else 'File-based'}",
        impact=None if is_postgres else "SQLite is single-writer; use PostgreSQL for high-concurrency deployments",
        level="recommended",
    ))

    redis_url = os.environ.get("REDIS_URL", "")
    checks.append(IntegrationHealth(
        key="redis",
        label="Redis",
        configured=bool(redis_url),
        detail=_host(redis_url) if redis_url else None,
        impact=None if redis_url else "Without Redis, mid-stream interrupt/inject does not work across workers (WORKERS>1)",
        level="optional",
    ))

    # ── AI Models ────────────────────────────────────────────────────────
    llm_model = os.environ.get("LLM_MODEL", "").strip('"')
    llm_key = os.environ.get("LLM_API_KEY", "") or os.environ.get("OPENAI_API_KEY", "")
    llm_base = os.environ.get("LLM_BASE_URL", "")
    llm_configured = bool(llm_model and llm_key) or has_db_general
    reasoning_effort = os.environ.get("LLM_REASONING_EFFORT", "").strip().lower()
    reasoning_label = f"Reasoning: {reasoning_effort}" if reasoning_effort in ("low", "medium", "high") else None
    llm_detail_parts = [p for p in [llm_model, _host(llm_base) if llm_base else None, reasoning_label] if p]
    llm_detail: str | None
    if has_db_general and not (llm_model and llm_key):
        llm_detail = "Admin Models"
        if reasoning_label:
            llm_detail += f" · {reasoning_label}"
    else:
        llm_detail = " · ".join(llm_detail_parts) if llm_detail_parts else None
    checks.append(IntegrationHealth(
        key="llm", label="Main LLM",
        configured=llm_configured,
        detail=llm_detail,
        impact=None if llm_configured else "Chat will not work — configure via Admin → Models or set LLM_API_KEY",
        level="required",
    ))

    fast_model = os.environ.get("FAST_LLM_MODEL", "").strip('"')
    fast_configured = bool(fast_model) or has_db_fast
    fast_parts = [p for p in [fast_model, _host(llm_base) if llm_base else None] if p]
    fast_detail: str | None
    if has_db_fast and not fast_model:
        fast_detail = "Admin Models"
    else:
        fast_detail = " · ".join(fast_parts) if fast_parts else None
    checks.append(IntegrationHealth(
        key="fast_llm", label="Fast LLM",
        configured=fast_configured,
        detail=fast_detail,
        impact=None if fast_configured else "Falls back to main LLM; dedicated fast model improves speed and cost",
        level="recommended",
    ))

    # ── Retrieval ────────────────────────────────────────────────────────
    jina_key = os.environ.get("JINA_API_KEY", "")
    emb_model = os.environ.get("EMBEDDING_MODEL", "")
    emb_base = os.environ.get("EMBEDDING_BASE_URL", "")
    emb_configured = bool(emb_model) or bool(jina_key)
    emb_parts = [p for p in [
        emb_model,
        _host(emb_base) if emb_base else ("jina" if jina_key else None),
    ] if p]
    checks.append(IntegrationHealth(
        key="embedding", label="Embedding",
        configured=emb_configured,
        detail=" · ".join(emb_parts) if emb_parts else None,
        impact=None if emb_configured else "Knowledge base document ingestion and retrieval unavailable",
        level="recommended",
    ))

    reranker_provider = os.environ.get("RERANKER_PROVIDER", "")
    reranker_model = os.environ.get("RERANKER_MODEL", "")
    reranker_configured = bool(reranker_provider) or bool(jina_key)
    reranker_parts = [p for p in [
        reranker_model,
        reranker_provider or ("jina" if jina_key else None),
    ] if p]
    checks.append(IntegrationHealth(
        key="reranker", label="Reranker",
        configured=reranker_configured,
        detail=" · ".join(reranker_parts) if reranker_parts else None,
        impact=None if reranker_configured else "Search results use fusion scoring only; reranker improves precision",
        level="optional",
    ))

    # ── Web Tools ────────────────────────────────────────────────────────
    search_provider = os.environ.get("WEB_SEARCH_PROVIDER", "jina")
    search_key = (
        os.environ.get("JINA_API_KEY", "")
        or os.environ.get("TAVILY_API_KEY", "")
        or os.environ.get("BRAVE_API_KEY", "")
        or os.environ.get("EXA_API_KEY", "")
    )
    checks.append(IntegrationHealth(
        key="web_search", label="Web Search",
        configured=True,
        detail=search_provider + (" (no API key)" if not search_key else ""),
        level="optional",
    ))

    fetch_provider = os.environ.get("WEB_FETCH_PROVIDER", "")
    fetch_detail = fetch_provider if fetch_provider else ("jina" if jina_key else "httpx")
    checks.append(IntegrationHealth(
        key="web_fetch", label="Web Fetch",
        configured=True,
        detail=fetch_detail,
        level="optional",
    ))

    # ── Image Generation ─────────────────────────────────────────────────
    image_key = os.environ.get("IMAGE_GEN_API_KEY", "")
    image_provider = os.environ.get("IMAGE_GEN_PROVIDER", "google").lower()
    image_model = os.environ.get("IMAGE_GEN_MODEL", "gemini-3.1-flash-image-preview")
    image_base = os.environ.get("IMAGE_GEN_BASE_URL", "")
    image_configured = bool(image_key)
    image_parts = [p for p in [
        image_provider,
        image_model,
        _host(image_base) if image_base else None,
    ] if p]
    checks.append(IntegrationHealth(
        key="image_gen", label="Image Generation",
        configured=image_configured,
        detail=" · ".join(image_parts) if image_configured else None,
        impact=None if image_configured else "Image generation tool will not be available to agents",
        level="optional",
    ))

    # ── Email ────────────────────────────────────────────────────────────
    smtp_ok = _smtp_configured()
    smtp_host = os.environ.get("SMTP_HOST", "")
    smtp_from = os.environ.get("SMTP_FROM", "") or os.environ.get("SMTP_USER", "")
    smtp_parts = [p for p in [smtp_host, smtp_from] if p]
    checks.append(IntegrationHealth(
        key="smtp", label="SMTP (Email)",
        configured=smtp_ok,
        detail=" · ".join(smtp_parts) if smtp_ok and smtp_parts else None,
        impact=None if smtp_ok else "Email code login, email verification, and forgot password unavailable",
        level="recommended",
    ))

    # ── OAuth ────────────────────────────────────────────────────────────
    from fim_one.web.oauth import get_configured_providers  # noqa: PLC0415
    oauth_providers = get_configured_providers()
    feishu_ok = "feishu" in oauth_providers
    feishu_app_id = os.environ.get("FEISHU_APP_ID", "")
    checks.append(IntegrationHealth(
        key="oauth_feishu", label="Feishu OAuth",
        configured=feishu_ok,
        detail=feishu_app_id if feishu_ok else None,
        impact=None if feishu_ok else "Feishu login button will not appear",
        level="optional",
    ))

    github_ok = "github" in oauth_providers
    github_client_id = os.environ.get("GITHUB_CLIENT_ID", "")
    checks.append(IntegrationHealth(
        key="oauth_github", label="GitHub OAuth",
        configured=github_ok,
        detail=github_client_id if github_ok else None,
        impact=None if github_ok else "GitHub login button will not appear",
        level="optional",
    ))

    google_ok = "google" in oauth_providers
    google_client_id = os.environ.get("GOOGLE_CLIENT_ID", "")
    checks.append(IntegrationHealth(
        key="oauth_google", label="Google OAuth",
        configured=google_ok,
        detail=google_client_id if google_ok else None,
        impact=None if google_ok else "Google login button will not appear",
        level="optional",
    ))

    discord_ok = "discord" in oauth_providers
    discord_client_id = os.environ.get("DISCORD_CLIENT_ID", "")
    checks.append(IntegrationHealth(
        key="oauth_discord", label="Discord OAuth",
        configured=discord_ok,
        detail=discord_client_id if discord_ok else None,
        impact=None if discord_ok else "Discord login button will not appear",
        level="optional",
    ))

    # ── Analytics ────────────────────────────────────────────────────────
    ga_id = os.environ.get("NEXT_PUBLIC_GA_MEASUREMENT_ID", "")
    checks.append(IntegrationHealth(
        key="analytics_ga4",
        label="Google Analytics (GA4)",
        configured=bool(ga_id),
        detail=ga_id if ga_id else None,
        impact=None if ga_id else "Set NEXT_PUBLIC_GA_MEASUREMENT_ID to enable Google Analytics tracking",
        level="optional",
    ))

    umami_url = os.environ.get("NEXT_PUBLIC_UMAMI_SCRIPT_URL", "")
    umami_id = os.environ.get("NEXT_PUBLIC_UMAMI_WEBSITE_ID", "")
    umami_configured = bool(umami_url and umami_id)
    checks.append(IntegrationHealth(
        key="analytics_umami",
        label="Umami Analytics",
        configured=umami_configured,
        detail=_host(umami_url) if umami_url else None,
        impact=None if umami_configured else "Set NEXT_PUBLIC_UMAMI_SCRIPT_URL and NEXT_PUBLIC_UMAMI_WEBSITE_ID to enable Umami tracking",
        level="optional",
    ))

    plausible_domain = os.environ.get("NEXT_PUBLIC_PLAUSIBLE_DOMAIN", "")
    checks.append(IntegrationHealth(
        key="analytics_plausible",
        label="Plausible Analytics",
        configured=bool(plausible_domain),
        detail=plausible_domain if plausible_domain else None,
        impact=None if plausible_domain else "Set NEXT_PUBLIC_PLAUSIBLE_DOMAIN to enable Plausible tracking",
        level="optional",
    ))

    return checks


# ---------------------------------------------------------------------------
# Feature 3 — Conversation moderation
# ---------------------------------------------------------------------------

_PROJECT_ROOT = Path(__file__).resolve().parents[3]
_uploads_base = Path(os.environ.get("UPLOADS_DIR", "uploads"))
_UPLOADS_BASE = _uploads_base if _uploads_base.is_absolute() else _PROJECT_ROOT / _uploads_base
_UPLOADS_CONVERSATIONS_DIR = _UPLOADS_BASE / "conversations"
_CONVERSATIONS_DIR = _PROJECT_ROOT.parent / "data" / "sandbox"


@router.get("/conversations", response_model=PaginatedResponse)
async def list_all_conversations(
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    user_id: str | None = Query(None),
    q: str | None = Query(None),
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse:
    """List all conversations with optional user/search filter. Requires admin privileges."""
    stmt = (
        select(Conversation, User)
        .join(User, User.id == Conversation.user_id)
    )
    if user_id:
        stmt = stmt.where(Conversation.user_id == user_id)
    if q:
        stmt = stmt.where(
            or_(
                Conversation.title.icontains(q, autoescape=True),
                User.username.icontains(q, autoescape=True),
                User.email.icontains(q, autoescape=True),
            )
        )

    count_stmt = select(func.count()).select_from(stmt.subquery())
    total = (await db.execute(count_stmt)).scalar_one()

    rows = (await db.execute(
        stmt.order_by(Conversation.created_at.desc())
        .offset((page - 1) * size)
        .limit(size)
    )).all()

    # Bulk message counts
    conv_ids = [row[0].id for row in rows]
    msg_counts: dict[str, int] = {}
    if conv_ids:
        msg_count_rows = await db.execute(
            select(Message.conversation_id, func.count())
            .where(Message.conversation_id.in_(conv_ids))
            .group_by(Message.conversation_id)
        )
        msg_counts = {row[0]: row[1] for row in msg_count_rows.all()}

    items = [
        AdminConversationInfo(
            id=conv.id,
            title=conv.title,
            mode=conv.mode,
            model_name=conv.model_name,
            total_tokens=conv.total_tokens,
            message_count=msg_counts.get(conv.id, 0),
            user_id=user.id,
            username=user.username or user.email,
            created_at=conv.created_at.isoformat() if conv.created_at else "",
        ).model_dump()
        for conv, user in rows
    ]
    return PaginatedResponse(
        items=items,
        total=total,
        page=page,
        size=size,
        pages=math.ceil(total / size) if total > 0 else 1,
    )


@router.get("/conversations/{conv_id}/messages", response_model=list[AdminMessageInfo])
async def admin_get_conversation_messages(
    conv_id: str,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> list[AdminMessageInfo]:
    """Fetch all messages of a conversation for admin inspection. Read-only."""
    # Verify conversation exists
    conv_result = await db.execute(
        select(Conversation).where(Conversation.id == conv_id)
    )
    conv = conv_result.scalar_one_or_none()
    if conv is None:
        raise AppError("conversation_not_found", status_code=404)

    # Fetch messages ordered by created_at ASC
    msg_result = await db.execute(
        select(Message)
        .where(Message.conversation_id == conv_id)
        .order_by(Message.created_at.asc())
    )
    messages = msg_result.scalars().all()

    # Audit log
    await write_audit(
        db, current_user, "conversation.viewed",
        target_type="conversation", target_id=conv_id,
        target_label=conv.title or None,
    )

    return [
        AdminMessageInfo(
            id=msg.id,
            role=msg.role,
            content=msg.content,
            created_at=msg.created_at.isoformat() if msg.created_at else "",
        )
        for msg in messages
    ]


@router.delete("/conversations/{conv_id}", status_code=204)
async def admin_delete_conversation(
    conv_id: str,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> None:
    """Delete any conversation by ID. Requires admin privileges."""
    result = await db.execute(
        select(Conversation).options(selectinload(Conversation.messages)).where(Conversation.id == conv_id)
    )
    conv = result.scalar_one_or_none()
    if conv is None:
        raise AppError("conversation_not_found", status_code=404)

    await db.execute(
        sa_delete(ConversationEvent).where(ConversationEvent.conversation_id == conv_id)
    )
    from fim_one.db.models import ChatTurnRun
    from fim_one.web.services import chat_turns

    await db.execute(sa_delete(ChatTurnRun).where(ChatTurnRun.conversation_id == conv_id))
    await db.delete(conv)
    await db.commit()
    chat_turns.stop_local_turns_of([conv_id])

    # Clean up file system
    sandbox_dir = _CONVERSATIONS_DIR / conv_id
    if sandbox_dir.exists():
        shutil.rmtree(sandbox_dir, ignore_errors=True)
    uploads_dir = _UPLOADS_CONVERSATIONS_DIR / conv_id
    if uploads_dir.exists():
        shutil.rmtree(uploads_dir, ignore_errors=True)

    await write_audit(
        db, current_user, "conversation.delete",
        target_type="conversation", target_id=conv_id,
    )


# ---------------------------------------------------------------------------
# Feature 4 — Invite codes
# ---------------------------------------------------------------------------


@router.get("/invite-codes", response_model=list[InviteCodeInfo])
async def list_invite_codes(
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> list[InviteCodeInfo]:
    """List all invite codes. Requires admin privileges."""
    result = await db.execute(select(InviteCode).order_by(InviteCode.created_at.desc()))
    codes = result.scalars().all()
    return [
        InviteCodeInfo(
            id=c.id, code=c.code, note=c.note,
            max_uses=c.max_uses, use_count=c.use_count,
            expires_at=c.expires_at.isoformat() if c.expires_at else None,
            is_active=c.is_active,
            created_at=c.created_at.isoformat() if c.created_at else "",
        )
        for c in codes
    ]


@router.post("/invite-codes", response_model=InviteCodeInfo, status_code=201)
async def create_invite_code(
    body: CreateInviteCodeRequest,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> InviteCodeInfo:
    """Create a new invite code. Requires admin privileges."""
    code_str = "".join(
        secrets.choice(string.ascii_uppercase + string.digits) for _ in range(8)
    )
    code = InviteCode(
        code=code_str,
        created_by_id=current_user.id,
        note=body.note,
        max_uses=body.max_uses,
        expires_at=body.expires_at,
    )
    db.add(code)
    await db.flush()
    await stage_audit(
        db, current_user, "invite_code.create",
        target_type="invite_code", target_id=code.id,
        # Enough to tell which code it was; the code itself admits whoever holds it.
        detail=f"code={redact_hint(code_str)}",
    )
    await db.commit()
    await db.refresh(code)
    return InviteCodeInfo(
        id=code.id, code=code.code, note=code.note,
        max_uses=code.max_uses, use_count=code.use_count,
        expires_at=code.expires_at.isoformat() if code.expires_at else None,
        is_active=code.is_active,
        created_at=code.created_at.isoformat() if code.created_at else "",
    )


@router.delete("/invite-codes/{code_id}", status_code=204)
async def revoke_invite_code(
    code_id: str,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> None:
    """Revoke (deactivate) an invite code. Requires admin privileges."""
    result = await db.execute(select(InviteCode).where(InviteCode.id == code_id))
    code = result.scalar_one_or_none()
    if code is None:
        raise AppError("invite_code_not_found", status_code=404)
    code.is_active = False
    await db.flush()
    await stage_audit(
        db, current_user, "invite_code.revoke",
        target_type="invite_code", target_id=code_id,
        detail=f"code_id={code_id}, code={redact_hint(code.code)}",
    )
    await db.commit()


# ---------------------------------------------------------------------------
# Feature 5 — Storage management
# ---------------------------------------------------------------------------


@router.get("/storage", response_model=StorageStatsResponse)
async def get_storage_stats(
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> StorageStatsResponse:
    """Return per-user file storage statistics. Requires admin privileges."""
    import os as _os

    uploads_dir = Path("uploads")
    user_stats: dict[str, dict[str, Any]] = {}

    if uploads_dir.exists():
        for item in uploads_dir.iterdir():
            if item.is_dir() and item.name.startswith("user_"):
                uid = item.name[5:]  # strip "user_"
                total_bytes = 0
                file_count = 0
                for dirpath, _, filenames in _os.walk(item):
                    for fn in filenames:
                        fp = Path(dirpath) / fn
                        try:
                            total_bytes += fp.stat().st_size
                            file_count += 1
                        except OSError:
                            pass
                user_stats[uid] = {"file_count": file_count, "total_bytes": total_bytes}

    # Resolve usernames (with email fallback)
    if user_stats:
        user_rows = await db.execute(
            select(User.id, User.username, User.email).where(User.id.in_(list(user_stats.keys())))
        )
        username_map = {row[0]: (row[1] or row[2]) for row in user_rows.all()}
    else:
        username_map = {}

    users = [
        UserStorageStat(
            user_id=uid,
            username=username_map.get(uid, "unknown"),
            file_count=stats["file_count"],
            total_bytes=stats["total_bytes"],
        )
        for uid, stats in sorted(user_stats.items(), key=lambda x: -x[1]["total_bytes"])
    ]
    total_bytes = sum(s.total_bytes for s in users)
    return StorageStatsResponse(total_bytes=total_bytes, users=users)


@router.delete("/storage/user/{user_id}", status_code=204)
async def clear_user_storage(
    user_id: str,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> None:
    """Delete all uploaded files for a user. Requires admin privileges."""
    user_dir = Path("uploads") / f"user_{user_id}"
    if user_dir.exists():
        shutil.rmtree(user_dir)
    await write_audit(
        db, current_user, "storage.clear_user",
        target_type="user", target_id=user_id,
    )


@router.delete("/storage/orphaned", status_code=204)
async def clean_orphaned_storage(
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> None:
    """Remove conversation upload directories for deleted conversations. Requires admin privileges."""
    conv_uploads = _UPLOADS_CONVERSATIONS_DIR
    if not conv_uploads.exists():
        return

    result = await db.execute(select(Conversation.id))
    existing_ids = {row[0] for row in result.fetchall()}

    deleted_count = 0
    for item in conv_uploads.iterdir():
        if item.is_dir() and item.name not in existing_ids:
            shutil.rmtree(item)
            deleted_count += 1

    await write_audit(
        db, current_user, "storage.cleanup_orphaned",
        detail=f"deleted {deleted_count} orphaned dirs",
    )


@router.get("/storage/user/{user_id}/files")
async def list_user_files(
    user_id: str,
    page: int = Query(1, ge=1),  # noqa: B008
    size: int = Query(50, ge=1, le=200),  # noqa: B008
    current_user: User = Depends(get_current_admin),  # noqa: B008
) -> PaginatedFiles:
    """List files uploaded by a specific user (paginated)."""
    index = _load_index(user_id)
    all_items = [
        AdminFileItem(
            file_id=fid,
            filename=str(meta["filename"]),
            size=int(str(meta["size"])),
            mime_type=str(meta.get("mime_type", "application/octet-stream")),
            stored_name=str(meta["stored_name"]),
        )
        for fid, meta in index.items()
    ]
    total = len(all_items)
    pages = math.ceil(total / size) if total else 0
    start = (page - 1) * size
    return PaginatedFiles(
        items=all_items[start : start + size],
        total=total,
        page=page,
        size=size,
        pages=pages,
    )


@router.get("/storage/user/{user_id}/files/{file_id}")
async def download_user_file(
    user_id: str,
    file_id: str,
    current_user: User = Depends(get_current_admin),  # noqa: B008
) -> FileResponse:
    """Download a specific file uploaded by a user."""
    index = _load_index(user_id)
    meta = index.get(file_id)
    if meta is None:
        raise AppError("file_not_found", status_code=404)
    file_path = _user_dir(user_id) / str(meta["stored_name"])
    if not file_path.exists():
        raise AppError("file_not_found", status_code=404)
    return FileResponse(
        path=str(file_path),
        filename=str(meta["filename"]),
        media_type="application/octet-stream",
    )



# Admin Model Management
# ---------------------------------------------------------------------------


class AdminModelCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    provider: str = ""
    model_name: str = Field(min_length=1, max_length=100)
    base_url: str | None = None
    api_key: str | None = None
    category: str = "llm"
    temperature: float | None = None
    max_output_tokens: int | None = None
    context_size: int | None = None
    role: str | None = None
    is_active: bool = True
    json_mode_enabled: bool = True
    supports_vision: bool = False


class AdminModelUpdate(BaseModel):
    name: str | None = None
    provider: str | None = None
    model_name: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    category: str | None = None
    temperature: float | None = None
    max_output_tokens: int | None = None
    context_size: int | None = None
    role: str | None = None
    is_active: bool | None = None
    json_mode_enabled: bool | None = None
    supports_vision: bool | None = None


class AdminToggleActiveModelRequest(BaseModel):
    is_active: bool


class AdminSetModelRoleRequest(BaseModel):
    role: str | None = None


class EnvFallbackInfo(BaseModel):
    llm_model: str
    llm_base_url: str
    llm_temperature: float
    llm_context_size: int
    llm_max_output_tokens: int
    fast_llm_model: str
    fast_llm_context_size: int
    fast_llm_max_output_tokens: int
    has_api_key: bool


class AdminModelsListResponse(BaseModel):
    models: list[ModelConfigResponse]
    env_fallback: EnvFallbackInfo


def _model_config_to_response(cfg: ModelConfig) -> ModelConfigResponse:
    """Convert a ModelConfig ORM object to a response schema."""
    return ModelConfigResponse(
        id=cfg.id,
        name=cfg.name,
        provider=cfg.provider,
        model_name=cfg.model_name,
        base_url=cfg.base_url,
        category=cfg.category,
        temperature=cfg.temperature,
        max_output_tokens=getattr(cfg, "max_output_tokens", None),
        context_size=getattr(cfg, "context_size", None),
        role=getattr(cfg, "role", None),
        is_default=cfg.is_default,
        is_active=cfg.is_active,
        json_mode_enabled=getattr(cfg, "json_mode_enabled", True),
        supports_vision=getattr(cfg, "supports_vision", False),
        created_at=cfg.created_at.isoformat() if cfg.created_at else "",
        updated_at=cfg.updated_at.isoformat() if cfg.updated_at else None,
    )


def _build_env_fallback() -> EnvFallbackInfo:
    """Build environment variable fallback information."""
    llm_model = os.getenv("LLM_MODEL", "gpt-4o")
    llm_context_size = int(os.getenv("LLM_CONTEXT_SIZE", "128000"))
    llm_max_output_tokens = int(os.getenv("LLM_MAX_OUTPUT_TOKENS", "64000"))
    return EnvFallbackInfo(
        llm_model=llm_model,
        llm_base_url=os.getenv("LLM_BASE_URL", "https://api.openai.com/v1"),
        llm_temperature=float(os.getenv("LLM_TEMPERATURE", "0.7")),
        llm_context_size=llm_context_size,
        llm_max_output_tokens=llm_max_output_tokens,
        fast_llm_model=os.getenv("FAST_LLM_MODEL") or llm_model,
        fast_llm_context_size=int(
            os.getenv("FAST_LLM_CONTEXT_SIZE") or str(llm_context_size)
        ),
        fast_llm_max_output_tokens=int(
            os.getenv("FAST_LLM_MAX_OUTPUT_TOKENS") or str(llm_max_output_tokens)
        ),
        has_api_key=bool(os.getenv("LLM_API_KEY")),
    )


async def _admin_unset_role(
    db: AsyncSession,
    role: str,
    exclude_id: str | None = None,
) -> None:
    """Ensure only one system-level config holds a given role."""
    stmt = select(ModelConfig).where(
        ModelConfig.role == role,
        ModelConfig.user_id.is_(None),
    )
    if exclude_id:
        stmt = stmt.where(ModelConfig.id != exclude_id)
    result = await db.execute(stmt)
    for cfg in result.scalars().all():
        cfg.role = None


@router.get("/models", response_model=AdminModelsListResponse)
async def admin_list_models(
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> AdminModelsListResponse:
    """List all system-level model configurations with ENV fallback info."""
    from sqlalchemy import case

    # Order: general first, fast second, then by created_at
    role_order = case(
        (ModelConfig.role == "general", 0),
        (ModelConfig.role == "fast", 1),
        else_=2,
    )
    result = await db.execute(
        select(ModelConfig)
        .where(ModelConfig.user_id.is_(None))
        .order_by(role_order, ModelConfig.created_at.asc())
    )
    configs = result.scalars().all()
    return AdminModelsListResponse(
        models=[_model_config_to_response(c) for c in configs],
        env_fallback=_build_env_fallback(),
    )


@router.post("/models", response_model=ModelConfigResponse, status_code=201)
async def admin_create_model(
    body: AdminModelCreate,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ModelConfigResponse:
    """Create a system-level model configuration."""
    if body.role in ("general", "fast"):
        await _admin_unset_role(db, body.role)

    cfg = ModelConfig(
        user_id=None,
        name=body.name,
        provider=body.provider,
        model_name=body.model_name,
        base_url=body.base_url,
        api_key=body.api_key,
        category=body.category,
        temperature=body.temperature,
        max_output_tokens=body.max_output_tokens,
        context_size=body.context_size,
        role=body.role,
        is_active=body.is_active,
        json_mode_enabled=body.json_mode_enabled,
        supports_vision=body.supports_vision,
    )
    db.add(cfg)
    await db.commit()
    await db.refresh(cfg)
    await write_audit(
        db,
        current_user,
        "model.create",
        target_type="model",
        target_id=cfg.id,
        target_label=cfg.name,
        detail=f"provider={cfg.provider}, model={cfg.model_name}, role={cfg.role}",
    )
    return _model_config_to_response(cfg)


@router.put("/models/{model_id}", response_model=ModelConfigResponse)
async def admin_update_model(
    model_id: str,
    body: AdminModelUpdate,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ModelConfigResponse:
    """Update a system-level model configuration."""
    result = await db.execute(
        select(ModelConfig).where(
            ModelConfig.id == model_id,
            ModelConfig.user_id.is_(None),
        )
    )
    cfg = result.scalar_one_or_none()
    if cfg is None:
        raise AppError("admin_model_not_found", status_code=404)

    update_data = body.model_dump(exclude_unset=True)

    new_role = update_data.get("role")
    if new_role in ("general", "fast"):
        await _admin_unset_role(db, new_role, exclude_id=cfg.id)

    for field, value in update_data.items():
        setattr(cfg, field, value)

    await db.commit()
    await db.refresh(cfg)
    await write_audit(
        db,
        current_user,
        "model.update",
        target_type="model",
        target_id=cfg.id,
        target_label=cfg.name,
    )
    return _model_config_to_response(cfg)


@router.delete("/models/{model_id}", status_code=204)
async def admin_delete_model(
    model_id: str,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> None:
    """Delete a system-level model configuration."""
    result = await db.execute(
        select(ModelConfig).where(
            ModelConfig.id == model_id,
            ModelConfig.user_id.is_(None),
        )
    )
    cfg = result.scalar_one_or_none()
    if cfg is None:
        raise AppError("admin_model_not_found", status_code=404)

    name = cfg.name
    # Organizations' department limits on the model go with it.
    from fim_one.core.assembly.org_units import MODEL_CONFIG
    from fim_one.db.models.organization import OrgUnitGrant

    await db.execute(
        sa_delete(OrgUnitGrant).where(
            OrgUnitGrant.subject_type == MODEL_CONFIG, OrgUnitGrant.subject_id == model_id
        )
    )
    await db.delete(cfg)
    await db.commit()
    await write_audit(
        db,
        current_user,
        "model.delete",
        target_type="model",
        target_id=model_id,
        target_label=name,
    )


@router.patch("/models/{model_id}/active")
async def admin_toggle_model_active(
    model_id: str,
    body: AdminToggleActiveModelRequest,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> dict[str, Any]:
    """Toggle the active status of a system-level model configuration."""
    result = await db.execute(
        select(ModelConfig).where(
            ModelConfig.id == model_id,
            ModelConfig.user_id.is_(None),
        )
    )
    cfg = result.scalar_one_or_none()
    if cfg is None:
        raise AppError("admin_model_not_found", status_code=404)

    cfg.is_active = body.is_active
    await db.commit()
    action = "model.enable" if body.is_active else "model.disable"
    await write_audit(
        db,
        current_user,
        action,
        target_type="model",
        target_id=model_id,
        target_label=cfg.name,
    )
    return {"ok": True}


@router.patch("/models/{model_id}/role")
async def admin_set_model_role(
    model_id: str,
    body: AdminSetModelRoleRequest,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> dict[str, Any]:
    """Set or clear the role for a system-level model configuration."""
    result = await db.execute(
        select(ModelConfig).where(
            ModelConfig.id == model_id,
            ModelConfig.user_id.is_(None),
        )
    )
    cfg = result.scalar_one_or_none()
    if cfg is None:
        raise AppError("admin_model_not_found", status_code=404)

    if body.role and body.role not in ("general", "fast"):
        raise AppError("invalid_model_role", status_code=400)

    if body.role:
        await _admin_unset_role(db, body.role, exclude_id=cfg.id)

    cfg.role = body.role
    await db.commit()
    await write_audit(
        db,
        current_user,
        "model.set_role",
        target_type="model",
        target_id=model_id,
        target_label=cfg.name,
        detail=f"role={body.role}",
    )
    return {"ok": True}


# ---------------------------------------------------------------------------
# Review Log
# ---------------------------------------------------------------------------


class ReviewLogItem(BaseModel):
    id: str
    created_at: str
    org_id: str
    org_name: str | None = None
    resource_type: str
    resource_id: str
    resource_name: str | None = None
    action: str
    actor_id: str | None = None
    actor_name: str | None = None


class ReviewLogPage(BaseModel):
    items: list[ReviewLogItem]
    total: int
    limit: int
    offset: int


@router.get("/review-log", response_model=ReviewLogPage)
async def list_review_log(
    org_id: str | None = Query(None),
    resource_type: str | None = Query(None),
    action: str | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    _admin: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ReviewLogPage:
    """List review log entries with optional filters. Admin only."""
    base = select(ReviewLog)
    count_base = select(func.count()).select_from(ReviewLog)

    if org_id:
        base = base.where(ReviewLog.org_id == org_id)
        count_base = count_base.where(ReviewLog.org_id == org_id)
    if resource_type:
        base = base.where(ReviewLog.resource_type == resource_type)
        count_base = count_base.where(ReviewLog.resource_type == resource_type)
    if action:
        base = base.where(ReviewLog.action == action)
        count_base = count_base.where(ReviewLog.action == action)

    total_result = await db.execute(count_base)
    total = total_result.scalar_one()

    result = await db.execute(
        base.order_by(ReviewLog.created_at.desc()).offset(offset).limit(limit)
    )
    logs = result.scalars().all()

    # Collect org IDs to fetch org names in one query
    org_ids = list({log.org_id for log in logs})
    org_map: dict[str, str] = {}
    if org_ids:
        org_result = await db.execute(
            select(Organization.id, Organization.name).where(Organization.id.in_(org_ids))
        )
        org_map = {row.id: row.name for row in org_result.all()}

    items = [
        ReviewLogItem(
            id=log.id,
            created_at=log.created_at.isoformat() if log.created_at else "",
            org_id=log.org_id,
            org_name=org_map.get(log.org_id),
            resource_type=log.resource_type,
            resource_id=log.resource_id,
            resource_name=log.resource_name,
            action=log.action,
            actor_id=log.actor_id,
            actor_name=log.actor_username,
        )
        for log in logs
    ]

    return ReviewLogPage(items=items, total=total, limit=limit, offset=offset)


# ---------------------------------------------------------------------------
# Model Providers / Models / Groups (three-tier model management)
# ---------------------------------------------------------------------------


from fim_one.db.models.model_provider import (
    ModelGroup,
    ModelProvider,
    ModelProviderModel,
)
from fim_one.web.schemas.model_provider import (
    ActiveConfigResponse,
    EffectiveModelInfo,
    EnvFallbackInfoV2,
    GroupCreate,
    GroupExportData,
    GroupListResponse,
    GroupModelRef,
    GroupResponse,
    GroupUpdate,
    ModelConfigExportEnvelope,
    ModelConfigExportResponse,
    ModelConfigImportRequest,
    ModelConfigImportSummary,
    ModelExportData,
    ModelSlotInfo,
    ProviderCreate,
    ProviderExportData,
    ProviderListResponse,
    ProviderModelBatchDeleteRequest,
    ProviderModelBatchDeleteResponse,
    ProviderModelCreate,
    ProviderModelFullResponse,
    ProviderModelResponse,
    ProviderModelUpdate,
    ProviderResponse,
    ProviderUpdate,
)


# -- Helpers ------------------------------------------------------------------


def _provider_model_to_response(m: ModelProviderModel) -> ProviderModelResponse:
    return ProviderModelResponse(
        id=m.id,
        name=m.name,
        model_name=m.model_name,
        temperature=m.temperature,
        max_output_tokens=m.max_output_tokens,
        context_size=m.context_size,
        json_mode_enabled=m.json_mode_enabled,
        tool_choice_enabled=m.tool_choice_enabled,
        supports_vision=getattr(m, "supports_vision", False),
        is_active=m.is_active,
        created_at=m.created_at.isoformat() if m.created_at else "",
        updated_at=m.updated_at.isoformat() if m.updated_at else None,
    )


def _provider_to_response(p: ModelProvider) -> ProviderResponse:
    return ProviderResponse(
        id=p.id,
        name=p.name,
        base_url=p.base_url,
        has_api_key=bool(p.api_key),
        is_active=p.is_active,
        models=[_provider_model_to_response(m) for m in (p.models or [])],
        created_at=p.created_at.isoformat() if p.created_at else "",
        updated_at=p.updated_at.isoformat() if p.updated_at else None,
    )


def _model_slot_info(
    model: ModelProviderModel | None,
) -> ModelSlotInfo | None:
    """Build a ModelSlotInfo from an ORM model instance."""
    if model is None:
        return None
    provider = model.provider
    return ModelSlotInfo(
        id=model.id,
        name=model.name,
        model_name=model.model_name,
        provider_name=provider.name if provider else "Unknown",
        is_available=model.is_active and (provider.is_active if provider else False),
    )


def _group_to_response(g: ModelGroup) -> GroupResponse:
    return GroupResponse(
        id=g.id,
        name=g.name,
        description=g.description,
        general_model_id=g.general_model_id,
        fast_model_id=g.fast_model_id,
        reasoning_model_id=g.reasoning_model_id,
        general_model=_model_slot_info(g.general_model),
        fast_model=_model_slot_info(g.fast_model),
        reasoning_model=_model_slot_info(g.reasoning_model),
        is_active=g.is_active,
        created_at=g.created_at.isoformat() if g.created_at else "",
        updated_at=g.updated_at.isoformat() if g.updated_at else None,
    )


def _build_env_fallback_v2() -> EnvFallbackInfoV2:
    """Build extended environment variable fallback information."""
    llm_model = os.getenv("LLM_MODEL", "gpt-4o")
    llm_base_url = os.getenv("LLM_BASE_URL", "https://api.openai.com/v1")
    fast_llm_model = os.getenv("FAST_LLM_MODEL") or llm_model
    fast_llm_base_url = os.getenv("FAST_LLM_BASE_URL") or llm_base_url
    reasoning_model = os.getenv("REASONING_LLM_MODEL") or llm_model
    reasoning_base_url = os.getenv("REASONING_LLM_BASE_URL") or llm_base_url
    return EnvFallbackInfoV2(
        llm_model=llm_model,
        llm_base_url=llm_base_url,
        fast_llm_model=fast_llm_model,
        fast_llm_base_url=fast_llm_base_url,
        reasoning_llm_model=reasoning_model,
        reasoning_llm_base_url=reasoning_base_url,
        has_api_key=bool(os.getenv("LLM_API_KEY")),
        has_fast_api_key=bool(os.getenv("FAST_LLM_API_KEY") or os.getenv("LLM_API_KEY")),
        has_reasoning_api_key=bool(os.getenv("REASONING_LLM_API_KEY") or os.getenv("LLM_API_KEY")),
    )


# -- Provider endpoints -------------------------------------------------------


@router.get("/model-providers", response_model=ProviderListResponse)
async def admin_list_providers(
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ProviderListResponse:
    """List all model providers with their models."""
    result = await db.execute(
        select(ModelProvider).order_by(ModelProvider.created_at.asc())
    )
    providers = result.scalars().unique().all()
    return ProviderListResponse(
        providers=[_provider_to_response(p) for p in providers],
        total=len(providers),
    )


@router.post("/model-providers", response_model=ProviderResponse, status_code=201)
async def admin_create_provider(
    body: ProviderCreate,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ProviderResponse:
    """Create a new model provider."""
    existing = await db.execute(
        select(ModelProvider).where(ModelProvider.name == body.name)
    )
    if existing.scalar_one_or_none() is not None:
        raise AppError("model_provider_name_taken", status_code=409)

    provider = ModelProvider(
        name=body.name,
        base_url=body.base_url,
        api_key=body.api_key,
        is_active=body.is_active,
    )
    db.add(provider)
    await db.commit()
    await db.refresh(provider)
    _invalidate_model_group_cache()
    await write_audit(
        db,
        current_user,
        "model_provider.create",
        target_type="model_provider",
        target_id=provider.id,
        target_label=provider.name,
    )
    return _provider_to_response(provider)


@router.put("/model-providers/{provider_id}", response_model=ProviderResponse)
async def admin_update_provider(
    provider_id: str,
    body: ProviderUpdate,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ProviderResponse:
    """Update a model provider. api_key only updates if provided (not empty)."""
    result = await db.execute(
        select(ModelProvider).where(ModelProvider.id == provider_id)
    )
    provider = result.scalar_one_or_none()
    if provider is None:
        raise AppError("model_provider_not_found", status_code=404)

    update_data = body.model_dump(exclude_unset=True)

    # Reject a rename that collides with another provider's name
    if "name" in update_data and update_data["name"] != provider.name:
        clash = await db.execute(
            select(ModelProvider).where(
                ModelProvider.name == update_data["name"],
                ModelProvider.id != provider_id,
            )
        )
        if clash.scalar_one_or_none() is not None:
            raise AppError("model_provider_name_taken", status_code=409)

    # Only update api_key if explicitly provided and non-empty
    if "api_key" in update_data and not update_data["api_key"]:
        del update_data["api_key"]

    for field, value in update_data.items():
        setattr(provider, field, value)

    await db.commit()
    await db.refresh(provider)
    _invalidate_model_group_cache()
    await write_audit(
        db,
        current_user,
        "model_provider.update",
        target_type="model_provider",
        target_id=provider.id,
        target_label=provider.name,
    )
    return _provider_to_response(provider)


@router.delete("/model-providers/{provider_id}", status_code=204)
async def admin_delete_provider(
    provider_id: str,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> None:
    """Delete a provider and cascade-delete all its models.

    Groups referencing deleted models will have those slots set to NULL.
    """
    result = await db.execute(
        select(ModelProvider).where(ModelProvider.id == provider_id)
    )
    provider = result.scalar_one_or_none()
    if provider is None:
        raise AppError("model_provider_not_found", status_code=404)

    name = provider.name
    await db.delete(provider)
    await db.commit()
    _invalidate_model_group_cache()
    await write_audit(
        db,
        current_user,
        "model_provider.delete",
        target_type="model_provider",
        target_id=provider_id,
        target_label=name,
    )


# -- Provider Model endpoints -------------------------------------------------


@router.post(
    "/model-providers/{provider_id}/models",
    response_model=ProviderModelFullResponse,
    status_code=201,
)
async def admin_create_provider_model(
    provider_id: str,
    body: ProviderModelCreate,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ProviderModelFullResponse:
    """Create a model under an existing provider."""
    result = await db.execute(
        select(ModelProvider).where(ModelProvider.id == provider_id)
    )
    provider = result.scalar_one_or_none()
    if provider is None:
        raise AppError("model_provider_not_found", status_code=404)

    dup = await db.execute(
        select(ModelProviderModel).where(
            ModelProviderModel.provider_id == provider_id,
            ModelProviderModel.model_name == body.model_name,
        )
    )
    if dup.scalar_one_or_none() is not None:
        raise AppError("model_name_taken", status_code=409)

    model = ModelProviderModel(
        provider_id=provider_id,
        name=body.name,
        model_name=body.model_name,
        temperature=body.temperature,
        max_output_tokens=body.max_output_tokens,
        context_size=body.context_size,
        json_mode_enabled=body.json_mode_enabled,
        tool_choice_enabled=body.tool_choice_enabled,
        supports_vision=getattr(body, "supports_vision", False),
    )
    db.add(model)
    await db.commit()
    await db.refresh(model)
    _invalidate_model_group_cache()
    await write_audit(
        db,
        current_user,
        "model_provider_model.create",
        target_type="model_provider_model",
        target_id=model.id,
        target_label=f"{provider.name}/{model.name}",
        detail=f"model_name={model.model_name}",
    )
    return ProviderModelFullResponse(
        id=model.id,
        provider_id=provider_id,
        provider_name=provider.name,
        name=model.name,
        model_name=model.model_name,
        temperature=model.temperature,
        max_output_tokens=model.max_output_tokens,
        context_size=model.context_size,
        json_mode_enabled=model.json_mode_enabled,
        tool_choice_enabled=model.tool_choice_enabled,
        supports_vision=getattr(model, "supports_vision", False),
        is_active=model.is_active,
        created_at=model.created_at.isoformat() if model.created_at else "",
        updated_at=model.updated_at.isoformat() if model.updated_at else None,
    )


@router.put(
    "/model-provider-models/{model_id}",
    response_model=ProviderModelFullResponse,
)
async def admin_update_provider_model(
    model_id: str,
    body: ProviderModelUpdate,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ProviderModelFullResponse:
    """Update a provider model."""
    result = await db.execute(
        select(ModelProviderModel).where(ModelProviderModel.id == model_id)
    )
    model = result.scalar_one_or_none()
    if model is None:
        raise AppError("model_provider_model_not_found", status_code=404)

    update_data = body.model_dump(exclude_unset=True)

    # Reject a rename that collides with another model under the same provider
    if "model_name" in update_data and update_data["model_name"] != model.model_name:
        clash = await db.execute(
            select(ModelProviderModel).where(
                ModelProviderModel.provider_id == model.provider_id,
                ModelProviderModel.model_name == update_data["model_name"],
                ModelProviderModel.id != model.id,
            )
        )
        if clash.scalar_one_or_none() is not None:
            raise AppError("model_name_taken", status_code=409)

    for field, value in update_data.items():
        setattr(model, field, value)

    await db.commit()
    await db.refresh(model)
    _invalidate_model_group_cache()
    # Ensure provider is loaded
    provider = model.provider
    await write_audit(
        db,
        current_user,
        "model_provider_model.update",
        target_type="model_provider_model",
        target_id=model.id,
        target_label=f"{provider.name}/{model.name}" if provider else model.name,
    )
    return ProviderModelFullResponse(
        id=model.id,
        provider_id=model.provider_id,
        provider_name=provider.name if provider else "",
        name=model.name,
        model_name=model.model_name,
        temperature=model.temperature,
        max_output_tokens=model.max_output_tokens,
        context_size=model.context_size,
        json_mode_enabled=model.json_mode_enabled,
        tool_choice_enabled=model.tool_choice_enabled,
        supports_vision=getattr(model, "supports_vision", False),
        is_active=model.is_active,
        created_at=model.created_at.isoformat() if model.created_at else "",
        updated_at=model.updated_at.isoformat() if model.updated_at else None,
    )


@router.delete("/model-provider-models/{model_id}", status_code=204)
async def admin_delete_provider_model(
    model_id: str,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> None:
    """Delete a provider model. Groups referencing it get NULL for that slot."""
    result = await db.execute(
        select(ModelProviderModel).where(ModelProviderModel.id == model_id)
    )
    model = result.scalar_one_or_none()
    if model is None:
        raise AppError("model_provider_model_not_found", status_code=404)

    label = f"{model.provider.name}/{model.name}" if model.provider else model.name
    await db.delete(model)
    await db.commit()
    _invalidate_model_group_cache()
    await write_audit(
        db,
        current_user,
        "model_provider_model.delete",
        target_type="model_provider_model",
        target_id=model_id,
        target_label=label,
    )


@router.post(
    "/model-provider-models/batch-delete",
    response_model=ProviderModelBatchDeleteResponse,
)
async def admin_batch_delete_provider_models(
    body: ProviderModelBatchDeleteRequest,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ProviderModelBatchDeleteResponse:
    """Delete several provider models at once.

    Groups referencing a deleted model get NULL for that slot, same as the
    single-model delete.
    """
    result = await db.execute(
        select(ModelProviderModel).where(ModelProviderModel.id.in_(body.ids))
    )
    models = list(result.scalars().all())
    not_found = sorted(set(body.ids) - {m.id for m in models})

    labels = [
        f"{m.provider.name}/{m.name}" if m.provider else m.name for m in models
    ]
    for model in models:
        await db.delete(model)
    await db.commit()

    if models:
        _invalidate_model_group_cache()
        await write_audit(
            db,
            current_user,
            "model_provider_model.batch_delete",
            target_type="model_provider_model",
            detail=f"Deleted {len(models)} model(s): {', '.join(labels[:10])}",
        )

    return ProviderModelBatchDeleteResponse(
        deleted=len(models), not_found=not_found
    )


# -- Model Group endpoints ----------------------------------------------------


@router.get("/model-groups", response_model=GroupListResponse)
async def admin_list_model_groups(
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> GroupListResponse:
    """List all model groups with resolved model info."""
    result = await db.execute(
        select(ModelGroup).order_by(ModelGroup.created_at.asc())
    )
    groups = result.scalars().unique().all()

    active_group_id: str | None = None
    for g in groups:
        if g.is_active:
            active_group_id = g.id
            break

    return GroupListResponse(
        groups=[_group_to_response(g) for g in groups],
        env_fallback=_build_env_fallback_v2(),
        active_group_id=active_group_id,
    )


@router.post("/model-groups", response_model=GroupResponse, status_code=201)
async def admin_create_model_group(
    body: GroupCreate,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> GroupResponse:
    """Create a new model group."""
    group = ModelGroup(
        name=body.name,
        description=body.description,
        general_model_id=body.general_model_id,
        fast_model_id=body.fast_model_id,
        reasoning_model_id=body.reasoning_model_id,
        is_active=False,
    )
    db.add(group)
    await db.commit()
    await db.refresh(group)
    _invalidate_model_group_cache()
    await write_audit(
        db,
        current_user,
        "model_group.create",
        target_type="model_group",
        target_id=group.id,
        target_label=group.name,
    )
    return _group_to_response(group)


@router.put("/model-groups/{group_id}", response_model=GroupResponse)
async def admin_update_model_group(
    group_id: str,
    body: GroupUpdate,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> GroupResponse:
    """Update a model group."""
    result = await db.execute(
        select(ModelGroup).where(ModelGroup.id == group_id)
    )
    group = result.scalar_one_or_none()
    if group is None:
        raise AppError("model_group_not_found", status_code=404)

    update_data = body.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        setattr(group, field, value)

    await db.commit()
    await db.refresh(group)
    _invalidate_model_group_cache()
    await write_audit(
        db,
        current_user,
        "model_group.update",
        target_type="model_group",
        target_id=group.id,
        target_label=group.name,
    )
    return _group_to_response(group)


@router.delete("/model-groups/{group_id}", status_code=204)
async def admin_delete_model_group(
    group_id: str,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> None:
    """Delete a model group."""
    result = await db.execute(
        select(ModelGroup).where(ModelGroup.id == group_id)
    )
    group = result.scalar_one_or_none()
    if group is None:
        raise AppError("model_group_not_found", status_code=404)

    was_active = group.is_active
    name = group.name
    await db.delete(group)
    await db.commit()

    # If the deleted group was active, invalidate the registry cache
    if was_active:
        _invalidate_model_group_cache()

    await write_audit(
        db,
        current_user,
        "model_group.delete",
        target_type="model_group",
        target_id=group_id,
        target_label=name,
    )


@router.patch("/model-groups/{group_id}/activate")
async def admin_activate_model_group(
    group_id: str,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> dict[str, Any]:
    """Activate a model group. Deactivates all other groups."""
    result = await db.execute(
        select(ModelGroup).where(ModelGroup.id == group_id)
    )
    group = result.scalar_one_or_none()
    if group is None:
        raise AppError("model_group_not_found", status_code=404)

    # Deactivate all groups first
    all_result = await db.execute(
        select(ModelGroup).where(ModelGroup.is_active == True)  # noqa: E712
    )
    for g in all_result.scalars().all():
        g.is_active = False

    # Activate the target group
    group.is_active = True
    await db.commit()

    _invalidate_model_group_cache()

    await write_audit(
        db,
        current_user,
        "model_group.activate",
        target_type="model_group",
        target_id=group.id,
        target_label=group.name,
    )
    return {"success": True}


@router.post("/model-groups/deactivate")
async def admin_deactivate_all_groups(
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> dict[str, Any]:
    """Deactivate all model groups (revert to ENV defaults)."""
    result = await db.execute(
        select(ModelGroup).where(ModelGroup.is_active == True)  # noqa: E712
    )
    for g in result.scalars().all():
        g.is_active = False
    await db.commit()

    _invalidate_model_group_cache()

    await write_audit(
        db,
        current_user,
        "model_group.deactivate_all",
        target_type="model_group",
    )
    return {"success": True}


# -- Active Configuration endpoint --------------------------------------------


@router.get("/model-active-config", response_model=ActiveConfigResponse)
async def admin_get_active_config(
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ActiveConfigResponse:
    """Get the currently effective model configuration.

    Shows whether models come from an active group or ENV defaults.
    """
    env_fallback = _build_env_fallback_v2()

    # Find active group
    result = await db.execute(
        select(ModelGroup).where(ModelGroup.is_active == True).limit(1)  # noqa: E712
    )
    active_group = result.scalar_one_or_none()

    if active_group is None:
        # All from ENV
        return ActiveConfigResponse(
            mode="env",
            active_group=None,
            effective={
                "general": EffectiveModelInfo(
                    model_name=env_fallback.llm_model,
                    provider_name=None,
                    source="env",
                ),
                "fast": EffectiveModelInfo(
                    model_name=env_fallback.fast_llm_model,
                    provider_name=None,
                    source="env",
                ),
                "reasoning": EffectiveModelInfo(
                    model_name=env_fallback.reasoning_llm_model,
                    provider_name=None,
                    source="env",
                ),
            },
            env_fallback=env_fallback,
        )

    # Build effective config: group slots take priority, fallback to ENV
    effective: dict[str, EffectiveModelInfo] = {}
    for role, model_obj, env_model in [
        ("general", active_group.general_model, env_fallback.llm_model),
        ("fast", active_group.fast_model, env_fallback.fast_llm_model),
        ("reasoning", active_group.reasoning_model, env_fallback.reasoning_llm_model),
    ]:
        if model_obj and model_obj.is_active and model_obj.provider and model_obj.provider.is_active:
            effective[role] = EffectiveModelInfo(
                model_name=model_obj.model_name,
                provider_name=model_obj.provider.name,
                source="group",
            )
        else:
            effective[role] = EffectiveModelInfo(
                model_name=env_model,
                provider_name=None,
                source="env",
            )

    return ActiveConfigResponse(
        mode="group",
        active_group={"id": active_group.id, "name": active_group.name},
        effective=effective,
        env_fallback=env_fallback,
    )


# -- Model Config Export / Import ----------------------------------------------


@router.get("/model-config/export")
async def admin_export_model_config(
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> StreamingResponse:
    """Export all model providers, models, and groups as a portable JSON file.

    API keys are always stripped (set to null) for security. The exported
    file can be re-imported into any FIM One instance.
    """
    from datetime import UTC, datetime

    # Fetch providers (models are selectin-loaded automatically)
    result = await db.execute(
        select(ModelProvider).order_by(ModelProvider.created_at.asc())
    )
    providers = result.scalars().unique().all()

    # Fetch groups (model relationships are selectin-loaded automatically)
    group_result = await db.execute(
        select(ModelGroup).order_by(ModelGroup.created_at.asc())
    )
    groups = group_result.scalars().unique().all()

    # Build provider export data
    providers_data: list[ProviderExportData] = []
    for p in providers:
        models_data = [
            ModelExportData(
                name=m.name,
                model_name=m.model_name,
                temperature=m.temperature,
                max_output_tokens=m.max_output_tokens,
                context_size=m.context_size,
                json_mode_enabled=m.json_mode_enabled,
                tool_choice_enabled=m.tool_choice_enabled,
                supports_vision=getattr(m, "supports_vision", False),
                is_active=m.is_active,
            )
            for m in (p.models or [])
        ]
        providers_data.append(
            ProviderExportData(
                name=p.name,
                base_url=p.base_url,
                api_key=None,
                is_active=p.is_active,
                models=models_data,
            )
        )

    # Build group export data — resolve FKs to portable references
    def _model_ref(model: ModelProviderModel | None) -> GroupModelRef | None:
        if model is None:
            return None
        provider_name = model.provider.name if model.provider else "Unknown"
        return GroupModelRef(provider=provider_name, model_name=model.model_name)

    groups_data: list[GroupExportData] = [
        GroupExportData(
            name=g.name,
            description=g.description,
            general_model=_model_ref(g.general_model),
            fast_model=_model_ref(g.fast_model),
            reasoning_model=_model_ref(g.reasoning_model),
            is_active=g.is_active,
        )
        for g in groups
    ]

    export_payload = ModelConfigExportResponse(
        fim_model_config_v1=ModelConfigExportEnvelope(
            exported_at=datetime.now(UTC).isoformat(),
            providers=providers_data,
            groups=groups_data,
        )
    )

    content = json.dumps(export_payload.model_dump(), indent=2, ensure_ascii=False)
    today = date.today().isoformat()
    await write_audit(
        db,
        current_user,
        "model_config.export",
        target_type="model_config",
        detail=f"providers={len(providers_data)}, groups={len(groups_data)}",
    )
    return StreamingResponse(
        iter([content]),
        media_type="application/json",
        headers={
            "Content-Disposition": f'attachment; filename="model-config-{today}.json"',
        },
    )


@router.post("/model-config/import", response_model=ApiResponse)
async def admin_import_model_config(
    body: ModelConfigImportRequest,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Import model providers, models, and groups from an exported JSON payload.

    Merge mode: existing providers are skipped (api_key/base_url preserved),
    but existing models are updated with imported settings (FC, JSON mode,
    vision, temperature, etc.). New entries are created.
    Optionally supply ``api_keys`` mapping provider names to API key strings.
    """
    data = body.fim_model_config_v1
    api_keys = body.api_keys

    created = {"providers": 0, "models": 0, "groups": 0}
    updated = {"providers": 0, "models": 0, "groups": 0}
    skipped = {"providers": 0, "models": 0, "groups": 0}
    warnings: list[str] = []
    deleted = {"providers": 0, "models": 0, "groups": 0}

    # -- Phase 0: Clear existing (optional) ------------------------------------
    if body.clear_existing:
        # Delete all groups first (no FK deps on other tables)
        groups_to_del = await db.execute(select(ModelGroup))
        for g in groups_to_del.scalars().all():
            deleted["groups"] += 1
            await db.delete(g)

        # Delete all providers (cascade deletes their models)
        provs_to_del = await db.execute(
            select(ModelProvider).options(selectinload(ModelProvider.models))
        )
        for p in provs_to_del.scalars().unique().all():
            deleted["models"] += len(p.models or [])
            deleted["providers"] += 1
            await db.delete(p)

        await db.flush()

    newly_created_providers: set[str] = set()

    # -- Phase 1: Providers & Models ------------------------------------------

    # Load existing providers keyed by name for dedup.
    # Explicit selectinload avoids MissingGreenlet when accessing .models later.
    result = await db.execute(
        select(ModelProvider).options(selectinload(ModelProvider.models))
    )
    existing_providers = {p.name: p for p in result.scalars().unique().all()}

    for prov_data in data.providers:
        if prov_data.name in existing_providers:
            skipped["providers"] += 1
            provider = existing_providers[prov_data.name]
        else:
            provider = ModelProvider(
                name=prov_data.name,
                base_url=prov_data.base_url,
                api_key=api_keys.get(prov_data.name),
                is_active=prov_data.is_active,
            )
            db.add(provider)
            await db.flush()  # get provider.id
            existing_providers[prov_data.name] = provider
            newly_created_providers.add(prov_data.name)
            created["providers"] += 1

        # Process models for this provider
        # Build dict of existing models keyed by model_name under this provider.
        # Newly created providers have no models yet — skip relationship
        # access to avoid MissingGreenlet in async context.
        existing_models: dict[str, ModelProviderModel] = {}
        if prov_data.name not in newly_created_providers:
            for m in (provider.models or []):
                existing_models[m.model_name] = m

        for model_data in prov_data.models:
            if model_data.model_name in existing_models:
                # Update existing model settings
                existing_model = existing_models[model_data.model_name]
                existing_model.name = model_data.name
                existing_model.temperature = model_data.temperature
                existing_model.max_output_tokens = model_data.max_output_tokens
                existing_model.context_size = model_data.context_size
                existing_model.json_mode_enabled = model_data.json_mode_enabled
                existing_model.tool_choice_enabled = model_data.tool_choice_enabled
                existing_model.supports_vision = model_data.supports_vision
                existing_model.is_active = model_data.is_active
                updated["models"] += 1
            else:
                model = ModelProviderModel(
                    provider_id=provider.id,
                    name=model_data.name,
                    model_name=model_data.model_name,
                    temperature=model_data.temperature,
                    max_output_tokens=model_data.max_output_tokens,
                    context_size=model_data.context_size,
                    json_mode_enabled=model_data.json_mode_enabled,
                    tool_choice_enabled=model_data.tool_choice_enabled,
                    supports_vision=model_data.supports_vision,
                    is_active=model_data.is_active,
                )
                db.add(model)
                created["models"] += 1

    # Flush to get all model IDs assigned
    await db.flush()

    # -- Phase 2: Groups ------------------------------------------------------

    # Reload all models for FK resolution (need fresh data including newly created)
    models_result = await db.execute(select(ModelProviderModel))
    all_models = models_result.scalars().unique().all()

    # Build lookup: (provider_name, model_name) -> model.id
    model_lookup: dict[tuple[str, str], str] = {}
    for m in all_models:
        prov = existing_providers.get(m.provider_id)
        # provider_id is a UUID string; look up by iterating
        provider_name: str | None = None
        for pn, po in existing_providers.items():
            if po.id == m.provider_id:
                provider_name = pn
                break
        if provider_name:
            model_lookup[(provider_name, m.model_name)] = m.id

    # Load existing groups keyed by name
    groups_result = await db.execute(select(ModelGroup))
    existing_groups = {g.name: g for g in groups_result.scalars().unique().all()}

    def _resolve_model_ref(
        ref: GroupModelRef | None, slot_name: str, group_name: str
    ) -> str | None:
        """Resolve a portable model reference to a DB model ID."""
        if ref is None:
            return None
        key = (ref.provider, ref.model_name)
        model_id = model_lookup.get(key)
        if model_id is None:
            warnings.append(
                f"Group '{group_name}' {slot_name}: "
                f"model '{ref.provider}/{ref.model_name}' not found, set to null"
            )
            return None
        return model_id

    for group_data in data.groups:
        if group_data.name in existing_groups:
            skipped["groups"] += 1
            continue

        general_id = _resolve_model_ref(
            group_data.general_model, "general_model", group_data.name
        )
        fast_id = _resolve_model_ref(
            group_data.fast_model, "fast_model", group_data.name
        )
        reasoning_id = _resolve_model_ref(
            group_data.reasoning_model, "reasoning_model", group_data.name
        )

        group = ModelGroup(
            name=group_data.name,
            description=group_data.description,
            general_model_id=general_id,
            fast_model_id=fast_id,
            reasoning_model_id=reasoning_id,
            is_active=False,  # Never auto-activate imported groups
        )
        db.add(group)
        created["groups"] += 1

    await db.commit()
    _invalidate_model_group_cache()

    # Remind admin to configure API keys for newly created providers
    for name in newly_created_providers:
        new_prov = existing_providers.get(name)
        if new_prov and not new_prov.api_key:
            warnings.append(
                f"Provider '{name}' was imported without an API key. "
                "Please configure it in Admin → Model Management."
            )

    detail_parts = [
        f"created: {created['providers']}p/{created['models']}m/{created['groups']}g",
        f"updated: {updated['providers']}p/{updated['models']}m/{updated['groups']}g",
        f"skipped: {skipped['providers']}p/{skipped['models']}m/{skipped['groups']}g",
    ]
    if body.clear_existing:
        detail_parts.insert(0, f"cleared: {deleted['providers']}p/{deleted['models']}m/{deleted['groups']}g")

    await write_audit(
        db,
        current_user,
        "model_config.import",
        target_type="model_config",
        detail=", ".join(detail_parts),
    )

    summary = ModelConfigImportSummary(
        created=created,
        updated=updated,
        skipped=skipped,
        deleted=deleted,
        warnings=warnings,
    )
    return ApiResponse(data=summary.model_dump())


# -- Model group cache invalidation (used by deps.py) -------------------------


# Module-level version counter for hot-switching.
# Incremented when a group is activated/deactivated.
# deps.py checks this to know when to rebuild the model registry.
_model_group_version: int = 0


def _invalidate_model_group_cache() -> None:
    """Increment the version counter to signal deps.py to rebuild the registry."""
    global _model_group_version
    _model_group_version += 1


def get_model_group_version() -> int:
    """Return the current model group version (used by deps.py)."""
    return _model_group_version


# ---------------------------------------------------------------------------
# Billing — plans CRUD
# ---------------------------------------------------------------------------
#
# Plan rows are the catalogue: ``stripe_price_id`` links to the Stripe Price
# (price source-of-truth), ``slug`` keys customer-facing references and is
# IMMUTABLE post-creation. ``is_active=False`` is a soft-delete; we never
# hard-delete rows that have ever had a subscription, because canceled subs
# still need their plan name to render in user history.

# Stripe lifecycle states that count as "actively consuming" a plan. Anything
# outside this set (canceled / unpaid / incomplete_expired) means the user
# is no longer billed against the plan and the row is safe to retire.
_ACTIVE_SUB_STATUSES = ("active", "trialing", "past_due")


def _plan_to_read(
    plan: BillingPlan,
    active_count: int = 0,
    *,
    is_default: bool = False,
) -> AdminBillingPlanRead:
    """Project a :class:`BillingPlan` ORM row into :class:`AdminBillingPlanRead`.

    ``features_json`` is a free-form blob for forward-compat (we may
    surface arbitrary plan metadata later). For the MVP the admin UI
    cares about two well-known keys:

    - ``features``: ``list[str]`` of bullet-point feature labels.
    - ``price_cents``: legacy display override (kept for backwards
      compat). Stripe Price is the authoritative source for the
      ``price_*`` fields below — populated live so the admin table
      matches the user-facing card byte-for-byte.
    """
    features_json: dict[str, Any] = plan.features_json or {}
    raw_features = features_json.get("features", [])
    features: list[str] = [str(f) for f in raw_features] if isinstance(raw_features, list) else []
    price_cents_raw = features_json.get("price_cents")
    price_cents: int | None = int(price_cents_raw) if isinstance(price_cents_raw, int) else None

    # Live Stripe price — same helper the user-facing /api/billing/plans
    # endpoint uses, so the admin display can never drift from what
    # paying users see. Empty / None for the Free tier (no Stripe Price)
    # or when Stripe is unreachable; the frontend renders a fallback.
    price_amount_cents: int | None = None
    price_currency: str | None = None
    price_interval: str | None = None
    price_display: str = ""
    if plan.stripe_price_id:
        details = fetch_stripe_price_details(plan.stripe_price_id)
        amount = details.get("amount_cents")
        currency = details.get("currency")
        interval = details.get("interval")
        if isinstance(amount, int):
            price_amount_cents = amount
        if isinstance(currency, str):
            price_currency = currency
        if isinstance(interval, str):
            price_interval = interval
        price_display = format_stripe_price(
            price_amount_cents, price_currency, price_interval
        )

    return AdminBillingPlanRead(
        id=plan.id,
        slug=plan.slug,
        name=plan.name,
        monthly_token_quota=plan.monthly_token_quota,
        stripe_price_id=plan.stripe_price_id,
        price_cents=price_cents,
        price_amount_cents=price_amount_cents,
        price_currency=price_currency,
        price_interval=price_interval,
        price_display=price_display,
        description=plan.description,
        features=features,
        features_json=features_json,
        sort_order=plan.sort_order,
        is_active=plan.is_active,
        is_default=is_default,
        active_subscription_count=active_count,
        created_at=plan.created_at,
    )


async def _default_plan_id(db: AsyncSession) -> int | None:
    from fim_one.web.services.default_plan import get_default_plan_id

    return await get_default_plan_id(db)


async def _count_active_subs_for_plan(db: AsyncSession, plan_id: int) -> int:
    """Count subscriptions in any active billing state for a given plan."""
    stmt = (
        select(func.count())
        .select_from(Subscription)
        .where(
            Subscription.plan_id == plan_id,
            Subscription.status.in_(_ACTIVE_SUB_STATUSES),
        )
    )
    result = await db.execute(stmt)
    return int(result.scalar_one() or 0)


@router.get(
    "/billing/plans",
    response_model=list[AdminBillingPlanRead],
    dependencies=[Depends(require_billing_enabled)],
)
async def list_billing_plans(
    current_user: User = Depends(get_current_admin),  # noqa: B008,ARG001
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> list[AdminBillingPlanRead]:
    """List every plan (active or soft-deleted) with active sub counts."""
    plans_result = await db.execute(
        select(BillingPlan).order_by(BillingPlan.sort_order.asc(), BillingPlan.id.asc())
    )
    plans = list(plans_result.scalars().all())

    counts_result = await db.execute(
        select(Subscription.plan_id, func.count(Subscription.id))
        .where(Subscription.status.in_(_ACTIVE_SUB_STATUSES))
        .group_by(Subscription.plan_id)
    )
    counts: dict[int, int] = {row[0]: int(row[1]) for row in counts_result.all()}
    default_id = await _default_plan_id(db)

    return [
        _plan_to_read(
            p, counts.get(p.id, 0), is_default=(default_id == p.id)
        )
        for p in plans
    ]


@router.post(
    "/billing/plans",
    response_model=AdminBillingPlanRead,
    status_code=201,
    dependencies=[Depends(require_billing_enabled)],
)
async def create_billing_plan(
    body: AdminBillingPlanCreate,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> AdminBillingPlanRead:
    """Create a new billing plan.

    ``slug`` must be unique — duplicates return 409. ``features`` and
    ``price_cents`` are merged into ``features_json`` for forward-compat.
    """
    existing = await db.execute(
        select(BillingPlan).where(BillingPlan.slug == body.slug)
    )
    if existing.scalar_one_or_none() is not None:
        raise AppError("billing_plan_slug_taken", status_code=409)

    if body.stripe_price_id:
        existing_price = await db.execute(
            select(BillingPlan).where(
                BillingPlan.stripe_price_id == body.stripe_price_id
            )
        )
        if existing_price.scalar_one_or_none() is not None:
            raise AppError("billing_plan_stripe_price_taken", status_code=409)

    features_json: dict[str, Any] = {"features": list(body.features)}
    plan = BillingPlan(
        slug=body.slug,
        name=body.name,
        monthly_token_quota=body.monthly_token_quota,
        stripe_price_id=body.stripe_price_id,
        description=body.description,
        features_json=features_json,
        sort_order=body.sort_order,
        is_active=body.is_active,
    )
    db.add(plan)
    await db.flush()
    await stage_audit(
        db,
        current_user,
        "billing_plan.create",
        target_type="billing_plan",
        target_id=str(plan.id),
        target_label=plan.slug,
    )
    await db.commit()
    await db.refresh(plan)

    return _plan_to_read(plan, active_count=0)


@router.get(
    "/billing/plans/{plan_id}",
    response_model=AdminBillingPlanRead,
    dependencies=[Depends(require_billing_enabled)],
)
async def get_billing_plan(
    plan_id: int,
    current_user: User = Depends(get_current_admin),  # noqa: B008,ARG001
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> AdminBillingPlanRead:
    """Return a single plan row + active subscription count."""
    result = await db.execute(select(BillingPlan).where(BillingPlan.id == plan_id))
    plan = result.scalar_one_or_none()
    if plan is None:
        raise AppError("billing_plan_not_found", status_code=404)

    count = await _count_active_subs_for_plan(db, plan_id)
    default_id = await _default_plan_id(db)
    return _plan_to_read(
        plan, active_count=count, is_default=(default_id == plan.id)
    )


@router.patch(
    "/billing/plans/{plan_id}",
    response_model=AdminBillingPlanRead,
    dependencies=[Depends(require_billing_enabled)],
)
async def update_billing_plan(
    plan_id: int,
    body: AdminBillingPlanUpdate,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> AdminBillingPlanRead:
    """Update mutable fields on a plan.

    Slug is intentionally not part of :class:`AdminBillingPlanUpdate`. If a
    request still tries (via ``model_extra`` etc.), the schema's
    ``extra='ignore'`` default silently drops it — but to avoid silent
    drift we additionally reject any incoming dict-flavoured ``slug`` key
    by inspecting the raw request earlier in the chain. Pydantic v2 ignores
    unknown fields by default, so the explicit absence of slug here is the
    enforcement.
    """
    result = await db.execute(select(BillingPlan).where(BillingPlan.id == plan_id))
    plan = result.scalar_one_or_none()
    if plan is None:
        raise AppError("billing_plan_not_found", status_code=404)

    payload = body.model_dump(exclude_unset=True)

    # Defence-in-depth: if a malformed client tries to smuggle slug via
    # the JSON body, pydantic will already have dropped it because
    # AdminBillingPlanUpdate has no slug field. We assert here anyway so
    # this contract is impossible to silently regress later.
    if "slug" in payload:
        raise AppError("billing_plan_slug_immutable", status_code=400)

    default_id = await _default_plan_id(db)
    is_default = default_id == plan.id

    if "stripe_price_id" in payload:
        new_price_id = payload["stripe_price_id"]
        if new_price_id and is_default:
            raise AppError("billing_plan_is_default", status_code=409)
        if new_price_id and new_price_id != plan.stripe_price_id:
            existing_price = await db.execute(
                select(BillingPlan).where(
                    BillingPlan.stripe_price_id == new_price_id,
                    BillingPlan.id != plan_id,
                )
            )
            if existing_price.scalar_one_or_none() is not None:
                raise AppError("billing_plan_stripe_price_taken", status_code=409)
        plan.stripe_price_id = new_price_id

    if "name" in payload:
        plan.name = payload["name"]
    if "monthly_token_quota" in payload:
        # Scheme A invariant: the Free plan's quota is the canonical
        # "default" for unsubscribed users — its source of truth is
        # ``system_settings.default_token_quota`` (kept in sync from
        # the system-settings PATCH handler). We forgive instead of
        # 400ing so a curl user gets a quiet no-op rather than a
        # confusing failure; the admin UI surfaces the lock in the
        # form itself with a "Edit there →" link.
        if plan.slug == "free":
            import logging as _logging
            _logging.getLogger(__name__).warning(
                "Ignoring monthly_token_quota change on Free plan "
                "(slug='free'); Free's quota is sourced from "
                "system_settings.default_token_quota."
            )
        else:
            plan.monthly_token_quota = payload["monthly_token_quota"]
    if "description" in payload:
        plan.description = payload["description"]
    if "sort_order" in payload and payload["sort_order"] is not None:
        plan.sort_order = payload["sort_order"]
    if "is_active" in payload and payload["is_active"] is not None:
        if is_default and payload["is_active"] is False:
            raise AppError("billing_plan_is_default", status_code=409)
        plan.is_active = payload["is_active"]

    # features_json patch: features list + price_cents are stored under
    # well-known keys; everything else carried forward verbatim.
    features_json: dict[str, Any] = dict(plan.features_json or {})
    if "features" in payload and payload["features"] is not None:
        features_json["features"] = list(payload["features"])
    if "price_cents" in payload and payload["price_cents"] is not None:
        features_json["price_cents"] = int(payload["price_cents"])
    plan.features_json = features_json

    await db.flush()
    await stage_audit(
        db,
        current_user,
        "billing_plan.update",
        target_type="billing_plan",
        target_id=str(plan.id),
        target_label=plan.slug,
    )
    await db.commit()
    await db.refresh(plan)

    count = await _count_active_subs_for_plan(db, plan_id)
    return _plan_to_read(plan, active_count=count, is_default=is_default)


@router.delete(
    "/billing/plans/{plan_id}",
    response_model=AdminBillingPlanRead,
    dependencies=[Depends(require_billing_enabled)],
)
async def delete_billing_plan(
    plan_id: int,
    current_user: User = Depends(get_current_admin),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> AdminBillingPlanRead:
    """Soft-delete a plan by flipping ``is_active`` to false.

    Refuses with 409 if any subscription is still in an active billing
    state — admins must migrate users off the plan first, otherwise the
    row vanishes from listings and breaks already-paid customers.
    """
    result = await db.execute(select(BillingPlan).where(BillingPlan.id == plan_id))
    plan = result.scalar_one_or_none()
    if plan is None:
        raise AppError("billing_plan_not_found", status_code=404)

    default_id = await _default_plan_id(db)
    if default_id == plan.id:
        raise AppError("billing_plan_is_default", status_code=409)

    active_count = await _count_active_subs_for_plan(db, plan_id)
    if active_count > 0:
        raise AppError(
            "billing_plan_has_active_subscriptions",
            status_code=409,
            detail_args={"count": active_count},
        )

    plan.is_active = False
    await db.flush()
    await stage_audit(
        db,
        current_user,
        "billing_plan.delete",
        target_type="billing_plan",
        target_id=str(plan.id),
        target_label=plan.slug,
    )
    await db.commit()
    await db.refresh(plan)

    return _plan_to_read(plan, active_count=0)


# ---------------------------------------------------------------------------
# Billing — subscriptions list / detail (read-only)
# ---------------------------------------------------------------------------


def _subscription_to_read(
    sub: Subscription, plan: BillingPlan, user: User
) -> AdminSubscriptionRead:
    return AdminSubscriptionRead(
        id=sub.id,
        user_id=sub.user_id,
        user_email=user.email,
        user_username=user.username,
        plan_id=sub.plan_id,
        plan_slug=plan.slug,
        plan_name=plan.name,
        stripe_subscription_id=sub.stripe_subscription_id,
        stripe_price_id=sub.stripe_price_id,
        status=sub.status,
        current_period_start=sub.current_period_start,
        current_period_end=sub.current_period_end,
        cancel_at_period_end=sub.cancel_at_period_end,
        canceled_at=sub.canceled_at,
        created_at=sub.created_at,
        updated_at=sub.updated_at,
    )


@router.get(
    "/billing/subscriptions",
    response_model=AdminSubscriptionListResponse,
    dependencies=[Depends(require_billing_enabled)],
)
async def list_billing_subscriptions(
    status: str | None = Query(default=None, max_length=32),
    plan_slug: str | None = Query(default=None, max_length=32),
    search: str | None = Query(default=None, max_length=128),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_admin),  # noqa: B008,ARG001
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> AdminSubscriptionListResponse:
    """List subscriptions joined to plan + user.

    Filter knobs (all optional):

    - ``status``: Stripe subscription status (``active``, ``canceled`` ...).
    - ``plan_slug``: limit to a specific plan.
    - ``search``: substring match against ``user.email``.
    - ``limit`` / ``offset``: pagination.
    """
    base_stmt = (
        select(Subscription, BillingPlan, User)
        .join(BillingPlan, Subscription.plan_id == BillingPlan.id)
        .join(User, Subscription.user_id == User.id)
    )
    count_stmt = (
        select(func.count())
        .select_from(Subscription)
        .join(BillingPlan, Subscription.plan_id == BillingPlan.id)
        .join(User, Subscription.user_id == User.id)
    )

    if status:
        base_stmt = base_stmt.where(Subscription.status == status)
        count_stmt = count_stmt.where(Subscription.status == status)
    if plan_slug:
        base_stmt = base_stmt.where(BillingPlan.slug == plan_slug)
        count_stmt = count_stmt.where(BillingPlan.slug == plan_slug)
    if search:
        email_match = User.email.icontains(search, autoescape=True)
        base_stmt = base_stmt.where(email_match)
        count_stmt = count_stmt.where(email_match)

    total_result = await db.execute(count_stmt)
    total = int(total_result.scalar_one() or 0)

    base_stmt = (
        base_stmt.order_by(Subscription.created_at.desc())
        .offset(offset)
        .limit(limit)
    )
    rows = (await db.execute(base_stmt)).all()
    items = [_subscription_to_read(sub, plan, user) for sub, plan, user in rows]

    return AdminSubscriptionListResponse(
        items=items, total=total, limit=limit, offset=offset
    )


@router.get(
    "/billing/subscriptions/{sub_id}",
    response_model=AdminSubscriptionRead,
    dependencies=[Depends(require_billing_enabled)],
)
async def get_billing_subscription(
    sub_id: int,
    current_user: User = Depends(get_current_admin),  # noqa: B008,ARG001
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> AdminSubscriptionRead:
    """Return full detail of a single subscription, joined to plan + user."""
    stmt = (
        select(Subscription, BillingPlan, User)
        .join(BillingPlan, Subscription.plan_id == BillingPlan.id)
        .join(User, Subscription.user_id == User.id)
        .where(Subscription.id == sub_id)
    )
    row = (await db.execute(stmt)).one_or_none()
    if row is None:
        raise AppError("subscription_not_found", status_code=404)
    sub, plan, user = row
    return _subscription_to_read(sub, plan, user)
