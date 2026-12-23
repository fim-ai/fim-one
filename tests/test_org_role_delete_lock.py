"""Changing a role, deleting it and giving it to a member take the organization's lock.

Without it, a role handed out while a delete request has already counted
its holders is deleted under the member, who is left a plain member with no
error; and a role deleted while it is being changed fails the change on a
row that is gone (a 500). All of them read the role under the same lock
(``org_structure._lock_org``), so each sees what the one before committed.

The lock is checked as taken on every backend, and with two sessions on
PostgreSQL when ``FIM_TEST_PG_URL`` is set.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest

from fim_one.db.models.organization import OrgRole
from fim_one.web.api import org_structure
from tests.audit.harness import World, backends, world  # noqa: F401


@pytest.fixture(params=backends())
def audit_backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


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


async def test_changing_a_role_locks_the_organization(world: World, locked: list[str]) -> None:
    boss = await world.user("boss")
    org = await world.org("Acme", boss)
    role = await _role(world, org.id)
    r = await world.call(
        "PUT", f"/api/orgs/{org.id}/roles/{role.id}", by=boss,
        json={"name": "Reviewer", "permissions": []},
    )
    assert locked == [org.id]
    assert r.json()["data"]["name"] == "Reviewer"


async def test_a_role_deleted_while_it_is_being_changed_is_not_found(world: World) -> None:
    """Two sessions: the change waits for the delete, then answers 404, not 500."""
    if world.backend != "postgresql":
        pytest.skip("row locks: PostgreSQL only")
    boss = await world.user("boss")
    org = await world.org("Acme", boss)
    role = await _role(world, org.id)

    async with world.factory() as other:
        # The other session holds the organization, as a delete in flight does.
        await org_structure._lock_org(other, org.id)
        change = asyncio.create_task(
            world.call(
                "PUT", f"/api/orgs/{org.id}/roles/{role.id}", by=boss,
                json={"name": "Reviewer", "permissions": []}, expect=(200, 404, 500),
            )
        )
        await asyncio.sleep(0.5)
        assert not change.done(), "the change did not wait for the organization's lock"
        doomed = await other.get(OrgRole, role.id)
        assert doomed is not None
        await other.delete(doomed)
        await other.commit()

    response = await asyncio.wait_for(change, timeout=10)
    assert response.status_code == 404
    assert response.json()["error_code"] == "org_role_not_found"
