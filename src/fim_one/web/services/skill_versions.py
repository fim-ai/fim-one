"""Versions of a skill's content: kept on every save or upload, compared, restored.

Follows :mod:`fim_one.web.services.agent_versions`: a version is a snapshot
of :data:`VERSIONED_FIELDS`; whether the skill is switched on, where it is
published, its review state and its rollout are not part of it. A restore
puts the content back and is kept as a new version.

An uploaded package's files are stored once per skill and content hash in
``skill_blobs``; a version names them by hash in its ``files`` list. Blobs
no kept version and not the current content refer to are removed when old
versions are.
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core.skills.package import PackageFile
from fim_one.db.models.skill import Skill, SkillBlob, SkillVersion

VERSIONED_FIELDS: tuple[str, ...] = (
    "name",
    "description",
    "content",
    "script",
    "script_type",
    "resource_refs",
    "files",
)

MAX_VERSIONS = 50

SOURCE_CREATE = "create"
SOURCE_UPDATE = "update"
SOURCE_UPLOAD = "upload"
SOURCE_RESTORE = "restore"
SOURCE_BASELINE = "baseline"
SOURCE_COPY = "copy"


def _plain(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


def skill_snapshot(skill: Skill) -> dict[str, Any]:
    """The versioned fields of *skill* now."""
    snapshot: dict[str, Any] = _plain({f: getattr(skill, f, None) for f in VERSIONED_FIELDS})
    return snapshot


def changed_fields(older: dict[str, Any] | None, newer: dict[str, Any]) -> list[str]:
    if older is None:
        return []
    return [f for f in VERSIONED_FIELDS if older.get(f) != newer.get(f)]


async def latest_version(db: AsyncSession, skill_id: str) -> SkillVersion | None:
    result = await db.execute(
        select(SkillVersion)
        .where(SkillVersion.skill_id == skill_id)
        .order_by(SkillVersion.version_number.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def get_version(db: AsyncSession, skill_id: str, number: int) -> SkillVersion | None:
    result = await db.execute(
        select(SkillVersion).where(
            SkillVersion.skill_id == skill_id, SkillVersion.version_number == number
        )
    )
    return result.scalar_one_or_none()


async def store_files(db: AsyncSession, skill_id: str, files: list[PackageFile]) -> list[dict[str, Any]]:
    """Keep *files*' bytes for the skill; return the manifest a skill and its versions hold."""
    if files:
        existing = set(
            (
                await db.execute(
                    select(SkillBlob.sha256).where(
                        SkillBlob.skill_id == skill_id,
                        SkillBlob.sha256.in_([f.sha256 for f in files]),
                    )
                )
            ).scalars()
        )
        for f in files:
            if f.sha256 not in existing:
                db.add(SkillBlob(skill_id=skill_id, sha256=f.sha256, size=f.size, content=f.data))
                existing.add(f.sha256)
        await db.flush()
    return [{"path": f.path, "size": f.size, "sha256": f.sha256} for f in files]


async def record_version(
    db: AsyncSession,
    skill: Skill,
    *,
    source: str,
    before: dict[str, Any] | None = None,
    restored_from: int | None = None,
) -> SkillVersion | None:
    """Add a version holding *skill*'s content now, unless the latest one already does.

    Same rules as :func:`fim_one.web.services.agent_versions.record_version`:
    a *before* that is not the latest version is kept first as a
    ``baseline`` (a skill from before versioning, or changed by a path that
    keeps none); the skill's row is locked (PostgreSQL) and a number clash
    is retried once (SQLite).
    """
    await db.flush()
    await db.execute(select(Skill.id).where(Skill.id == skill.id).with_for_update())
    try:
        async with db.begin_nested():
            return await _record(db, skill, source=source, before=before, restored_from=restored_from)
    except IntegrityError:
        async with db.begin_nested():
            return await _record(db, skill, source=source, before=before, restored_from=restored_from)


