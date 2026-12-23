"""Skill CRUD endpoints with publish/unpublish lifecycle."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from fastapi.responses import Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core.audit import actions
from fim_one.core.skills.package import MAX_ARCHIVE_BYTES, PackageError, SkillPackage, parse_package
from fim_one.db import get_session
from fim_one.db.models import User
from fim_one.db.models.resource_subscription import ResourceSubscription
from fim_one.db.models.skill import Skill, SkillBlob, SkillVersion
from fim_one.web.audit_events import (
    record_resource,
    record_resource_change,
    record_unpublish_by_other,
    snapshot,
)
from fim_one.web.auth import get_current_user, get_user_org_ids
from fim_one.web.exceptions import AppError
from fim_one.web.platform import MARKET_ORG_ID, is_market_org
from fim_one.web.schemas.common import ApiResponse, PaginatedResponse, PublishRequest
from fim_one.web.schemas.skill import (
    SkillCreate,
    SkillForkRequest,
    SkillResponse,
    SkillRolloutRequest,
    SkillUpdate,
    SkillVersionDetail,
    SkillVersionDiff,
    SkillVersionSummary,
)
from fim_one.web.services import skill_versions
from fim_one.web.services.feature_flags import require_skills_enabled
from fim_one.web.visibility import build_visibility_filter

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
        files=skill.files if is_owner else None,
        canary_version=skill.canary_version if is_owner else None,
        canary_percent=(skill.canary_percent or 0) if is_owner else 0,
        platform_enabled=bool(skill.platform_enabled),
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


async def _get_reviewable_skill(skill_id: str, user: User, db: AsyncSession) -> Skill:
    """A skill the user owns, or may review: a platform administrator, or a member
    holding ``reviews.manage`` in the organization it is published to."""
    skill = (await db.execute(select(Skill).where(Skill.id == skill_id))).scalar_one_or_none()
    if skill is None:
        raise AppError("skill_not_found", status_code=404)
    if skill.user_id == user.id or user.is_admin:
        return skill
    if skill.org_id and not is_market_org(skill.org_id):
        from fim_one.core import org_permissions as perms
        from fim_one.web.auth import user_has_org_permission

        if await user_has_org_permission(skill.org_id, user, db, perms.REVIEWS_MANAGE):
            return skill
    raise AppError("skill_not_found", status_code=404)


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


async def _apply_content(
    skill: Skill,
    update_data: dict[str, Any],
    current_user: User,
    db: AsyncSession,
    *,
    source: str = skill_versions.SOURCE_UPDATE,
    restored_from: int | None = None,
) -> bool:
    """Apply *update_data* to *skill*, keep a version, record it.

    Returns whether the change sent a published skill back to review. The
    caller commits.
    """
    before = snapshot(skill, SKILL_AUDITED_FIELDS)
    before_version = skill_versions.skill_snapshot(skill)
    for field, value in update_data.items():
        setattr(skill, field, value)

    reverted = False
    if update_data.keys() - {"is_active"}:
        from fim_one.web.publish_review import check_edit_revert

        reverted = await check_edit_revert(skill, db)
        await skill_versions.record_version(
            db, skill, source=source, before=before_version, restored_from=restored_from
        )
    if restored_from is not None or source == skill_versions.SOURCE_UPLOAD:
        # A restore or a package replaces what the skill does: always on the record.
        await record_resource(
            db, current_user, actions.SKILL_UPDATE, "skill", skill,
            detail=(
                f"restored version {restored_from}"
                if restored_from is not None
                else "uploaded a package"
            ),
        )
    else:
        await record_resource_change(
            db, current_user, actions.SKILL_UPDATE, "skill", skill, before
        )
    return reverted


async def _read_package(file: UploadFile) -> SkillPackage:
    data = await file.read(MAX_ARCHIVE_BYTES + 1)
    try:
        return parse_package(data)
    except PackageError as exc:
        raise AppError(
            "skill_package_invalid", status_code=400, detail=f"{exc.code}: {exc.detail}"
        ) from exc


def _package_values(package: SkillPackage, manifest: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "name": package.name,
        "description": package.description,
        "content": package.body,
        "script": None,
        "script_type": None,
        "files": manifest or None,
    }


async def _check_resource_refs(
    db: AsyncSession,
    user_id: str,
    refs: list[dict[str, Any]] | None,
    *,
    stored: list[dict[str, Any]] | None = None,
) -> None:
    """Refuse a reference to a resource the skill's owner cannot use.

    The same condition as binding a resource to an agent
    (``usable_reference_ids``): the owner's own, or one they are subscribed
    to while it is shared with them. References the skill already *stored*
    are not asked again, so a skill whose resource has since gone can still
    be edited; such a reference is ignored wherever dependencies are read.
    Raises 403 ``skill_reference_denied`` without saying which or why.
    """
    from fim_one.core.assembly.visibility import ResourceKind, usable_reference_ids
    from fim_one.web.dependency_analyzer import SKILL_REF_TYPES

    def _ids(items: list[dict[str, Any]] | None) -> dict[str, set[str]]:
        found: dict[str, set[str]] = {}
        for ref in items or []:
            if not isinstance(ref, dict):
                continue
            ref_type, ref_id = ref.get("type"), ref.get("id")
            if ref_type in SKILL_REF_TYPES and isinstance(ref_id, str) and ref_id:
                found.setdefault(ref_type, set()).add(ref_id)
        return found

    known = _ids(stored)
    for ref_type, ids in _ids(refs).items():
        asked = sorted(ids - known.get(ref_type, set()))
        if not asked:
            continue
        usable = await usable_reference_ids(db, ResourceKind(ref_type), user_id, asked)
        if usable != set(asked):
            raise AppError(
                "skill_reference_denied",
                status_code=403,
                detail="A referenced resource was not found or is not available to you",
            )


# ---------------------------------------------------------------------------
# CRUD endpoints
# ---------------------------------------------------------------------------


# What an audit record compares of a skill: whether it is on. Its text and
# script are content.
SKILL_AUDITED_FIELDS = ("is_active",)


@router.post("", response_model=ApiResponse)
async def create_skill(
    body: SkillCreate,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    await _check_resource_refs(db, current_user.id, body.resource_refs)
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
    await db.flush()
    await skill_versions.record_version(db, skill, source=skill_versions.SOURCE_CREATE)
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
    await _check_resource_refs(
        db, current_user.id, body.resource_refs, stored=skill.resource_refs
    )
    reverted = await _apply_content(
        skill, body.model_dump(exclude_unset=True), current_user, db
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
        files=source.files,
        is_active=True,
        status="draft",
        forked_from=source.id,
        visibility="personal",
        org_id=None,
        publish_status=None,
    )
    db.add(forked)
    await db.flush()
    hashes = [f.get("sha256") for f in (source.files or [])]
    if hashes:
        for blob in (
            await db.execute(
                select(SkillBlob).where(SkillBlob.skill_id == source.id, SkillBlob.sha256.in_(hashes))
            )
        ).scalars():
            db.add(
                SkillBlob(skill_id=forked.id, sha256=blob.sha256, size=blob.size, content=blob.content)
            )
    await skill_versions.record_version(db, forked, source=skill_versions.SOURCE_COPY)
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
        from fim_one.core import org_permissions as perms
        from fim_one.web.auth import require_org_permission

        if not is_market_org(body.org_id):
            await require_org_permission(body.org_id, current_user, db, perms.RESOURCES_PUBLISH)
        skill.visibility = "org"
        skill.org_id = body.org_id
        from fim_one.web.publish_review import apply_publish_status

        await apply_publish_status(skill, body.org_id, db, resource_type="skill", publisher_id=current_user.id)
        from fim_one.web.api.org_structure import publish_scope
        await publish_scope(
            db, current_user, org_id=body.org_id, resource_type="skill",
            resource=skill, unit_ids=body.unit_ids,
        )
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
    from fim_one.web.publish_review import require_may_resubmit

    await require_may_resubmit(skill, current_user, db)
    skill.publish_status = "pending_review"
    skill.reviewed_by = None
    skill.reviewed_at = None
    skill.review_note = None

    if skill.org_id:
        from fim_one.web.api.reviews import log_review_event
        from fim_one.web.review_webhook import announce_after_commit

        announce_after_commit(db, skill, "skill")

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
        from fim_one.core import org_permissions as perms
        from fim_one.web.auth import user_has_org_permission

        is_org_admin = await user_has_org_permission(
            skill.org_id, current_user, db, perms.RESOURCES_UNPUBLISH
        )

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

    from fim_one.web.api.org_structure import clear_scope

    await clear_scope(db, "skill", skill.id)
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


# ---------------------------------------------------------------------------
# Packages (a zip with SKILL.md and its files)
# ---------------------------------------------------------------------------


@router.post("/upload", response_model=ApiResponse)
async def upload_skill_package(
    file: UploadFile = File(...),  # noqa: B008
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Create a skill from a package; it becomes the skill's version 1."""
    package = await _read_package(file)
    skill = Skill(
        user_id=current_user.id,
        name=package.name,
        description=package.description,
        content=package.body,
        is_active=True,
        status="draft",
    )
    db.add(skill)
    await db.flush()
    skill.files = await skill_versions.store_files(db, skill.id, package.files) or None
    await skill_versions.record_version(db, skill, source=skill_versions.SOURCE_UPLOAD)
    await record_resource(db, current_user, actions.SKILL_CREATE, "skill", skill, detail="package")
    await db.commit()
    skill = (await db.execute(select(Skill).where(Skill.id == skill.id))).scalar_one()
    return ApiResponse(data=_skill_to_response(skill, is_owner=True).model_dump())


