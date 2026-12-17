"""Skill CRUD endpoints with publish/unpublish lifecycle."""

from __future__ import annotations

import math
from typing import Any
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core.audit import actions
from fim_one.db import get_session
from fim_one.web.exceptions import AppError
from fim_one.web.audit_events import (
    record_resource,
    record_resource_change,
    record_unpublish_by_other,
    snapshot,
)
from fim_one.web.auth import get_current_user, get_user_org_ids
from fim_one.web.platform import MARKET_ORG_ID, is_market_org
from fim_one.db.models import User
from fim_one.db.models.skill import Skill
from fim_one.db.models.resource_subscription import ResourceSubscription
from fim_one.web.schemas.common import ApiResponse, PaginatedResponse, PublishRequest
from fim_one.web.schemas.skill import SkillCreate, SkillForkRequest, SkillResponse, SkillUpdate
from fim_one.web.visibility import build_visibility_filter
from fim_one.web.services.feature_flags import require_skills_enabled

# The whole Skills module is soft-shelvable (off by default). Gating at the
# router level means every endpoint 404s in lock-step when an admin has not
# enabled the module — no per-handler drift.
router = APIRouter(
    prefix="/api/skills",
    tags=["skills"],
    dependencies=[Depends(require_skills_enabled)],
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _skill_to_response(skill: Skill, *, is_owner: bool) -> SkillResponse:
    # Non-owners: strip internal content (SOP content and script are IP)
    if is_owner:
        content = skill.content
        script = skill.script
    else:
        content = None
        script = None
    return SkillResponse(
        id=skill.id,
        user_id=skill.user_id,
        name=skill.name,
        description=skill.description,
        content=content,
        script=script,
        script_type=skill.script_type,
        forked_from=getattr(skill, "forked_from", None),
        visibility=getattr(skill, "visibility", "personal"),
        org_id=getattr(skill, "org_id", None),
        is_active=skill.is_active,
        status=skill.status,
        publish_status=getattr(skill, "publish_status", None),
        published_at=(
            skill.published_at.isoformat()
            if skill.published_at
            else None
        ),
        reviewed_by=getattr(skill, "reviewed_by", None),
        reviewed_at=(
            skill.reviewed_at.isoformat()
            if skill.reviewed_at
            else None
        ),
        review_note=getattr(skill, "review_note", None),
        resource_refs=getattr(skill, "resource_refs", None),
        created_at=skill.created_at.isoformat() if skill.created_at else "",
        updated_at=skill.updated_at.isoformat() if skill.updated_at else None,
    )


async def _get_owned_skill(
    skill_id: str,
    user_id: str,
    db: AsyncSession,
) -> Skill:
    """Fetch a skill that the user owns."""
    result = await db.execute(
        select(Skill).where(Skill.id == skill_id, Skill.user_id == user_id)
    )
    skill = result.scalar_one_or_none()
    if skill is None:
        raise AppError("skill_not_found", status_code=404)
    return skill


async def _get_accessible_skill(
    skill_id: str,
    user_id: str,
    db: AsyncSession,
) -> Skill:
    """Fetch a skill the user owns, org-shared, or Market-installed."""
    from fim_one.web.visibility import resolve_visibility
    vis_filter, _, _ = await resolve_visibility(Skill, user_id, "skill", db)
    result = await db.execute(
        select(Skill).where(Skill.id == skill_id, vis_filter)
    )
    skill = result.scalar_one_or_none()
    if skill is None:
        raise AppError("skill_not_found", status_code=404)
    return skill


# ---------------------------------------------------------------------------
# CRUD endpoints
# ---------------------------------------------------------------------------


# What an audit record compares of a skill: whether it is on. Its text and
# script are content.
SKILL_AUDITED_FIELDS = ("is_active",)


async def _validate_resource_refs(
    user_id: str, resource_refs: list[dict[str, Any]] | None, db: AsyncSession
) -> None:
    """What a skill references must be usable by its author.

    Connectors, MCP servers, agents and knowledge bases follow the rule an
    agent's bindings do (``use_clause_for``): the author owns it, or holds a
    subscription to one that is still shared. A reference is what a
    subscriber to the skill is later given access to, so an id the author
    could not use must not be stored.

    Raises HTTP 403 naming the kind of the first reference that fails.
    """
    if not resource_refs:
        return
    from fim_one.core.assembly.visibility import ResourceKind, use_clause_for
    from fim_one.db.models.agent import Agent
    from fim_one.db.models.connector import Connector
    from fim_one.db.models.knowledge_base import KnowledgeBase
    from fim_one.db.models.mcp_server import MCPServer

    kinds: dict[str, tuple[Any, ResourceKind]] = {
        "connector": (Connector, ResourceKind.CONNECTOR),
        "mcp_server": (MCPServer, ResourceKind.MCP_SERVER),
        "knowledge_base": (KnowledgeBase, ResourceKind.KNOWLEDGE_BASE),
        "agent": (Agent, ResourceKind.AGENT),
    }
    wanted: dict[str, set[str]] = {}
    for ref in resource_refs:
        if not isinstance(ref, dict):
            continue
        ref_type, ref_id = ref.get("type"), ref.get("id")
        if isinstance(ref_type, str) and ref_type in kinds and isinstance(ref_id, str) and ref_id:
            wanted.setdefault(ref_type, set()).add(ref_id)
    for ref_type, ids in wanted.items():
        model, kind = kinds[ref_type]
        clause = await use_clause_for(db, kind, user_id)
        usable = await db.execute(
            select(func.count()).select_from(model).where(model.id.in_(ids), clause)
        )
        if usable.scalar_one() != len(ids):
            raise AppError(f"{ref_type}_ownership_denied", status_code=403)


@router.post("", response_model=ApiResponse)
async def create_skill(
    body: SkillCreate,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    await _validate_resource_refs(current_user.id, body.resource_refs, db)
    skill = Skill(
        user_id=current_user.id,
        name=body.name,
        description=body.description,
        content=body.content,
        script=body.script,
        script_type=body.script_type,
        is_active=body.is_active,
        resource_refs=body.resource_refs,
        status="draft",
    )
    db.add(skill)
    await record_resource(db, current_user, actions.SKILL_CREATE, "skill", skill)
    await db.commit()
    result = await db.execute(select(Skill).where(Skill.id == skill.id))
    skill = result.scalar_one()
    return ApiResponse(data=_skill_to_response(skill, is_owner=True).model_dump())


@router.get("", response_model=PaginatedResponse)
async def list_skills(
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse:
    user_org_ids = await get_user_org_ids(current_user.id, db)

    # Get subscribed skill IDs with org_id for source tagging
    sub_result = await db.execute(
        select(ResourceSubscription.resource_id, ResourceSubscription.org_id).where(
            ResourceSubscription.user_id == current_user.id,
            ResourceSubscription.resource_type == "skill",
        )
    )
    sub_rows = sub_result.all()
    subscribed_skill_ids = [r.resource_id for r in sub_rows]
    sub_org_map = {r.resource_id: r.org_id for r in sub_rows}

    base = select(Skill).where(
        build_visibility_filter(
            Skill, current_user.id, user_org_ids, subscribed_ids=subscribed_skill_ids
        ),
    )

    count_result = await db.execute(
        select(func.count()).select_from(base.subquery())
    )
    total = count_result.scalar_one()

    result = await db.execute(
        base.order_by(Skill.created_at.desc())
        .offset((page - 1) * size)
        .limit(size)
    )
    skills = result.scalars().all()

    subscribed_skill_ids_set = set(subscribed_skill_ids)
    items = []
    for s in skills:
        _is_owner = s.user_id == current_user.id
        resp = _skill_to_response(s, is_owner=_is_owner)
        if _is_owner:
            resp.source = "own"
        elif s.id in subscribed_skill_ids_set:
            sub_org_id = sub_org_map.get(s.id)
            resp.source = "market" if sub_org_id == MARKET_ORG_ID else "org"
        else:
            resp.source = "org"  # fallback, should not be reached
        items.append(resp.model_dump())

    return PaginatedResponse(
        items=items,
        total=total,
        page=page,
        size=size,
        pages=math.ceil(total / size) if total else 0,
    )


@router.get("/{skill_id}", response_model=ApiResponse)
async def get_skill(
    skill_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    skill = await _get_accessible_skill(skill_id, current_user.id, db)
    _is_owner = skill.user_id == current_user.id
    return ApiResponse(data=_skill_to_response(skill, is_owner=_is_owner).model_dump())


@router.put("/{skill_id}", response_model=ApiResponse)
async def update_skill(
    skill_id: str,
    body: SkillUpdate,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    skill = await _get_owned_skill(skill_id, current_user.id, db)
    before = snapshot(skill, SKILL_AUDITED_FIELDS)

    update_data = body.model_dump(exclude_unset=True)
    if "resource_refs" in update_data:
        # Only what this save adds: the form sends every reference with each
        # save, and one stored before this check existed must not block an
        # unrelated edit.
        stored = {
            (r.get("type"), r.get("id"))
            for r in (skill.resource_refs or [])
            if isinstance(r, dict)
        }
        added = [
            r
            for r in (update_data["resource_refs"] or [])
            if isinstance(r, dict) and (r.get("type"), r.get("id")) not in stored
        ]
        await _validate_resource_refs(current_user.id, added, db)
    for field, value in update_data.items():
        setattr(skill, field, value)

    content_changed = bool(update_data.keys() - {"is_active"})
    if content_changed:
        from fim_one.web.publish_review import check_edit_revert

        reverted = await check_edit_revert(skill, db)
    else:
        reverted = False

    await record_resource_change(
        db, current_user, actions.SKILL_UPDATE, "skill", skill, before
    )
    await db.commit()
    result = await db.execute(select(Skill).where(Skill.id == skill.id))
    skill = result.scalar_one()
    data = _skill_to_response(skill, is_owner=True).model_dump()
    if reverted:
        data["publish_status_reverted"] = True
    return ApiResponse(data=data)


@router.delete("/{skill_id}", response_model=ApiResponse)
async def delete_skill(
    skill_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    skill = await _get_owned_skill(skill_id, current_user.id, db)
    from fim_one.web.api.market import purge_resource_subscriptions

    await purge_resource_subscriptions(
        db, resource_type="skill", resource_id=skill_id
    )
    await record_resource(db, current_user, actions.SKILL_DELETE, "skill", skill)
    await db.delete(skill)
    await db.commit()
    return ApiResponse(data={"deleted": skill_id})


# ---------------------------------------------------------------------------
# Fork (clone)
# ---------------------------------------------------------------------------


@router.post("/{skill_id}/fork", response_model=ApiResponse)
async def fork_skill(
    skill_id: str,
    body: SkillForkRequest | None = None,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Clone an existing skill for the current user.

    Copies all content fields but NOT org_id or publish_status.
    The forked skill is set to personal/draft ownership.
    Only the owner of the source skill can fork it.
    """
    source = await _get_accessible_skill(skill_id, current_user.id, db)
    if source.user_id != current_user.id:
        raise AppError("fork_denied", status_code=403, detail="Only the owner can fork this resource")

    fork_name = (body.name if body and body.name else f"{source.name} (Copy)")[:200]

    forked = Skill(
        user_id=current_user.id,
        name=fork_name,
        description=source.description,
        content=source.content,
        script=source.script,
        script_type=source.script_type,
        resource_refs=source.resource_refs,
        is_active=True,
        status="draft",
        forked_from=source.id,
        visibility="personal",
        org_id=None,
        publish_status=None,
    )
    db.add(forked)
    await record_resource(
        db, current_user, actions.SKILL_CREATE, "skill", forked, detail=f"fork of {source.id}"
    )
    await db.commit()

    result = await db.execute(
        select(Skill).where(Skill.id == forked.id)
    )
    forked = result.scalar_one()
    return ApiResponse(data=_skill_to_response(forked, is_owner=True).model_dump())


# ---------------------------------------------------------------------------
# Publish / Unpublish / Resubmit / Toggle
# ---------------------------------------------------------------------------


@router.post("/{skill_id}/publish", response_model=ApiResponse)
async def publish_skill(
    skill_id: str,
    body: PublishRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Publish skill to org or global scope."""
    skill = await _get_owned_skill(skill_id, current_user.id, db)

    if body.scope == "org":
        if not body.org_id:
            raise AppError("org_id_required", status_code=400)
        from fim_one.web.auth import require_org_member

        if not is_market_org(body.org_id):
            await require_org_member(body.org_id, current_user, db)
        skill.visibility = "org"
        skill.org_id = body.org_id
        from fim_one.web.publish_review import apply_publish_status

        await apply_publish_status(skill, body.org_id, db, resource_type="skill", publisher_id=current_user.id)
    else:
        raise AppError("invalid_scope", status_code=400)

    skill.published_at = datetime.now(UTC)
    skill.status = "published"

    # Audit log: submitted (org scope only)
    if body.scope == "org" and body.org_id:
        from fim_one.web.api.reviews import log_review_event

        await log_review_event(
            db=db,
            org_id=body.org_id,
            resource_type="skill",
            resource_id=skill.id,
            resource_name=skill.name,
            action="submitted",
            actor=current_user,
        )

    await db.commit()
    await db.refresh(skill)

    return ApiResponse(data=_skill_to_response(skill, is_owner=True).model_dump())


@router.post("/{skill_id}/resubmit", response_model=ApiResponse)
async def resubmit_skill(
    skill_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Resubmit a rejected skill for review."""
    skill = await _get_owned_skill(skill_id, current_user.id, db)
    if skill.publish_status != "rejected":
        raise AppError("not_rejected", status_code=400)
    skill.publish_status = "pending_review"
    skill.reviewed_by = None
    skill.reviewed_at = None
    skill.review_note = None

    if skill.org_id:
        from fim_one.web.api.reviews import log_review_event

        await log_review_event(
            db=db,
            org_id=skill.org_id,
            resource_type="skill",
            resource_id=skill.id,
            resource_name=skill.name,
            action="resubmitted",
            actor=current_user,
        )

    await db.commit()
    await db.refresh(skill)
    return ApiResponse(data=_skill_to_response(skill, is_owner=True).model_dump())


@router.post("/{skill_id}/unpublish", response_model=ApiResponse)
async def unpublish_skill(
    skill_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Revert skill to personal visibility."""
    result = await db.execute(select(Skill).where(Skill.id == skill_id))
    skill = result.scalar_one_or_none()
    if skill is None:
        raise AppError("skill_not_found", status_code=404)

    is_owner = skill.user_id == current_user.id
    is_admin = current_user.is_admin
    is_org_admin = False

    if skill.visibility == "org" and skill.org_id and not is_owner:
        from fim_one.web.auth import user_is_org_admin

        is_org_admin = await user_is_org_admin(skill.org_id, current_user, db)

    if not (is_owner or is_admin or is_org_admin):
        raise AppError("unpublish_denied", status_code=403)

    # Log BEFORE clearing org_id
    await record_unpublish_by_other(
        db, current_user, actions.SKILL_UNPUBLISH_BY_ADMIN, "skill", skill
    )
    if skill.org_id:
        from fim_one.web.api.reviews import log_review_event

        await log_review_event(
            db=db,
            org_id=skill.org_id,
            resource_type="skill",
            resource_id=skill.id,
            resource_name=skill.name,
            action="unpublished",
            actor=current_user,
        )

    skill.visibility = "personal"
    skill.org_id = None
    skill.published_at = None
    skill.publish_status = None
    skill.status = "draft"

    await db.commit()
    await db.refresh(skill)
    return ApiResponse(data=_skill_to_response(skill, is_owner=skill.user_id == current_user.id).model_dump())


@router.post("/{skill_id}/toggle", response_model=ApiResponse)
async def toggle_skill(
    skill_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Toggle skill is_active status."""
    skill = await _get_owned_skill(skill_id, current_user.id, db)
    before = snapshot(skill, SKILL_AUDITED_FIELDS)
    skill.is_active = not skill.is_active
    await record_resource_change(db, current_user, actions.SKILL_UPDATE, "skill", skill, before)
    await db.commit()
    await db.refresh(skill)
    return ApiResponse(data=_skill_to_response(skill, is_owner=True).model_dump())
