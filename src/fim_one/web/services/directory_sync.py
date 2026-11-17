"""Departments and user groups brought in from a directory.

Two ways in, both one-way (the directory is read, never written):

- :func:`apply_directory`: an LDAP provider's organizational units become
  departments and its groups become user groups of one organization, and
  the people linked to the provider who are members of that organization
  are placed and listed to match.
- :func:`apply_oidc_groups`: at an OIDC sign-in, the values of the
  provider's groups claim become user groups of the provider's
  organization, and the person signing in is listed in exactly those of
  them.

What these never do:

- Delete a node, or touch ``org_unit_grants``. A node the directory no
  longer has is switched off (``is_active``): what was limited to it stays
  limited, and it reaches nobody. So no sync result opens a limited
  resource to more people than the directory itself put in its nodes.
- Make anyone a member of the organization, or take anyone out.
- Move a member placed in a local department, or remove a member of a
  group that was added here (``source`` ``local``).

Both run under the organization's row lock, which the caller takes; the
directory is read before it (no network wait while the lock is held).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.db.models.identity import ExternalIdentity
from fim_one.db.models.organization import (
    UNIT_DEPARTMENT,
    UNIT_GROUP,
    OrgMembership,
    OrgUnit,
    OrgUnitMember,
)
from fim_one.web.sso_ldap import DirectoryNode, DirectorySnapshot

__all__ = [
    "MAX_CLAIMED_GROUPS",
    "SyncCounts",
    "TooManyLeaving",
    "TreeTooDeep",
    "apply_directory",
    "apply_oidc_groups",
    "claimed_groups",
    "drop_listings",
    "drop_provider_listings",
    "rebuild_paths",
]

#: Most groups one OIDC sign-in may name; the rest are ignored.
MAX_CLAIMED_GROUPS = 100
# ``org_units.path`` is at most 400 characters (ten levels of ids).
_MAX_PATH = 400


class TreeTooDeep(Exception):
    """A sync would put a local subtree deeper than a path can hold."""


class TooManyLeaving(Exception):
    """A sync would take more than half of the provider's linked members out
    of their department or groups: more likely a directory that answered
    with too little (an access rule, a wrong subject attribute) than that
    many people leaving at once."""

    def __init__(self, leaving: int, linked: int) -> None:
        super().__init__(f"{leaving} of {linked}")
        self.leaving = leaving
        self.linked = linked


#: A sync that would take out at least this many people, and more than half
#: of the provider's linked members, needs ``force``.
MASS_LEAVING_MIN = 5


@dataclass
class SyncCounts:
    created: int = 0
    renamed: int = 0
    moved: int = 0
    deactivated: int = 0
    reactivated: int = 0
    placed: int = 0
    added: int = 0
    removed: int = 0
    # Nodes not brought in, or not moved: the organization is at its limit,
    # or the tree would be deeper than a department may sit.
    skipped: int = 0
    # Nodes told apart by their DN (the id attribute had no value).
    dn_ids: int = 0
    # Names of synced departments left where they were because moving them
    # would have put their subtree too deep.
    unmoved: list[str] = field(default_factory=list)
    # Members taken out of a synced department or out of a group.
    leaving: set[str] = field(default_factory=set)

    def changed(self) -> bool:
        return any(
            (
                self.created,
                self.renamed,
                self.moved,
                self.deactivated,
                self.reactivated,
                self.placed,
                self.added,
                self.removed,
            )
        )

    def as_dict(self) -> dict[str, int]:
        return {
            "created": self.created,
            "renamed": self.renamed,
            "moved": self.moved,
            "deactivated": self.deactivated,
            "reactivated": self.reactivated,
            "placed": self.placed,
            "added": self.added,
            "removed": self.removed,
            "skipped": self.skipped,
            "dn_ids": self.dn_ids,
        }

    def detail(self, prefix: str) -> str:
        parts = ", ".join(f"{k} {v}" for k, v in self.as_dict().items() if v)
        return f"{prefix}: {parts or 'no change'}"


async def rebuild_paths(db: AsyncSession, org_id: str) -> None:
    """Recompute every node's ``path`` and ``depth`` from ``parent_id``.

    Only for a tree whose parents were just set by a sync: every synced
    department's parent is another synced department or the top, so no
    cycle can arise. Nodes are left as they are where nothing changed.
    """
    units = list(
        (await db.execute(select(OrgUnit).where(OrgUnit.org_id == org_id))).scalars().all()
    )
    children: dict[str | None, list[OrgUnit]] = {}
    for unit in units:
        children.setdefault(unit.parent_id, []).append(unit)
    stack: list[tuple[OrgUnit, str, int]] = [(u, "/", 1) for u in children.get(None, [])]
    while stack:
        unit, prefix, depth = stack.pop()
        path = f"{prefix}{unit.id}/"
        if len(path) > _MAX_PATH:
            raise TreeTooDeep(unit.name)
        if unit.path != path:
            unit.path = path
        if unit.depth != depth:
            unit.depth = depth
        stack.extend((child, path, depth + 1) for child in children.get(unit.id, []))


async def _synced(
    db: AsyncSession, org_id: str, provider_id: str, unit_type: str
) -> dict[str, OrgUnit]:
    rows = (
        await db.execute(
            select(OrgUnit).where(
                OrgUnit.org_id == org_id,
                OrgUnit.external_provider_id == provider_id,
                OrgUnit.unit_type == unit_type,
            )
        )
    ).scalars()
    return {u.external_id: u for u in rows.all() if u.external_id}


async def _room(db: AsyncSession, org_id: str, unit_type: str) -> int:
    """How many more nodes of *unit_type* the organization may hold."""
    from fim_one.web.api.org_structure import unit_room

    return await unit_room(db, org_id, unit_type)


async def _upsert_nodes(
    db: AsyncSession,
    org_id: str,
    provider_id: str,
    unit_type: str,
    nodes: list[DirectoryNode],
    counts: SyncCounts,
) -> dict[str, OrgUnit]:
    """Create, rename, re-parent and switch on the nodes the directory has;
    switch off the synced ones it no longer has. Returns the active ones by
    external id."""
    from fim_one.web.api.org_structure import MAX_UNIT_DEPTH

    existing = await _synced(db, org_id, provider_id, unit_type)
    room = await _room(db, org_id, unit_type)
    # The tree as it is, to tell how deep each node's subtree reaches.
    tree = list(
        (await db.execute(select(OrgUnit.path, OrgUnit.depth).where(OrgUnit.org_id == org_id)))
        .tuples()
        .all()
    )

    def height(unit: OrgUnit) -> int:
        return max((d for p, d in tree if p.startswith(unit.path)), default=unit.depth) - unit.depth

    seen: dict[str, OrgUnit] = {}
    depth: dict[str, int] = {}
    for node in nodes:
        if node.external_id in seen:
            continue
        parent = seen.get(node.parent_external_id) if node.parent_external_id else None
        if node.parent_external_id and parent is None:
            # Its parent was skipped: so is it.
            counts.skipped += 1
            continue
        level = depth[node.parent_external_id] + 1 if parent is not None and node.parent_external_id else 1
        if level > MAX_UNIT_DEPTH:
            counts.skipped += 1
            continue
        depth[node.external_id] = level
        unit = existing.get(node.external_id)
        wanted_parent = parent.id if parent is not None else None
        if unit is not None and unit.parent_id != wanted_parent and level + height(unit) > MAX_UNIT_DEPTH:
            # Moving it would put what is below it (local departments and
            # workspaces too) deeper than allowed: it stays where it is.
            counts.skipped += 1
            counts.unmoved.append(unit.name)
            wanted_parent = unit.parent_id
            depth[node.external_id] = unit.depth
        if unit is None:
            if room <= 0:
                counts.skipped += 1
                continue
            room -= 1
            unit = OrgUnit(
                org_id=org_id,
                parent_id=parent.id if parent is not None else None,
                name=node.name or node.external_id[:100],
                unit_type=unit_type,
                path="",
                depth=1,
                is_active=True,
                external_provider_id=provider_id,
                external_id=node.external_id,
            )
            db.add(unit)
            await db.flush()
            counts.created += 1
        else:
            if node.name and unit.name != node.name:
                unit.name = node.name
                counts.renamed += 1
            if unit.parent_id != wanted_parent:
                unit.parent_id = wanted_parent
                counts.moved += 1
            if not unit.is_active:
                unit.is_active = True
                counts.reactivated += 1
        seen[node.external_id] = unit
    for external_id, unit in existing.items():
        if external_id not in seen and unit.is_active:
            unit.is_active = False
            counts.deactivated += 1
    return seen


async def _linked_members(
    db: AsyncSession, org_id: str, provider_id: str
) -> dict[str, OrgMembership]:
    """The provider's linked people who are members of *org_id*, by subject."""
    rows = (
        await db.execute(
            select(ExternalIdentity.subject, OrgMembership)
            .join(OrgMembership, OrgMembership.user_id == ExternalIdentity.user_id)
            .where(ExternalIdentity.provider_id == provider_id, OrgMembership.org_id == org_id)
        )
    ).all()
    return {subject: membership for subject, membership in rows}