@router.post("/{skill_id}/upload", response_model=ApiResponse)
async def upload_skill_version(
    skill_id: str,
    file: UploadFile = File(...),  # noqa: B008
    activate: bool = Form(True),  # noqa: B008
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Upload a new version of a skill from a package.

    ``activate`` (default): the package becomes the skill's content. Off:
    it is only kept as a version, to be rolled out to some users
    (``PUT /rollout``) or restored later.
    """
    skill = await _get_owned_skill(skill_id, current_user.id, db)
    package = await _read_package(file)
    manifest = await skill_versions.store_files(db, skill.id, package.files)
    values = _package_values(package, manifest)
    reverted = False
    version_number: int | None
    if activate:
        reverted = await _apply_content(
            skill, values, current_user, db, source=skill_versions.SOURCE_UPLOAD
        )
        version_number = await skill_versions.current_version_number(db, skill)
    else:
        version = await skill_versions.add_version(
            db, skill, {**skill_versions.skill_snapshot(skill), **values},
            source=skill_versions.SOURCE_UPLOAD,
        )
        version_number = version.version_number
        await record_resource(
            db, current_user, actions.SKILL_UPDATE, "skill", skill,
            detail=f"uploaded version {version_number} (not activated)",
        )
    await db.commit()
    skill = (await db.execute(select(Skill).where(Skill.id == skill.id))).scalar_one()
    data = _skill_to_response(skill, is_owner=True).model_dump()
    data["version_number"] = version_number
    if reverted:
        data["publish_status_reverted"] = True
    return ApiResponse(data=data)


@router.get("/{skill_id}/files/{path:path}")
async def get_skill_file(
    skill_id: str,
    path: str,
    version: int | None = Query(None),
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> Response:
    """One attached file of the skill, for its owner or a reviewer.

    ``?version=`` reads the file from a stored version: any of them for the
    owner, as the version list is theirs alone; for a reviewer only the
    current version and the one being rolled out, which is what
    ``GET /review`` shows them.
    """
    skill = await _get_reviewable_skill(skill_id, current_user, db)
    files = skill.files or []
    if version is not None:
        if skill.user_id != current_user.id:
            rolled_out = skill.canary_version is not None and (skill.canary_percent or 0) > 0
            reviewed = {await skill_versions.current_version_number(db, skill)}
            if rolled_out:
                reviewed.add(skill.canary_version)
            if version not in reviewed:
                raise AppError("skill_version_not_found", status_code=404)
        row = await skill_versions.get_version(db, skill.id, version)
        if row is None:
            raise AppError("skill_version_not_found", status_code=404)
        files = (row.snapshot or {}).get("files") or []
    entry = next((f for f in files if f.get("path") == path), None)
    if entry is None:
        raise AppError("skill_file_not_found", status_code=404)
    content = (
        await db.execute(
            select(SkillBlob.content).where(
                SkillBlob.skill_id == skill.id, SkillBlob.sha256 == entry.get("sha256")
            )
        )
    ).scalar_one_or_none()
    if content is None:
        raise AppError("skill_file_not_found", status_code=404)
    return Response(
        content=bytes(content),
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": attachment_disposition(path.rsplit("/", 1)[-1]),
            "X-Content-Type-Options": "nosniff",
        },
    )


def attachment_disposition(name: str) -> str:
    """``Content-Disposition`` for a download: RFC 5987 ``filename*`` with an ASCII fallback."""
    fallback = "".join(
        ch if 32 <= ord(ch) < 127 and ch not in '"\\;' else "_" for ch in name
    ) or "file"
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"


@router.get("/{skill_id}/review", response_model=ApiResponse)
async def get_skill_for_review(
    skill_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """What a reviewer approves: the content, the attached files and any rolled-out version.

    For the owner, a platform administrator, or a member holding
    ``reviews.manage`` in the organization the skill is published to.
    Files are read with ``GET /{skill_id}/files/{path}`` (``?version=`` for
    the rolled-out version).
    """
    skill = await _get_reviewable_skill(skill_id, current_user, db)
    canary: dict[str, Any] | None = None
    if skill.canary_version is not None and (skill.canary_percent or 0) > 0:
        version = await skill_versions.get_version(db, skill.id, skill.canary_version)
        if version is not None:
            canary = {
                "version_number": version.version_number,
                "percent": skill.canary_percent,
                "snapshot": version.snapshot or {},
            }
    return ApiResponse(
        data={
            **_skill_to_response(skill, is_owner=True).model_dump(),
            "canary": canary,
        }
    )


# ---------------------------------------------------------------------------
# Versions and rollout
# ---------------------------------------------------------------------------


def _version_summary(version: SkillVersion) -> SkillVersionSummary:
    return SkillVersionSummary(
        id=version.id,
        version_number=version.version_number,
        source=version.source,
        restored_from=version.restored_from,
        changed_fields=list(version.changed_fields or []),
        file_count=len((version.snapshot or {}).get("files") or []),
        created_at=version.created_at.isoformat() if version.created_at else "",
    )


async def _version_or_404(db: AsyncSession, skill_id: str, number: int) -> SkillVersion:
    version = await skill_versions.get_version(db, skill_id, number)
    if version is None:
        raise AppError("skill_version_not_found", status_code=404)
    return version


@router.get("/{skill_id}/versions", response_model=ApiResponse)
async def list_skill_versions(
    skill_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """The kept versions of a skill of the caller's, newest first, and its rollout."""
    skill = await _get_owned_skill(skill_id, current_user.id, db)
    versions = list(
        (
            await db.execute(
                select(SkillVersion)
                .where(SkillVersion.skill_id == skill.id)
                .order_by(SkillVersion.version_number.desc())
            )
        ).scalars()
    )
    return ApiResponse(
        data={
            "items": [_version_summary(v).model_dump() for v in versions],
            "current_version": await skill_versions.current_version_number(db, skill),
            "canary_version": skill.canary_version,
            "canary_percent": skill.canary_percent or 0,
            "max_versions": skill_versions.MAX_VERSIONS,
        }
    )


@router.get("/{skill_id}/versions/{version_number}", response_model=ApiResponse)
async def get_skill_version(
    skill_id: str,
    version_number: int,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    skill = await _get_owned_skill(skill_id, current_user.id, db)
    version = await _version_or_404(db, skill.id, version_number)
    detail = SkillVersionDetail(
        **_version_summary(version).model_dump(),
        snapshot=version.snapshot or {},
        diff=[SkillVersionDiff(**d) for d in skill_versions.diff_against(version.snapshot or {}, skill)],
    )
    return ApiResponse(data=detail.model_dump())


@router.post("/{skill_id}/versions/{version_number}/restore", response_model=ApiResponse)
async def restore_skill_version(
    skill_id: str,
    version_number: int,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Make a version the skill's content; kept as a new version.

    A canary of the restored version ends: everyone gets it now.
    """
    skill = await _get_owned_skill(skill_id, current_user.id, db)
    version = await _version_or_404(db, skill.id, version_number)
    if skill.canary_version == version.version_number:
        skill.canary_version = None
        skill.canary_percent = 0
    reverted = await _apply_content(
        skill,
        skill_versions.restore_values(version.snapshot or {}),
        current_user,
        db,
        source=skill_versions.SOURCE_RESTORE,
        restored_from=version.version_number,
    )
    await db.commit()
    skill = (await db.execute(select(Skill).where(Skill.id == skill.id))).scalar_one()
    data = _skill_to_response(skill, is_owner=True).model_dump()
    data["restored_from"] = version.version_number
    if reverted:
        data["publish_status_reverted"] = True
    return ApiResponse(data=data)


@router.put("/{skill_id}/rollout", response_model=ApiResponse)
async def set_skill_rollout(
    skill_id: str,
    body: SkillRolloutRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Roll a version out to a share of users (stable per user), or end the canary."""
    skill = await _get_owned_skill(skill_id, current_user.id, db)
    reverted = False
    if body.canary_version is None or body.canary_percent == 0:
        skill.canary_version = None
        skill.canary_percent = 0
        detail = "canary ended"
    else:
        await _version_or_404(db, skill.id, body.canary_version)
        skill.canary_version = body.canary_version
        skill.canary_percent = body.canary_percent
        detail = f"canary version {body.canary_version} at {body.canary_percent}%"
        # A rollout hands out content no reviewer has seen: a published skill
        # in an organization that reviews skills goes back to review, as
        # after an edit.
        from fim_one.web.publish_review import check_edit_revert

        reverted = await check_edit_revert(skill, db)
    await record_resource(db, current_user, actions.SKILL_UPDATE, "skill", skill, detail=detail)
    await db.commit()
    skill = (await db.execute(select(Skill).where(Skill.id == skill.id))).scalar_one()
    data = _skill_to_response(skill, is_owner=True).model_dump()
    if reverted:
        data["publish_status_reverted"] = True
    return ApiResponse(data=data)
