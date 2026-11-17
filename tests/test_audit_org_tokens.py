"""Organization tokens on both databases: their audit records, and a call made with one.

The fuller behaviour (routes, limits, the chat turn, deletion) is in
``tests/test_org_tokens.py`` on SQLite; this runs the administration and a
call on SQLite and, with ``FIM_TEST_PG_URL``, on PostgreSQL.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

import pytest
from sqlalchemy import select

from fim_one.db.models import Agent, Conversation, OrgToken, User
from fim_one.db.models.organization import Organization, OrgUnit, OrgUnitGrant
from tests.audit.harness import World, backends, world  # noqa: F401

_BASE = "/api/org-tokens"


@pytest.fixture(params=backends())
def audit_backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture(autouse=True)
def _fresh_limiter(monkeypatch: pytest.MonkeyPatch) -> None:
    from fim_one.web import org_tokens

    monkeypatch.setattr(org_tokens, "_limiter", org_tokens.RequestLimiter())


@dataclass
class Cast:
    root: User
    ann: User  # owner of Acme
    bob: User  # owner of Globex
    acme: Organization
    agent: str


@pytest.fixture()
async def cast(world: World) -> Cast:
    root = await world.user("root", admin=True)
    ann, bob = await world.user("ann"), await world.user("bob")
    acme = await world.org("Acme", ann)
    await world.org("Globex", bob)
    agent = str(uuid.uuid4())
    await world.add(
        Agent(
            id=agent,
            user_id=ann.id,
            name="Contracts",
            visibility="org",
            org_id=acme.id,
            status="published",
            is_active=True,
        )
    )
    return Cast(root, ann, bob, acme, agent)


async def test_create_update_rotate_and_delete_are_recorded_without_the_secret(
    world: World, cast: Cast
) -> None:
    created = (
        await world.call(
            "POST",
            _BASE,
            by=cast.ann,
            json={"org_id": cast.acme.id, "name": "ERP", "agent_ids": [cast.agent]},
        )
    ).json()["data"]
    secret = created["secret"]
    target = ("org_token", created["id"])
    row = await world.one("org_token.create", actor=cast.ann, org=cast.acme, target=target)
    world.assert_absent(row, secret)
    assert row.changes is not None and row.changes["agent_ids"] == {"from": None, "to": [cast.agent]}

    await world.call(
        "PATCH", f"{_BASE}/{created['id']}", by=cast.root, json={"is_active": False}
    )
    row = await world.one("org_token.update", actor=cast.root, org=cast.acme, target=target)
    assert row.changes == {"is_active": {"from": True, "to": False}}

    # Another organization's owner is told nothing.
    await world.call(
        "PATCH", f"{_BASE}/{created['id']}", by=cast.bob, json={"is_active": True}, expect=404
    )

    rotated = (
        await world.call("POST", f"{_BASE}/{created['id']}/rotate", by=cast.ann)
    ).json()["data"]
    row = await world.one("org_token.rotate", actor=cast.ann, org=cast.acme, target=target)
    world.assert_absent(row, secret, rotated["secret"])

    await world.call("DELETE", f"{_BASE}/{created['id']}", by=cast.ann)
    row = await world.one("org_token.delete", actor=cast.ann, org=cast.acme, target=target)
    world.assert_absent(row, rotated["secret"])
    async with world.factory() as db:
        assert (await db.execute(select(OrgToken))).scalars().all() == []


async def test_a_call_with_the_token_acts_through_its_account(world: World, cast: Cast) -> None:
    unit_id = str(uuid.uuid4())
    await world.add(
        OrgUnit(
            id=unit_id, org_id=cast.acme.id, name="Legal", unit_type="department",
            path=f"/{unit_id}/", depth=1,
        ),
    )
    await world.add(
        OrgUnitGrant(org_id=cast.acme.id, subject_type="agent", subject_id=cast.agent, unit_id=unit_id)
    )
    created = (
        await world.call(
            "POST",
            _BASE,
            by=cast.ann,
            json={
                "org_id": cast.acme.id,
                "name": "ERP",
                "agent_ids": [cast.agent],
                "unit_id": unit_id,
            },
        )
    ).json()["data"]
    headers = {"Authorization": f"Bearer {created['secret']}"}
    agents = (await world.call("GET", "/api/agents", headers=headers)).json()["items"]
    assert [a["id"] for a in agents] == [cast.agent]
    conv = (
        await world.call(
            "POST", "/api/conversations", headers=headers, json={"mode": "react", "agent_id": cast.agent}
        )
    ).json()["data"]
    async with world.factory() as db:
        token = await db.get(OrgToken, created["id"])
        row = await db.get(Conversation, conv["id"])
    assert token is not None and row is not None and row.user_id == token.service_user_id
    await world.call("GET", "/api/orgs", headers=headers, expect=403)

    # Deleting the organization takes the token and its account.
    await world.call("DELETE", f"/api/orgs/{cast.acme.id}", by=cast.ann)
    async with world.factory() as db:
        assert await db.get(OrgToken, created["id"]) is None
        assert await db.get(User, token.service_user_id) is None
    await world.call("GET", "/api/agents", headers=headers, expect=401)
