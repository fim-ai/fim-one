"""Which skills a call may use, and which version of each it gets.

**Three switches, all must be on.** This module is the one place that
decides it (chat, the planner and ``read_skill`` all come through here):

1. *Platform*: ``Skill.platform_enabled``, the platform administrator's
   switch.
2. *Organization*: a ``skill_org_settings`` row with ``enabled = false``
   switches a skill off when it is the row of the organization the skill
   is published to (for everyone using it through that publication), or,
   for a Market skill, of an organization the user belongs to that a
   platform administrator has allowed to narrow what its members use
   (:func:`fim_one.core.assembly.org_units.narrowing_org_ids`). Belonging
   to an organization is not enough: anyone can create one and add anyone
   to it. No row means on.
3. *Personal*: what the user may use at all — their own skills and the
   ones they hold a subscription to while still shared, switched on by the
   owner (``Skill.is_active``). This is the assembly layer's use-time rule
   (:func:`fim_one.core.assembly.visibility.list_usable`).

**Canary rollout.** A skill with ``canary_version`` and a
``canary_percent`` above 0 gives that version to the users whose bucket is
below the percentage, and the current content to everyone else. Starting a
rollout of a published skill in an organization that reviews skills sends
it back to review (``web/api/skills.py``); while it waits for review or was
rejected, no canary version is handed out. The
bucket (0-99) comes from a hash of the skill id and the user id, so a user
stays on the same side across turns and processes. A canary version that
no longer exists falls back to the current content.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from fim_one.core.assembly.principal import CallContext
    from fim_one.db.models.skill import Skill

__all__ = [
    "SkillView",
    "disabled_by_org",
    "load_skill_file",
    "rollout_bucket",
    "skill_views",
    "usable_skill_ids",
]


@dataclass(frozen=True)
class SkillView:
    """A skill as one user gets it: the current content or the canary version."""

    id: str
    name: str
    description: str | None
    content: str
    script: str | None = None
    script_type: str | None = None
    resource_refs: list[dict[str, Any]] = field(default_factory=list)
    files: list[dict[str, Any]] = field(default_factory=list)
    version_number: int | None = None
    canary: bool = False


def rollout_bucket(skill_id: str, user_id: str) -> int:
    """The user's bucket for one skill's rollout, 0-99, stable across processes."""
    digest = hashlib.sha256(f"{skill_id}:{user_id}".encode()).digest()
    return int.from_bytes(digest[:4], "big") % 100


# Review states in which a canary version is not handed out: what a
# reviewer has not approved reaches nobody through a rollout.
_UNREVIEWED = frozenset({"pending_review", "rejected"})


def in_canary(skill: Skill, user_id: str) -> bool:
    percent = skill.canary_percent or 0
    return (
        skill.publish_status not in _UNREVIEWED
        and skill.canary_version is not None
        and percent > 0
        and rollout_bucket(skill.id, user_id) < percent
    )


async def disabled_by_org(
    session: AsyncSession, user_id: str, skills: Sequence[Skill]
) -> set[str]:
    """The ids among *skills* an organization switched off for *user_id* (rule 2)."""
    if not skills:
        return set()
    from fim_one.core.assembly.org_units import narrowing_org_ids
    from fim_one.core.assembly.visibility import MARKET_ORG_ID
    from fim_one.db.models.skill import SkillOrgSetting

    by_id = {s.id: s for s in skills}
    rows = (
        await session.execute(
            select(SkillOrgSetting.skill_id, SkillOrgSetting.org_id).where(
                SkillOrgSetting.skill_id.in_(list(by_id)),
                SkillOrgSetting.enabled == False,  # noqa: E712
            )
        )
    ).all()
    if not rows:
        return set()
    off = {skill_id for skill_id, org_id in rows if org_id == by_id[skill_id].org_id}
    elsewhere = [
        (skill_id, org_id)
        for skill_id, org_id in rows
        if skill_id not in off and by_id[skill_id].org_id == MARKET_ORG_ID
    ]
    if elsewhere:
        narrowing = await narrowing_org_ids(session, user_id)
        off |= {skill_id for skill_id, org_id in elsewhere if org_id in narrowing}
    return off


async def _enabled(session: AsyncSession, user_id: str, skills: Sequence[Skill]) -> list[Skill]:
    """*skills* with every switch on (rules 1 and 2; rule 3 is the caller's query)."""
    on = [s for s in skills if s.platform_enabled and s.is_active]
    off = await disabled_by_org(session, user_id, on)
    return [s for s in on if s.id not in off]


async def usable_skill_ids(session: AsyncSession, ctx: CallContext) -> list[str]:
    """The skills this call may use, all three switches on."""
    from fim_one.core.assembly.visibility import ResourceKind, list_usable

    rows = await list_usable(session, ctx, ResourceKind.SKILL)
    return [s.id for s in await _enabled(session, ctx.principal.user_id, rows)]


async def skill_views(
    session: AsyncSession, skill_ids: Sequence[str], user_id: str
) -> list[SkillView]:
    """The usable skills among *skill_ids* as *user_id* gets them, by name."""
    from fim_one.db.models.skill import Skill, SkillVersion

    if not skill_ids:
        return []
    skills = list(
        (await session.execute(select(Skill).where(Skill.id.in_(list(skill_ids))))).scalars()
    )
    skills = await _enabled(session, user_id, skills)
    wanted = {(s.id, s.canary_version) for s in skills if in_canary(s, user_id)}
    canary: dict[str, SkillVersion] = {}
    if wanted:
        for version in (
            await session.execute(
                select(SkillVersion).where(SkillVersion.skill_id.in_([sid for sid, _ in wanted]))
            )
        ).scalars():
            if (version.skill_id, version.version_number) in wanted:
                canary[version.skill_id] = version

    views: list[SkillView] = []
    for skill in skills:
        chosen = canary.get(skill.id)
        if chosen is not None:
            snap = chosen.snapshot or {}
            views.append(
                SkillView(
                    id=skill.id,
                    name=str(snap.get("name") or skill.name),
                    description=snap.get("description"),
                    content=str(snap.get("content") or ""),
                    script=snap.get("script"),
                    script_type=snap.get("script_type"),
                    resource_refs=list(snap.get("resource_refs") or []),
                    files=list(snap.get("files") or []),
                    version_number=chosen.version_number,
                    canary=True,
                )
            )
        else:
            views.append(
                SkillView(
                    id=skill.id,
                    name=skill.name,
                    description=skill.description,
                    content=skill.content or "",
                    script=skill.script,
                    script_type=skill.script_type,
                    resource_refs=list(skill.resource_refs or []),
                    files=list(skill.files or []),
                )
            )
    views.sort(key=lambda v: v.name)
    return views


async def load_skill_file(session: AsyncSession, view: SkillView, path: str) -> bytes | None:
    """The bytes of one of *view*'s attached files, or ``None`` when it has no such file."""
    from fim_one.db.models.skill import SkillBlob

    entry = next((f for f in view.files if f.get("path") == path), None)
    if entry is None:
        return None
    blob = (
        await session.execute(
            select(SkillBlob.content).where(
                SkillBlob.skill_id == view.id, SkillBlob.sha256 == entry.get("sha256")
            )
        )
    ).scalar_one_or_none()
    return bytes(blob) if blob is not None else None
