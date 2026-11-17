"""Org-level publish review endpoints."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.db import get_session
from fim_one.core import org_permissions as perms
from fim_one.web.auth import get_current_user, require_org_permission
from fim_one.web.exceptions import AppError
from fim_one.db.models.agent import Agent
from fim_one.db.models.connector import Connector
from fim_one.db.models.knowledge_base import KnowledgeBase
from fim_one.db.models.mcp_server import MCPServer
from fim_one.db.models.skill import Skill
from fim_one.db.models.workflow import Workflow
from fim_one.db.models.user import User
from fim_one.web.schemas.common import ApiResponse

router = APIRouter(prefix="/api/orgs/{org_id}/reviews", tags=["reviews"])

# ---------------------------------------------------------------------------
# Resource type registry
# ---------------------------------------------------------------------------

RESOURCE_MODELS: dict[str, Any] = {
    "agent": Agent,
    "connector": Connector,
    "knowledge_base": KnowledgeBase,
    "mcp_server": MCPServer,
    "skill": Skill,
    "workflow": Workflow,
}


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class ReviewActionRequest(BaseModel):
    resource_type: str
    resource_id: str
    note: str | None = None


class ReviewItem(BaseModel):
    resource_type: str
    resource_id: str
    resource_name: str
    owner_id: str | None = None
    owner_username: str | None = None
    submitted_at: str | None = None
    publish_status: str | None = None
    review_note: str | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _get_model(resource_type: str) -> Any:
    """Resolve resource type string to ORM model class."""
    model = RESOURCE_MODELS.get(resource_type)
    if model is None:
        raise AppError(
            "invalid_resource_type",
            status_code=400,
            detail=f"Unknown resource type: {resource_type}",
        )
    return model


async def _check_review_permission(
    org_id: str, current_user: User, db: AsyncSession
) -> None:
    """Verify user is org admin+ or system admin."""
    if current_user.is_admin:
        return
    await require_org_permission(org_id, current_user, db, perms.REVIEWS_MANAGE)


async def log_review_event(
    db: AsyncSession,
    org_id: str,
    resource_type: str,
    resource_id: str,
    resource_name: str,
    action: str,
    actor: User | None = None,
    note: str | None = None,
) -> None:
    """Append a review audit log entry.  Caller must commit after calling this."""
    from fim_one.core.audit import writer as audit
    from fim_one.core.audit.events import Actor

    await audit.record_review(
        db,
        org_id=org_id,
        resource_type=resource_type,
        resource_id=resource_id,
        resource_name=resource_name,
        action=action,
        # The review trail names the actor by username alone, as it always has.
        actor=Actor(user_id=actor.id, label=actor.username, kind="user") if actor else None,
        note=note,
    )


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get("/log", response_model=ApiResponse)
async def list_review_log(
    org_id: str,
    resource_type: str | None = Query(None),
    resource_id: str | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Return the review audit trail for an org (newest first)."""
    await _check_review_permission(org_id, current_user, db)

    from fim_one.db.models.review_log import ReviewLog

    query = select(ReviewLog).where(ReviewLog.org_id == org_id)
    if resource_type:
        query = query.where(ReviewLog.resource_type == resource_type)
    if resource_id:
        query = query.where(ReviewLog.resource_id == resource_id)
    query = query.order_by(ReviewLog.created_at.desc()).limit(limit)

    result = await db.execute(query)
    logs = result.scalars().all()

    return ApiResponse(
        data=[
            {
                "id": log.id,
                "org_id": log.org_id,
                "resource_type": log.resource_type,
                "resource_id": log.resource_id,
                "resource_name": log.resource_name,
                "action": log.action,
                "actor_id": log.actor_id,
                "actor_username": log.actor_username,
                "note": log.note,
                "created_at": (
                    log.created_at.isoformat() if log.created_at else None
                ),
            }
            for log in logs
        ]
    )


