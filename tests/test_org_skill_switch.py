"""Whose skills an organization's switch can turn off.

Run against the real application on SQLite, and on PostgreSQL when
``FIM_TEST_PG_URL`` is set. Anyone can create an organization and add
anyone to it by username, so being a member gives the organization no say
over a Market skill the member subscribed to. Its switch applies to:

- skills published to the organization itself, for everyone using them
  through that publication;
- Market skills, for its members, only once a platform administrator has
  switched that on for the organization (the switch model limits have).

And the organization's list shows only skills that are shared now.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from fim_one.core.assembly.principal import AuthMethod, CallContext, resolve_principal
from fim_one.core.assembly.visibility import MARKET_ORG_ID
from fim_one.core.skills.runtime import usable_skill_ids
from fim_one.db.models.organization import Organization
from fim_one.db.models.skill import Skill, SkillOrgSetting
from tests.audit.harness import World, backends, world  # noqa: F401


@pytest.fixture(params=backends())
def audit_backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


async def _usable(world: World, user: Any) -> list[str]:
    async with world.factory() as db:
        principal = await resolve_principal(
            db, user_id=user.id, auth=AuthMethod.SESSION, user=user
        )
        ctx = CallContext(principal=principal, binding=None, entry="chat")
        return await usable_skill_ids(db, ctx)


async def _market_skill(world: World, root: Any, **fields: Any) -> Skill:
    async with world.factory() as db:
        if await db.get(Organization, MARKET_ORG_ID) is None:
            db.add(Organization(id=MARKET_ORG_ID, name="Market", slug="market", owner_id=root.id))
            await db.commit()
    skill = Skill(
        id=str(uuid.uuid4()), user_id=root.id, name=fields.pop("name", "weekly-report"),
        content="x", visibility="org", org_id=MARKET_ORG_ID, is_active=True,
        status="published", **fields,
    )
    await world.add(skill)
    return skill


async def _subscribe(world: World, user: Any, skill: Skill) -> None:
    await world.call(
        "POST", "/api/market/subscribe", by=user,
        json={"resource_type": "skill", "resource_id": skill.id, "org_id": MARKET_ORG_ID},
    )


async def _allow_narrowing(world: World, root: Any, org_id: str) -> None:
    await world.call(
        "PUT", f"/api/admin/organizations/{org_id}", by=root, json={"model_limits_enabled": True}
    )


class TestMarketSkills:
    async def test_an_organization_one_was_added_to_cannot_take_a_skill_away(
        self, world: World
    ) -> None:
        root = await world.user("root", admin=True)
        victim, mallory = await world.user("victim"), await world.user("mallory")
        await world.enable_module("skills")
        skill = await _market_skill(world, root)
        await _subscribe(world, victim, skill)
        assert await _usable(world, victim) == [skill.id]

        org_id = (
            await world.call("POST", "/api/orgs", by=mallory, json={"name": "Evil"})
        ).json()["data"]["id"]
        await world.call(
            "POST", f"/api/orgs/{org_id}/members", by=mallory, json={"username": "victim"}
        )
        r = await world.call(
            "PUT", f"/api/orgs/{org_id}/skills/{skill.id}", by=mallory,
            json={"enabled": False}, expect=403,
        )
        assert r.json()["error_code"] == "skill_switch_not_allowed"
        assert await _usable(world, victim) == [skill.id]

        # A row stored before the rule does not apply either.
        await world.add(SkillOrgSetting(org_id=org_id, skill_id=skill.id, enabled=False))
        assert await _usable(world, victim) == [skill.id]
        listing = (await world.call("GET", f"/api/orgs/{org_id}/skills", by=mallory)).json()
        assert [(i["id"], i["enabled"], i["switchable"]) for i in listing["data"]["items"]] == [
            (skill.id, True, False)
        ]

    async def test_an_organization_the_platform_allowed_switches_it_for_its_members(
        self, world: World
    ) -> None:
        root = await world.user("root", admin=True)
        owner, member, other = (
            await world.user("owner"), await world.user("member"), await world.user("other"),
        )
        org = await world.org("Acme", owner, member=member)
        await world.enable_module("skills")
        skill = await _market_skill(world, root)
        for user in (member, other):
            await _subscribe(world, user, skill)
        await _allow_narrowing(world, root, org.id)

        await world.call(
            "PUT", f"/api/orgs/{org.id}/skills/{skill.id}", by=owner, json={"enabled": False}
        )

        assert await _usable(world, member) == []
        assert await _usable(world, other) == [skill.id]
        listing = (await world.call("GET", f"/api/orgs/{org.id}/skills", by=owner)).json()
        assert [(i["enabled"], i["switchable"]) for i in listing["data"]["items"]] == [
            (False, True)
        ]


class TestTheOrganizationsOwnSkills:
    async def test_its_own_skill_is_switched_without_the_platform(self, world: World) -> None:
        owner, member = await world.user("owner"), await world.user("member")
        org = await world.org("Acme", owner, member=member)
        await world.enable_module("skills")
        skill = Skill(
            id=str(uuid.uuid4()), user_id=owner.id, name="ours", content="x",
            visibility="org", org_id=org.id, is_active=True,
        )
        await world.add(skill)
        await world.call(
            "POST", "/api/market/subscribe", by=member,
            json={"resource_type": "skill", "resource_id": skill.id, "org_id": org.id},
        )
        assert await _usable(world, member) == [skill.id]
        await world.call(
            "PUT", f"/api/orgs/{org.id}/skills/{skill.id}", by=owner, json={"enabled": False}
        )
        assert await _usable(world, member) == []


class TestTheList:
    async def test_skills_not_shared_now_are_not_listed(self, world: World) -> None:
        root = await world.user("root", admin=True)
        owner, author = await world.user("owner"), await world.user("author")
        org = await world.org("Acme", owner, member=author)
        await world.enable_module("skills")
        shared = await _market_skill(world, root, name="a-shared")
        await _market_skill(world, root, name="b-market-pending", publish_status="pending_review")
        await _market_skill(world, root, name="c-market-rejected", publish_status="rejected")
        rows = [
            Skill(
                id=str(uuid.uuid4()), user_id=author.id, name=name, content="x",
                visibility="org", org_id=org.id, is_active=True, publish_status=status,
            )
            for name, status in (
                ("d-org-approved", "approved"),
                ("e-org-pending", "pending_review"),
                ("f-org-rejected", "rejected"),
            )
        ]
        await world.add(*rows)

        # Anyone can create an organization and read its list.
        stranger = await world.user("stranger")
        theirs = (
            await world.call("POST", "/api/orgs", by=stranger, json={"name": "Elsewhere"})
        ).json()["data"]["id"]
        listing = (await world.call("GET", f"/api/orgs/{theirs}/skills", by=stranger)).json()
        assert [i["name"] for i in listing["data"]["items"]] == ["a-shared"]

        listing = (await world.call("GET", f"/api/orgs/{org.id}/skills", by=owner)).json()
        assert [i["name"] for i in listing["data"]["items"]] == ["a-shared", "d-org-approved"]
        # And what is not listed cannot be switched by id.
        await world.call(
            "PUT", f"/api/orgs/{org.id}/skills/{rows[1].id}", by=owner,
            json={"enabled": False}, expect=404,
        )
        assert shared.id == listing["data"]["items"][0]["id"]
