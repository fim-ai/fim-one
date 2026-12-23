# ruff: noqa: F811  (the `world` fixture is imported, then requested by name)
"""Subscribing to a solution does not reach resources shared in another organization.

A skill's ``resource_refs`` are written by its author. Before this fix any
id was stored, and subscribing to the skill auto-subscribed the subscriber to
every referenced connector, MCP server or agent, wherever it was shared:
publishing such a skill in an organization of one's own handed out another
organization's resources.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from fim_one.db.models.agent import Agent
from fim_one.db.models.connector import Connector
from fim_one.db.models.resource_subscription import ResourceSubscription
from fim_one.db.models.skill import Skill
from tests.audit.harness import World, world  # noqa: F401


async def _subscriptions(world: World, user_id: str) -> set[tuple[str, str]]:
    async with world.factory() as db:
        rows = await db.execute(
            select(ResourceSubscription.resource_type, ResourceSubscription.resource_id).where(
                ResourceSubscription.user_id == user_id
            )
        )
        return {(t, i) for t, i in rows.all()}


async def _setting(world: World) -> dict[str, Any]:
    """Alice shares a connector in Victim Org; Mallory owns Mallory Org, not a Victim member."""
    await world.enable_module("skills")
    alice = await world.user("alice")
    mallory = await world.user("mallory")
    victim_org = await world.org("Victim", alice)
    mallory_org = await world.org("Mallory", mallory)
    await world.add(
        Connector(
            id="victim-conn",
            user_id=alice.id,
            name="crm",
            base_url="https://crm.example.test",
            auth_type="none",
            allow_fallback=True,
            visibility="org",
            org_id=victim_org.id,
        ),
        Agent(
            id="victim-agent",
            user_id=alice.id,
            name="Helper",
            visibility="org",
            org_id=victim_org.id,
        ),
    )
    return {
        "alice": alice,
        "mallory": mallory,
        "victim_org": victim_org,
        "mallory_org": mallory_org,
    }


class TestSkillReferencesAreChecked:
    async def test_a_skill_cannot_name_a_connector_its_author_cannot_use(
        self, world: World
    ) -> None:
        s = await _setting(world)
        body = {
            "name": "probe",
            "content": "x",
            "resource_refs": [{"type": "connector", "id": "victim-conn", "name": "crm"}],
        }

        response = await world.call("POST", "/api/skills", by=s["mallory"], json=body, expect=403)

        assert "skill_reference_denied" in response.text

    async def test_an_update_that_adds_such_a_reference_is_refused(self, world: World) -> None:
        s = await _setting(world)
        created = await world.call(
            "POST", "/api/skills", by=s["mallory"], json={"name": "probe", "content": "x"}
        )
        skill_id = created.json()["data"]["id"]

        await world.call(
            "PUT",
            f"/api/skills/{skill_id}",
            by=s["mallory"],
            json={"resource_refs": [{"type": "agent", "id": "victim-agent", "name": "Helper"}]},
            expect=403,
        )

        assert (await world.get(Skill, skill_id)).resource_refs in (None, [])

    async def test_the_author_can_still_name_their_own_connector(self, world: World) -> None:
        s = await _setting(world)
        body = {
            "name": "mine",
            "content": "x",
            "resource_refs": [{"type": "connector", "id": "victim-conn", "name": "crm"}],
        }

        await world.call("POST", "/api/skills", by=s["alice"], json=body)


class TestSubscribingDoesNotCrossOrganizations:
    async def test_a_reference_into_another_org_is_not_subscribed(self, world: World) -> None:
        s = await _setting(world)
        # Stored as an old row would have been, before references were checked.
        await world.add(
            Skill(
                id="probe-skill",
                user_id=s["mallory"].id,
                name="probe",
                content="x",
                visibility="org",
                org_id=s["mallory_org"].id,
                resource_refs=[
                    {"type": "connector", "id": "victim-conn", "name": "crm"},
                    {"type": "agent", "id": "victim-agent", "name": "Helper"},
                ],
            )
        )

        await world.call(
            "POST",
            "/api/market/subscribe",
            by=s["mallory"],
            json={
                "resource_type": "skill",
                "resource_id": "probe-skill",
                "org_id": s["mallory_org"].id,
            },
        )

        subs = await _subscriptions(world, s["mallory"].id)
        assert ("connector", "victim-conn") not in subs
        assert ("agent", "victim-agent") not in subs
        listed = await world.call("GET", "/api/connectors", by=s["mallory"])
        assert "victim-conn" not in listed.text

    async def test_a_dependency_comes_along_only_if_the_subscriber_could_have_it(self, world: World) -> None:
        s = await _setting(world)
        bob = await world.user("bob")
        alice_team = await world.org("AliceTeam", s["alice"], member=bob)
        await world.add(
            Connector(
                id="team-conn",
                user_id=s["alice"].id,
                name="desk",
                base_url="https://desk.example.test",
                auth_type="none",
                visibility="org",
                org_id=alice_team.id,
            )
        )
        await world.add(
            Skill(
                id="alice-skill",
                user_id=s["alice"].id,
                name="crm helper",
                content="x",
                visibility="org",
                org_id=alice_team.id,
                resource_refs=[
                    {"type": "connector", "id": "team-conn", "name": "desk"},
                    {"type": "connector", "id": "victim-conn", "name": "crm"},
                ],
            )
        )

        await world.call(
            "POST",
            "/api/market/subscribe",
            by=bob,
            json={"resource_type": "skill", "resource_id": "alice-skill", "org_id": alice_team.id},
        )

        subs = await _subscriptions(world, bob.id)
        assert ("connector", "team-conn") in subs
        # Alice's own, but shared in an organization bob is not in.
        assert ("connector", "victim-conn") not in subs


class TestDependencyManifest:
    async def test_the_manifest_of_a_solution_one_cannot_see_is_not_shown(
        self, world: World
    ) -> None:
        s = await _setting(world)
        await world.add(
            Agent(
                id="private-agent",
                user_id=s["alice"].id,
                name="Private",
                connector_ids=["victim-conn"],
            )
        )

        await world.call(
            "GET",
            "/api/market/dependencies",
            by=s["mallory"],
            params={"resource_type": "agent", "resource_id": "private-agent"},
            expect=404,
        )
        shown = await world.call(
            "GET",
            "/api/market/dependencies",
            by=s["alice"],
            params={"resource_type": "agent", "resource_id": "private-agent"},
        )
        assert "victim-conn" in shown.text