@router.get("", response_model=ApiResponse)
async def list_reviews(
    org_id: str,
    resource_type: str | None = Query(None),
    status: str | None = Query(None),
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """List pending reviews for an org."""
    await _check_review_permission(org_id, current_user, db)

    models_to_query = (
        {resource_type: _get_model(resource_type)}
        if resource_type
        else RESOURCE_MODELS
    )

    items: list[dict[str, object]] = []
    for rtype, model in models_to_query.items():
        query = select(model).where(model.org_id == org_id)
        if status:
            query = query.where(model.publish_status == status)
        result = await db.execute(query)
        resources = result.scalars().all()

        for r in resources:
            # Try to get owner username
            owner_username = None
            owner_id = getattr(r, "user_id", None)
            if owner_id:
                from fim_one.db.models.user import User as UserModel

                user_result = await db.execute(
                    select(UserModel.username).where(UserModel.id == owner_id)
                )
                owner_username = user_result.scalar_one_or_none()

            items.append(
                ReviewItem(
                    resource_type=rtype,
                    resource_id=r.id,
                    resource_name=r.name,
                    owner_id=owner_id,
                    owner_username=owner_username,
                    submitted_at=r.updated_at.isoformat() if r.updated_at else (
                        r.created_at.isoformat() if r.created_at else None
                    ),
                    publish_status=r.publish_status,
                    review_note=r.review_note,
                ).model_dump()
            )

    return ApiResponse(data=items)


@router.post("/approve", response_model=ApiResponse)
async def approve_resource(
    org_id: str,
    body: ReviewActionRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Approve a resource for publication in the org."""
    await _check_review_permission(org_id, current_user, db)

    model = _get_model(body.resource_type)
    result = await db.execute(
        select(model).where(model.id == body.resource_id, model.org_id == org_id)
    )
    resource = result.scalar_one_or_none()
    if resource is None:
        raise AppError("resource_not_found", status_code=404)

    if resource.publish_status != "pending_review":
        raise AppError(
            "not_pending_review",
            status_code=400,
            detail="Resource is not pending review",
        )

    resource.publish_status = "approved"
    resource.reviewed_by = current_user.id
    resource.reviewed_at = datetime.now(UTC)
    if body.note:
        resource.review_note = body.note

    await log_review_event(
        db=db,
        org_id=org_id,
        resource_type=body.resource_type,
        resource_id=body.resource_id,
        resource_name=resource.name,
        action="approved",
        actor=current_user,
        note=body.note,
    )

    await db.commit()
    return ApiResponse(
        data={
            "resource_type": body.resource_type,
            "resource_id": body.resource_id,
            "publish_status": "approved",
        }
    )


@router.post("/reject", response_model=ApiResponse)
async def reject_resource(
    org_id: str,
    body: ReviewActionRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Reject a resource publication in the org."""
    await _check_review_permission(org_id, current_user, db)

    model = _get_model(body.resource_type)
    result = await db.execute(
        select(model).where(model.id == body.resource_id, model.org_id == org_id)
    )
    resource = result.scalar_one_or_none()
    if resource is None:
        raise AppError("resource_not_found", status_code=404)

    if resource.publish_status != "pending_review":
        raise AppError(
            "not_pending_review",
            status_code=400,
            detail="Resource is not pending review",
        )

    resource.publish_status = "rejected"
    resource.reviewed_by = current_user.id
    resource.reviewed_at = datetime.now(UTC)
    resource.review_note = body.note

    await log_review_event(
        db=db,
        org_id=org_id,
        resource_type=body.resource_type,
        resource_id=body.resource_id,
        resource_name=resource.name,
        action="rejected",
        actor=current_user,
        note=body.note,
    )

    await db.commit()
    return ApiResponse(
        data={
            "resource_type": body.resource_type,
            "resource_id": body.resource_id,
            "publish_status": "rejected",
        }
    )


# ---------------------------------------------------------------------------
# Review through an outside approval system (``fim_one.web.review_webhook``)
# ---------------------------------------------------------------------------


class ReviewWebhookUpdate(BaseModel):
    url: str
    # A new secret is made when the organization has none, or when asked.
    rotate_secret: bool = False


async def _org_for_review(org_id: str, db: AsyncSession) -> Any:
    from fim_one.db.models.organization import Organization

    org = (
        await db.execute(select(Organization).where(Organization.id == org_id))
    ).scalar_one_or_none()
    if org is None:
        raise AppError("org_not_found", status_code=404)
    return org


async def _webhook_view(org: Any, db: AsyncSession, secret: str | None = None) -> dict[str, Any]:
    from fim_one.web.review_webhook import callback_url

    configured_by = None
    if org.review_webhook_configured_by:
        configured_by = (
            await db.execute(
                select(User.username).where(User.id == org.review_webhook_configured_by)
            )
        ).scalar_one_or_none()
    at = org.review_webhook_configured_at
    if at is not None and at.tzinfo is None:
        # SQLite gives the stored value back without its zone; it is UTC.
        at = at.replace(tzinfo=UTC)
    view: dict[str, Any] = {
        "configured": bool(org.review_webhook_url),
        "has_secret": bool(org.review_webhook_secret),
        "callback_url": callback_url(org.id),
        "configured_by": configured_by,
        "configured_at": at.isoformat() if at is not None else None,
    }
    if secret is not None:
        # Shown once, when it is made.
        view["secret"] = secret
    return view


async def _validated_review_url(url: str) -> str:
    from fim_one.web.api.admin_alert_webhooks import _validated_url

    try:
        return await _validated_url(url)
    except AppError as exc:
        code = (
            "review_webhook_url_not_allowed"
            if exc.error_code == "alert_webhook_url_not_allowed"
            else "review_webhook_url_invalid"
        )
        raise AppError(code, status_code=400) from None


@router.get("/webhook", response_model=ApiResponse)
async def get_review_webhook(
    org_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Whether the organization's reviews go to an outside system (never the address)."""
    await _check_review_permission(org_id, current_user, db)
    return ApiResponse(data=await _webhook_view(await _org_for_review(org_id, db), db))


@router.put("/webhook", response_model=ApiResponse)
async def put_review_webhook(
    org_id: str,
    body: ReviewWebhookUpdate,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Send the organization's review requests to *url* (https, a public host).

    The answer carries the signing secret once, when one is made.
    """
    from fim_one.core.audit import actions
    from fim_one.core.audit import writer as audit
    from fim_one.web.review_webhook import new_secret

    await _check_review_permission(org_id, current_user, db)
    org = await _org_for_review(org_id, db)
    url = await _validated_review_url(body.url)
    secret: str | None = None
    if body.rotate_secret or not org.review_webhook_secret:
        secret = new_secret()
        org.review_webhook_secret = secret
        # Whoever made the secret is the reviewer the callbacks are trusted
        # for. Changing only the address leaves both as they are: a secret
        # made by someone who has since left stays refused until rotated.
        org.review_webhook_configured_by = current_user.id
        org.review_webhook_configured_at = datetime.now(UTC)
    org.review_webhook_url = url
    await audit.record(
        actions.ORG_UPDATE,
        actor=audit.actor_of(current_user),
        org_id=org_id,
        target_type="organization",
        target_id=org_id,
        target_label=org.name,
        changes={
            "review_webhook_url": {"changed": True},
            **({"review_webhook_secret": {"changed": True}} if secret else {}),
        },
        db=db,
    )
    await db.commit()
    view = await _webhook_view(org, db, secret)
    # The secret still belongs to someone else: said, not forced.
    view["secret_made_by_other"] = (
        secret is None and org.review_webhook_configured_by != current_user.id
    )
    return ApiResponse(data=view)


@router.delete("/webhook", response_model=ApiResponse)
async def delete_review_webhook(
    org_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Stop sending review requests out; reviews stay in the portal."""
    from fim_one.core.audit import actions
    from fim_one.core.audit import writer as audit

    await _check_review_permission(org_id, current_user, db)
    org = await _org_for_review(org_id, db)
    if org.review_webhook_url or org.review_webhook_secret:
        org.review_webhook_url = None
        org.review_webhook_secret = None
        org.review_webhook_configured_by = None
        org.review_webhook_configured_at = None
        await audit.record(
            actions.ORG_UPDATE,
            actor=audit.actor_of(current_user),
            org_id=org_id,
            target_type="organization",
            target_id=org_id,
            target_label=org.name,
            changes={
                "review_webhook_url": {"changed": True},
                "review_webhook_secret": {"changed": True},
            },
            db=db,
        )
        await db.commit()
    return ApiResponse(data=await _webhook_view(org, db))


callback_router = APIRouter(prefix="/api/review-callbacks", tags=["reviews"])

# Longest callback body read.
_CALLBACK_MAX_BYTES = 16_384


class ReviewCallback(BaseModel):
    # The request's id, sent back as it came.
    delivery_id: str
    resource_type: str
    resource_id: str
    decision: str  # "approve" | "reject"
    note: str | None = None
    reviewer: str | None = None


async def _bounded_body(request: Request) -> bytes:
    """The request body, refused (413) past :data:`_CALLBACK_MAX_BYTES` without reading on."""
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > _CALLBACK_MAX_BYTES:
                raise AppError("review_callback_too_large", status_code=413)
        except ValueError:
            raise AppError("review_callback_invalid", status_code=400) from None
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > _CALLBACK_MAX_BYTES:
            raise AppError("review_callback_too_large", status_code=413)
        chunks.append(chunk)
    return b"".join(chunks)


async def _configurer_may_review(org: Any, db: AsyncSession) -> bool:
    """Whether the person who set the webhook up is active and may still manage reviews."""
    user_id = org.review_webhook_configured_by
    if not user_id:
        return False
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if user is None or not user.is_active:
        return False
    try:
        await _check_review_permission(org.id, user, db)
    except HTTPException:
        return False
    return True


@callback_router.post("/{org_id}", response_model=ApiResponse)
async def review_callback(
    org_id: str,
    request: Request,
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """An outside approval system's decision on a resource waiting for review.

    Signed like the request it answers (``X-FIM-Timestamp``,
    ``X-FIM-Signature``) with the organization's webhook secret. 401 when
    the organization has no webhook, the signature does not match or the
    timestamp is too old; 409 when the resource is no longer pending.
    """
    from fim_one.core.audit import writer as audit
    from fim_one.core.audit.events import Actor
    from fim_one.web.alerts import SIGNATURE_HEADER, TIMESTAMP_HEADER
    from fim_one.web.review_webhook import verify_signature

    raw = await _bounded_body(request)
    from fim_one.db.models.organization import Organization

    org = (
        await db.execute(select(Organization).where(Organization.id == org_id))
    ).scalar_one_or_none()
    secret = org.review_webhook_secret if org is not None else None
    if not secret or not verify_signature(
        secret,
        request.headers.get(TIMESTAMP_HEADER),
        raw,
        request.headers.get(SIGNATURE_HEADER),
    ):
        # One answer for an unknown organization, no webhook and a bad
        # signature: the caller learns nothing about which it was.
        raise AppError("review_callback_unauthorized", status_code=401)
    # The secret is trusted while the person who set it up may still review.
    if not await _configurer_may_review(org, db):
        raise AppError("review_callback_unauthorized", status_code=401)
    try:
        body = ReviewCallback.model_validate_json(raw)
    except ValueError:
        raise AppError("review_callback_invalid", status_code=422) from None
    if body.decision not in ("approve", "reject"):
        raise AppError("review_callback_invalid", status_code=422)

    model = _get_model(body.resource_type)
    resource = (
        await db.execute(
            select(model).where(model.id == body.resource_id, model.org_id == org_id)
        )
    ).scalar_one_or_none()
    if resource is None:
        raise AppError("resource_not_found", status_code=404)
    if resource.publish_status != "pending_review":
        raise AppError(
            "not_pending_review", status_code=409, detail="Resource is not pending review"
        )
    from fim_one.web.review_webhook import claim_delivery

    if not await claim_delivery(
        db,
        org_id=org_id,
        resource_type=body.resource_type,
        resource_id=body.resource_id,
        delivery_id=body.delivery_id,
    ):
        # Answered already, or an answer to an earlier request of a
        # resource that was resubmitted or edited since.
        raise AppError(
            "review_delivery_not_current",
            status_code=409,
            detail="This decision answers a review request that is no longer open",
        )
    status = "approved" if body.decision == "approve" else "rejected"
    note = (body.note or "")[:2000] or None
    resource.publish_status = status
    resource.reviewed_by = None
    resource.reviewed_at = datetime.now(UTC)
    resource.review_note = note
    reviewer = (body.reviewer or "").strip()[:80]
    await audit.record_review(
        db,
        org_id=org_id,
        resource_type=body.resource_type,
        resource_id=body.resource_id,
        resource_name=resource.name,
        action=status,
        actor=Actor(
            user_id=None,
            label=f"{reviewer} (external)" if reviewer else "external reviewer",
            kind="external",
        ),
        note=note,
    )
    await db.commit()
    return ApiResponse(
        data={
            "resource_type": body.resource_type,
            "resource_id": body.resource_id,
            "publish_status": status,
        }
    )
