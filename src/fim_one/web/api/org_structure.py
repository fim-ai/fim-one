"""An organization's structure: departments, custom roles and department scopes.

- **Departments** (``/api/orgs/{org_id}/units``): a tree of nodes under the
  organization. A member is placed in at most one department; a member in
  none belongs to the organization only.
- **Roles** (``/api/orgs/{org_id}/roles``): named sets of permission points
  (:mod:`fim_one.core.org_permissions`) that replace a member's built-in role.
- **Scopes**: a shared resource, or a platform model, limited to some
  departments (and their subtrees). The rule is applied by
  :mod:`fim_one.core.assembly.org_units`; this module only maintains the rows.

Every id in a request is checked to belong to the organization in the path:
another organization's department, role or resource answers 404.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core import org_permissions as perms
from fim_one.core.assembly.org_units import MODEL_CONFIG, SCOPED_RESOURCE_TYPES
from fim_one.core.audit import actions
from fim_one.core.audit import writer as audit
from fim_one.core.audit.redact import diff_changes
from fim_one.db import get_session
from fim_one.db.models.model_config import ModelConfig
from fim_one.db.models.organization import (
    Organization,
    OrgMembership,
    OrgRole,
    OrgUnit,
    OrgUnitGrant,
)
from fim_one.db.models.user import User
from fim_one.web.audit_events import label_of
from fim_one.web.auth import (
    get_current_user,
    org_permissions_of,
    require_org_member,
    require_org_permission,
)
from fim_one.web.exceptions import AppError
from fim_one.web.platform import is_market_org
from fim_one.web.schemas.common import ApiResponse

router = APIRouter(prefix="/api/orgs", tags=["organizations"])

#: Deepest a department may sit (a top-level department is depth 1).
MAX_UNIT_DEPTH = 6
#: Most departments directly under one parent (or at the top).
MAX_CHILDREN_PER_UNIT = 100
#: Most departments in one organization.
MAX_UNITS_PER_ORG = 1000
#: Most custom roles in one organization.
MAX_ROLES_PER_ORG = 50
#: Most departments one resource or model may be limited to.
MAX_UNITS_PER_SCOPE = 50

UNIT_TYPE_DEPARTMENT = "department"


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


# Names are stripped before their length is checked.
_Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class UnitCreate(BaseModel):
    name: _Name
    parent_id: str | None = Field(None, max_length=36)


class UnitUpdate(BaseModel):
    name: _Name


class UnitMove(BaseModel):
    # ``None``: to the top of the tree.
    parent_id: str | None = Field(None, max_length=36)


class MemberUnitUpdate(BaseModel):
    # ``None``: in no department.
    unit_id: str | None = Field(None, max_length=36)


class RoleBody(BaseModel):
    name: _Name
    description: str | None = Field(None, max_length=1000)
    permissions: list[str] = Field(default_factory=list, max_length=len(perms.ALL_PERMISSIONS))


class ScopeBody(BaseModel):
    # Empty: the whole organization.
    unit_ids: list[str] = Field(default_factory=list, max_length=MAX_UNITS_PER_SCOPE)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _refuse_market(org_id: str) -> None:
    if is_market_org(org_id):
        raise AppError(
            "market_org_has_no_structure",
            status_code=400,
            detail="The Market has no departments or roles",
        )


async def _lock_org(db: AsyncSession, org_id: str) -> Organization:
    """Lock the organization's row until the transaction ends, and return it.

    Every change to the tree, and every write of a department scope, takes
    this lock first, so two moves cannot each pass the cycle check against
    the other's old tree, and a department cannot be deleted while a scope
    naming it is being written. PostgreSQL: ``FOR NO KEY UPDATE``. SQLite has no
    row locks; a no-op ``UPDATE`` takes the database's write lock instead.
    """
    if db.bind.dialect.name == "sqlite":
        await db.execute(
            update(Organization).where(Organization.id == org_id).values(id=Organization.id)
        )
        org = await db.get(Organization, org_id, populate_existing=True)
    else:
        # FOR NO KEY UPDATE: publishing into the organization inserts rows that
        # reference it (grants), which take KEY SHARE on its row; a plain FOR
        # UPDATE would deadlock two such publishes against each other.
        org = (
            await db.execute(
                select(Organization)
                .where(Organization.id == org_id)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
    if org is None:
        raise AppError("org_not_found", status_code=404)
    return org


async def _unit(db: AsyncSession, org_id: str, unit_id: str) -> OrgUnit:
    # Read again: a row loaded before the lock may describe an older tree.
    unit = await db.get(OrgUnit, unit_id, populate_existing=True)
    if unit is None or unit.org_id != org_id:
        raise AppError("org_unit_not_found", status_code=404)
    return unit


async def _role(db: AsyncSession, org_id: str, role_id: str) -> OrgRole:
    role = await db.get(OrgRole, role_id)
    if role is None or role.org_id != org_id:
        raise AppError("org_role_not_found", status_code=404)
    return role


def _unit_out(unit: OrgUnit, member_count: int = 0) -> dict[str, Any]:
    return {
        "id": unit.id,
        "org_id": unit.org_id,
        "parent_id": unit.parent_id,
        "name": unit.name,
        "unit_type": unit.unit_type,
        "depth": unit.depth,
        "member_count": member_count,
        "created_at": unit.created_at.isoformat() if unit.created_at else "",
    }


def _role_out(role: OrgRole, member_count: int = 0) -> dict[str, Any]:
    return {
        "id": role.id,
        "org_id": role.org_id,
        "name": role.name,
        "description": role.description,
        "permissions": [p for p in perms.ALL_PERMISSIONS if p in (role.permissions or [])],
        "member_count": member_count,
        "created_at": role.created_at.isoformat() if role.created_at else "",
    }


async def _children_count(db: AsyncSession, org_id: str, parent_id: str | None) -> int:
    condition = OrgUnit.parent_id.is_(None) if parent_id is None else OrgUnit.parent_id == parent_id
    return int(
        (
            await db.execute(
                select(func.count(OrgUnit.id)).where(OrgUnit.org_id == org_id, condition)
            )
        ).scalar_one()
    )


async def _record(
    db: AsyncSession,
    actor: User,
    action: str,
    org_id: str,
    *,
    target_type: str,
    target_id: str,
    target_label: str | None,
    changes: dict[str, dict[str, Any]] | None = None,
    detail: str | None = None,
) -> None:
    await audit.record(
        action,
        actor=audit.actor_of(actor),
        org_id=org_id,
        target_type=target_type,
        target_id=target_id,
        target_label=target_label,
        changes=changes,
        detail=detail,
        db=db,
    )


async def _unit_names(db: AsyncSession, unit_ids: list[str]) -> list[str]:
    if not unit_ids:
        return []
    rows = (
        await db.execute(select(OrgUnit.id, OrgUnit.name).where(OrgUnit.id.in_(unit_ids)))
    ).all()
    names: dict[str, str] = {row[0]: row[1] for row in rows}
    return sorted(names.get(uid, uid) for uid in unit_ids)


async def scope_unit_ids(db: AsyncSession, subject_type: str, subject_id: str) -> list[str]:
    """The departments *subject* is limited to; empty is the whole organization."""
    rows = (
        await db.execute(
            select(OrgUnitGrant.unit_id).where(
                OrgUnitGrant.subject_type == subject_type,
                OrgUnitGrant.subject_id == subject_id,
            )
        )
    ).scalars()
    return sorted(rows.all())


async def write_scope(
    db: AsyncSession,
    actor: User,
    *,
    org_id: str,
    subject_type: str,
    subject_id: str,
    unit_ids: list[str],
    action: str,
    target_label: str | None,
) -> list[str]:
    """Replace *subject*'s departments with *unit_ids* and record a change.

    Each department must be one of *org_id*'s (another organization's is
    404). Rows the subject holds under another organization are dropped
    too. Records *action* only when the set changed. Does not commit.
    """
    wanted = sorted(dict.fromkeys(unit_ids))
    if len(wanted) > MAX_UNITS_PER_SCOPE:
        raise AppError("too_many_units", status_code=400)
    if wanted:
        _refuse_market(org_id)
        await _lock_org(db, org_id)
        found = set(
            (
                await db.execute(
                    select(OrgUnit.id).where(OrgUnit.id.in_(wanted), OrgUnit.org_id == org_id)
                )
            )
            .scalars()
            .all()
        )
        if found != set(wanted):
            raise AppError("org_unit_not_found", status_code=404)
    before = await scope_unit_ids(db, subject_type, subject_id)
    if before == wanted:
        return wanted
    before_names = await _unit_names(db, before)
    await db.execute(
        delete(OrgUnitGrant).where(
            OrgUnitGrant.subject_type == subject_type,
            OrgUnitGrant.subject_id == subject_id,
        )
    )
    for unit_id in wanted:
        db.add(
            OrgUnitGrant(
                org_id=org_id, subject_type=subject_type, subject_id=subject_id, unit_id=unit_id
            )
        )
    await _record(
        db,
        actor,
        action,
        org_id,
        target_type=subject_type,
        target_id=subject_id,
        target_label=target_label,
        changes=diff_changes(
            {"departments": ", ".join(before_names) or None},
            {"departments": ", ".join(await _unit_names(db, wanted)) or None},
        ),
    )
    return wanted


async def clear_scope(db: AsyncSession, subject_type: str, subject_id: str) -> None:
    """Drop every department limit of *subject* (unpublished or deleted). Does not commit."""
    await db.execute(
        delete(OrgUnitGrant).where(
            OrgUnitGrant.subject_type == subject_type,
            OrgUnitGrant.subject_id == subject_id,
        )
    )


async def publish_scope(
    db: AsyncSession,
    actor: User,
    *,
    org_id: str,
    resource_type: str,
    resource: Any,
    unit_ids: list[str] | None,
) -> None:
    """The department scope a resource is published with.

    *unit_ids* ``None`` (the request named none) keeps the scope the resource
    already has in *org_id*, and drops one it had in another organization;
    an empty list opens it to the whole organization.
    """
    if unit_ids is None:
        await db.execute(
            delete(OrgUnitGrant).where(
                OrgUnitGrant.subject_type == resource_type,
                OrgUnitGrant.subject_id == resource.id,
                OrgUnitGrant.org_id != org_id,
            )
        )
        return
    await write_scope(
        db,
        actor,
        org_id=org_id,
        subject_type=resource_type,
        subject_id=resource.id,
        unit_ids=list(unit_ids),
        action=actions.ORG_RESOURCE_SCOPE_CHANGE,
        target_label=getattr(resource, "name", None),
    )


# ---------------------------------------------------------------------------
# Permission catalogue
# ---------------------------------------------------------------------------


@router.get("/{org_id}/permissions", response_model=ApiResponse)
async def list_permissions(
    org_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """The permission points, the built-in roles' points, and the caller's own."""
    membership = await require_org_member(org_id, current_user, db)
    return ApiResponse(
        data={
            "permissions": list(perms.ALL_PERMISSIONS),
            "builtin_roles": {
                name: [p for p in perms.ALL_PERMISSIONS if p in points]
                for name, points in perms.BUILTIN_ROLES.items()
            },
            "mine": [
                p for p in perms.ALL_PERMISSIONS if p in await org_permissions_of(membership, db)
            ],
        }
    )


# ---------------------------------------------------------------------------
# Departments
# ---------------------------------------------------------------------------


@router.get("/{org_id}/units", response_model=ApiResponse)
async def list_units(
    org_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """The organization's departments, parents before children. Any member."""
    await require_org_member(org_id, current_user, db)
    units = (
        (await db.execute(select(OrgUnit).where(OrgUnit.org_id == org_id).order_by(OrgUnit.path)))
        .scalars()
        .all()
    )
    counts: dict[str | None, int] = {
        row[0]: int(row[1])
        for row in (
            await db.execute(
                select(OrgMembership.unit_id, func.count(OrgMembership.id))
                .where(OrgMembership.org_id == org_id, OrgMembership.unit_id.is_not(None))
                .group_by(OrgMembership.unit_id)
            )
        ).all()
    }
    # Siblings by name, each subtree after its parent.
    by_parent: dict[str | None, list[OrgUnit]] = {}
    for unit in units:
        by_parent.setdefault(unit.parent_id, []).append(unit)
    ordered: list[dict[str, Any]] = []

    def walk(parent: str | None) -> None:
        for child in sorted(by_parent.get(parent, []), key=lambda u: (u.name.lower(), u.id)):
            ordered.append(_unit_out(child, int(counts.get(child.id, 0))))
            walk(child.id)

    walk(None)
    return ApiResponse(data=ordered)


