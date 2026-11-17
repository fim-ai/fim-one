"""Publish review through an outside approval system.

An organization that reviews what its members publish may name a webhook
(``organizations.review_webhook_url``). When a resource enters
``pending_review`` (published, resubmitted, or edited after approval) the
platform POSTs it there once the change is committed::

    {"event": "publish_review.requested", "delivery_id": "...",
     "org_id": "...", "resource_type": "agent", "resource_id": "...",
     "resource_name": "...", "owner_id": "...", "requested_at": "...",
     "callback_url": "https://<host>/api/review-callbacks/<org_id>"}

The approval system answers by POSTing its decision to the callback::

    {"delivery_id": "...", "resource_type": "agent", "resource_id": "...",
     "decision": "approve" | "reject", "note": "...", "reviewer": "..."}

``delivery_id`` is the request's, sent back as it came: an answer is
applied once, and only to the latest request of the resource (one sent
before the resource was resubmitted or edited is refused, 409). A callback
is accepted only while the person who set the webhook up is still a member
of the organization who may manage reviews (401 otherwise).

Both directions are signed with the organization's webhook secret: the
``X-FIM-Signature`` header is ``sha256=`` + the hex HMAC-SHA256 of
``"<X-FIM-Timestamp>." + body``, as for platform alerts. A callback whose
timestamp is more than :data:`CALLBACK_WINDOW_SECONDS` away from the
server's clock, or whose signature does not match, is refused (401). The
decision is applied only to a resource that is still pending review; it is
written to the organization's review trail with the reviewer's name.

The outbound request goes through the platform's SSRF-guarded client: an
address that resolves to a private or internal host is refused, at save
time and again at delivery. Neither the URL nor the secret is ever
returned by the API or written to a log.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

logger = logging.getLogger(__name__)

__all__ = [
    "CALLBACK_WINDOW_SECONDS",
    "announce_after_commit",
    "callback_url",
    "new_secret",
    "verify_signature",
]

#: How far a callback's timestamp may be from the server's clock.
CALLBACK_WINDOW_SECONDS = 300
EVENT = "publish_review.requested"
EVENT_HEADER = "X-FIM-Event"
DELIVERY_HEADER = "X-FIM-Delivery-Id"

_AFTER_COMMIT = "review_webhook_after_commit"
_hooks_installed = False


def new_secret() -> str:
    """A webhook secret: shown to the organization's reviewer once."""
    return "whsec_" + secrets.token_urlsafe(32)


def public_base_url() -> str:
    """The address outside systems reach this instance at."""
    # The variable OAuth callbacks are built from, then the one channel
    # callbacks fall back to.
    for name in ("API_BASE_URL", "BACKEND_URL"):
        value = os.environ.get(name, "").strip()
        if value:
            return value.rstrip("/")
    return "http://localhost:8000"


def callback_url(org_id: str) -> str:
    return f"{public_base_url()}/api/review-callbacks/{org_id}"


def verify_signature(secret: str, timestamp: str | None, body: bytes, signature: str | None) -> bool:
    """Whether *signature* signs *body* at *timestamp*, and the timestamp is recent."""
    if not secret or not timestamp or not signature:
        return False
    try:
        sent = int(timestamp)
    except ValueError:
        return False
    if abs(time.time() - sent) > CALLBACK_WINDOW_SECONDS:
        return False
    from fim_one.web.alerts import sign

    # Compared as bytes: a header value with characters outside ASCII is a
    # mismatch, not an error. Header values arrive decoded as Latin-1.
    try:
        presented = signature.strip().encode("latin-1")
    except UnicodeEncodeError:
        return False
    return hmac.compare_digest(sign(secret, timestamp, body).encode("ascii"), presented)


@dataclass(frozen=True)
class _Request:
    org_id: str
    resource_type: str
    resource_id: str
    resource_name: str
    owner_id: str | None


def _install_hooks() -> None:
    global _hooks_installed
    if _hooks_installed:
        return
    from sqlalchemy import event
    from sqlalchemy.orm import Session

    def _committed(session: Session) -> None:
        pending = session.info.pop(_AFTER_COMMIT, ())
        if not pending:
            return
        from fim_one.core.utils import spawn_background

        for item in pending:
            spawn_background(_announce(item), name=f"review-webhook-{item.resource_id}")

    def _rolled_back(session: Session, *_args: Any) -> None:
        session.info.pop(_AFTER_COMMIT, None)

    event.listen(Session, "after_commit", _committed)
    event.listen(Session, "after_soft_rollback", _rolled_back)
    _hooks_installed = True


def announce_after_commit(db: Any, resource: Any, resource_type: str) -> None:
    """Announce *resource* as waiting for review once *db* commits.

    Nothing is sent when the organization has no review webhook (that is
    read at delivery, in a session of its own) or the transaction rolls
    back.
    """
    org_id = getattr(resource, "org_id", None)
    if not org_id:
        return
    _install_hooks()
    session = getattr(db, "sync_session", db)
    session.info.setdefault(_AFTER_COMMIT, []).append(
        _Request(
            org_id=org_id,
            resource_type=resource_type,
            resource_id=str(resource.id),
            resource_name=str(getattr(resource, "name", "") or ""),
            owner_id=getattr(resource, "user_id", None),
        )
    )


