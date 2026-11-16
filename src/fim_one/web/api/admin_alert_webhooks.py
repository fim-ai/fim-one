"""Alert webhooks: where platform alerts are POSTed (platform administrators only).

Configured with a signed-in session: an API key, whatever its scopes, is
refused (``session_required``), since a webhook decides where the platform
sends data. The address and the signing key are stored encrypted and never
returned; a list item shows the address's scheme and host only.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core.audit import actions
from fim_one.core.audit import writer as audit
from fim_one.core.audit.redact import diff_changes
from fim_one.db import get_session
from fim_one.db.models import AlertWebhook, User
from fim_one.web import alerts
from fim_one.web.auth import get_current_admin
from fim_one.web.exceptions import AppError

router = APIRouter(prefix="/api/admin/alert-webhooks", tags=["admin"])

URL_MAX_LENGTH = 2000
SECRET_MIN_LENGTH = 16
SECRET_MAX_LENGTH = 256


async def require_admin_session(
    request: Request,
    admin: User = Depends(get_current_admin),  # noqa: B008
) -> User:
    """A platform administrator signed in with a session, not an API key."""
    scheme, _, credential = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer" and credential.strip().startswith("fim_"):
        raise AppError("session_required", status_code=403)
    return admin


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


def _check_categories(value: list[str]) -> list[str]:
    unknown = [c for c in value if c not in alerts.CATEGORIES]
    if unknown or not value:
        raise ValueError("categories must be a non-empty list of known alert categories")
    return sorted(set(value))


class AlertWebhookCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    url: str = Field(..., min_length=1, max_length=URL_MAX_LENGTH)
    secret: str | None = Field(None, max_length=SECRET_MAX_LENGTH)
    categories: list[str]
    is_active: bool = True

    _categories = field_validator("categories")(_check_categories)


class AlertWebhookUpdate(BaseModel):
    """Fields left out are kept. ``url`` and ``secret`` empty are kept too;
    ``clear_secret`` removes the signing key."""

    name: str | None = Field(None, min_length=1, max_length=100)
    url: str | None = Field(None, max_length=URL_MAX_LENGTH)
    secret: str | None = Field(None, max_length=SECRET_MAX_LENGTH)
    clear_secret: bool = False
    categories: list[str] | None = None
    is_active: bool | None = None

    @field_validator("categories")
    @classmethod
    def _categories(cls, value: list[str] | None) -> list[str] | None:
        return None if value is None else _check_categories(value)

    @model_validator(mode="after")
    def _one_secret_instruction(self) -> AlertWebhookUpdate:
        if self.clear_secret and self.secret:
            raise ValueError("send either secret or clear_secret, not both")
        return self


class AlertWebhookItem(BaseModel):
    id: str
    name: str
    url_preview: str
    has_secret: bool
    categories: list[str]
    is_active: bool
    last_delivery_at: datetime | None
    last_delivery_ok: bool | None
    last_delivery_error_code: str | None
    last_delivery_status_code: int | None
    created_at: datetime | None
    updated_at: datetime | None


class AlertCategoryInfo(BaseModel):
    key: str
    window_seconds: int


class AlertWebhookList(BaseModel):
    items: list[AlertWebhookItem]
    categories: list[AlertCategoryInfo]
    max_webhooks: int


class AlertWebhookTestResult(BaseModel):
    ok: bool
    status_code: int | None = None
    # An alerts.ERROR_* code.
    error_code: str | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _url_preview(url: str) -> str:
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return "(invalid)"
    return f"{parts.scheme}://{host}{port}/…"


def _split_error(stored: str | None) -> tuple[str | None, int | None]:
    """``"http_status:503"`` is ``("http_status", 503)``; ``"timed_out"`` has no status."""
    if not stored:
        return None, None
    code, _, status = stored.partition(":")
    return code, int(status) if status.isdigit() else None


def _item(hook: AlertWebhook) -> AlertWebhookItem:
    error_code, status_code = _split_error(hook.last_delivery_error)
    return AlertWebhookItem(
        id=hook.id,
        name=hook.name,
        url_preview=_url_preview(hook.url),
        has_secret=bool(hook.secret),
        categories=list(hook.categories or []),
        is_active=hook.is_active,
        last_delivery_at=hook.last_delivery_at,
        last_delivery_ok=hook.last_delivery_ok,
        last_delivery_error_code=error_code,
        last_delivery_status_code=status_code,
        created_at=hook.created_at,
        updated_at=hook.updated_at,
    )


async def _validated_url(url: str) -> str:
    """*url*, stripped, when it may receive alerts; else a 400 for the field.

    https only, no user-info, and the host must resolve to public addresses
    only. Each delivery checks the address again (the SSRF-safe transport),
    so a host that later resolves inward is refused at send time.
    """
    url = url.strip()
    # Control characters (CR, LF, NUL, …) and inner spaces: urlsplit keeps
    # them, and httpx refuses such a URL only when it sends.
    if any(ord(ch) < 0x21 or ord(ch) == 0x7F for ch in url):
        raise AppError("alert_webhook_url_invalid", status_code=400)
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 — raises on a malformed port
        httpx.URL(url)
    except (ValueError, httpx.InvalidURL):
        raise AppError("alert_webhook_url_invalid", status_code=400) from None
    if parts.scheme != "https" or not parts.hostname or "@" in parts.netloc:
        raise AppError("alert_webhook_url_invalid", status_code=400)
    try:
        async with asyncio.timeout(alerts.ATTEMPT_TIMEOUT_SECONDS):
            await alerts.resolve_host(parts.hostname)
    except (ValueError, TimeoutError):
        # Internal, or does not resolve; which one is not said.
        raise AppError("alert_webhook_url_not_allowed", status_code=400) from None
    return url


def _validated_secret(secret: str) -> str:
    if len(secret) < SECRET_MIN_LENGTH or secret != secret.strip():
        raise AppError(
            "alert_webhook_secret_invalid",
            status_code=400,
            detail_args={"min": SECRET_MIN_LENGTH},
        )
    return secret


def _audited(hook: AlertWebhook) -> dict[str, Any]:
    return {
        "name": hook.name,
        "url": hook.url,
        "secret": hook.secret,
        "categories": ", ".join(hook.categories or []),
        "is_active": hook.is_active,
    }


#: The transaction lock creations take on PostgreSQL (an arbitrary constant).
_LIMIT_LOCK_KEY = 0x41_4C_45_52_54  # "ALERT"


async def _count(db: AsyncSession) -> int:
    return int(await db.scalar(select(func.count()).select_from(AlertWebhook)) or 0)


async def _get(db: AsyncSession, hook_id: str) -> AlertWebhook:
    hook = await db.get(AlertWebhook, hook_id)
    if hook is None:
        raise AppError("alert_webhook_not_found", status_code=404)
    return hook


async def _refresh_subscriptions() -> None:
    # A failure here is caught up by the reload every SUBSCRIPTIONS_TTL_SECONDS.
    with contextlib.suppress(Exception):
        await alerts.refresh_subscriptions()


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get("", response_model=AlertWebhookList)
async def list_alert_webhooks(
    _admin: User = Depends(require_admin_session),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> AlertWebhookList:
    rows = (await db.scalars(select(AlertWebhook).order_by(AlertWebhook.created_at))).all()
    return AlertWebhookList(
        items=[_item(hook) for hook in rows],
        categories=[
            AlertCategoryInfo(key=c.key, window_seconds=int(c.window.total_seconds()))
            for c in alerts.CATEGORIES.values()
        ],
        max_webhooks=alerts.MAX_WEBHOOKS,
    )


@router.post("", response_model=AlertWebhookItem, status_code=201)
async def create_alert_webhook(
    body: AlertWebhookCreate,
    admin: User = Depends(require_admin_session),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> AlertWebhookItem:
    limit_reached = AppError(
        "alert_webhook_limit_reached",
        status_code=400,
        detail_args={"max": alerts.MAX_WEBHOOKS},
    )
    if await _count(db) >= alerts.MAX_WEBHOOKS:
        raise limit_reached
    hook = AlertWebhook(
        id=str(uuid.uuid4()),
        name=body.name.strip() or body.name,
        url=await _validated_url(body.url),
        secret=_validated_secret(body.secret) if body.secret else None,
        categories=body.categories,
        is_active=body.is_active,
    )
    # The limit holds for requests arriving together: on PostgreSQL they
    # queue on a transaction lock; on SQLite the insert takes the database's
    # single write lock. The count is taken after the insert, so the second
    # of two simultaneous requests sees the first and is rolled back.
    if db.get_bind().dialect.name == "postgresql":
        await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _LIMIT_LOCK_KEY})
    db.add(hook)
    await db.flush()
    if await _count(db) > alerts.MAX_WEBHOOKS:
        await db.rollback()
        raise limit_reached
    await audit.record(
        actions.ALERT_WEBHOOK_CREATE,
        actor=audit.actor_of(admin),
        target_type="alert_webhook",
        target_id=hook.id,
        target_label=hook.name,
        changes=diff_changes(None, _audited(hook), secret_fields=("url", "secret")),
        db=db,
    )
    await db.commit()
    await db.refresh(hook)
    await _refresh_subscriptions()
    return _item(hook)


@router.patch("/{hook_id}", response_model=AlertWebhookItem)
async def update_alert_webhook(
    hook_id: str,
    body: AlertWebhookUpdate,
    admin: User = Depends(require_admin_session),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> AlertWebhookItem:
    hook = await _get(db, hook_id)
    before = _audited(hook)
    if body.name is not None:
        hook.name = body.name.strip() or body.name
    if body.url:
        hook.url = await _validated_url(body.url)
    if body.clear_secret:
        hook.secret = None
    elif body.secret:
        hook.secret = _validated_secret(body.secret)
    if body.categories is not None:
        hook.categories = body.categories
    if body.is_active is not None:
        hook.is_active = body.is_active
    changes = diff_changes(before, _audited(hook), secret_fields=("url", "secret"))
    if changes:
        await audit.record(
            actions.ALERT_WEBHOOK_UPDATE,
            actor=audit.actor_of(admin),
            target_type="alert_webhook",
            target_id=hook.id,
            target_label=hook.name,
            changes=changes,
            db=db,
        )
    hook.updated_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(hook)
    await _refresh_subscriptions()
    return _item(hook)


@router.delete("/{hook_id}", status_code=204)
async def delete_alert_webhook(
    hook_id: str,
    admin: User = Depends(require_admin_session),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> None:
    hook = await _get(db, hook_id)
    await audit.record(
        actions.ALERT_WEBHOOK_DELETE,
        actor=audit.actor_of(admin),
        target_type="alert_webhook",
        target_id=hook.id,
        target_label=hook.name,
        db=db,
    )
    await db.delete(hook)
    await db.commit()
    await _refresh_subscriptions()


@router.post("/{hook_id}/test", response_model=AlertWebhookTestResult)
async def test_alert_webhook(
    hook_id: str,
    admin: User = Depends(require_admin_session),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> AlertWebhookTestResult:
    """Send one test alert now (one attempt, no retry) and say how it went."""
    hook = await _get(db, hook_id)
    target = (hook.id, hook.name, hook.url, hook.secret)
    await db.close()
    alert = alerts.Alert(
        category=alerts.TEST,
        subject_type="test",
        subject_id="test",
        subject_name=None,
        details={"message": "This is a test alert from FIM One."},
    )
    body = alerts.build_payload(alert, test=True)
    result = await alerts.deliver(
        target[2], target[3], body, alert_id=alert.id, category=alerts.TEST, attempts=1
    )
    await alerts.record_delivery(
        target[0],
        target[1],
        alerts.TEST,
        result,
        action=actions.ALERT_WEBHOOK_TEST,
        actor=audit.actor_of(admin),
    )
    return AlertWebhookTestResult(
        ok=result.ok, status_code=result.status_code, error_code=result.error
    )
