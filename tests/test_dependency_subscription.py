"""What comes along when a user subscribes to a skill or a workflow.

Run against the real application on SQLite, and on PostgreSQL when
``FIM_TEST_PG_URL`` is set. A solution names other resources by id. One
rule decides what that naming gives a subscriber
(``fim_one.web.dependency_analyzer.resolve_dependencies_for``):

- a reference counts only while the owner of the resource that makes it
  can use its target;
- the subscriber gets a dependency only when they own it or could have
  subscribed to it directly at that moment;
- everything else is a number in the response, with no name, address or
  other field of the resource.

Saving a skill that names a resource its author cannot use is refused.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select

from fim_one.core.assembly.errors import AssemblyRefusal
from fim_one.core.assembly.principal import AuthMethod, CallContext, resolve_principal
from fim_one.core.assembly.visibility import ResourceKind, authorize_entry, authorize_use
from fim_one.db.models.agent import Agent
from fim_one.db.models.connector import Connector
from fim_one.db.models.knowledge_base import KnowledgeBase
from fim_one.db.models.mcp_server import MCPServer
from fim_one.db.models.resource_subscription import ResourceSubscription
from fim_one.db.models.skill import Skill
from fim_one.web.dependency_analyzer import (
    resolve_dependencies_for,
    resolve_solution_dependencies,
)
from tests.audit.harness import World, backends, world  # noqa: F401


@pytest.fixture(params=backends())
def audit_backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


SECRETS = ("Payroll", "payroll.internal", "HR bot", "HR salaries", "Private", "mcp.victim")


def _id() -> str:
    return str(uuid.uuid4())


def _connector(owner: Any, org: Any | None, name: str = "Payroll API") -> Connector:
    return Connector(
        id=_id(), user_id=owner.id, name=name, type="api",
        base_url=(
            "https://crm.example.test" if name == "CRM" else "https://payroll.internal.example/v1"
        ),
        auth_type="bearer",
        visibility="org" if org is not None else "personal",
        org_id=org.id if org is not None else None, status="published", is_active=True,
    )


def _skill(owner: Any, org: Any, refs: list[dict[str, str]]) -> Skill:
    """A skill shared in *org* whose stored references are *refs*, as written."""
    return Skill(
        id=_id(), user_id=owner.id, name=f"skill-{_id()[:6]}", content="x",
        resource_refs=refs, visibility="org", org_id=org.id, status="published", is_active=True,
    )


async def _subscribe(world: World, user: Any, kind: str, rid: str, org: Any) -> dict[str, Any]:
    r = await world.call(
        "POST", "/api/market/subscribe", by=user,
        json={"resource_type": kind, "resource_id": rid, "org_id": org.id},
    )
    text = r.text
    for secret in SECRETS:
        assert secret not in text, f"{secret!r} is in the subscribe response: {text}"
    data: dict[str, Any] = r.json()["data"]
    return data


async def _rows(world: World, user: Any) -> set[tuple[str, str, str]]:
    async with world.factory() as db:
        rows = await db.execute(
            select(
                ResourceSubscription.resource_type,
                ResourceSubscription.resource_id,
                ResourceSubscription.source,
            ).where(ResourceSubscription.user_id == user.id)
        )
        return {(r[0], r[1], r[2]) for r in rows.all()}


async def _uses(world: World, user: Any, kind: ResourceKind, rid: str) -> bool:
    async with world.factory() as db:
        principal = await resolve_principal(
            db, user_id=user.id, auth=AuthMethod.SESSION, user=user
        )
        ctx = CallContext(principal=principal, binding=None, entry="chat")
        return bool((await authorize_use(db, ctx, kind, [rid])).usable)


async def _enters(world: World, user: Any, agent_id: str) -> bool:
    async with world.factory() as db:
        principal = await resolve_principal(
            db, user_id=user.id, auth=AuthMethod.SESSION, user=user
        )
        try:
            await authorize_entry(db, principal, ResourceKind.AGENT, agent_id)
        except AssemblyRefusal:
            return False
        return True


class TestAnotherOrganizationsResource:
    async def test_naming_a_foreign_connector_gives_nothing(self, world: World) -> None:
        vera, mallory = await world.user("vera"), await world.user("mallory")
        theirs = await world.org("Theirs", vera)
        mine = await world.org("Mine", mallory)
        await world.enable_module("skills")
        connector = _connector(vera, theirs)
        skill = _skill(mallory, mine, [{"type": "connector", "id": connector.id}])
        await world.add(connector, skill)

        data = await _subscribe(world, mallory, "skill", skill.id, mine)

        assert data["dependencies"] == {
            "content_deps": [], "connection_deps": [], "unavailable": 1,
        }
        assert await _rows(world, mallory) == {("skill", skill.id, "direct")}
        assert not await _uses(world, mallory, ResourceKind.CONNECTOR, connector.id)
        await world.call("GET", f"/api/connectors/{connector.id}", by=mallory, expect=404)
        listed = await world.call("GET", "/api/connectors", by=mallory, params={"size": 100})
        assert listed.json()["items"] == []
        r = await world.call(
            "GET", "/api/market/dependencies", by=mallory,
            params={"resource_type": "skill", "resource_id": skill.id},
        )
        assert r.json()["data"]["unavailable"] == 1 and "Payroll" not in r.text

    async def test_a_former_member_does_not_get_the_agent_back(self, world: World) -> None:
        vera, mallory = await world.user("vera"), await world.user("mallory")
        theirs = await world.org("Theirs", vera, member=mallory)
        mine = await world.org("Mine", mallory)
        await world.enable_module("skills")
        kb = KnowledgeBase(id=_id(), user_id=vera.id, name="HR salaries KB")
        private = _connector(vera, None, name="Private connector")
        agent = Agent(
            id=_id(), user_id=vera.id, name="HR bot", visibility="org", org_id=theirs.id,
            status="published", is_active=True, kb_ids=[kb.id], connector_ids=[private.id],
        )
        mcp = MCPServer(
            id=_id(), user_id=vera.id, name="Victim MCP", transport="streamable_http",
            url="https://mcp.victim.example/mcp", visibility="org", org_id=theirs.id,
            is_active=True,
        )
        await world.add(kb, private, agent, mcp)
        await world.call("DELETE", f"/api/orgs/{theirs.id}/members/{mallory.id}", by=vera)
        skill = _skill(
            mallory, mine,
            [{"type": "agent", "id": agent.id}, {"type": "mcp_server", "id": mcp.id}],
        )
        await world.add(skill)

        data = await _subscribe(world, mallory, "skill", skill.id, mine)

        # The agent is not followed: what it uses is not counted either.
        assert data["dependencies"] == {
            "content_deps": [], "connection_deps": [], "unavailable": 2,
        }
        assert await _rows(world, mallory) == {("skill", skill.id, "direct")}
        assert not await _enters(world, mallory, agent.id)
        assert not await _uses(world, mallory, ResourceKind.MCP_SERVER, mcp.id)
        await world.call("GET", f"/api/agents/{agent.id}", by=mallory, expect=404)

    async def test_a_workflow_step_naming_a_foreign_agent_gives_nothing(
        self, world: World
    ) -> None:
        vera, mallory = await world.user("vera"), await world.user("mallory")
        theirs = await world.org("Theirs", vera)
        mine = await world.org("Mine", mallory)
        await world.enable_module("workflows")
        agent = Agent(
            id=_id(), user_id=vera.id, name="HR bot", visibility="org", org_id=theirs.id,
            status="published", is_active=True,
        )
        await world.add(agent)
        blueprint = {
            "nodes": [
                {"id": "s", "type": "START", "position": {"x": 0, "y": 0}, "data": {}},
                {
                    "id": "a", "type": "AGENT", "position": {"x": 1, "y": 0},
                    "data": {"agent_id": agent.id, "prompt": "hi"},
                },
                {"id": "e", "type": "END", "position": {"x": 2, "y": 0}, "data": {}},
            ],
            "edges": [
                {"id": "1", "source": "s", "target": "a"},
                {"id": "2", "source": "a", "target": "e"},
            ],
            "viewport": {},
        }
        r = await world.call(
            "POST", "/api/workflows", by=mallory, json={"name": "w", "blueprint": blueprint}
        )
        workflow_id = r.json()["data"]["id"]
        await world.call(
            "POST", f"/api/workflows/{workflow_id}/publish", by=mallory,
            json={"scope": "org", "org_id": mine.id},
        )

        data = await _subscribe(world, mallory, "workflow", workflow_id, mine)

        assert data["dependencies"]["unavailable"] == 1
        assert data["dependencies"]["content_deps"] == []
        assert await _rows(world, mallory) == {("workflow", workflow_id, "direct")}
        assert not await _enters(world, mallory, agent.id)


class TestWhatASubscriberDoesGet:
    async def test_a_dependency_shared_with_the_subscriber_comes_along(
        self, world: World
    ) -> None:
        alice, bob = await world.user("alice"), await world.user("bob")
        org = await world.org("Acme", alice, member=bob)
        await world.enable_module("skills")
        connector = _connector(alice, org, name="CRM")
        skill = _skill(alice, org, [{"type": "connector", "id": connector.id}])
        await world.add(connector, skill)

        data = await _subscribe(world, bob, "skill", skill.id, org)

        deps = data["dependencies"]
        assert [d["resource_name"] for d in deps["connection_deps"]] == ["CRM"]
        assert deps["unavailable"] == 0
        assert await _rows(world, bob) == {
            ("skill", skill.id, "direct"), ("connector", connector.id, "auto"),
        }
        assert await _uses(world, bob, ResourceKind.CONNECTOR, connector.id)

    async def test_the_authors_unshared_resource_is_a_number(self, world: World) -> None:
        """Shared nowhere: the subscriber could not subscribe to it, so it is not named."""
        alice, bob = await world.user("alice"), await world.user("bob")
        org = await world.org("Acme", alice, member=bob)
        await world.enable_module("skills")
        private = _connector(alice, None, name="Private connector")
        skill = _skill(alice, org, [{"type": "connector", "id": private.id}])
        await world.add(private, skill)

        data = await _subscribe(world, bob, "skill", skill.id, org)

        assert data["dependencies"] == {
            "content_deps": [], "connection_deps": [], "unavailable": 1,
        }
        assert await _rows(world, bob) == {("skill", skill.id, "direct")}
        # Its author sees what the skill uses, by name.
        r = await world.call(
            "GET", "/api/market/dependencies", by=alice,
            params={"resource_type": "skill", "resource_id": skill.id},
        )
        mine = r.json()["data"]
        assert [d["resource_name"] for d in mine["connection_deps"]] == ["Private connector"]
        assert mine["unavailable"] == 0

    async def test_a_department_limit_on_the_dependency_holds(self, world: World) -> None:
        alice, bob = await world.user("alice"), await world.user("bob")
        org = await world.org("Acme", alice, member=bob)
        await world.enable_module("skills")
        connector = _connector(alice, org, name="CRM")
        skill = _skill(alice, org, [{"type": "connector", "id": connector.id}])
        await world.add(connector, skill)
        unit = (
            await world.call("POST", f"/api/orgs/{org.id}/units", by=alice, json={"name": "Eng"})
        ).json()["data"]["id"]
        await world.call(
            "PUT", f"/api/orgs/{org.id}/scopes/connector/{connector.id}", by=alice,
            json={"unit_ids": [unit]},
        )

        data = await _subscribe(world, bob, "skill", skill.id, org)

        assert data["dependencies"]["unavailable"] == 1
        assert data["dependencies"]["connection_deps"] == []
        assert await _rows(world, bob) == {("skill", skill.id, "direct")}

    async def test_what_the_author_cannot_use_is_not_passed_on(self, world: World) -> None:
        """The subscriber could subscribe to it themselves; naming it does not do that for them."""
        vera, mallory, sam = (
            await world.user("vera"), await world.user("mallory"), await world.user("sam"),
        )
        theirs = await world.org("Theirs", vera, member=sam)
        mine = await world.org("Mine", mallory, member=sam)
        await world.enable_module("skills")
        connector = _connector(vera, theirs)
        skill = _skill(mallory, mine, [{"type": "connector", "id": connector.id}])
        await world.add(connector, skill)

        data = await _subscribe(world, sam, "skill", skill.id, mine)

        assert data["dependencies"]["unavailable"] == 1
        assert await _rows(world, sam) == {("skill", skill.id, "direct")}


class TestTheWalk:
    async def test_a_skill_and_an_agent_naming_each_other_end(self, world: World) -> None:
        alice = await world.user("alice")
        org = await world.org("Acme", alice)
        agent_id, skill_id = _id(), _id()
        agent = Agent(
            id=agent_id, user_id=alice.id, name="A", visibility="org", org_id=org.id,
            status="published", is_active=True, skill_ids=[skill_id],
        )
        skill = Skill(
            id=skill_id, user_id=alice.id, name="S", content="x",
            resource_refs=[{"type": "agent", "id": agent_id}],
            visibility="org", org_id=org.id, is_active=True,
        )
        await world.add(agent, skill)
        async with world.factory() as db:
            checked = await resolve_dependencies_for("skill", skill_id, db, viewer_id=alice.id)
            raw = await resolve_solution_dependencies("skill", skill_id, db)
        assert [(d.resource_type, d.resource_id) for d in raw.content_deps] == [
            ("agent", agent_id), ("skill", skill_id),
        ]
        assert [d.resource_id for d in checked.content_deps] == [agent_id, skill_id]

    async def test_an_id_that_names_nothing_counts_like_any_other(self, world: World) -> None:
        alice = await world.user("alice")
        org = await world.org("Acme", alice)
        skill = _skill(alice, org, [{"type": "connector", "id": _id()}])
        await world.add(skill)
        async with world.factory() as db:
            manifest = await resolve_dependencies_for("skill", skill.id, db, viewer_id=alice.id)
        assert manifest.to_dict() == {
            "content_deps": [], "connection_deps": [], "unavailable": 1,
        }


class TestSavingASkill:
    async def test_a_reference_the_author_cannot_use_is_refused(self, world: World) -> None:
        vera, mallory = await world.user("vera"), await world.user("mallory")
        theirs = await world.org("Theirs", vera)
        await world.enable_module("skills")
        connector = _connector(vera, theirs)
        await world.add(connector)
        ref = [{"type": "connector", "id": connector.id, "name": "x", "alias": "x"}]

        r = await world.call(
            "POST", "/api/skills", by=mallory,
            json={"name": "s", "content": "x", "resource_refs": ref}, expect=403,
        )
        assert r.json()["error_code"] == "skill_reference_denied"
        assert "Payroll" not in r.text

        sid = (
            await world.call("POST", "/api/skills", by=mallory, json={"name": "s", "content": "x"})
        ).json()["data"]["id"]
        r = await world.call(
            "PUT", f"/api/skills/{sid}", by=mallory, json={"resource_refs": ref}, expect=403
        )
        assert r.json()["error_code"] == "skill_reference_denied"
        assert (await world.get(Skill, sid)).resource_refs is None

    async def test_own_and_subscribed_resources_may_be_referenced(self, world: World) -> None:
        alice, bob = await world.user("alice"), await world.user("bob")
        org = await world.org("Acme", alice, member=bob)
        await world.enable_module("skills")
        shared, own = _connector(alice, org, name="CRM"), _connector(bob, None, name="Mine")
        await world.add(
            shared, own,
            ResourceSubscription(
                user_id=bob.id, resource_type="connector", resource_id=shared.id, org_id=org.id
            ),
        )
        refs = [{"type": "connector", "id": shared.id}, {"type": "connector", "id": own.id}]
        r = await world.call(
            "POST", "/api/skills", by=bob, json={"name": "s", "content": "x", "resource_refs": refs}
        )
        assert r.json()["data"]["resource_refs"] == refs

    async def test_a_stored_reference_that_went_away_does_not_block_an_edit(
        self, world: World
    ) -> None:
        alice = await world.user("alice")
        await world.enable_module("skills")
        gone = [{"type": "connector", "id": _id()}]
        skill = Skill(
            id=_id(), user_id=alice.id, name="s", content="x", resource_refs=gone, is_active=True
        )
        await world.add(skill)
        r = await world.call(
            "PUT", f"/api/skills/{skill.id}", by=alice,
            json={"content": "y", "resource_refs": gone},
        )
        assert r.json()["data"]["content"] == "y"


class TestUnsubscribeStillCleansUp:
    async def test_rows_an_earlier_subscription_installed_are_removed(
        self, world: World
    ) -> None:
        """A row written before the rule, for a resource the user cannot reach."""
        vera, mallory = await world.user("vera"), await world.user("mallory")
        theirs = await world.org("Theirs", vera)
        mine = await world.org("Mine", mallory)
        await world.enable_module("skills")
        connector = _connector(vera, theirs)
        skill = _skill(mallory, mine, [{"type": "connector", "id": connector.id}])
        await world.add(
            connector, skill,
            ResourceSubscription(
                user_id=mallory.id, resource_type="skill", resource_id=skill.id,
                org_id=mine.id, source="direct",
            ),
            ResourceSubscription(
                user_id=mallory.id, resource_type="connector", resource_id=connector.id,
                org_id=mine.id, source="auto",
            ),
        )
        await world.call(
            "DELETE", "/api/market/unsubscribe", by=mallory,
            json={"resource_type": "skill", "resource_id": skill.id, "org_id": mine.id},
        )
        assert await _rows(world, mallory) == set()

