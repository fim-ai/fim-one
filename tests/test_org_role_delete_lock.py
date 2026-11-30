"""Deleting a role and giving it to a member take the organization's lock.

Without it, a role handed out while a delete request has already counted
its holders is deleted under the member, who is left a plain member with no
error. Both sides read the role under the same lock
(``org_structure._lock_org``), so one of them sees the other's result.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest

from fim_one.db.models.organization import OrgRole
from fim_one.web.api import org_structure
from tests.audit.harness import World, world  # noqa: F401


@pytest.fixture()
def locked() -> Iterator[list[str]]:
    """The organization ids the lock was taken for, in order."""
    taken: list[str] = []
    real = org_structure._lock_org

    async def _recording(db: Any, org_id: str) -> Any:
        taken.append(org_id)
        return await real(db, org_id)

    with patch.object(org_structure, "_lock_org", _recording):
        yield taken


async def _role(world: World, org_id: str) -> OrgRole:
    role = OrgRole(id=str(uuid.uuid4()), org_id=org_id, name="Reader", permissions=[])
    await world.add(role)
    return role


async def test_deleting_a_role_locks_the_organization(world: World, locked: list[str]) -> None:
    boss = await world.user("boss")
    org = await world.org("Acme", boss)
    role = await _role(world, org.id)
    await world.call("DELETE", f"/api/orgs/{org.id}/roles/{role.id}", by=boss)
    assert locked == [org.id]
    assert await world.get(OrgRole, role.id) is None


async def test_giving_a_role_locks_the_organization(world: World, locked: list[str]) -> None:
    boss, member, joiner = (
        await world.user("boss"), await world.user("member"), await world.user("joiner"),
    )
    org = await world.org("Acme", boss, member=member)
    role = await _role(world, org.id)

    await world.call(
        "PATCH", f"/api/orgs/{org.id}/members/{member.id}", by=boss, json={"role_id": role.id}
    )
    assert locked == [org.id]
    await world.call(
        "POST", f"/api/orgs/{org.id}/members", by=boss,
        json={"username": "joiner", "role_id": role.id},
    )
    assert locked == [org.id, org.id]
    assert joiner.id

    # Held now: the delete is refused instead of stripping it.
    r = await world.call("DELETE", f"/api/orgs/{org.id}/roles/{role.id}", by=boss, expect=409)
    assert r.json()["error_code"] == "org_role_in_use"