async def _record(
    db: AsyncSession,
    skill: Skill,
    *,
    source: str,
    before: dict[str, Any] | None,
    restored_from: int | None,
) -> SkillVersion | None:
    latest = await latest_version(db, skill.id)
    latest_snapshot: dict[str, Any] | None = latest.snapshot if latest else None
    number = latest.version_number if latest else 0

    if before is not None and before != latest_snapshot and not await _kept(db, skill.id, before):
        number += 1
        db.add(
            SkillVersion(
                skill_id=skill.id,
                version_number=number,
                snapshot=before,
                source=SOURCE_BASELINE,
                changed_fields=changed_fields(latest_snapshot, before),
            )
        )
        latest_snapshot = before

    snapshot = skill_snapshot(skill)
    if snapshot == latest_snapshot:
        await db.flush()
        await _prune(db, skill, number)
        return None
    number += 1
    version = SkillVersion(
        skill_id=skill.id,
        version_number=number,
        snapshot=snapshot,
        source=source,
        restored_from=restored_from,
        changed_fields=changed_fields(latest_snapshot, snapshot),
    )
    db.add(version)
    await db.flush()
    await _prune(db, skill, number)
    return version


async def add_version(
    db: AsyncSession, skill: Skill, snapshot: dict[str, Any], *, source: str
) -> SkillVersion:
    """Keep *snapshot* as the skill's next version without making it the content.

    For an upload that is not activated: it can be rolled out to some users
    or restored later. The current content is kept first as a ``baseline``
    when no version holds it, so it can be returned to.
    """
    await db.flush()
    await db.execute(select(Skill.id).where(Skill.id == skill.id).with_for_update())
    latest = await latest_version(db, skill.id)
    number = latest.version_number if latest else 0
    current = skill_snapshot(skill)
    previous: dict[str, Any] | None = latest.snapshot if latest else None
    if previous != current and not await _kept(db, skill.id, current):
        number += 1
        db.add(
            SkillVersion(
                skill_id=skill.id,
                version_number=number,
                snapshot=current,
                source=SOURCE_BASELINE,
                changed_fields=changed_fields(previous, current),
            )
        )
        previous = current
    snap = _plain(snapshot)
    version = SkillVersion(
        skill_id=skill.id,
        version_number=number + 1,
        snapshot=snap,
        source=source,
        changed_fields=changed_fields(previous, snap),
    )
    db.add(version)
    await db.flush()
    await _prune(db, skill, number + 1)
    return version


async def _kept(db: AsyncSession, skill_id: str, snapshot: dict[str, Any]) -> bool:
    """Whether a kept version already holds *snapshot* (an upload not activated
    leaves the current content in an older version than the latest)."""
    for (snap,) in (
        await db.execute(select(SkillVersion.snapshot).where(SkillVersion.skill_id == skill_id))
    ).all():
        if snap == snapshot:
            return True
    return False


async def _prune(db: AsyncSession, skill: Skill, newest: int) -> None:
    result = await db.execute(
        delete(SkillVersion).where(
            SkillVersion.skill_id == skill.id,
            SkillVersion.version_number <= newest - MAX_VERSIONS,
        )
    )
    if not getattr(result, "rowcount", 0):
        return
    referenced = {f.get("sha256") for f in (skill.files or [])}
    for (snap,) in (
        await db.execute(select(SkillVersion.snapshot).where(SkillVersion.skill_id == skill.id))
    ).all():
        referenced |= {f.get("sha256") for f in ((snap or {}).get("files") or [])}
    await db.execute(
        delete(SkillBlob).where(
            SkillBlob.skill_id == skill.id, SkillBlob.sha256.not_in(referenced - {None})
        )
    )


async def current_version_number(db: AsyncSession, skill: Skill) -> int | None:
    """The newest version whose content is the skill's content now, if any."""
    now = skill_snapshot(skill)
    rows = (
        await db.execute(
            select(SkillVersion.version_number, SkillVersion.snapshot)
            .where(SkillVersion.skill_id == skill.id)
            .order_by(SkillVersion.version_number.desc())
        )
    ).all()
    for number, snap in rows:
        if snap == now:
            return int(number)
    return None


def restore_values(snapshot: dict[str, Any]) -> dict[str, Any]:
    """The field values that put a skill back to *snapshot*."""
    return {f: snapshot.get(f) for f in VERSIONED_FIELDS if f in snapshot}


def diff_against(snapshot: dict[str, Any], skill: Skill) -> list[dict[str, Any]]:
    current = skill_snapshot(skill)
    return [
        {"field": f, "version": snapshot.get(f), "current": current.get(f)}
        for f in VERSIONED_FIELDS
        if snapshot.get(f) != current.get(f)
    ]
