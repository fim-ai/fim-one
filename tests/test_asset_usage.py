"""Asset reuse statistics: the numbers, and who is given which.

Driven through the three endpoints on SQLite and (with ``FIM_TEST_PG_URL``)
PostgreSQL. The world: Acme and Globex, an agent / connector / MCP server /
skill / workflow of Olive's published to Acme, subscriptions held by Acme's
members, rows left by someone outside Acme (which are not subscribers: only
a subscription that still grants access is counted) and calls recorded for
both organizations.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from fim_one.db.models import User
from fim_one.db.models.agent import Agent
from fim_one.db.models.connector import Connector
from fim_one.db.models.connector_call_log import ConnectorCallLog
from fim_one.db.models.mcp_server import MCPServer
from fim_one.db.models.organization import Organization
from fim_one.db.models.resource_subscription import ResourceSubscription
from fim_one.db.models.skill import Skill
from fim_one.db.models.usage_ledger import UsageLedger
from fim_one.db.models.workflow import Workflow, WorkflowRun
from tests.audit.harness import World, backends, world  # noqa: F401

pytestmark = pytest.mark.timeout(120)

SECRET = "payload-nobody-else-should-read"


@pytest.fixture(params=backends())
def audit_backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@dataclass
class Scene:
    root: User
    olive: User  # owns the assets
    ada: User  # administrator of Acme
    gus: User  # administrator of Globex
    mel: User  # plain member of Acme
    acme: Organization
    globex: Organization
    agent: Agent
    connector: Connector
    mcp: MCPServer
    skill: Skill
    workflow: Workflow
    other_agent: Agent  # Gus's, published to Globex


def _call(resource: Any, *, org: str | None, user: str, ok: bool = True, **extra: Any) -> Any:
    is_mcp = isinstance(resource, MCPServer)
    return ConnectorCallLog(
        id=str(uuid.uuid4()),
        connector_id=None if is_mcp else resource.id,
        mcp_server_id=resource.id if is_mcp else None,
        resource_kind="mcp" if is_mcp else "connector",
        connector_name=resource.name,
        action_name="lookup",
        request_method="POST",
        request_url=f"https://example.test/{SECRET}",
        success=ok,
        error_message=None if ok else SECRET,
        response_time_ms=100,
        user_id=user,
        org_id=org,
        **extra,
    )


def _usage(agent: Agent, *, source: str, user: str, **extra: Any) -> UsageLedger:
    return UsageLedger(
        user_id=user,
        org_id=agent.org_id,
        source_type="conversation",
        source_id=source,
        entry="chat",
        agent_id=agent.id,
        model="m",
        total_tokens=10,
        **extra,
    )


@pytest.fixture()
async def scene(world: World) -> Scene:  # noqa: F811
    root = await world.user("root", admin=True)
    olive = await world.user("olive")
    ada = await world.user("ada")
    gus = await world.user("gus")
    mel = await world.user("mel")
    acme = await world.org("Acme", olive, admin=ada, member=mel)
    globex = await world.org("Globex", gus)

    shared: dict[str, Any] = {"user_id": olive.id, "visibility": "org", "org_id": acme.id}
    agent = Agent(id=str(uuid.uuid4()), name="Helper", **shared)
    connector = Connector(id=str(uuid.uuid4()), name="CRM", **shared)
    mcp = MCPServer(id=str(uuid.uuid4()), name="Search", transport="sse", **shared)
    skill = Skill(id=str(uuid.uuid4()), name="Refunds", content="…", **shared)
    workflow = Workflow(id=str(uuid.uuid4()), name="Intake", blueprint={}, **shared)
    other_agent = Agent(
        id=str(uuid.uuid4()), name="Rival", user_id=gus.id, visibility="org", org_id=globex.id
    )
    agent.connector_ids = [connector.id]
    agent.mcp_server_ids = [mcp.id]
    agent.skill_ids = [skill.id]
    other_agent.connector_ids = [connector.id]
    await world.add(agent, connector, mcp, skill, workflow, other_agent)

    def sub(user: User, kind: str, resource: Any, org: Organization) -> ResourceSubscription:
        return ResourceSubscription(
            user_id=user.id, resource_type=kind, resource_id=resource.id, org_id=org.id
        )

    old = datetime.now(UTC) - timedelta(days=60)
    await world.add(
        sub(mel, "agent", agent, acme),
        sub(ada, "agent", agent, acme),
        # Gus is not in Acme: these two rows grant nothing and are not counted.
        sub(gus, "agent", agent, globex),
        sub(mel, "connector", connector, acme),
        sub(gus, "connector", connector, globex),
        sub(mel, "skill", skill, acme),
        # Two conversations of Mel's and one of Ada's ran through the agent;
        # one turn left two ledger rows, and one conversation is too old.
        _usage(agent, source="c1", user=mel.id),
        _usage(agent, source="c1", user=mel.id),
        _usage(agent, source="c2", user=mel.id),
        _usage(agent, source="c3", user=ada.id),
        _usage(agent, source="c-old", user=ada.id, created_at=old),
        _usage(other_agent, source="c9", user=gus.id),
        # The connector: twice through Acme's agent, once through Globex's,
        # once with no organization, once long ago.
        _call(connector, org=acme.id, user=mel.id),
        _call(connector, org=acme.id, user=ada.id, ok=False),
        _call(connector, org=globex.id, user=gus.id),
        _call(connector, org=None, user=olive.id),
        _call(connector, org=acme.id, user=mel.id, created_at=old),
        _call(mcp, org=acme.id, user=mel.id),
        _call(mcp, org=globex.id, user=gus.id, ok=False),
        WorkflowRun(
            id=str(uuid.uuid4()),
            workflow_id=workflow.id,
            user_id=mel.id,
            blueprint_snapshot={},
            status="completed",
        ),
        WorkflowRun(
            id=str(uuid.uuid4()),
            workflow_id=workflow.id,
            user_id=ada.id,
            blueprint_snapshot={},
            status="failed",
        ),
        # Gus is not a member of Acme: his run is not Acme's number.
        WorkflowRun(
            id=str(uuid.uuid4()),
            workflow_id=workflow.id,
            user_id=gus.id,
            blueprint_snapshot={},
            status="completed",
        ),
    )
    return Scene(
        root=root,
        olive=olive,
        ada=ada,
        gus=gus,
        mel=mel,
        acme=acme,
        globex=globex,
        agent=agent,
        connector=connector,
        mcp=mcp,
        skill=skill,
        workflow=workflow,
        other_agent=other_agent,
    )


async def _items(world: World, path: str, by: User, **params: Any) -> list[dict[str, Any]]:  # noqa: F811
    body = (await world.call("GET", path, by=by, params=params)).json()
    assert body["total"] == len(body["items"])
    return list(body["items"])


def _by_id(items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {item["id"]: item for item in items}


def _orgs(item: dict[str, Any]) -> dict[str, tuple[int, int]]:
    return {o["org_name"]: (o["subscribers"], o["calls"]) for o in item["orgs"]}


class TestPlatformAdministrator:
    async def test_agents_count_conversations_callers_and_subscribers(
        self, world: World, scene: Scene  # noqa: F811
    ) -> None:
        items = _by_id(
            await _items(world, "/api/admin/asset-usage", scene.root, resource_type="agent")
        )

        helper = items[scene.agent.id]
        assert (helper["calls"], helper["users"], helper["subscribers"]) == (3, 2, 2)
        assert helper["owner_name"] == "olive" and helper["org_name"] == "Acme"
        assert helper["last_used_at"]
        assert _orgs(helper) == {"Acme": (2, 3)}
        assert items[scene.other_agent.id]["calls"] == 1

    async def test_most_called_first(self, world: World, scene: Scene) -> None:  # noqa: F811
        items = await _items(world, "/api/admin/asset-usage", scene.root, resource_type="agent")
        assert [i["name"] for i in items] == ["Helper", "Rival"]

    async def test_a_connector_is_counted_per_organization_that_called_it(
        self, world: World, scene: Scene  # noqa: F811
    ) -> None:
        (crm,) = await _items(
            world, "/api/admin/asset-usage", scene.root, resource_type="connector"
        )

        # Four calls in the period (the one with no organization included),
        # by four people; two agents name it.
        assert (crm["calls"], crm["users"], crm["subscribers"], crm["references"]) == (4, 4, 1, 2)
        assert _orgs(crm) == {"Acme": (1, 2), "Globex": (0, 1)}

    async def test_the_period_narrows_the_calls(self, world: World, scene: Scene) -> None:  # noqa: F811
        (crm,) = await _items(
            world, "/api/admin/asset-usage", scene.root, resource_type="connector", period="90d"
        )
        assert crm["calls"] == 5

    async def test_mcp_servers_workflows_and_skills(self, world: World, scene: Scene) -> None:  # noqa: F811
        (mcp,) = await _items(
            world, "/api/admin/asset-usage", scene.root, resource_type="mcp_server"
        )
        assert (mcp["calls"], mcp["users"], mcp["references"]) == (2, 2, 1)

        (flow,) = await _items(
            world, "/api/admin/asset-usage", scene.root, resource_type="workflow"
        )
        assert (flow["calls"], flow["users"]) == (3, 3)

        # A skill leaves no call record: no count, not a zero.
        (skill,) = await _items(world, "/api/admin/asset-usage", scene.root, resource_type="skill")
        assert skill["calls"] is None and skill["users"] is None
        assert (skill["subscribers"], skill["references"]) == (1, 1)

    async def test_search_by_name(self, world: World, scene: Scene) -> None:  # noqa: F811
        items = await _items(
            world, "/api/admin/asset-usage", scene.root, resource_type="agent", q="riv"
        )
        assert [i["name"] for i in items] == ["Rival"]
        # ``%`` is a character to look for, not a wildcard.
        assert not await _items(
            world, "/api/admin/asset-usage", scene.root, resource_type="agent", q="%"
        )

    async def test_anybody_else_is_refused(self, world: World, scene: Scene) -> None:  # noqa: F811
        for user in (scene.olive, scene.ada):
            await world.call("GET", "/api/admin/asset-usage", by=user, expect=403)
        await world.call("GET", "/api/admin/asset-usage", expect=401)


class TestOrganizationAdministrator:
    async def test_only_the_organizations_assets_and_numbers(
        self, world: World, scene: Scene  # noqa: F811
    ) -> None:
        path = f"/api/orgs/{scene.acme.id}/asset-usage"

        (helper,) = await _items(world, path, scene.ada, resource_type="agent")
        # Globex's subscription is not counted, and Globex is not named.
        assert (helper["id"], helper["subscribers"], helper["calls"]) == (scene.agent.id, 2, 3)
        assert _orgs(helper) == {"Acme": (2, 3)}

        (crm,) = await _items(world, path, scene.ada, resource_type="connector")
        assert (crm["calls"], crm["users"], crm["subscribers"], crm["references"]) == (2, 2, 1, 1)
        assert _orgs(crm) == {"Acme": (1, 2)}

        # A workflow's runs: the ones Acme's members started.
        (flow,) = await _items(world, path, scene.ada, resource_type="workflow")
        assert (flow["calls"], flow["users"]) == (2, 2)

    async def test_another_organization_sees_none_of_it(
        self, world: World, scene: Scene  # noqa: F811
    ) -> None:
        path = f"/api/orgs/{scene.globex.id}/asset-usage"
        items = await _items(world, path, scene.gus, resource_type="agent")
        assert [i["id"] for i in items] == [scene.other_agent.id]
        assert not await _items(world, path, scene.gus, resource_type="connector")

    async def test_a_member_an_outsider_and_a_platform_administrator_are_refused(
        self, world: World, scene: Scene  # noqa: F811
    ) -> None:
        path = f"/api/orgs/{scene.acme.id}/asset-usage"
        for user in (scene.mel, scene.gus, scene.root):
            await world.call("GET", path, by=user, expect=403)
        await world.call("GET", path, expect=401)


class TestOwner:
    async def test_own_assets_with_every_number(self, world: World, scene: Scene) -> None:  # noqa: F811
        (helper,) = await _items(world, "/api/asset-usage/mine", scene.olive, resource_type="agent")
        assert (helper["calls"], helper["users"], helper["subscribers"]) == (3, 2, 2)
        # By name for the organization Olive is a member of; the rest as one
        # share that says how many they are and what they add up to.
        assert _orgs(helper) == {"Acme": (2, 3)}
        assert helper["other_orgs"] == {"count": 0, "subscribers": 0, "calls": 0}
        # Who else there is is not said.
        assert helper["owner_name"] is None

    async def test_an_organization_the_owner_is_not_in_is_not_named(
        self, world: World, scene: Scene  # noqa: F811
    ) -> None:
        (crm,) = await _items(
            world, "/api/asset-usage/mine", scene.olive, resource_type="connector"
        )
        assert _orgs(crm) == {"Acme": (1, 2)}
        assert crm["other_orgs"] == {"count": 1, "subscribers": 0, "calls": 1}
        # The totals still count every organization.
        assert (crm["calls"], crm["subscribers"]) == (4, 1)

        for kind in ("agent", "connector", "mcp_server", "workflow", "skill"):
            response = await world.call(
                "GET", "/api/asset-usage/mine", by=scene.olive, params={"resource_type": kind}
            )
            assert "Globex" not in response.text
            assert scene.globex.id not in response.text

    async def test_administrators_are_given_no_merged_share(
        self, world: World, scene: Scene  # noqa: F811
    ) -> None:
        (crm,) = await _items(
            world, "/api/admin/asset-usage", scene.root, resource_type="connector"
        )
        assert crm["other_orgs"] is None
        assert _orgs(crm) == {"Acme": (1, 2), "Globex": (0, 1)}
        (crm,) = await _items(
            world, f"/api/orgs/{scene.acme.id}/asset-usage", scene.ada, resource_type="connector"
        )
        assert crm["other_orgs"] is None

    async def test_somebody_elses_asset_is_not_listed(self, world: World, scene: Scene) -> None:  # noqa: F811
        assert not await _items(
            world, "/api/asset-usage/mine", scene.ada, resource_type="agent"
        )
        assert not await _items(
            world,
            "/api/asset-usage/mine",
            scene.gus,
            resource_type="connector",
            resource_id=scene.connector.id,
        )
        await world.call("GET", "/api/asset-usage/mine", expect=401)

    async def test_one_asset_by_id(self, world: World, scene: Scene) -> None:  # noqa: F811
        (mcp,) = await _items(
            world,
            "/api/asset-usage/mine",
            scene.olive,
            resource_type="mcp_server",
            resource_id=scene.mcp.id,
        )
        assert mcp["calls"] == 2


async def test_nothing_a_call_carried_is_in_any_answer(world: World, scene: Scene) -> None:  # noqa: F811
    """Request addresses and error texts stay in the call log."""
    for path, user in (
        ("/api/admin/asset-usage", scene.root),
        (f"/api/orgs/{scene.acme.id}/asset-usage", scene.ada),
        ("/api/asset-usage/mine", scene.olive),
    ):
        for kind in ("agent", "connector", "mcp_server", "workflow", "skill"):
            response = await world.call("GET", path, by=user, params={"resource_type": kind})
            assert SECRET not in response.text


async def test_an_unknown_type_or_period_is_a_422(world: World, scene: Scene) -> None:  # noqa: F811
    await world.call(
        "GET", "/api/admin/asset-usage", by=scene.root, params={"resource_type": "kb"}, expect=422
    )
    await world.call(
        "GET", "/api/admin/asset-usage", by=scene.root, params={"period": "1y"}, expect=422
    )


def _flow(*steps: dict[str, Any], **fields: Any) -> Workflow:
    nodes = [{"id": f"n{i}", "type": "x", "data": data} for i, data in enumerate(steps)]
    return Workflow(id=str(uuid.uuid4()), name="Flow", blueprint={"nodes": nodes}, **fields)


class TestReferencesFromWorkflowSteps:
    async def test_a_workflow_that_names_an_asset_in_a_step_counts_once(
        self, world: World, scene: Scene  # noqa: F811
    ) -> None:
        await world.add(
            # Two steps on the connector: one workflow, one reference.
            _flow(
                {"connector_id": scene.connector.id},
                {"connector_id": scene.connector.id},
                {"server_id": scene.mcp.id},
                {"agent_id": scene.agent.id},
                user_id=scene.olive.id,
                visibility="org",
                org_id=scene.acme.id,
            ),
            # Gus's own, published nowhere near Acme.
            _flow({"connector_id": scene.connector.id}, user_id=scene.gus.id),
            # An id that only starts like the connector's is not it.
            _flow({"connector_id": scene.connector.id + "0"}, user_id=scene.gus.id),
        )

        admin = "/api/admin/asset-usage"
        (crm,) = await _items(world, admin, scene.root, resource_type="connector")
        # Two agents, as before, and two workflows.
        assert crm["references"] == 4
        (mcp,) = await _items(world, admin, scene.root, resource_type="mcp_server")
        assert mcp["references"] == 2
        agents = _by_id(await _items(world, admin, scene.root, resource_type="agent"))
        assert agents[scene.agent.id]["references"] == 1

        # An organization counts what is published to it.
        org = f"/api/orgs/{scene.acme.id}/asset-usage"
        (crm,) = await _items(world, org, scene.ada, resource_type="connector")
        assert crm["references"] == 2

        # The owner is given every reference.
        (crm,) = await _items(
            world, "/api/asset-usage/mine", scene.olive, resource_type="connector"
        )
        assert crm["references"] == 4


async def test_a_nul_in_a_search_is_a_422(world: World, scene: Scene) -> None:  # noqa: F811
    """PostgreSQL refuses a NUL in a parameter; it never reaches a query."""
    for path, user in (
        ("/api/admin/asset-usage", scene.root),
        (f"/api/orgs/{scene.acme.id}/asset-usage", scene.ada),
        ("/api/admin/mcp-hub", scene.root),
        (f"/api/orgs/{scene.acme.id}/mcp-hub", scene.ada),
    ):
        await world.call("GET", path, by=user, params={"q": "a\x00b"}, expect=422)
    await world.call(
        "GET", "/api/asset-usage/mine", by=scene.olive, params={"resource_id": "\x00"}, expect=422
    )
    await world.call(
        "GET",
        f"/api/agents/{scene.agent.id}/export-bundle",
        by=scene.olive,
        params={"workflow_ids": ["\x00"]},
    )