def build_payload(item: _Request, delivery_id: str) -> bytes:
    payload = {
        "event": EVENT,
        "delivery_id": delivery_id,
        "org_id": item.org_id,
        "resource_type": item.resource_type,
        "resource_id": item.resource_id,
        "resource_name": item.resource_name,
        "owner_id": item.owner_id,
        "requested_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "callback_url": callback_url(item.org_id),
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


async def _announce(item: _Request) -> None:
    """POST one review request to the organization's webhook, if it has one."""
    from sqlalchemy import select

    from fim_one.db import create_session
    from fim_one.db.models.organization import Organization
    from fim_one.db.models.review_webhook_delivery import ReviewWebhookDelivery

    try:
        async with create_session() as db:
            row = (
                await db.execute(
                    select(Organization.review_webhook_url, Organization.review_webhook_secret).where(
                        Organization.id == item.org_id
                    )
                )
            ).one_or_none()
        if row is None or not row[0]:
            return
        url, secret = str(row[0]), (str(row[1]) if row[1] else None)
        delivery_id = str(uuid.uuid4())
        # Recorded before it is sent: the answer names it, and only the
        # latest request of the resource is answered (see claim_delivery).
        async with create_session() as db:
            db.add(
                ReviewWebhookDelivery(
                    delivery_id=delivery_id,
                    org_id=item.org_id,
                    resource_type=item.resource_type,
                    resource_id=item.resource_id,
                    created_at=datetime.now(UTC),
                )
            )
            await db.commit()
        result = await deliver(url, secret, build_payload(item, delivery_id), delivery_id=delivery_id)
        if result.ok:
            logger.info(
                "Review request for %s %s delivered to org %s's webhook",
                item.resource_type,
                item.resource_id,
                item.org_id,
            )
        else:
            # The address is never logged: it can carry a token.
            logger.warning(
                "Review request for %s %s not delivered to org %s's webhook (%s, status %s)",
                item.resource_type,
                item.resource_id,
                item.org_id,
                result.error,
                result.status_code,
            )
        await _record_delivery(item, result)
    except Exception:
        logger.warning(
            "Review request for %s %s could not be sent", item.resource_type, item.resource_id,
            exc_info=False,
        )


async def claim_delivery(
    db: Any, *, org_id: str, resource_type: str, resource_id: str, delivery_id: str
) -> bool:
    """Mark the answer to *delivery_id* as used; whether it may be applied.

    It may when it is the latest request sent for this resource of this
    organization and has not been answered before. The mark is a
    conditional update, so of two answers sent together one is applied.
    The caller commits it with the decision.
    """
    from sqlalchemy import CursorResult, select, update

    from fim_one.db.models.review_webhook_delivery import ReviewWebhookDelivery

    latest = (
        await db.execute(
            select(ReviewWebhookDelivery.delivery_id)
            .where(
                ReviewWebhookDelivery.org_id == org_id,
                ReviewWebhookDelivery.resource_type == resource_type,
                ReviewWebhookDelivery.resource_id == resource_id,
            )
            .order_by(
                ReviewWebhookDelivery.created_at.desc(), ReviewWebhookDelivery.delivery_id.desc()
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if latest is None or latest != delivery_id:
        return False
    result = await db.execute(
        update(ReviewWebhookDelivery)
        .where(
            ReviewWebhookDelivery.delivery_id == delivery_id,
            ReviewWebhookDelivery.used_at.is_(None),
        )
        .values(used_at=datetime.now(UTC))
        .execution_options(synchronize_session=False)
    )
    return (cast(CursorResult[Any], result).rowcount or 0) == 1


async def deliver(url: str, secret: str | None, body: bytes, *, delivery_id: str) -> Any:
    """POST *body* to *url*, signed, through the SSRF-guarded client (retries 5xx/429)."""
    from fim_one.web import alerts

    return await alerts.deliver_signed(
        url,
        secret,
        body,
        headers={
            EVENT_HEADER: EVENT,
            DELIVERY_HEADER: delivery_id,
        },
        user_agent="FIM-One-Review/1",
    )


async def _record_delivery(item: _Request, result: Any) -> None:
    """The organization's audit trail says whether the review system was told."""
    from fim_one.core.audit import actions
    from fim_one.core.audit import writer as audit

    await audit.record(
        actions.ORG_UPDATE,
        actor=audit.system_actor("review webhook"),
        org_id=item.org_id,
        target_type=item.resource_type,
        target_id=item.resource_id,
        target_label=item.resource_name,
        outcome="success" if result.ok else "failed",
        detail=(
            "review webhook delivered"
            if result.ok
            else f"review webhook not delivered: {result.error} {result.status_code or ''}".strip()
        ),
    )
