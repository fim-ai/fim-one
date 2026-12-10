"""A subscription grants access only while its holder could still subscribe.

Run against the real application on SQLite, and on PostgreSQL when
``FIM_TEST_PG_URL`` is set. A subscription row is the user's choice, not a
grant: where the resource is shared is read on every query. So the row
stops granting anything when the owner publishes the resource to another
organization, when the holder leaves the organization, or when the
resource is limited to departments the holder is not in; a row left behind
by any of those is inert and needs no cleanup.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select

from fim_one.core.assembly.errors import AssemblyRefusal
from fim_one.core.assembly.principal import AuthMethod, CallContext, resolve_principal
from fim_one.core.assembly.visibility import (
    MARKET_ORG_ID,
    ResourceKind,
    authorize_entry,
    authorize_use,
)
from fim_one.db.models.agent import Agent
from fim_one.db.models.connector import Connector
from fim_one.db.models.connector_credential import ConnectorCredential
from fim_one.db.models.mcp_server import MCPServer
from fim_one.db.models.mcp_server_credential import MCPServerCredential
from fim_one.db.models.organization import Organization
from fim_one.db.models.resource_subscription import ResourceSubscription
from fim_one.db.models.system_setting import SystemSetting
from tests.audit.harness import World, backends, world  # noqa: F401


@pytest.fixture(params=backends())
def audit_backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


def _id() -> str:
    return str(uuid.uuid4())


async def _agent(world: World, owner: Any) -> str:
    r = await world.call("POST", "/api/agents", by=owner, json={"name": "Helper"})
    return str(r.json()["data"]["id"])


async def _listed(world: World, user: Any) -> set[str]:
    r = await world.call("GET", "/api/agents", by=user, params={"size": 100})
    return {item["id"] for item in r.json()["items"]}


async def _enters(world: World, user: Any, agent_id: str) -> bool:
    async with world.factory() as db:
        principal = await resolve_principal(
            db, user_id=user.id, auth=AuthMethod.SESSION, user=user
        )
        try:
            await authorize_entry(db, principal, ResourceKind.AGENT, agent_id)
        except AssemblyRefusal as refusal:
            assert refusal.error_code == "resource_not_found"
            return False
        return True


async def _uses(world: World, user: Any, kind: ResourceKind, rid: str) -> bool:
    async with world.factory() as db:
        principal = await resolve_principal(
            db, user_id=user.id, auth=AuthMethod.SESSION, user=user
        )
        ctx = CallContext(principal=principal, binding=None, entry="chat")
        return bool((await authorize_use(db, ctx, kind, [rid])).usable)


async def _subscribe(world: World, user: Any, agent_id: str, org_id: str) -> None:
    await world.call(
        "POST",
        "/api/market/subscribe",
        by=user,
        json={"resource_type": "agent", "resource_id": agent_id, "org_id": org_id},
    )


class TestSubscriptionFollowsTheOrganization:
    async def test_republishing_elsewhere_ends_the_old_subscribers_access(
        self, world: World
    ) -> None:
        alice, bob = await world.user("alice"), await world.user("bob")
        first = await world.org("First", alice, member=bob)
        second = await world.org("Second", alice)  # bob is not a member
        agent_id = await _agent(world, alice)
        await world.call(
            "POST", f"/api/agents/{agent_id}/publish", by=alice,
            json={"scope": "org", "org_id": first.id},
        )
        await _subscribe(world, bob, agent_id, first.id)
        assert agent_id in await _listed(world, bob)
        assert await _enters(world, bob, agent_id)

        await world.call(
            "POST", f"/api/agents/{agent_id}/publish", by=alice,
            json={"scope": "org", "org_id": second.id},
        )

        assert agent_id not in await _listed(world, bob)
        assert not await _enters(world, bob, agent_id)
        await world.call("GET", f"/api/agents/{agent_id}", by=bob, expect=404)

    async def test_leaving_the_organization_ends_access(self, world: World) -> None:
        alice, bob = await world.user("alice"), await world.user("bob")
        org = await world.org("Acme", alice, member=bob)
        agent_id = await _agent(world, alice)
        await world.call(
            "POST", f"/api/agents/{agent_id}/publish", by=alice,
            json={"scope": "org", "org_id": org.id},
        )
        await _subscribe(world, bob, agent_id, org.id)
        assert await _enters(world, bob, agent_id)

        await world.call("DELETE", f"/api/orgs/{org.id}/members/{bob.id}", by=alice)
        # Removal cleans the member's rows up; the rule does not depend on
        # it. Put one back, as a database from before the cleanup has them.
        async with world.factory() as db:
            left = (
                await db.execute(
                    select(ResourceSubscription.id).where(
                        ResourceSubscription.user_id == bob.id,
                        ResourceSubscription.resource_id == agent_id,
                    )
                )
            ).first()
            if left is None:
                db.add(
                    ResourceSubscription(
                        user_id=bob.id, resource_type="agent",
                        resource_id=agent_id, org_id=org.id, source="direct",
                    )
                )
                await db.commit()

        assert agent_id not in await _listed(world, bob)
        assert not await _enters(world, bob, agent_id)

    async def test_a_row_for_another_organizations_resource_is_inert(
        self, world: World
    ) -> None:
        """A row that exists without the holder ever having been entitled to it."""
        vera, mallory = await world.user("vera"), await world.user("mallory")
        theirs = await world.org("Theirs", vera)
        await world.org("Mine", mallory)
        connector = Connector(
            id=_id(), user_id=vera.id, name="Payroll API", type="api",
            base_url="https://payroll.internal.example/v1", auth_type="bearer",
            visibility="org", org_id=theirs.id, status="published", is_active=True,
        )
        await world.add(
            connector,
            ResourceSubscription(
                user_id=mallory.id, resource_type="connector",
                resource_id=connector.id, org_id=theirs.id, source="auto",
            ),
        )

        await world.call("GET", f"/api/connectors/{connector.id}", by=mallory, expect=404)
        assert not await _uses(world, mallory, ResourceKind.CONNECTOR, connector.id)
        r = await world.call(
            "POST", "/api/agents", by=mallory,
            json={"name": "m", "connector_ids": [connector.id]}, expect=403,
        )
        assert r.json()["error_code"] == "connector_ownership_denied"
        # The row is listed so it can be removed, without the resource's name.
        listing = (await world.call("GET", "/api/me/subscriptions", by=mallory)).json()
        assert [item["resource_id"] for item in listing["items"]] == [connector.id]
        assert "Payroll" not in str(listing)

    async def test_a_credential_kept_for_an_unreachable_resource_is_listed_unnamed(
        self, world: World
    ) -> None:
        vera, mallory, bob = (
            await world.user("vera"), await world.user("mallory"), await world.user("bob"),
        )
        theirs = await world.org("Theirs", vera, member=bob)
        connector = Connector(
            id=_id(), user_id=vera.id, name="Payroll API", type="api",
            base_url="https://payroll.internal.example/v1", auth_type="bearer",
            visibility="org", org_id=theirs.id, status="published", is_active=True,
        )
        server = MCPServer(
            id=_id(), user_id=vera.id, name="Payroll MCP", transport="streamable_http",
            url="https://mcp.example.test/mcp", visibility="org", org_id=theirs.id,
            is_active=True,
        )
        rows: list[Any] = [connector, server]
        for user in (mallory, bob):
            rows += [
                ResourceSubscription(
                    user_id=user.id, resource_type="connector",
                    resource_id=connector.id, org_id=theirs.id,
                ),
                ResourceSubscription(
                    user_id=user.id, resource_type="mcp_server",
                    resource_id=server.id, org_id=theirs.id,
                ),
                ConnectorCredential(
                    connector_id=connector.id, user_id=user.id, credentials_blob="{}"
                ),
                MCPServerCredential(server_id=server.id, user_id=user.id),
            ]
        await world.add(*rows)

        # A member's subscription holds: the names are theirs to see.
        mine = (await world.call("GET", "/api/me/credentials", by=bob)).json()
        assert [c["name"] for c in mine["connector_credentials"]] == ["Payroll API"]
        assert [c["name"] for c in mine["mcp_credentials"]] == ["Payroll MCP"]
        # Mallory was never in the organization: listed, to be removed, unnamed.
        r = await world.call("GET", "/api/me/credentials", by=mallory)
        kept = r.json()
        assert [c["resource_id"] for c in kept["connector_credentials"]] == [connector.id]
        assert [c["resource_id"] for c in kept["mcp_credentials"]] == [server.id]
        assert "Payroll" not in r.text

    async def test_a_market_subscription_needs_no_membership(self, world: World) -> None:
        root, carol = await world.user("root", admin=True), await world.user("carol")
        async with world.factory() as db:
            if await db.get(Organization, MARKET_ORG_ID) is None:
                db.add(
                    Organization(id=MARKET_ORG_ID, name="Market", slug="market", owner_id=root.id)
                )
                await db.commit()
        agent = Agent(
            id=_id(), user_id=root.id, name="Public helper", visibility="org",
            org_id=MARKET_ORG_ID, status="published", is_active=True,
        )
        await world.add(agent)
        await _subscribe(world, carol, agent.id, MARKET_ORG_ID)

        assert agent.id in await _listed(world, carol)
        assert await _enters(world, carol, agent.id)
        listing = (await world.call("GET", "/api/me/subscriptions", by=carol)).json()
        assert [item["resource_name"] for item in listing["items"]] == ["Public helper"]

    async def test_a_department_limit_still_narrows_a_members_subscription(
        self, world: World
    ) -> None:
        alice, bob = await world.user("alice"), await world.user("bob")
        org = await world.org("Acme", alice, member=bob)
        unit = (
            await world.call("POST", f"/api/orgs/{org.id}/units", by=alice, json={"name": "Eng"})
        ).json()["data"]["id"]
        agent_id = await _agent(world, alice)
        await world.call(
            "POST", f"/api/agents/{agent_id}/publish", by=alice,
            json={"scope": "org", "org_id": org.id},
        )
        await _subscribe(world, bob, agent_id, org.id)
        assert await _enters(world, bob, agent_id)

        await world.call(
            "PUT", f"/api/orgs/{org.id}/scopes/agent/{agent_id}", by=alice,
            json={"unit_ids": [unit]},
        )
        assert not await _enters(world, bob, agent_id)


class TestListingSubscriptions:
    """``GET /api/me/subscriptions`` reads the names of a type together."""

    async def _market(self, world: World, root: Any) -> None:
        async with world.factory() as db:
            if await db.get(Organization, MARKET_ORG_ID) is None:
                db.add(
                    Organization(id=MARKET_ORG_ID, name="Market", slug="market", owner_id=root.id)
                )
                await db.commit()

    async def _subscribed_agents(self, world: World, root: Any, user: Any, count: int) -> list[str]:
        agents = [
            Agent(
                id=_id(), user_id=root.id, name=f"Helper {user.id[:4]} {n}", visibility="org",
                org_id=MARKET_ORG_ID, status="published", is_active=True,
            )
            for n in range(count)
        ]
        await world.add(*agents)
        for agent in agents:
            await _subscribe(world, user, agent.id, MARKET_ORG_ID)
        return [agent.id for agent in agents]

    async def _selects_of_a_listing(self, world: World, user: Any) -> tuple[int, dict[str, Any]]:
        from sqlalchemy import event

        import fim_one.db.engine as db_engine

        assert db_engine._engine is not None
        statements: list[str] = []

        def _seen(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
            if statement.lstrip().upper().startswith("SELECT"):
                statements.append(statement)

        sync_engine = db_engine._engine.sync_engine
        event.listen(sync_engine, "before_cursor_execute", _seen)
        try:
            listing = (await world.call("GET", "/api/me/subscriptions", by=user)).json()
        finally:
            event.remove(sync_engine, "before_cursor_execute", _seen)
        return len(statements), listing

    async def test_the_queries_do_not_grow_with_the_subscriptions(self, world: World) -> None:
        root = await world.user("root", admin=True)
        few, many = await world.user("few"), await world.user("many")
        await self._market(world, root)
        await self._subscribed_agents(world, root, few, 2)
        ids = await self._subscribed_agents(world, root, many, 14)

        few_selects, _ = await self._selects_of_a_listing(world, few)
        many_selects, listing = await self._selects_of_a_listing(world, many)

        assert many_selects == few_selects
        assert listing["total"] == 14
        assert {item["resource_id"] for item in listing["items"]} == set(ids)
        assert all(item["resource_name"].startswith("Helper ") for item in listing["items"])

    async def test_named_stale_and_unnamed_rows_are_listed_together(self, world: World) -> None:
        """What each row answered one by one, it answers in one listing."""
        root, vera, carol = (
            await world.user("root", admin=True), await world.user("vera"),
            await world.user("carol"),
        )
        await self._market(world, root)
        theirs = await world.org("Theirs", vera)
        [agent_id] = await self._subscribed_agents(world, root, carol, 1)
        server = MCPServer(
            id=_id(), user_id=root.id, name="Public MCP", transport="streamable_http",
            url="https://mcp.example.test/mcp", visibility="org", org_id=MARKET_ORG_ID,
            is_active=True,
        )
        # Another organization's connector: the row grants nothing.
        connector = Connector(
            id=_id(), user_id=vera.id, name="Payroll API", type="api",
            base_url="https://payroll.internal.example/v1", auth_type="bearer",
            visibility="org", org_id=theirs.id, status="published", is_active=True,
        )
        gone, skill, workflow = _id(), _id(), _id()
        await world.add(
            server,
            connector,
            ResourceSubscription(
                user_id=carol.id, resource_type="mcp_server", resource_id=server.id,
                org_id=MARKET_ORG_ID, source="manual",
            ),
            ResourceSubscription(
                user_id=carol.id, resource_type="connector", resource_id=connector.id,
                org_id=theirs.id, source="auto",
            ),
            # The agent it named was deleted.
            ResourceSubscription(
                user_id=carol.id, resource_type="agent", resource_id=gone,
                org_id=MARKET_ORG_ID, source="manual",
            ),
            # Skills and workflows: their modules are switched off.
            ResourceSubscription(
                user_id=carol.id, resource_type="skill", resource_id=skill,
                org_id=MARKET_ORG_ID, source="manual",
            ),
            ResourceSubscription(
                user_id=carol.id, resource_type="workflow", resource_id=workflow,
                org_id=MARKET_ORG_ID, source="manual",
            ),
        )

        listing = (await world.call("GET", "/api/me/subscriptions", by=carol)).json()

        # What a switched-off module holds is not listed, nor counted.
        assert listing["total"] == len(listing["items"]) == 4
        assert {skill, workflow}.isdisjoint(item["resource_id"] for item in listing["items"])

        # Switched on: listed. These two name nothing that exists, so unnamed.
        await world.add(
            SystemSetting(key="feature.skills", value="true"),
            SystemSetting(key="feature.workflows", value="true"),
        )
        listing = (await world.call("GET", "/api/me/subscriptions", by=carol)).json()
        assert listing["total"] == len(listing["items"]) == 6
        by_id = {item["resource_id"]: item for item in listing["items"]}
        assert by_id[agent_id]["resource_name"].startswith("Helper ")
        assert by_id[server.id]["resource_name"] == "Public MCP"
        assert (by_id[connector.id]["resource_type"], by_id[connector.id]["resource_name"]) == (
            "connector", None,
        )
        assert (by_id[gone]["resource_type"], by_id[gone]["resource_name"]) == ("agent", None)
        assert (by_id[skill]["resource_type"], by_id[skill]["resource_name"]) == ("skill", None)
        assert by_id[workflow]["resource_name"] is None
        assert "Payroll" not in str(listing)

        # Every row can be removed from here, the ones that grant nothing included.
        for item in listing["items"]:
            await world.call(
                "DELETE", "/api/market/unsubscribe", by=carol,
                json={
                    "resource_type": item["resource_type"],
                    "resource_id": item["resource_id"],
                    "org_id": item["org_id"],
                },
            )
        listing = (await world.call("GET", "/api/me/subscriptions", by=carol)).json()
        assert (listing["items"], listing["total"]) == ([], 0)

    async def test_a_workflow_of_a_module_that_is_on_is_named(self, world: World) -> None:
        from fim_one.db.models.workflow import Workflow

        root, carol = await world.user("root", admin=True), await world.user("carol")
        await self._market(world, root)
        workflow = Workflow(
            id=_id(), user_id=root.id, name="Public flow", blueprint={"nodes": [], "edges": []},
            visibility="org", org_id=MARKET_ORG_ID, status="active", is_active=True,
        )
        await world.add(
            workflow,
            ResourceSubscription(
                user_id=carol.id, resource_type="workflow", resource_id=workflow.id,
                org_id=MARKET_ORG_ID, source="manual",
            ),
        )
        listing = (await world.call("GET", "/api/me/subscriptions", by=carol)).json()
        assert listing == {"items": [], "total": 0}

        await world.add(SystemSetting(key="feature.workflows", value="true"))
        listing = (await world.call("GET", "/api/me/subscriptions", by=carol)).json()
        assert [item["resource_name"] for item in listing["items"]] == ["Public flow"]
        assert listing["total"] == 1