async def _set_listed(
    db: AsyncSession,
    org_id: str,
    unit: OrgUnit,
    provider_id: str,
    wanted: set[str],
    counts: SyncCounts,
) -> None:
    """Make the provider's rows of *unit* exactly *wanted* (user ids); leave local rows."""
    rows = list(
        (await db.execute(select(OrgUnitMember).where(OrgUnitMember.unit_id == unit.id)))
        .scalars()
        .all()
    )
    present = {row.user_id for row in rows}
    for row in rows:
        if row.source == provider_id and row.user_id not in wanted:
            await db.delete(row)
            counts.removed += 1
            counts.leaving.add(row.user_id)
    for user_id in sorted(wanted - present):
        db.add(OrgUnitMember(org_id=org_id, unit_id=unit.id, user_id=user_id, source=provider_id))
        counts.added += 1


async def apply_directory(
    db: AsyncSession,
    org_id: str,
    provider_id: str,
    snapshot: DirectorySnapshot,
    *,
    force: bool = False,
) -> SyncCounts:
    """Bring *snapshot* into *org_id*. The caller holds the organization's lock
    and commits (or rolls back). See the module docstring for what is and is
    not changed.

    Raises :class:`TooManyLeaving`, having changed rows the caller must roll
    back, when more than half of the provider's linked members (and at least
    :data:`MASS_LEAVING_MIN`) would be taken out of a synced department or a
    group, unless *force*.
    """
    counts = SyncCounts(dn_ids=snapshot.dn_ids)
    members = await _linked_members(db, org_id, provider_id)

    if snapshot.departments is not None:
        departments = await _upsert_nodes(
            db, org_id, provider_id, UNIT_DEPARTMENT, snapshot.departments, counts
        )
        await db.flush()
        await rebuild_paths(db, org_id)
        synced_ids = {
            u.id for u in (await _synced(db, org_id, provider_id, UNIT_DEPARTMENT)).values()
        }
        for subject, membership in members.items():
            # A member placed in a local department stays where they are.
            if membership.unit_id is not None and membership.unit_id not in synced_ids:
                continue
            # Someone the directory no longer has, like someone in no synced
            # unit, is placed nowhere.
            department = snapshot.people.get(subject)
            target = departments.get(department) if department else None
            target_id = target.id if target is not None else None
            if membership.unit_id != target_id:
                if target_id is None:
                    counts.leaving.add(membership.user_id)
                membership.unit_id = target_id
                counts.placed += 1

    if snapshot.groups is not None:
        # Groups sit at the top, whatever the directory nests.
        flat = [DirectoryNode(n.external_id, n.name) for n in snapshot.groups]
        groups = await _upsert_nodes(db, org_id, provider_id, UNIT_GROUP, flat, counts)
        await db.flush()
        await rebuild_paths(db, org_id)
        for external_id, unit in groups.items():
            wanted = {
                members[subject].user_id
                for subject in snapshot.group_members.get(external_id, set())
                if subject in members
            }
            await _set_listed(db, org_id, unit, provider_id, wanted, counts)
    leaving = len(counts.leaving)
    if not force and leaving >= MASS_LEAVING_MIN and leaving * 2 > len(members):
        raise TooManyLeaving(leaving, len(members))
    return counts


