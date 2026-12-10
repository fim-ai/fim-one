"""Schemas for /api/me/ personal settings endpoints."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# API Keys
# ---------------------------------------------------------------------------


class UserApiKeyInfo(BaseModel):
    id: str
    name: str
    key_prefix: str
    scopes: str | None = None
    is_active: bool
    expires_at: datetime | None = None
    last_used_at: datetime | None = None
    total_requests: int = 0
    created_at: str


class UserApiKeyCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    scopes: str | None = None
    expires_at: datetime | None = None


class UserApiKeyCreateResponse(BaseModel):
    """Returned only at creation time -- includes the full key."""

    id: str
    name: str
    key: str
    key_prefix: str
    scopes: str | None = None
    expires_at: datetime | None = None
    created_at: str


class UserApiKeyToggleRequest(BaseModel):
    is_active: bool


class PaginatedUserApiKeyResponse(BaseModel):
    items: list[UserApiKeyInfo]
    total: int
    page: int
    size: int
    pages: int


# ---------------------------------------------------------------------------
# Sessions (LoginHistory)
# ---------------------------------------------------------------------------


class SessionInfo(BaseModel):
    id: str
    ip_address: str | None = None
    user_agent: str | None = None
    success: bool
    failure_reason: str | None = None
    method: str | None = None
    # ``success``, ``pending_second_factor`` or ``failed``.
    outcome: str = "success"
    created_at: str


class SessionListResponse(BaseModel):
    items: list[SessionInfo]
    total: int


# ---------------------------------------------------------------------------
# Security events (audit records of the user's own account)
# ---------------------------------------------------------------------------


class SecurityEventInfo(BaseModel):
    id: str
    created_at: str
    # An audit action name: ``auth.password_change``, ``api_key.create``, ...
    action: str
    outcome: str = "success"
    target_label: str | None = None
    changes: dict[str, Any] | None = None
    detail: str | None = None
    # True when a platform administrator did this to the account. Such an
    # event carries no name, no detail and no address: those are the
    # administrator's.
    by_administrator: bool = False
    # The user's own address and device, on their own actions.
    ip_address: str | None = None
    user_agent: str | None = None


class SecurityEventListResponse(BaseModel):
    items: list[SecurityEventInfo]
    total: int
    page: int
    size: int
    pages: int


# ---------------------------------------------------------------------------
# Credentials (read-only aggregation)
# ---------------------------------------------------------------------------


class ConnectorCredentialInfo(BaseModel):
    id: str
    name: str
    resource_type: str = "connector"
    resource_id: str
    status: str = "configured"
    # False when the resource is no longer visible to the user: the name is
    # then a placeholder, and the credential can only be deleted.
    available: bool = True
    # True when the row includes an OAuth token the user authorized.
    oauth: bool = False
    created_at: str | None = None
    updated_at: str | None = None


class McpCredentialInfo(BaseModel):
    id: str
    name: str
    resource_type: str = "mcp"
    resource_id: str
    status: str = "configured"
    # False when the resource is no longer visible to the user: the name is
    # then a placeholder, and the credential can only be deleted.
    available: bool = True
    # True when the row includes an OAuth token the user authorized.
    oauth: bool = False
    created_at: str | None = None
    updated_at: str | None = None


class CredentialsResponse(BaseModel):
    connector_credentials: list[ConnectorCredentialInfo]
    mcp_credentials: list[McpCredentialInfo]


# ---------------------------------------------------------------------------
# Usage
# ---------------------------------------------------------------------------


class DailyUsage(BaseModel):
    date: str
    tokens: int


class AgentUsage(BaseModel):
    agent_id: str | None = None
    # The agent's name; ``None`` on a row that no existing agent accounts
    # for, which has ``origin`` instead.
    agent_name: str | None = None
    # What usage through no (existing) agent was, as a stable key the client
    # translates: ``direct_chat``, ``workflows``, ``evaluations``,
    # ``ai_assist`` or ``deleted_agents``.
    origin: str | None = None
    tokens: int


class UsageResponse(BaseModel):
    total_tokens: int
    # ``total_tokens``, ``daily`` and ``by_agent`` cover the selected stats
    # ``period``; all of them, and ``window_tokens``, are read from the
    # usage ledger (what was consumed, when it was consumed).
    # ``window_tokens`` is usage over the billing-aligned quota window
    # (subscription anniversary for paid, calendar month for free): the
    # number the quota is enforced against.
    window_tokens: int = 0
    # ISO-8601 timestamp at which the quota window (and ``window_tokens``)
    # resets. ``None`` only if the window could not be resolved.
    reset_at: str | None = None
    quota: int | None = None
    quota_used_pct: float | None = None
    # True when access_model is paid_only and this user has no plan.
    unentitled: bool = False
    daily: list[DailyUsage]
    by_agent: list[AgentUsage]


# ---------------------------------------------------------------------------
# Notification Preferences
# ---------------------------------------------------------------------------


class NotificationPrefInfo(BaseModel):
    id: str
    event_type: str
    channel: str
    enabled: bool
    config: str | None = None


class NotificationPrefItem(BaseModel):
    event_type: str = Field(..., max_length=50)
    channel: str = Field(..., max_length=20)
    enabled: bool = True
    config: str | None = None


class NotificationPrefBulkRequest(BaseModel):
    preferences: list[NotificationPrefItem]


class NotificationPrefListResponse(BaseModel):
    items: list[NotificationPrefInfo]


# ---------------------------------------------------------------------------
# Subscriptions
# ---------------------------------------------------------------------------


class SubscriptionInfo(BaseModel):
    id: str
    resource_type: str
    resource_id: str
    resource_name: str | None = None
    org_id: str
    subscribed_at: str


class SubscriptionListResponse(BaseModel):
    items: list[SubscriptionInfo]
    total: int


# ---------------------------------------------------------------------------
# 2FA
# ---------------------------------------------------------------------------


class TwoFactorSetupResponse(BaseModel):
    secret: str
    otpauth_uri: str


class TwoFactorEnableRequest(BaseModel):
    code: str = Field(..., min_length=6, max_length=6)


class TwoFactorEnableResponse(BaseModel):
    backup_codes: list[str]


class TwoFactorDisableRequest(BaseModel):
    password: str


class TwoFactorBackupCodesRequest(BaseModel):
    password: str


class TwoFactorBackupCodesResponse(BaseModel):
    backup_codes: list[str]


class TwoFactorVerifyRequest(BaseModel):
    temp_token: str
    code: str = Field(..., min_length=6, max_length=10)


class TwoFactorLoginResponse(BaseModel):
    requires_2fa: bool = True
    temp_token: str


# ---------------------------------------------------------------------------
# Email Change
# ---------------------------------------------------------------------------


class ChangeEmailRequestBody(BaseModel):
    new_email: str = Field(..., max_length=255)
    password: str


class ChangeEmailConfirmBody(BaseModel):
    new_email: str = Field(..., max_length=255)
    code: str = Field(..., min_length=6, max_length=6)
