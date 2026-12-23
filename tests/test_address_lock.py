"""One address, one account, when several ways of creating it run at once."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import func, select

from fim_one.db.models import User
from fim_one.web.services.address_lock import lock_address
from tests.audit.harness import World, backends, world  # noqa: F401

pytestmark = pytest.mark.timeout(120)


@pytest.fixture(params=backends())
def audit_backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


async def test_an_administrator_creating_one_user_twice_at_once(world: World) -> None:  # noqa: F811
    root = await world.user("root", admin=True)
    body = {"email": "twice@example.test", "password": "new-password-1"}

    async def create(name: str) -> int:
        response = await world.call(
            "POST", "/api/admin/users", by=root, json={**body, "username": name}, expect=(200, 409)
        )
        return response.status_code

    outcome = await asyncio.gather(*(create(f"twice{n}") for n in range(5)))

    assert sorted(outcome) == [200, 409, 409, 409, 409]
    async with world.factory() as db:
        assert await db.scalar(select(func.count(User.id)).where(User.email == body["email"])) == 1


async def test_the_second_waits_whatever_the_case_of_the_address(world: World) -> None:  # noqa: F811
    async with world.factory() as first, world.factory() as second:
        await lock_address(first, "Ada@Example.test")
        waiting = asyncio.create_task(lock_address(second, "ada@example.test"))
        await asyncio.sleep(0.3)
        assert not waiting.done()
        await first.commit()
        await asyncio.wait_for(waiting, 10)
        await second.rollback()
