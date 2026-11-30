"""An organization's structure: departments, workspaces, user groups, custom roles and scopes.

- **Units** (``/api/orgs/{org_id}/units``): the nodes of the organization's
  tree, each of a ``unit_type``:

  - ``department``: a tree. A member is placed in at most one department; a
    member in none belongs to the organization only.
  - ``workspace``: a leaf at the top or under a department, whose members
    are listed one by one (``/units/{unit_id}/members``) and are not taken
    from the department above it.
  - ``group``: a user group at the top, members listed one by one; one
    person may be in many groups.

  Departments and groups may also come from a directory
  (``/directory-sync``, LDAP; OIDC sign-in for groups).
- **Roles** (``/api/orgs/{org_id}/roles``): named sets of permission points
  (:mod:`fim_one.core.org_permissions`) that replace a member's built-in role.
- **Scopes**: a shared resource, or a platform model, limited to some
  units (a department with its subtree, a workspace, a group). The rule is applied by
  :mod:`fim_one.core.assembly.org_units`; this module only maintains the rows.

Every id in a request is checked to belong to the organization in the path:
another organization's department, role or resource answers 404.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any, Literal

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
from fim_one.db.models.identity import IdentityProvider
from fim_one.db.models.organization import (
    MEMBER_SET_TYPES,
    UNIT_DEPARTMENT,
    UNIT_GROUP,
    UNIT_WORKSPACE,
    Organization,
    OrgMembership,
    OrgRole,
    OrgUnit,
    OrgUnitGrant,
    OrgUnitMember,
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
#: Most user groups in one organization. Groups are counted apart from
#: departments and workspaces (not in the two limits above), so that groups a
#: directory or a sign-in brings in cannot crowd out the department tree.
MAX_GROUPS_PER_ORG = 500
#: Most custom roles in one organization.
MAX_ROLES_PER_ORG = 50
#: Most departments one resource or model may be limited to.
MAX_UNITS_PER_SCOPE = 50

UNIT_TYPE_DEPARTMENT = UNIT_DEPARTMENT

#: The permission point that manages each kind of unit.
_MANAGE_POINT = {
    UNIT_DEPARTMENT: perms.DEPARTMENTS_MANAGE,
    UNIT_WORKSPACE: perms.WORKSPACES_MANAGE,
    UNIT_GROUP: perms.GROUPS_MANAGE,
}


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


# Names are stripped before their length is checked.
_Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class UnitCreate(BaseModel):
    name: _Name
    # A department's parent is a department; a workspace's is a department
    # or none; a group has none.
    parent_id: str | None = Field(None, max_length=36)
    unit_type: Literal["department", "workspace", "group"] = "department"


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


async def _locked_role(db: AsyncSession, org_id: str, role_id: str) -> OrgRole:
    """:func:`_role`, read under the organization's lock, for changing or deleting it.

    Changing a role, deleting it and giving it to a member all take the
    lock before they read the role, so each sees what the one before it
    committed: a role deleted meanwhile is not found, instead of the write
    failing on a row that is gone.
    """
    await _lock_org(db, org_id)
    role = await db.get(OrgRole, role_id, populate_existing=True)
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
        "is_active": unit.is_active,
        # The identity provider it was brought in from, or ``None``.
        "external_provider_id": unit.external_provider_id,
        "created_at": unit.created_at.isoformat() if unit.created_at else "",
    }


def _manage_point(unit_type: str) -> str:
    return _MANAGE_POINT.get(unit_type, perms.DEPARTMENTS_MANAGE)


def _kind_label(unit_type: str) -> str:
    return {UNIT_WORKSPACE: "workspace", UNIT_GROUP: "group"}.get(unit_type, "department")


async def _managed_unit(
    db: AsyncSession, org_id: str, unit_id: str, user: User
) -> tuple[OrgUnit, OrgMembership]:
    """The unit, and the caller's membership, when the caller may manage its kind.

    Membership is checked before the unit is looked up, so that someone
    outside the organization learns nothing about which ids exist.
    """
    await require_org_member(org_id, user, db)
    unit = await _unit(db, org_id, unit_id)
    actor = await require_org_permission(org_id, user, db, _manage_point(unit.unit_type))
    return unit, actor


def _check_parent(unit_type: str, parent: OrgUnit | None) -> None:
    """400 unless *parent* may hold a node of *unit_type*: only a department
    holds anything, and a group sits at the top."""
    if parent is None:
        return
    if unit_type == UNIT_GROUP or parent.unit_type != UNIT_DEPARTMENT:
        raise AppError(
            "unit_parent_invalid",
            status_code=400,
            detail="Only a department can hold a department or a workspace; a group has no parent",
        )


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
    """Departments and workspaces directly under *parent_id* (groups are not counted)."""
    condition = OrgUnit.parent_id.is_(None) if parent_id is None else OrgUnit.parent_id == parent_id
    return int(
        (
            await db.execute(
                select(func.count(OrgUnit.id)).where(
                    OrgUnit.org_id == org_id, condition, OrgUnit.unit_type != UNIT_GROUP
                )
            )
        ).scalar_one()
    )


async def unit_room(db: AsyncSession, org_id: str, unit_type: str) -> int:
    """How many more nodes of *unit_type* the organization may hold: groups
    against :data:`MAX_GROUPS_PER_ORG`, departments and workspaces together
    against :data:`MAX_UNITS_PER_ORG`."""
    is_group = OrgUnit.unit_type == UNIT_GROUP
    total = int(
        (
            await db.execute(
                select(func.count(OrgUnit.id)).where(
                    OrgUnit.org_id == org_id,
                    is_group if unit_type == UNIT_GROUP else ~is_group,
                )
            )
        ).scalar_one()
    )
    limit = MAX_GROUPS_PER_ORG if unit_type == UNIT_GROUP else MAX_UNITS_PER_ORG
    return max(0, limit - total)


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
    unit_type: Literal["department", "workspace", "group"] | None = None,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """The organization's units, parents before children. Any member.

    ``unit_type`` narrows the list to one kind. A department's
    ``member_count`` is who is placed in it; a workspace's or group's is who
    it lists.
    """
    await require_org_member(org_id, current_user, db)
    query = select(OrgUnit).where(OrgUnit.org_id == org_id)
    if unit_type is not None:
        query = query.where(OrgUnit.unit_type == unit_type)
    units = (await db.execute(query.order_by(OrgUnit.path))).scalars().all()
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
    counts.update(
        {
            row[0]: int(row[1])
            for row in (
                await db.execute(
                    select(OrgUnitMember.unit_id, func.count(OrgUnitMember.id))
                    .where(OrgUnitMember.org_id == org_id)
                    .group_by(OrgUnitMember.unit_id)
                )
            ).all()
        }
    )
    present = {u.id for u in units}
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
    # Narrowed to one kind, a node whose parent is of another kind (a
    # workspace under a department) starts a walk of its own.
    for parent in sorted(k for k in by_parent if k is not None and k not in present):
        walk(parent)
    return ApiResponse(data=ordered)


@router.post("/{org_id}/units", response_model=ApiResponse)
async def create_unit(
    org_id: str,
    body: UnitCreate,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    _refuse_market(org_id)
    await require_org_permission(org_id, current_user, db, _manage_point(body.unit_type))
    await _lock_org(db, org_id)
    parent = await _unit(db, org_id, body.parent_id) if body.parent_id else None
    _check_parent(body.unit_type, parent)
    depth = (parent.depth + 1) if parent is not None else 1
    if depth > MAX_UNIT_DEPTH:
        raise AppError("unit_too_deep", status_code=400, detail=f"At most {MAX_UNIT_DEPTH} levels")
    if (
        body.unit_type != UNIT_GROUP
        and await _children_count(db, org_id, body.parent_id) >= MAX_CHILDREN_PER_UNIT
    ):
        raise AppError("too_many_child_units", status_code=400)
    if await unit_room(db, org_id, body.unit_type) <= 0:
        raise AppError(
            "too_many_groups" if body.unit_type == UNIT_GROUP else "too_many_units",
            status_code=400,
        )

    unit = OrgUnit(
        org_id=org_id,
        parent_id=parent.id if parent is not None else None,
        name=body.name.strip(),
        unit_type=body.unit_type,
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
        changes=diff_changes(
            {},
            {
                # A department's record reads as it did before other kinds.
                **({} if unit.unit_type == UNIT_DEPARTMENT else {"type": unit.unit_type}),
                "parent": parent.name if parent is not None else None,
            },
        ),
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
    unit, _ = await _managed_unit(db, org_id, unit_id, current_user)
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
    await _managed_unit(db, org_id, unit_id, current_user)
    await _lock_org(db, org_id)
    unit = await _unit(db, org_id, unit_id)
    parent = await _unit(db, org_id, body.parent_id) if body.parent_id else None
    _check_parent(unit.unit_type, parent)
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
    """Delete an empty department, or a workspace or group nothing is limited to.

    Refused (409 ``unit_not_empty``) while it has sub-units, placed members
    (a department), or anything limited to it: removing the last unit a
    resource is limited to would open it to the whole organization. A
    workspace's or group's listed members go with it.
    """
    await _managed_unit(db, org_id, unit_id, current_user)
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
    if unit is not None and unit.unit_type != UNIT_DEPARTMENT:
        raise AppError(
            "unit_not_a_department",
            status_code=400,
            detail="A member is placed in a department; workspaces and groups list their members",
        )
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
# Members of workspaces and user groups
# ---------------------------------------------------------------------------


async def _member_set(db: AsyncSession, org_id: str, unit_id: str) -> OrgUnit:
    unit = await _unit(db, org_id, unit_id)
    if unit.unit_type not in MEMBER_SET_TYPES:
        raise AppError(
            "unit_not_a_member_set",
            status_code=400,
            detail="Members are placed in a department, not listed in it",
        )
    return unit


@router.get("/{org_id}/units/{unit_id}/members", response_model=ApiResponse)
async def list_unit_members(
    org_id: str,
    unit_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Who a workspace or group lists, and where each came from. Any member."""
    await require_org_member(org_id, current_user, db)
    unit = await _member_set(db, org_id, unit_id)
    rows = (
        await db.execute(
            select(OrgUnitMember, User)
            .join(User, User.id == OrgUnitMember.user_id)
            .where(OrgUnitMember.unit_id == unit.id)
            .order_by(User.username, User.id)
        )
    ).all()
    return ApiResponse(
        data=[
            {
                "user_id": user.id,
                "username": user.username,
                "display_name": user.display_name,
                "email": user.email,
                # ``local``, or the identity provider whose directory listed them.
                "source": row.source,
                "added_at": row.created_at.isoformat() if row.created_at else "",
            }
            for row, user in rows
        ]
    )


