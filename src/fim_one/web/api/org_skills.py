"""An organization's switches for skills.

An organization member holding ``skills.manage`` switches a skill off (or
back on) for the organization: a skill published to the organization, or
one from the Market. Off, it is unusable for every member of the
organization and for everyone using it through its publication there (see
:mod:`fim_one.core.skills.runtime`, rule 2). No row means on.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core import org_permissions as perms
from fim_one.core.audit import actions
from fim_one.db import get_session
from fim_one.db.models import User
from fim_one.db.models.skill import Skill, SkillOrgSetting
from fim_one.web.audit_events import record_resource
from fim_one.web.auth import get_current_user, require_org_permission
from fim_one.web.exceptions import AppError
from fim_one.web.platform import MARKET_ORG_ID
from fim_one.web.schemas.common import ApiResponse
from fim_one.web.services.feature_flags import require_skills_enabled

router = APIRouter(
    prefix="/api/orgs/{org_id}/skills",
    tags=["organizations"],
    dependencies=[Depends(require_skills_enabled)],
)

# The list shows at most this many skills.
MAX_LISTED = 500


class OrgSkillSwitch(BaseModel):
    enabled: bool


def _switchable(org_id: str) -> Any:
    """Skills the organization may switch: published to it, or from the Market."""
    return or_(
        Skill.org_id == org_id,
        Skill.org_id == MARKET_ORG_ID,
        Skill.id.in_(select(SkillOrgSetting.skill_id).where(SkillOrgSetting.org_id == org_id)),
    )


@router.get("", response_model=ApiResponse)
async def list_org_skills(
    org_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    await require_org_permission(org_id, current_user, db, perms.SKILLS_MANAGE)
    skills = list(
        (
            await db.execute(
                select(Skill).where(_switchable(org_id)).order_by(Skill.name).limit(MAX_LISTED)
            )
        ).scalars()
    )
    settings = {
        row.skill_id: row
        for row in (
            await db.execute(
                select(SkillOrgSetting).where(
                    SkillOrgSetting.org_id == org_id,
                    SkillOrgSetting.skill_id.in_([s.id for s in skills]),
                )
            )
        ).scalars()
    }
    items = []
    for skill in skills:
        row = settings.get(skill.id)
        items.append(
            {
                "id": skill.id,
                "name": skill.name,
                "description": skill.description,
                "source": "market" if skill.org_id == MARKET_ORG_ID else "org",
                "enabled": row.enabled if row else True,
                "platform_enabled": bool(skill.platform_enabled),
                "is_active": bool(skill.is_active),
                "updated_at": row.updated_at.isoformat() if row and row.updated_at else None,
            }
        )
    return ApiResponse(data={"items": items})


@router.put("/{skill_id}", response_model=ApiResponse)
async def set_org_skill(
    org_id: str,
    skill_id: str,
    body: OrgSkillSwitch,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    await require_org_permission(org_id, current_user, db, perms.SKILLS_MANAGE)
    skill = (
        await db.execute(select(Skill).where(Skill.id == skill_id, _switchable(org_id)))
    ).scalar_one_or_none()
    if skill is None:
        raise AppError("skill_not_found", status_code=404)
    row = (
        await db.execute(
            select(SkillOrgSetting).where(
                SkillOrgSetting.org_id == org_id, SkillOrgSetting.skill_id == skill_id
            )
        )
    ).scalar_one_or_none()
    if row is None:
        row = SkillOrgSetting(org_id=org_id, skill_id=skill_id, enabled=body.enabled)
        db.add(row)
    row.enabled = body.enabled
    row.updated_by = current_user.id
    row.updated_at = datetime.now(UTC)
    await record_resource(
        db,
        current_user,
        actions.SKILL_UPDATE,
        "skill",
        skill,
        org_id=org_id,
        detail="organization switch on" if body.enabled else "organization switch off",
    )
    await db.commit()
    return ApiResponse(data={"id": skill_id, "enabled": body.enabled})