@router.post("/{org_id}/units", response_model=ApiResponse)
async def create_unit(
    org_id: str,
    body: UnitCreate,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    _refuse_market(org_id)
    await require_org_permission(org_id, current_user, db, perms.DEPARTMENTS_MANAGE)
    await _lock_org(db, org_id)
    parent = await _unit(db, org_id, body.parent_id) if body.parent_id else None
    depth = (parent.depth + 1) if parent is not None else 1
    if depth > MAX_UNIT_DEPTH:
        raise AppError("unit_too_deep", status_code=400, detail=f"At most {MAX_UNIT_DEPTH} levels")
    if await _children_count(db, org_id, body.parent_id) >= MAX_CHILDREN_PER_UNIT:
        raise AppError("too_many_child_units", status_code=400)
    total = (
        await db.execute(select(func.count(OrgUnit.id)).where(OrgUnit.org_id == org_id))
    ).scalar_one()
    if total >= MAX_UNITS_PER_ORG:
        raise AppError("too_many_units", status_code=400)

    unit = OrgUnit(
        org_id=org_id,
        parent_id=parent.id if parent is not None else None,
        name=body.name.strip(),
        unit_type=UNIT_TYPE_DEPARTMENT,
        path="",
        depth=depth,
    )
    db.add(unit)
    await db.flush()
    unit.path = f"{parent.path if parent is not None else '/'}{unit.id}/"
    await _record(
        db,
        current_user,
        actions.ORG_UNIT_CREATE,
        org_id,
        target_type="org_unit",
        target_id=unit.id,
        target_label=unit.name,
        changes=diff_changes({}, {"parent": parent.name if parent is not None else None}),
    )
    await db.commit()
    await db.refresh(unit)
    return ApiResponse(data=_unit_out(unit))


@router.patch("/{org_id}/units/{unit_id}", response_model=ApiResponse)
async def rename_unit(
    org_id: str,
    unit_id: str,
    body: UnitUpdate,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    await require_org_permission(org_id, current_user, db, perms.DEPARTMENTS_MANAGE)
    unit = await _unit(db, org_id, unit_id)
    before = unit.name
    unit.name = body.name.strip()
    await _record(
        db,
        current_user,
        actions.ORG_UNIT_UPDATE,
        org_id,
        target_type="org_unit",
        target_id=unit.id,
        target_label=unit.name,
        changes=diff_changes({"name": before}, {"name": unit.name}),
    )
    await db.commit()
    await db.refresh(unit)
    return ApiResponse(data=_unit_out(unit))


@router.post("/{org_id}/units/{unit_id}/move", response_model=ApiResponse)
async def move_unit(
    org_id: str,
    unit_id: str,
    body: UnitMove,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Put a department, with its subtree, under another parent of the same organization.

    Members, roles and scopes stay with the departments they name; what a
    grant to an ancestor reaches changes at once, since scopes are read
    from the tree on every query.
    """
    await require_org_permission(org_id, current_user, db, perms.DEPARTMENTS_MANAGE)
    await _lock_org(db, org_id)
    unit = await _unit(db, org_id, unit_id)
    parent = await _unit(db, org_id, body.parent_id) if body.parent_id else None
    if parent is not None and parent.path.startswith(unit.path):
        raise AppError(
            "unit_move_into_itself",
            status_code=400,
            detail="A department cannot be moved under itself",
        )
    if (parent.id if parent is not None else None) == unit.parent_id:
        return ApiResponse(data=_unit_out(unit))
    subtree = (
        (
            await db.execute(
                select(OrgUnit).where(OrgUnit.org_id == org_id, OrgUnit.path.like(f"{unit.path}%"))
            )
        )
        .scalars()
        .all()
    )
    new_depth = (parent.depth + 1) if parent is not None else 1
    shift = new_depth - unit.depth
    if max(u.depth for u in subtree) + shift > MAX_UNIT_DEPTH:
        raise AppError("unit_too_deep", status_code=400, detail=f"At most {MAX_UNIT_DEPTH} levels")
    if await _children_count(db, org_id, parent.id if parent else None) >= MAX_CHILDREN_PER_UNIT:
        raise AppError("too_many_child_units", status_code=400)

    old_parent = await db.get(OrgUnit, unit.parent_id) if unit.parent_id else None
    old_prefix = unit.path
    new_prefix = f"{parent.path if parent is not None else '/'}{unit.id}/"
    for node in subtree:
        node.path = new_prefix + node.path[len(old_prefix) :]
        node.depth = node.depth + shift
    unit.parent_id = parent.id if parent is not None else None
    await _record(
        db,
        current_user,
        actions.ORG_UNIT_MOVE,
        org_id,
        target_type="org_unit",
        target_id=unit.id,
        target_label=unit.name,
        changes=diff_changes(
            {"parent": old_parent.name if old_parent is not None else None},
            {"parent": parent.name if parent is not None else None},
        ),
    )
    await db.commit()
    await db.refresh(unit)
    return ApiResponse(data=_unit_out(unit))


@router.delete("/{org_id}/units/{unit_id}", response_model=ApiResponse)
async def delete_unit(
    org_id: str,
    unit_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Delete an empty department.

    Refused (409 ``unit_not_empty``) while it has sub-departments, members,
    or anything limited to it: removing the last department a resource is
    limited to would open it to the whole organization.
    """
    await require_org_permission(org_id, current_user, db, perms.DEPARTMENTS_MANAGE)
    await _lock_org(db, org_id)
    unit = await _unit(db, org_id, unit_id)
    children = await _children_count(db, org_id, unit.id)
    members = (
        await db.execute(
            select(func.count(OrgMembership.id)).where(OrgMembership.unit_id == unit.id)
        )
    ).scalar_one()
    grants = (
        await db.execute(select(func.count(OrgUnitGrant.id)).where(OrgUnitGrant.unit_id == unit.id))
    ).scalar_one()
    if children or members or grants:
        raise AppError(
            "unit_not_empty",
            status_code=409,
            detail="Move its sub-departments and members out and lift its limits first",
            detail_args={"children": children, "members": members, "grants": grants},
        )
    await _record(
        db,
        current_user,
        actions.ORG_UNIT_DELETE,
        org_id,
        target_type="org_unit",
        target_id=unit.id,
        target_label=unit.name,
    )
    await db.delete(unit)
    try:
        await db.commit()
    except IntegrityError:
        # Something came to name it after the check (the foreign keys of
        # members and scopes refuse the delete rather than open a scope).
        await db.rollback()
        raise AppError(
            "unit_not_empty",
            status_code=409,
            detail="Move its sub-departments and members out and lift its limits first",
        ) from None
    return ApiResponse(data={"deleted": unit_id})


@router.put("/{org_id}/members/{user_id}/unit", response_model=ApiResponse)
async def set_member_unit(
    org_id: str,
    user_id: str,
    body: MemberUnitUpdate,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Place a member in a department of this organization, or in none."""
    actor = await require_org_permission(org_id, current_user, db, perms.DEPARTMENTS_MANAGE)
    from fim_one.web.org_tokens import refuse_org_token_account

    # A token's department is set on the token (``/api/org-tokens``).
    await refuse_org_token_account(db, user_id)
    await _lock_org(db, org_id)
    target = (
        await db.execute(
            select(OrgMembership).where(
                OrgMembership.org_id == org_id, OrgMembership.user_id == user_id
            )
        )
    ).scalar_one_or_none()
    if target is None:
        raise AppError("membership_not_found", status_code=404)
    if target.user_id != current_user.id and not perms.may_act_on(
        await org_permissions_of(actor, db),
        actor_is_owner=actor.role == "owner",
        target=await org_permissions_of(target, db),
        target_is_owner=target.role == "owner",
    ):
        # The owner places themselves; a member who holds permissions the
        # actor lacks is not theirs to move.
        raise HTTPException(status_code=403, detail="Organization admin access required")
    unit = await _unit(db, org_id, body.unit_id) if body.unit_id else None
    before = await db.get(OrgUnit, target.unit_id) if target.unit_id else None
    target.unit_id = unit.id if unit is not None else None
    member = await db.get(User, user_id)
    await _record(
        db,
        current_user,
        actions.ORG_MEMBER_UNIT_CHANGE,
        org_id,
        target_type="user",
        target_id=user_id,
        target_label=label_of(member) if member is not None else None,
        changes=diff_changes(
            {"department": before.name if before is not None else None},
            {"department": unit.name if unit is not None else None},
        ),
    )
    await db.commit()
    return ApiResponse(data={"user_id": user_id, "unit_id": target.unit_id})


# ---------------------------------------------------------------------------
# Roles
# ---------------------------------------------------------------------------


def _checked_points(actor_points: frozenset[str], wanted: list[str]) -> list[str]:
    try:
        points = perms.normalize(wanted)
    except ValueError as exc:
        raise AppError(
            "unknown_permission",
            status_code=400,
            detail=f"Unknown permission: {exc}",
            detail_args={"permission": str(exc)},
        ) from None
    # Strict: a role is a definition, and a role holding a point its author
    # lacks would be one they could later give to themselves.
    if not set(points) <= set(actor_points):
        raise AppError(
            "org_role_escalation",
            status_code=403,
            detail="You cannot give a role that holds permissions you do not hold",
        )
    return points


@router.get("/{org_id}/roles", response_model=ApiResponse)
async def list_roles(
    org_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """The custom roles, for members who manage roles or members."""
    membership = await require_org_member(org_id, current_user, db)
    held = await org_permissions_of(membership, db)
    if not ({perms.ROLES_MANAGE, perms.MEMBERS_MANAGE} & held):
        raise HTTPException(status_code=403, detail="Organization admin access required")
    roles = (
        (await db.execute(select(OrgRole).where(OrgRole.org_id == org_id).order_by(OrgRole.name)))
        .scalars()
        .all()
    )
    counts: dict[str | None, int] = {
        row[0]: int(row[1])
        for row in (
            await db.execute(
                select(OrgMembership.role_id, func.count(OrgMembership.id))
                .where(OrgMembership.org_id == org_id, OrgMembership.role_id.is_not(None))
                .group_by(OrgMembership.role_id)
            )
        ).all()
    }
    return ApiResponse(data=[_role_out(r, int(counts.get(r.id, 0))) for r in roles])


async def _name_taken(db: AsyncSession, org_id: str, name: str, exclude: str | None) -> bool:
    query = select(OrgRole.id).where(OrgRole.org_id == org_id, OrgRole.name == name)
    if exclude:
        query = query.where(OrgRole.id != exclude)
    return (await db.execute(query)).first() is not None


@router.post("/{org_id}/roles", response_model=ApiResponse)
async def create_role(
    org_id: str,
    body: RoleBody,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    _refuse_market(org_id)
    actor = await require_org_permission(org_id, current_user, db, perms.ROLES_MANAGE)
    points = _checked_points(await org_permissions_of(actor, db), body.permissions)
    name = body.name.strip()
    if name.lower() in perms.BUILTIN_ROLES or await _name_taken(db, org_id, name, None):
        raise AppError("org_role_name_taken", status_code=409)
    count = (
        await db.execute(select(func.count(OrgRole.id)).where(OrgRole.org_id == org_id))
    ).scalar_one()
    if count >= MAX_ROLES_PER_ORG:
        raise AppError("too_many_roles", status_code=400)
    role = OrgRole(org_id=org_id, name=name, description=body.description, permissions=points)
    db.add(role)
    try:
        await db.flush()
    except IntegrityError:
        # Another request took the name between the check and the insert.
        await db.rollback()
        raise AppError("org_role_name_taken", status_code=409) from None
    await _record(
        db,
        current_user,
        actions.ORG_ROLE_CREATE,
        org_id,
        target_type="org_role",
        target_id=role.id,
        target_label=role.name,
        changes=diff_changes({}, {"permissions": ", ".join(points) or None}),
    )
    await db.commit()
    await db.refresh(role)
    return ApiResponse(data=_role_out(role))


@router.put("/{org_id}/roles/{role_id}", response_model=ApiResponse)
async def update_role(
    org_id: str,
    role_id: str,
    body: RoleBody,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Change a role. Its current points, and the new ones, must all be the actor's."""
    actor = await require_org_permission(org_id, current_user, db, perms.ROLES_MANAGE)
    actor_points = await org_permissions_of(actor, db)
    role = await _role(db, org_id, role_id)
    _checked_points(actor_points, list(role.permissions or []))
    points = _checked_points(actor_points, body.permissions)
    name = body.name.strip()
    if name.lower() in perms.BUILTIN_ROLES or await _name_taken(db, org_id, name, role.id):
        raise AppError("org_role_name_taken", status_code=409)
    before = {
        "name": role.name,
        "description": role.description,
        "permissions": ", ".join(perms.normalize(role.permissions or [])) or None,
    }
    role.name = name
    role.description = body.description
    role.permissions = points
    await _record(
        db,
        current_user,
        actions.ORG_ROLE_UPDATE,
        org_id,
        target_type="org_role",
        target_id=role.id,
        target_label=role.name,
        changes=diff_changes(
            before,
            {
                "name": role.name,
                "description": role.description,
                "permissions": ", ".join(points) or None,
            },
            secret_fields=("description",),
        ),
    )
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise AppError("org_role_name_taken", status_code=409) from None
    await db.refresh(role)
    return ApiResponse(data=_role_out(role))


@router.delete("/{org_id}/roles/{role_id}", response_model=ApiResponse)
async def delete_role(
    org_id: str,
    role_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Delete a role no member holds (409 ``org_role_in_use`` otherwise)."""
    actor = await require_org_permission(org_id, current_user, db, perms.ROLES_MANAGE)
    role = await _role(db, org_id, role_id)
    _checked_points(await org_permissions_of(actor, db), list(role.permissions or []))
    in_use = (
        await db.execute(
            select(func.count(OrgMembership.id)).where(OrgMembership.role_id == role.id)
        )
    ).scalar_one()
    if in_use:
        raise AppError(
            "org_role_in_use",
            status_code=409,
            detail="Give its members another role first",
            detail_args={"members": in_use},
        )
    await _record(
        db,
        current_user,
        actions.ORG_ROLE_DELETE,
        org_id,
        target_type="org_role",
        target_id=role.id,
        target_label=role.name,
    )
    await db.delete(role)
    await db.commit()
    return ApiResponse(data={"deleted": role_id})


# ---------------------------------------------------------------------------
# Resource scopes
# ---------------------------------------------------------------------------


def _resource_model(resource_type: str) -> Any:
    from fim_one.core.assembly.visibility import ResourceKind, _model_for

    if resource_type not in SCOPED_RESOURCE_TYPES:
        raise AppError("invalid_resource_type", status_code=400)
    return _model_for(ResourceKind(resource_type))


async def _published_resource(
    db: AsyncSession, org_id: str, resource_type: str, resource_id: str
) -> Any:
    model = _resource_model(resource_type)
    row = await db.get(model, resource_id)
    if row is None or row.org_id != org_id or row.visibility != "org":
        raise AppError("resource_not_found", status_code=404)
    return row


@router.get("/{org_id}/scopes/{resource_type}/{resource_id}", response_model=ApiResponse)
async def get_resource_scope(
    org_id: str,
    resource_type: str,
    resource_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """The departments a resource published here is limited to. Its owner only."""
    await require_org_member(org_id, current_user, db)
    row = await _published_resource(db, org_id, resource_type, resource_id)
    if row.user_id != current_user.id:
        raise AppError("resource_not_found", status_code=404)
    return ApiResponse(data={"unit_ids": await scope_unit_ids(db, resource_type, resource_id)})


@router.put("/{org_id}/scopes/{resource_type}/{resource_id}", response_model=ApiResponse)
async def set_resource_scope(
    org_id: str,
    resource_type: str,
    resource_id: str,
    body: ScopeBody,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Limit a resource published here to departments; empty is the whole organization.

    The resource's owner, who must still be allowed to publish here.
    """
    await require_org_permission(org_id, current_user, db, perms.RESOURCES_PUBLISH)
    row = await _published_resource(db, org_id, resource_type, resource_id)
    if row.user_id != current_user.id:
        raise AppError("resource_not_found", status_code=404)
    unit_ids = await write_scope(
        db,
        current_user,
        org_id=org_id,
        subject_type=resource_type,
        subject_id=resource_id,
        unit_ids=body.unit_ids,
        action=actions.ORG_RESOURCE_SCOPE_CHANGE,
        target_label=getattr(row, "name", None),
    )
    await db.commit()
    return ApiResponse(data={"unit_ids": unit_ids})


# ---------------------------------------------------------------------------
# Model limits
# ---------------------------------------------------------------------------


async def _platform_model(db: AsyncSession, model_config_id: str) -> ModelConfig:
    cfg = await db.get(ModelConfig, model_config_id)
    # Only a model an administrator configured: a user's own model is theirs.
    if cfg is None or cfg.user_id is not None:
        raise AppError("model_config_not_found", status_code=404)
    return cfg


@router.get("/{org_id}/model-limits", response_model=ApiResponse)
async def list_model_limits(
    org_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """The platform's language models, each with the departments it is limited to here.

    Limits stored while the organization's switch was on are listed even when
    it is off; ``enabled`` says whether they apply.
    """
    await require_org_permission(org_id, current_user, db, perms.MODELS_MANAGE)
    org = await db.get(Organization, org_id)
    enabled = bool(org is not None and org.model_limits_enabled)
    configs = (
        (
            await db.execute(
                select(ModelConfig)
                .where(ModelConfig.user_id.is_(None), ModelConfig.category == "llm")
                .order_by(ModelConfig.name)
            )
        )
        .scalars()
        .all()
    )
    grants = (
        await db.execute(
            select(OrgUnitGrant.subject_id, OrgUnitGrant.unit_id).where(
                OrgUnitGrant.org_id == org_id, OrgUnitGrant.subject_type == MODEL_CONFIG
            )
        )
    ).all()
    by_model: dict[str, list[str]] = {}
    for subject_id, unit_id in grants:
        by_model.setdefault(subject_id, []).append(unit_id)
    return ApiResponse(
        data=[
            {
                "model_config_id": cfg.id,
                "name": cfg.name,
                "model_name": cfg.model_name,
                "is_active": cfg.is_active,
                "unit_ids": sorted(by_model.get(cfg.id, [])),
                "enabled": enabled,
            }
            for cfg in configs
        ]
    )


@router.put("/{org_id}/model-limits/{model_config_id}", response_model=ApiResponse)
async def set_model_limit(
    org_id: str,
    model_config_id: str,
    body: ScopeBody,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Limit a platform model to departments of this organization; empty lifts the limit.

    Members of this organization outside those departments neither see the
    model nor can use it. Members of other organizations are unaffected.
    """
    _refuse_market(org_id)
    await require_org_permission(org_id, current_user, db, perms.MODELS_MANAGE)
    org = await _lock_org(db, org_id)
    if not org.model_limits_enabled:
        raise AppError(
            "model_limits_disabled",
            status_code=403,
            detail="Model limits are not switched on for this organization",
        )
    cfg = await _platform_model(db, model_config_id)
    wanted = sorted(dict.fromkeys(body.unit_ids))
    if len(wanted) > MAX_UNITS_PER_SCOPE:
        raise AppError("too_many_units", status_code=400)
    if wanted:
        found = set(
            (
                await db.execute(
                    select(OrgUnit.id).where(OrgUnit.id.in_(wanted), OrgUnit.org_id == org_id)
                )
            )
            .scalars()
            .all()
        )
        if found != set(wanted):
            raise AppError("org_unit_not_found", status_code=404)
    # One model is limited by many organizations: only this one's rows change.
    before = sorted(
        (
            await db.execute(
                select(OrgUnitGrant.unit_id).where(
                    OrgUnitGrant.org_id == org_id,
                    OrgUnitGrant.subject_type == MODEL_CONFIG,
                    OrgUnitGrant.subject_id == cfg.id,
                )
            )
        )
        .scalars()
        .all()
    )
    if before != wanted:
        before_names = await _unit_names(db, before)
        await db.execute(
            delete(OrgUnitGrant).where(
                OrgUnitGrant.org_id == org_id,
                OrgUnitGrant.subject_type == MODEL_CONFIG,
                OrgUnitGrant.subject_id == cfg.id,
            )
        )
        for unit_id in wanted:
            db.add(
                OrgUnitGrant(
                    org_id=org_id, subject_type=MODEL_CONFIG, subject_id=cfg.id, unit_id=unit_id
                )
            )
        await _record(
            db,
            current_user,
            actions.ORG_MODEL_LIMIT_CHANGE,
            org_id,
            target_type=MODEL_CONFIG,
            target_id=cfg.id,
            target_label=cfg.name,
            changes=diff_changes(
                {"departments": ", ".join(before_names) or None},
                {"departments": ", ".join(await _unit_names(db, wanted)) or None},
            ),
        )
        await db.commit()
    return ApiResponse(data={"model_config_id": cfg.id, "unit_ids": wanted})