async def _member_change_target(
    db: AsyncSession, org_id: str, unit_id: str, user_id: str, current_user: User
) -> tuple[OrgUnit, OrgMembership]:
    """Lock, check the actor may change *user_id*'s listing in *unit_id*, and
    return the unit and the target's membership."""
    _refuse_market(org_id)
    _, actor = await _managed_unit(db, org_id, unit_id, current_user)
    await _lock_org(db, org_id)
    unit = await _member_set(db, org_id, unit_id)
    target = (
        await db.execute(
            select(OrgMembership).where(
                OrgMembership.org_id == org_id, OrgMembership.user_id == user_id
            )
        )
    ).scalar_one_or_none()
    if target is None:
        raise AppError("membership_not_found", status_code=404)
    from fim_one.web.org_tokens import refuse_org_token_account

    # A token reaches what its own department reaches, set on the token.
    await refuse_org_token_account(db, user_id)
    if target.user_id != current_user.id and not perms.may_act_on(
        await org_permissions_of(actor, db),
        actor_is_owner=actor.role == "owner",
        target=await org_permissions_of(target, db),
        target_is_owner=target.role == "owner",
    ):
        # Listing someone changes what they can reach: as with placing them
        # in a department, not for a member who holds more than the actor.
        raise HTTPException(status_code=403, detail="Organization admin access required")
    return unit, target