def claimed_groups(claims: dict[str, Any], claim: str, prefix: str = "") -> list[str]:
    """The group names *claim* holds: a list of strings, or one string.

    Each trimmed, at most 255 characters (longer ones are ignored), once
    each, at most :data:`MAX_CLAIMED_GROUPS`. With *prefix*, only names
    that start with it count (a Keycloak claim with full paths lists
    ``/fim/staff``; the prefix ``/fim/`` keeps the groups under ``fim``).
    """
    value = claims.get(claim)
    items: Iterable[Any]
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple)):
        items = value
    else:
        return []
    names: list[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        name = item.strip()
        if prefix and not name.startswith(prefix):
            continue
        if name and len(name) <= 255 and name not in names:
            names.append(name)
        if len(names) >= MAX_CLAIMED_GROUPS:
            break
    return names


async def apply_oidc_groups(
    db: AsyncSession,
    org_id: str,
    provider_id: str,
    user_id: str,
    names: list[str],
    *,
    create: bool = False,
) -> SyncCounts:
    """List *user_id* in exactly the provider's groups named *names* in *org_id*.

    Only groups this provider brought in count: a local group, or another
    provider's, of the same name is never matched. With *create*, a name
    with no such group yet gets one (the claim value is both its external
    id and its name), within the organization's group limit; without it,
    such a name is ignored. Only rows this provider added are removed; a
    group the person was added to here stays. Nothing happens for someone
    who is not a member of the organization. The caller holds the lock and
    commits.
    """
    counts = SyncCounts()
    is_member = (
        await db.execute(
            select(OrgMembership.id).where(
                OrgMembership.org_id == org_id, OrgMembership.user_id == user_id
            )
        )
    ).first()
    if is_member is None:
        return counts
    existing = await _synced(db, org_id, provider_id, UNIT_GROUP)
    room = await _room(db, org_id, UNIT_GROUP) if create else 0
    wanted: set[str] = set()
    for name in names:
        unit = existing.get(name)
        if unit is None:
            if not create:
                continue
            if room <= 0:
                counts.skipped += 1
                continue
            room -= 1
            unit = OrgUnit(
                org_id=org_id,
                parent_id=None,
                name=name[:100],
                unit_type=UNIT_GROUP,
                path="",
                depth=1,
                is_active=True,
                external_provider_id=provider_id,
                external_id=name,
            )
            db.add(unit)
            await db.flush()
            unit.path = f"/{unit.id}/"
            existing[name] = unit
            counts.created += 1
        if unit.is_active:
            wanted.add(unit.id)
    rows = list(
        (
            await db.execute(
                select(OrgUnitMember).where(
                    OrgUnitMember.user_id == user_id,
                    OrgUnitMember.unit_id.in_([u.id for u in existing.values()]),
                )
            )
        )
        .scalars()
        .all()
    )
    present = {row.unit_id for row in rows}
    for row in rows:
        if row.source == provider_id and row.unit_id not in wanted:
            await db.delete(row)
            counts.removed += 1
    for unit_id in sorted(wanted - present):
        db.add(OrgUnitMember(org_id=org_id, unit_id=unit_id, user_id=user_id, source=provider_id))
        counts.added += 1
    return counts


async def drop_provider_listings(db: AsyncSession, provider_id: str) -> int:
    """Remove every listing *provider_id* made, in any organization. Returns how many.

    For a provider deleted, or one whose groups claim is switched off: what
    it put people in should not outlive its say. Groups themselves stay.
    """
    result = await db.execute(delete(OrgUnitMember).where(OrgUnitMember.source == provider_id))
    return int(getattr(result, "rowcount", 0) or 0)


async def drop_listings(db: AsyncSession, org_id: str, user_id: str) -> None:
    """Take *user_id* out of every workspace and group of *org_id* (they left it)."""
    await db.execute(
        delete(OrgUnitMember).where(
            OrgUnitMember.org_id == org_id, OrgUnitMember.user_id == user_id
        )
    )
