"""Who may retrieve a knowledge base document.

A document of a knowledge base may be limited to some departments and some
people (``kb_documents.access_scope``). The limit is about *who is asking*:
a knowledge base reaches other people through an agent or a workflow it is
bound to, and the person whose search it is (the one chatting, the
workflow's runner, the user of an embedded chat or of an API key) is the
viewer the limit is checked against, not the agent's owner.

Rules:

- No scope: everyone who can use the knowledge base retrieves it.
- A scope: the knowledge base's owner, a listed person, and a member of a
  listed department or of any department below one do. Nobody else does.
- An id in a scope that no longer exists admits nobody: deleting a
  department or an account never widens a document.
- A scope that cannot be read admits only the owner.

:func:`viewer_unit_ids` is the one place that says which units a viewer is
in. Departments come from ``org_memberships.unit_id`` and the unit's path
(a department covers its subtree, so a member of ``/a/b/`` is reached by a
grant to ``a`` as well as to ``b``). Other kinds of unit (user groups,
workspaces) are to be added there.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

__all__ = [
    "MAX_SCOPE_ENTRIES",
    "hidden_document_ids",
    "normalize_scope",
    "scope_admits",
    "scope_entries",
    "unknown_scope_entries",
    "viewer_unit_ids",
]

#: The most departments, and the most people, one document can list.
MAX_SCOPE_ENTRIES = 100


def scope_entries(scope: Any) -> tuple[list[str], list[str]] | None:
    """``(unit_ids, user_ids)`` of a stored scope; ``None`` for no scope.

    A stored value that is not the expected shape reads as a scope listing
    nobody (only the owner retrieves the document).
    """
    if scope is None:
        return None
    if not isinstance(scope, Mapping):
        return [], []
    units = scope.get("unit_ids")
    users = scope.get("user_ids")
    return (
        [u for u in units if isinstance(u, str)] if isinstance(units, list) else [],
        [u for u in users if isinstance(u, str)] if isinstance(users, list) else [],
    )


def normalize_scope(unit_ids: Iterable[str], user_ids: Iterable[str]) -> dict[str, list[str]] | None:
    """The value stored for a scope: de-duplicated, in order; ``None`` when empty."""
    units = list(dict.fromkeys(u for u in unit_ids if u))
    users = list(dict.fromkeys(u for u in user_ids if u))
    if not units and not users:
        return None
    return {"unit_ids": units, "user_ids": users}


def scope_admits(
    scope: Any,
    *,
    viewer_id: str | None,
    owner_id: str,
    viewer_units: Collection[str],
) -> bool:
    """Whether *viewer_id*, in *viewer_units*, may retrieve a document with *scope*."""
    entries = scope_entries(scope)
    if entries is None:
        return True
    if viewer_id is not None and viewer_id == owner_id:
        return True
    if viewer_id is None:
        return False
    units, users = entries
    if viewer_id in users:
        return True
    return any(unit in viewer_units for unit in units)


async def viewer_unit_ids(db: AsyncSession, user_id: str) -> frozenset[str]:
    """The units *user_id* is in, with every unit above them.

    A department grant covers its subtree, so the ids on the path of each
    department the user is placed in are all units the user is reached
    through.
    """
    from fim_one.db.models.organization import OrgMembership, OrgUnit

    paths = (
        await db.execute(
            select(OrgUnit.path)
            .join(OrgMembership, OrgMembership.unit_id == OrgUnit.id)
            .where(OrgMembership.user_id == user_id)
        )
    ).scalars()
    found: set[str] = set()
    for path in paths:
        found.update(part for part in (path or "").split("/") if part)
    return frozenset(found)


async def hidden_document_ids(
    db: AsyncSession, kb_id: str, *, owner_id: str, viewer_id: str | None
) -> frozenset[str]:
    """The documents of *kb_id* that *viewer_id* may not retrieve.

    *owner_id* is the knowledge base's owner, who retrieves everything.
    ``viewer_id=None`` (no known viewer) retrieves only documents with no
    scope.
    """
    from fim_one.db.models.knowledge_base import KBDocument

    if viewer_id is not None and viewer_id == owner_id:
        return frozenset()
    rows = (
        await db.execute(
            select(KBDocument.id, KBDocument.access_scope).where(
                KBDocument.kb_id == kb_id, KBDocument.access_scope.is_not(None)
            )
        )
    ).all()
    if not rows:
        return frozenset()
    units = await viewer_unit_ids(db, viewer_id) if viewer_id else frozenset()
    return frozenset(
        doc_id
        for doc_id, scope in rows
        if not scope_admits(scope, viewer_id=viewer_id, owner_id=owner_id, viewer_units=units)
    )


async def unknown_scope_entries(
    db: AsyncSession,
    *,
    owner_id: str,
    unit_ids: Collection[str],
    user_ids: Collection[str],
    kept: Any = None,
) -> tuple[list[str], list[str]]:
    """The ids of a new scope the owner may not list: ``(units, users)``.

    An owner lists departments of the organizations they belong to, and
    people who are themselves or members of one of those organizations.
    Ids already in the stored scope *kept* stay allowed even when they no
    longer qualify (a department deleted, an organization left): dropping
    them would be the only way to save, and dropping the last of them
    would open the document to everyone.
    """
    from fim_one.db.models.organization import OrgMembership, OrgUnit

    stored = scope_entries(kept) or ([], [])
    new_units = [u for u in dict.fromkeys(unit_ids) if u not in stored[0]]
    new_users = [u for u in dict.fromkeys(user_ids) if u not in stored[1] and u != owner_id]
    if not new_units and not new_users:
        return [], []
    org_ids = list(
        (
            await db.execute(select(OrgMembership.org_id).where(OrgMembership.user_id == owner_id))
        ).scalars()
    )
    known_units: set[str] = set()
    known_users: set[str] = set()
    if org_ids and new_units:
        known_units = set(
            (
                await db.execute(
                    select(OrgUnit.id).where(OrgUnit.id.in_(new_units), OrgUnit.org_id.in_(org_ids))
                )
            ).scalars()
        )
    if org_ids and new_users:
        known_users = set(
            (
                await db.execute(
                    select(OrgMembership.user_id).where(
                        OrgMembership.user_id.in_(new_users), OrgMembership.org_id.in_(org_ids)
                    )
                )
            ).scalars()
        )
    return (
        [u for u in new_units if u not in known_units],
        [u for u in new_users if u not in known_users],
    )