@router.put("/{org_id}/units/{unit_id}/members/{user_id}", response_model=ApiResponse)
async def add_unit_member(
    org_id: str,
    unit_id: str,
    user_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """List a member of the organization in a workspace or group (``local``)."""
    unit, _ = await _member_change_target(db, org_id, unit_id, user_id, current_user)
    existing = (
        await db.execute(
            select(OrgUnitMember).where(
                OrgUnitMember.unit_id == unit.id, OrgUnitMember.user_id == user_id
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return ApiResponse(data={"user_id": user_id, "unit_id": unit.id, "source": existing.source})
    db.add(OrgUnitMember(org_id=org_id, unit_id=unit.id, user_id=user_id, source="local"))
    member = await db.get(User, user_id)
    await _record(
        db,
        current_user,
        actions.ORG_UNIT_MEMBER_ADD,
        org_id,
        target_type="user",
        target_id=user_id,
        target_label=label_of(member) if member is not None else None,
        changes=diff_changes({}, {_kind_label(unit.unit_type): unit.name}),
    )
    await db.commit()
    return ApiResponse(data={"user_id": user_id, "unit_id": unit.id, "source": "local"})


@router.delete("/{org_id}/units/{unit_id}/members/{user_id}", response_model=ApiResponse)
async def remove_unit_member(
    org_id: str,
    unit_id: str,
    user_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Take a member out of a workspace or group.

    One a directory listed comes back at its next sync while the directory
    still lists them.
    """
    unit, _ = await _member_change_target(db, org_id, unit_id, user_id, current_user)
    row = (
        await db.execute(
            select(OrgUnitMember).where(
                OrgUnitMember.unit_id == unit.id, OrgUnitMember.user_id == user_id
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise AppError("unit_member_not_found", status_code=404)
    member = await db.get(User, user_id)
    await _record(
        db,
        current_user,
        actions.ORG_UNIT_MEMBER_REMOVE,
        org_id,
        target_type="user",
        target_id=user_id,
        target_label=label_of(member) if member is not None else None,
        changes=diff_changes({_kind_label(unit.unit_type): unit.name}, {}),
        detail=None if row.source == "local" else "listed by a directory",
    )
    await db.delete(row)
    await db.commit()
    return ApiResponse(data={"removed": user_id, "unit_id": unit.id})


# ---------------------------------------------------------------------------
# Directory sync
# ---------------------------------------------------------------------------


class DirectorySyncBody(BaseModel):
    provider_id: str = Field(..., min_length=1, max_length=36)
    # Confirmed by the caller after a 409 ``directory_sync_mass_removal``.
    force: bool = False


@router.post("/{org_id}/directory-sync", response_model=ApiResponse)
async def sync_directory(
    org_id: str,
    body: DirectorySyncBody,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Bring an LDAP directory's departments and groups into this organization.

    The provider is the organization's own (``directory_sync.manage``), or
    an instance-wide one (a platform administrator only: its directory is
    not the organization's to read). The directory is read first, then
    the organization is locked and the result written
    (:func:`fim_one.web.services.directory_sync.apply_directory`). Nothing
    is deleted and no limit is lifted: a node the directory no longer has is
    switched off. If the directory cannot be read, nothing changes (502).
    """
    from fim_one.web import sso_ldap
    from fim_one.web.api.identity_providers import internal_ok, require_ldap_client
    from fim_one.web.services import directory_sync
    from fim_one.web.sso import SSOError

    _refuse_market(org_id)
    if not current_user.is_admin:
        await require_org_member(org_id, current_user, db)
    provider = await db.get(IdentityProvider, body.provider_id)
    if provider is None or provider.provider_type != "ldap" or (
        provider.org_id is not None and provider.org_id != org_id
    ):
        raise AppError("identity_provider_not_found", status_code=404)
    if provider.org_id is None:
        if not current_user.is_admin:
            raise AppError("identity_provider_not_found", status_code=404)
    elif not current_user.is_admin:
        await require_org_permission(org_id, current_user, db, perms.DIRECTORY_SYNC_MANAGE)
    if await db.get(Organization, org_id) is None:
        raise AppError("org_not_found", status_code=404)
    config = dict(provider.config or {})
    if not (config.get("department_base_dn") or config.get("group_base_dn")):
        raise AppError(
            "directory_sync_not_configured",
            status_code=400,
            detail="Set a department base DN or a group base DN on the provider first",
        )
    require_ldap_client()
    provider_id, provider_name, secret = provider.id, provider.name, provider.secret
    provider_org = provider.org_id
    inside_ok = internal_ok(provider)
    # Read the directory with no transaction open: the read may take seconds.
    await db.commit()
    try:
        snapshot = await asyncio.to_thread(
            sso_ldap.fetch_directory, config, secret, internal_ok=inside_ok
        )
    except sso_ldap.DirectoryNotUnique as exc:
        raise AppError(
            "directory_ids_not_unique", status_code=502, detail=exc.detail[:300]
        ) from exc
    except SSOError as exc:
        raise AppError(
            "identity_provider_unreachable", status_code=502, detail=exc.detail[:300]
        ) from exc

    duplicate = sso_ldap.duplicate_external_id(snapshot)
    if duplicate is not None:
        raise AppError(
            "directory_ids_not_unique",
            status_code=502,
            detail="Two directory entries share one id: set a unique id attribute",
        )
    await _lock_org(db, org_id)
    # Read again under the organization's lock (a change of an organization's
    # provider takes the same lock): deleted or pointed elsewhere meanwhile.
    again = await db.get(IdentityProvider, provider_id, populate_existing=True)
    if (
        again is None
        or again.org_id != provider_org
        or again.provider_type != "ldap"
        or dict(again.config or {}) != config
    ):
        raise AppError(
            "identity_provider_changed",
            status_code=409,
            detail="The provider changed during the sync; run it again",
        )
    try:
        counts = await directory_sync.apply_directory(
            db, org_id, provider_id, snapshot, force=body.force
        )
    except directory_sync.TooManyLeaving as exc:
        await db.rollback()
        raise AppError(
            "directory_sync_mass_removal",
            status_code=409,
            detail=(
                f"This sync would take {exc.leaving} of {exc.linked} linked members out of "
                "their department or groups. The directory may be answering with too little "
                "(an access rule on the service account, a wrong subject attribute). Check it, "
                "or run the sync again with force."
            ),
            detail_args={"leaving": exc.leaving, "linked": exc.linked},
        ) from None
    except directory_sync.TreeTooDeep as exc:
        await db.rollback()
        raise AppError(
            "directory_tree_too_deep",
            status_code=409,
            detail=f"The tree under {exc.args[0]} would be too deep",
        ) from None
    await _record(
        db,
        current_user,
        actions.ORG_DIRECTORY_SYNC,
        org_id,
        target_type="identity_provider",
        target_id=provider_id,
        target_label=provider_name,
        detail=counts.detail("ldap" + (" (forced)" if body.force else "")),
    )
    await db.commit()
    return ApiResponse(data={**counts.as_dict(), "unmoved": counts.unmoved[:20]})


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
    role = await _locked_role(db, org_id, role_id)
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
    # Read back under the lock: once it is released the role may be deleted.
    try:
        await db.flush()
        await db.refresh(role)
        out = _role_out(role)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise AppError("org_role_name_taken", status_code=409) from None
    return ApiResponse(data=out)


@router.delete("/{org_id}/roles/{role_id}", response_model=ApiResponse)
async def delete_role(
    org_id: str,
    role_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Delete a role no member holds (409 ``org_role_in_use`` otherwise)."""
    actor = await require_org_permission(org_id, current_user, db, perms.ROLES_MANAGE)
    # Giving a member a role takes the same lock: without it a role handed
    # out while this request counts its holders is deleted under the member,
    # who is left with no role and no error.
    role = await _locked_role(db, org_id, role_id)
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
            detail=(
                "Model limits are off for this organization; a platform administrator "
                "can switch on Limits on members for it under Admin > Organizations"
            ),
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
