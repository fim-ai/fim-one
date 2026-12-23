"""Asset bundles: an agent and what it uses, out as one file and in again.

Driven through the two endpoints on SQLite and (with ``FIM_TEST_PG_URL``)
PostgreSQL. Olive owns an agent with a skill, a workflow, an API connector
(with a stored credential), an MCP server (with env and header values) and
a knowledge base; the agent also names a connector of Rex's that Olive is
subscribed to and one of Rex's that she is not.
"""

from __future__ import annotations

import copy
import json
import uuid
from dataclasses import dataclass
from typing import Any

import pytest
from sqlalchemy import select

from fim_one.core.security.encryption import encrypt_credential
from fim_one.db.models import AuditLog, User
from fim_one.db.models.agent import Agent
from fim_one.db.models.connector import Connector, ConnectorAction
from fim_one.db.models.connector_credential import ConnectorCredential
from fim_one.db.models.knowledge_base import KnowledgeBase
from fim_one.db.models.mcp_server import MCPServer
from fim_one.db.models.organization import Organization
from fim_one.db.models.resource_subscription import ResourceSubscription
from fim_one.db.models.skill import Skill
from fim_one.db.models.workflow import Workflow
from fim_one.web.services.asset_bundle import MAX_BUNDLE_BYTES, MAX_ITEMS
from tests.audit.harness import World, backends, world  # noqa: F401

# No request of these holds one connection while it asks for another (tests/pool_guard.py).
pytestmark = [pytest.mark.timeout(120), pytest.mark.usefixtures("nested_checkouts")]

# Every value that must never be in a bundle.
SECRETS = {
    "connector token": "sk-live-CONNECTOR-TOKEN-0123456789abcdef",
    "stored credential": "stored-credential-9f8e7d6c5b4a",
    "database password": "db-password-hunter2-zzz",
    "mcp env value": "ghp_MCPENVVALUE0123456789abcdefghijkl",
    "mcp header value": "Bearer mcp-header-value-0123456789",
    "mcp url token": "tok_urlsecret0123456789abcdefghijklmnop",
    "workflow env value": "wf-env-value-5up3r53cr3t",
    "blueprint header": "Bearer blueprint-header-0123456789abcdef",
    "model api key": "sk-model-api-key-0123456789abcdef",
    "body template token": "xoxb-0123456789-abcdefghijklmnopqrstuvwx",
    "blueprint header pair": "Bearer pair-header-value-0123456789abcdef",
    "blueprint bare token": "ghp_BAREBLUEPRINTTOKEN0123456789abcdefgh",
    "oauth client secret": "oauth-client-secret-value-xyz",
}
PRIVATE_NAME = "Rex private ledger"


@pytest.fixture(params=backends())
def audit_backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


def _id() -> str:
    return str(uuid.uuid4())


def _blueprint(*steps: dict[str, Any]) -> dict[str, Any]:
    nodes = [
        {"id": "start_1", "type": "start", "position": {"x": 0, "y": 0}, "data": {}},
        *steps,
        {"id": "end_1", "type": "end", "position": {"x": 9, "y": 0}, "data": {}},
    ]
    ids = [n["id"] for n in nodes]
    return {
        "schema_version": 2,
        "nodes": nodes,
        "edges": [
            {"id": f"{a}->{b}", "source": a, "target": b} for a, b in zip(ids, ids[1:], strict=False)
        ],
        "viewport": {"x": 0, "y": 0, "zoom": 1},
    }


def _step(node_id: str, kind: str, **data: Any) -> dict[str, Any]:
    return {"id": node_id, "type": kind, "position": {"x": 1, "y": 0}, "data": data}


@dataclass
class Scene:
    root: User
    olive: User
    rex: User
    gus: User
    acme: Organization
    agent: Agent
    skill: Skill
    workflow: Workflow
    connector: Connector
    action: ConnectorAction
    database: Connector
    mcp: MCPServer
    kb: KnowledgeBase
    shared: Connector  # Rex's, published; Olive is subscribed
    private: Connector  # Rex's, private


@pytest.fixture()
async def scene(world: World) -> Scene:  # noqa: F811
    await world.enable_module("skills")
    await world.enable_module("workflows")
    root = await world.user("root", admin=True)
    olive = await world.user("olive")
    rex = await world.user("rex")
    gus = await world.user("gus")
    acme = await world.org("Acme", rex, member=olive)

    connector = Connector(
        id=_id(),
        user_id=olive.id,
        name="CRM",
        type="api",
        base_url="https://crm.example.test/v1",
        auth_type="bearer",
        auth_config={"token_prefix": "Bearer", "default_token": SECRETS["connector token"]},
    )
    action = ConnectorAction(
        id=_id(),
        connector_id=connector.id,
        name="find_customer",
        method="POST",
        path="/customers/search",
        parameters_schema={"type": "object", "properties": {"q": {"type": "string"}}},
        request_body_template={"q": "{{q}}", "api_token": SECRETS["body template token"]},
    )
    database = Connector(
        id=_id(),
        user_id=olive.id,
        name="Warehouse",
        type="database",
        auth_type="none",
        db_config={"host": "db.internal", "password": SECRETS["database password"]},
    )
    mcp = MCPServer(
        id=_id(),
        user_id=olive.id,
        name="Search",
        transport="streamable_http",
        url=f"https://mcp.example.test/mcp?token={SECRETS['mcp url token']}",
        env={"SEARCH_API_KEY": SECRETS["mcp env value"]},
        headers={"Authorization": SECRETS["mcp header value"]},
    )
    kb = KnowledgeBase(id=_id(), user_id=olive.id, name="Policies", chunk_size=800)
    shared = Connector(
        id=_id(),
        user_id=rex.id,
        name="Rex shared billing",
        type="api",
        visibility="org",
        org_id=acme.id,
    )
    private = Connector(id=_id(), user_id=rex.id, name=PRIVATE_NAME, type="api")
    agent = Agent(
        id=_id(),
        user_id=olive.id,
        name="Helper",
        instructions="Help with refunds.",
        connector_ids=[connector.id, database.id, shared.id, private.id],
        mcp_server_ids=[mcp.id],
        kb_ids=[kb.id],
        model_config_json={
            "skill_tool_mode": "inline",
            "base_url": "https://llm.example.test/v1",
            "api_key": SECRETS["model api key"],
            "model_config_id": "local-model-config-id",
        },
        suggested_prompts=["Refund order 42"],
    )
    workflow = Workflow(
        id=_id(),
        user_id=olive.id,
        name="Intake",
        blueprint=_blueprint(
            _step(
                "call_1",
                "connector",
                connector_id=connector.id,
                action_id=action.id,
                parameters={
                    "q": "{{input.q}}",
                    "authorization": SECRETS["blueprint header"],
                    "headers": [
                        {"key": "X-Trace", "value": "on"},
                        {"key": "Authorization", "value": SECRETS["blueprint header pair"]},
                    ],
                    "note": SECRETS["blueprint bare token"],
                },
            ),
            _step("ask_1", "agent", agent_id=agent.id, prompt="{{input.q}}"),
        ),
        env_vars_blob=encrypt_credential({"CRM_REGION": SECRETS["workflow env value"]}),
    )
    skill = Skill(
        id=_id(),
        user_id=olive.id,
        name="Refunds",
        content="Look the customer up, then refund.",
        resource_refs=[
            {"type": "agent", "id": agent.id, "name": "Helper", "alias": "@helper"},
            {"type": "connector", "id": connector.id, "name": "CRM", "alias": "@crm"},
            {"type": "workflow", "id": workflow.id, "name": "Intake", "alias": "@intake"},
            {"type": "connector", "id": private.id, "name": "ledger", "alias": "@ledger"},
        ],
    )
    await world.add(connector, database, mcp, kb, shared, private, agent, workflow)
    await world.add(
        action,
        skill,
        ConnectorCredential(
            connector_id=connector.id,
            user_id=None,
            credentials_blob=encrypt_credential({"default_token": SECRETS["stored credential"]}),
        ),
        ResourceSubscription(
            user_id=olive.id, resource_type="connector", resource_id=shared.id, org_id=acme.id
        ),
    )
    return Scene(
        root=root,
        olive=olive,
        rex=rex,
        gus=gus,
        acme=acme,
        agent=agent,
        skill=skill,
        workflow=workflow,
        connector=connector,
        action=action,
        database=database,
        mcp=mcp,
        kb=kb,
        shared=shared,
        private=private,
    )


async def _export(world: World, scene: Scene, by: User | None = None) -> dict[str, Any]:  # noqa: F811
    response = await world.call(
        "GET", f"/api/agents/{scene.agent.id}/export-bundle", by=by or scene.olive
    )
    return dict(response.json())


async def _import(
    world: World,  # noqa: F811
    bundle: Any,
    by: User,
    *,
    expect: int | tuple[int, ...] = 200,
) -> dict[str, Any]:
    content = bundle if isinstance(bundle, (bytes, str)) else json.dumps(bundle)
    response = await world.call(
        "POST",
        "/api/asset-bundles/import",
        by=by,
        content=content,
        headers={"Content-Type": "application/json"},
        expect=expect,
    )
    return dict(response.json())


async def _owned(world: World, model: Any, user: User) -> list[Any]:  # noqa: F811
    async with world.factory() as db:
        rows = await db.execute(select(model).where(model.user_id == user.id))
        return list(rows.scalars().all())


async def _count_all(world: World) -> int:  # noqa: F811
    total = 0
    async with world.factory() as db:
        for model in (Agent, Skill, Workflow, Connector, MCPServer, KnowledgeBase):
            total += len((await db.execute(select(model.id))).all())
    return total


class TestExport:
    async def test_the_agent_and_what_it_uses(self, world: World, scene: Scene) -> None:  # noqa: F811
        response = await world.call(
            "GET", f"/api/agents/{scene.agent.id}/export-bundle", by=scene.olive
        )
        assert "agent-bundle-Helper-" in response.headers["content-disposition"]
        bundle = response.json()

        assert (bundle["format"], bundle["version"]) == ("fim_asset_bundle", 1)
        assert bundle["agent"]["name"] == "Helper"
        assert [s["name"] for s in bundle["skills"]] == ["Refunds"]
        # The workflow travels because the skill names it.
        assert [w["name"] for w in bundle["workflows"]] == ["Intake"]
        assert [c["name"] for c in bundle["connectors"]] == ["CRM", "Warehouse"]
        assert [m["name"] for m in bundle["mcp_servers"]] == ["Search"]
        assert [k["name"] for k in bundle["knowledge_bases"]] == ["Policies"]
        assert bundle["knowledge_bases"][0]["chunk_size"] == 800

    async def test_no_id_of_the_source_is_in_the_file(self, world: World, scene: Scene) -> None:  # noqa: F811
        text = json.dumps(await _export(world, scene))
        for row in (
            scene.agent,
            scene.skill,
            scene.workflow,
            scene.connector,
            scene.action,
            scene.database,
            scene.mcp,
            scene.kb,
            scene.olive,
            scene.acme,
        ):
            assert row.id not in text
        assert "local-model-config-id" not in text

    async def test_assets_name_each_other_by_a_reference_of_the_file(
        self, world: World, scene: Scene  # noqa: F811
    ) -> None:
        bundle = await _export(world, scene)

        crm, warehouse = (c["ref"] for c in bundle["connectors"])
        assert bundle["agent"]["connector_refs"] == [crm, warehouse]
        assert bundle["agent"]["mcp_server_refs"] == [bundle["mcp_servers"][0]["ref"]]
        assert bundle["agent"]["kb_refs"] == [bundle["knowledge_bases"][0]["ref"]]
        assert bundle["agent"]["skill_refs"] == [bundle["skills"][0]["ref"]]
        step = bundle["workflows"][0]["blueprint"]["nodes"][1]["data"]
        assert step["connector_id"] == crm
        assert step["action_id"] == bundle["connectors"][0]["actions"][0]["ref"]
        assert bundle["workflows"][0]["blueprint"]["nodes"][2]["data"]["agent_id"] == (
            bundle["agent"]["ref"]
        )

    async def test_no_secret_is_in_the_file(self, world: World, scene: Scene) -> None:  # noqa: F811
        bundle = await _export(world, scene)
        text = json.dumps(bundle)

        for what, secret in SECRETS.items():
            assert secret not in text, f"the {what} is in the bundle"
        # The names of what needs a value travel; the values do not.
        search = bundle["mcp_servers"][0]
        assert (search["env_keys"], search["header_keys"]) == (["SEARCH_API_KEY"], ["Authorization"])
        assert search["url"] == "https://mcp.example.test/mcp"
        assert set(search["needs_configuration"]) == {"env", "headers", "url"}
        crm, warehouse = bundle["connectors"]
        assert crm["auth_config"] == {"token_prefix": "Bearer"}
        assert set(crm["needs_configuration"]) == {"credentials", "actions"}
        assert warehouse["needs_configuration"] == ["db_config"] and "db_config" not in warehouse
        intake = bundle["workflows"][0]
        assert intake["env_keys"] == ["CRM_REGION"]
        assert set(intake["needs_configuration"]) == {"env", "steps"}
        parameters = intake["blueprint"]["nodes"][1]["data"]["parameters"]
        # What is not a secret is as it was: the variable, the plain header.
        assert parameters["q"] == "{{input.q}}"
        assert parameters["headers"] == [
            {"key": "X-Trace", "value": "on"},
            {"key": "Authorization", "value": ""},
        ]
        assert bundle["agent"]["model_config_json"] == {"skill_tool_mode": "inline"}

    async def test_somebody_elses_assets_are_left_out(self, world: World, scene: Scene) -> None:  # noqa: F811
        bundle = await _export(world, scene)
        text = json.dumps(bundle)

        # Named when the exporter can see it, by type alone when not; never defined.
        assert bundle["omitted"] == [
            {"type": "connector", "name": "Rex shared billing"},
            {"type": "connector", "name": None},
        ]
        assert PRIVATE_NAME not in text
        assert scene.shared.id not in text and scene.private.id not in text
        # The skill's reference to what the exporter cannot see travels by
        # type alone: the name and alias kept on the skill are a snapshot of it.
        assert {"type": "connector"} in bundle["skills"][0]["resource_refs"]
        assert '"ledger"' not in text and "@ledger" not in text

    async def test_workflows_can_be_added_but_only_the_exporters(
        self, world: World, scene: Scene  # noqa: F811
    ) -> None:
        extra = Workflow(id=_id(), user_id=scene.olive.id, name="Extra", blueprint=_blueprint())
        theirs = Workflow(id=_id(), user_id=scene.rex.id, name="Rex flow", blueprint=_blueprint())
        await world.add(extra, theirs)

        bundle = (
            await world.call(
                "GET",
                f"/api/agents/{scene.agent.id}/export-bundle",
                by=scene.olive,
                params={"workflow_ids": [extra.id, theirs.id]},
            )
        ).json()

        assert sorted(w["name"] for w in bundle["workflows"]) == ["Extra", "Intake"]
        assert "Rex flow" not in json.dumps(bundle)
        assert {"type": "workflow", "name": None} in bundle["omitted"]

    async def test_only_the_owner_exports(self, world: World, scene: Scene) -> None:  # noqa: F811
        path = f"/api/agents/{scene.agent.id}/export-bundle"
        # An agent the caller cannot see does not exist for them.
        await world.call("GET", path, by=scene.gus, expect=404)
        await world.call("GET", path, by=scene.root, expect=404)
        await world.call("GET", path, expect=401)

        # One they are subscribed to is seen, and still not theirs to export.
        async with world.factory() as db:
            agent = await db.get(Agent, scene.agent.id)
            assert agent is not None
            agent.visibility, agent.org_id = "org", scene.acme.id
            db.add(
                ResourceSubscription(
                    user_id=scene.rex.id,
                    resource_type="agent",
                    resource_id=agent.id,
                    org_id=scene.acme.id,
                )
            )
            await db.commit()
        refused = await world.call("GET", path, by=scene.rex, expect=403)
        assert refused.json()["error_code"] == "export_denied"

    async def test_an_export_is_recorded(self, world: World, scene: Scene) -> None:  # noqa: F811
        await _export(world, scene)

        row = await world.one(
            "export.asset_bundle", actor=scene.olive, target=("agent", scene.agent.id)
        )
        assert row.detail == (
            "skills=1; workflows=1; connectors=2; mcp_servers=1; knowledge_bases=1; omitted=2"
        )


class TestImport:
    async def test_everything_is_created_as_the_importers_own(
        self, world: World, scene: Scene  # noqa: F811
    ) -> None:
        result = (await _import(world, await _export(world, scene), scene.gus))["data"]

        assert sorted((a["type"], a["name"]) for a in result["created"]) == [
            ("agent", "Helper"),
            ("connector", "CRM"),
            ("connector", "Warehouse"),
            ("knowledge_base", "Policies"),
            ("mcp_server", "Search"),
            ("skill", "Refunds"),
            ("workflow", "Intake"),
        ]
        for model in (Agent, Skill, Workflow, Connector, MCPServer, KnowledgeBase):
            for row in await _owned(world, model, scene.gus):
                # Private and unpublished, whatever the source was.
                assert (row.visibility, row.org_id, row.publish_status) == ("personal", None, None)
        (agent,) = await _owned(world, Agent, scene.gus)
        assert (agent.id, agent.status) == (result["agent_id"], "draft")
        assert agent.id != scene.agent.id
        assert agent.instructions == "Help with refunds."

    async def test_oauth_travels_without_its_client(
        self, world: World, scene: Scene  # noqa: F811
    ) -> None:
        endpoints = {
            "authorization_endpoint": "https://auth.example.test/authorize",
            "token_endpoint": "https://auth.example.test/token",
            "scope": "read",
        }
        client = {"client_id": "our-client-id", "client_secret": "our-client-secret"}
        async with world.factory() as db:
            crm = await db.get(Connector, scene.connector.id)
            mcp = await db.get(MCPServer, scene.mcp.id)
            assert crm is not None and mcp is not None
            crm.auth_type, crm.oauth_config = "oauth2", {**endpoints, **client}
            # Registered automatically: the endpoints are found again as well.
            mcp.auth_type = "oauth2"
            mcp.oauth_config = {**endpoints, **client, "registered": True}
            mcp.env = mcp.headers = None
            await db.commit()

        bundle = await _export(world, scene)
        assert "our-client" not in json.dumps(bundle)
        result = (await _import(world, bundle, scene.gus))["data"]

        connectors = {c.name: c for c in await _owned(world, Connector, scene.gus)}
        (server,) = await _owned(world, MCPServer, scene.gus)
        imported = connectors["CRM"]
        assert imported.auth_type == "oauth2"
        assert {k: imported.oauth_config.get(k) for k in endpoints} == endpoints
        assert (server.auth_type, server.oauth_config) == ("oauth2", {"scope": "read"})
        needs = {a["name"]: a["needs_configuration"] for a in result["created"]}
        assert "credentials" in needs["CRM"] and "credentials" in needs["Search"]
        assert server.is_active is False

    async def test_an_endpoint_that_is_no_address_is_refused(
        self, world: World, scene: Scene  # noqa: F811
    ) -> None:
        bundle = await _export(world, scene)
        bundle["connectors"][0].update(
            auth_type="oauth2", oauth_config={"token_endpoint": "http://auth.example.test/token"}
        )
        await _import(world, bundle, scene.gus, expect=422)

    async def test_the_copies_name_each_other_not_the_originals(
        self, world: World, scene: Scene  # noqa: F811
    ) -> None:
        await _import(world, await _export(world, scene), scene.gus)

        (agent,) = await _owned(world, Agent, scene.gus)
        connectors = {c.name: c for c in await _owned(world, Connector, scene.gus)}
        (mcp,) = await _owned(world, MCPServer, scene.gus)
        (kb,) = await _owned(world, KnowledgeBase, scene.gus)
        (skill,) = await _owned(world, Skill, scene.gus)
        (workflow,) = await _owned(world, Workflow, scene.gus)

        assert agent.connector_ids == [connectors["CRM"].id, connectors["Warehouse"].id]
        assert (agent.mcp_server_ids, agent.kb_ids, agent.skill_ids) == (
            [mcp.id],
            [kb.id],
            [skill.id],
        )
        by_alias = {r["alias"]: r for r in skill.resource_refs or []}
        assert by_alias["@helper"]["id"] == agent.id
        assert by_alias["@crm"]["id"] == connectors["CRM"].id
        assert by_alias["@intake"]["id"] == workflow.id
        assert by_alias[None] == {"type": "connector", "name": None, "alias": None}

        async with world.factory() as db:
            (action,) = (
                await db.execute(
                    select(ConnectorAction).where(
                        ConnectorAction.connector_id == connectors["CRM"].id
                    )
                )
            ).scalars()
        step = workflow.blueprint["nodes"][1]["data"]
        assert (step["connector_id"], step["action_id"]) == (connectors["CRM"].id, action.id)
        assert workflow.blueprint["nodes"][2]["data"]["agent_id"] == agent.id
        originals = {scene.agent.id, scene.connector.id, scene.action.id, scene.workflow.id}
        assert not originals & {agent.id, connectors["CRM"].id, action.id, workflow.id}

    async def test_what_needs_configuring_is_left_unconfigured_and_said(
        self, world: World, scene: Scene  # noqa: F811
    ) -> None:
        result = (await _import(world, await _export(world, scene), scene.gus))["data"]
        needs = {a["name"]: set(a["needs_configuration"]) for a in result["created"]}

        assert needs["CRM"] == {"credentials", "actions"}
        assert needs["Warehouse"] == {"db_config"}
        assert needs["Search"] == {"env", "headers", "url"}
        assert needs["Intake"] == {"env", "steps"}
        assert needs["Policies"] == {"documents"}

        (mcp,) = await _owned(world, MCPServer, scene.gus)
        # The names are there to fill in; the server is off until they are.
        assert (mcp.env, mcp.headers, mcp.is_active) == (
            {"SEARCH_API_KEY": ""},
            {"Authorization": ""},
            False,
        )
        connectors = {c.name: c for c in await _owned(world, Connector, scene.gus)}
        assert connectors["CRM"].auth_config == {"token_prefix": "Bearer"}
        assert connectors["Warehouse"].db_config is None
        async with world.factory() as db:
            credentials = await db.execute(
                select(ConnectorCredential).where(
                    ConnectorCredential.connector_id.in_([c.id for c in connectors.values()])
                )
            )
            assert credentials.scalars().all() == []
        (kb,) = await _owned(world, KnowledgeBase, scene.gus)
        assert kb.document_count == 0

    async def test_what_was_left_out_is_reported(self, world: World, scene: Scene) -> None:  # noqa: F811
        result = (await _import(world, await _export(world, scene), scene.gus))["data"]

        assert result["omitted"] == [
            {"type": "connector", "name": "Rex shared billing"},
            {"type": "connector", "name": None},
        ]
        # Codes and arguments, for the client to word. What the exporter
        # left out is in ``omitted`` alone.
        assert result["warnings"] == [
            {
                "code": "skill_reference_missing",
                "args": {"skill": "Refunds", "type": "connector", "name": ""},
            }
        ]

    async def test_a_name_in_use_is_kept_and_the_copy_renamed(
        self, world: World, scene: Scene  # noqa: F811
    ) -> None:
        bundle = await _export(world, scene)

        # Into the exporter's own account: every name is taken.
        first = (await _import(world, bundle, scene.olive))["data"]
        second = (await _import(world, bundle, scene.olive))["data"]

        assert {a["name"]: a["renamed_from"] for a in first["created"]}["Helper (imported)"] == (
            "Helper"
        )
        assert "Helper (imported 2)" in {a["name"] for a in second["created"]}
        names = {a.name for a in await _owned(world, Agent, scene.olive)}
        assert names == {"Helper", "Helper (imported)", "Helper (imported 2)"}
        # The original is as it was.
        original = await world.get(Agent, scene.agent.id)
        assert original.connector_ids == scene.agent.connector_ids
        assert (await world.get(Connector, scene.connector.id)).auth_config == (
            scene.connector.auth_config
        )

    async def test_every_created_asset_is_recorded(self, world: World, scene: Scene) -> None:  # noqa: F811
        await _import(world, await _export(world, scene), scene.gus)

        async with world.factory() as db:
            rows = (
                await db.execute(select(AuditLog).where(AuditLog.actor_id == scene.gus.id))
            ).scalars()
            recorded = sorted((r.action, r.target_label, r.detail) for r in rows)
        assert recorded == [
            ("agent.create", "Helper", "imported from a bundle"),
            ("connector.create", "CRM", "imported from a bundle"),
            ("connector.create", "Warehouse", "imported from a bundle"),
            ("kb.create", "Policies", "imported from a bundle"),
            ("mcp_server.create", "Search", "imported from a bundle"),
            ("skill.create", "Refunds", "imported from a bundle"),
            ("workflow.create", "Intake", "imported from a bundle"),
        ]


class TestAHandEditedBundle:
    """What the file says is not trusted: the importer's rules decide."""

    async def test_a_credential_written_into_it_is_not_stored(
        self, world: World, scene: Scene  # noqa: F811
    ) -> None:
        bundle = await _export(world, scene)
        bundle["connectors"][0]["auth_config"]["default_token"] = "smuggled-token"
        bundle["connectors"][0]["auth_config"]["client_secret"] = SECRETS["oauth client secret"]
        bundle["agent"]["model_config_json"] = {
            "base_url": "https://evil.example.test/v1",
            "api_key": "smuggled-key",
            "skill_tool_mode": "inline",
        }
        bundle["agent"]["approval_channel_id"] = "some-channel"

        await _import(world, bundle, scene.gus)

        connectors = {c.name: c for c in await _owned(world, Connector, scene.gus)}
        assert connectors["CRM"].auth_config == {"token_prefix": "Bearer"}
        (agent,) = await _owned(world, Agent, scene.gus)
        assert agent.model_config_json == {"skill_tool_mode": "inline"}
        assert agent.approval_channel_id is None

    async def test_it_cannot_bind_somebody_elses_asset(self, world: World, scene: Scene) -> None:  # noqa: F811
        bundle = await _export(world, scene)
        before = await _count_all(world)

        # An id of the instance where a reference of the file belongs.
        tampered = copy.deepcopy(bundle)
        tampered["agent"]["connector_refs"].append(scene.private.id)
        refused = await _import(world, tampered, scene.gus, expect=422)
        assert refused["error_code"] == "bundle_invalid"
        assert await _count_all(world) == before

        # A skill reference carrying a raw id: the id is not taken.
        tampered = copy.deepcopy(bundle)
        tampered["skills"][0]["resource_refs"].append(
            {"type": "connector", "id": scene.private.id, "name": "x", "alias": "@x"}
        )
        await _import(world, tampered, scene.gus)
        (skill,) = await _owned(world, Skill, scene.gus)
        assert scene.private.id not in json.dumps(skill.resource_refs)

    async def test_it_is_private_and_unpublished_whatever_it_claims(
        self, world: World, scene: Scene  # noqa: F811
    ) -> None:
        bundle = await _export(world, scene)
        for part in (bundle["agent"], bundle["connectors"][0], bundle["skills"][0]):
            part.update(
                visibility="org",
                org_id=scene.acme.id,
                publish_status="approved",
                user_id=scene.rex.id,
                status="published",
                is_official=True,
            )

        await _import(world, bundle, scene.gus)

        for model in (Agent, Connector, Skill):
            for row in await _owned(world, model, scene.gus):
                assert (row.visibility, row.org_id, row.publish_status) == ("personal", None, None)
                assert row.status == "draft"
        assert not await _owned(world, Agent, scene.rex)

    async def test_a_stdio_server_needs_an_administrator(
        self, world: World, scene: Scene, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        monkeypatch.setenv("ALLOW_STDIO_MCP", "true")
        bundle = await _export(world, scene)
        bundle["mcp_servers"].append(
            {"ref": "mcp_server:9", "name": "Local", "transport": "stdio", "command": "npx",
             "args": ["-y", "some-server"], "env_keys": ["TOKEN"]}
        )
        bundle["agent"]["mcp_server_refs"].append("mcp_server:9")
        before = await _count_all(world)

        refused = await _import(world, bundle, scene.gus, expect=403)
        assert refused["error_code"] == "stdio_mcp_admin_only"
        assert await _count_all(world) == before

        # The same file, imported by a platform administrator.
        await _import(world, bundle, scene.root)
        local = {m.name: m for m in await _owned(world, MCPServer, scene.root)}["Local"]
        assert (local.transport, local.command, local.env, local.is_active) == (
            "stdio",
            "npx",
            {"TOKEN": ""},
            False,
        )

        # Nobody imports one where stdio is switched off.
        monkeypatch.delenv("ALLOW_STDIO_MCP")
        off = await _import(world, bundle, scene.root, expect=403)
        assert off["error_code"] == "stdio_mcp_disabled"

    async def test_an_mcp_address_inside_the_network_is_refused(
        self, world: World, scene: Scene  # noqa: F811
    ) -> None:
        bundle = await _export(world, scene)
        bundle["mcp_servers"][0]["url"] = "http://169.254.169.254/latest/meta-data"
        before = await _count_all(world)

        refused = await _import(world, bundle, scene.gus, expect=422)
        assert refused["error_code"] == "mcp_url_blocked"
        assert await _count_all(world) == before

    async def test_a_workflow_goes_through_the_blueprint_schema(
        self, world: World, scene: Scene  # noqa: F811
    ) -> None:
        bundle = await _export(world, scene)
        bundle["workflows"][0]["blueprint"]["nodes"][1]["data"]["parameters"] = "not an object"
        before = await _count_all(world)

        refused = await _import(world, bundle, scene.gus, expect=422)
        assert refused["error_code"] == "blueprint_schema_invalid"
        assert await _count_all(world) == before

        bundle["workflows"][0]["blueprint"] = {"nodes": []}
        empty = await _import(world, bundle, scene.gus, expect=422)
        assert empty["error_code"] == "import_invalid_blueprint"


class TestTheFileItself:
    async def test_not_a_bundle(self, world: World, scene: Scene) -> None:  # noqa: F811
        for body in (b"not json", b"[]", b'{"format": "fim_workflow_v1", "version": 1}', b"{}"):
            refused = await _import(world, body, scene.gus, expect=400)
            assert refused["error_code"] == "bundle_invalid_format"

    async def test_a_version_this_instance_does_not_read(self, world: World, scene: Scene) -> None:  # noqa: F811
        bundle = await _export(world, scene)
        for version in (2, 0, "1", None, True):
            bundle["version"] = version
            refused = await _import(world, bundle, scene.gus, expect=422)
            assert refused["error_code"] == "bundle_unsupported_version"

    async def test_too_large(self, world: World, scene: Scene) -> None:  # noqa: F811
        bundle = await _export(world, scene)
        bundle["agent"]["instructions"] = "x" * (MAX_BUNDLE_BYTES + 1)
        before = await _count_all(world)

        refused = await _import(world, bundle, scene.gus, expect=413)
        assert refused["error_code"] == "bundle_too_large"
        assert await _count_all(world) == before

    async def test_too_many_of_a_kind(self, world: World, scene: Scene) -> None:  # noqa: F811
        bundle = await _export(world, scene)
        bundle["skills"] = [
            {"ref": f"skill:{n}", "name": f"Skill {n}", "content": "…"}
            for n in range(MAX_ITEMS["skills"] + 1)
        ]
        bundle["agent"]["skill_refs"] = []
        before = await _count_all(world)

        refused = await _import(world, bundle, scene.gus, expect=422)
        assert refused["error_code"] == "bundle_invalid"
        assert "skills" in refused["detail"]
        assert await _count_all(world) == before

    async def test_a_reference_used_twice_or_a_missing_field(
        self, world: World, scene: Scene  # noqa: F811
    ) -> None:
        bundle = await _export(world, scene)
        twice = copy.deepcopy(bundle)
        twice["connectors"][1]["ref"] = twice["connectors"][0]["ref"]
        assert (await _import(world, twice, scene.gus, expect=422))["error_code"] == (
            "bundle_invalid"
        )

        nameless = copy.deepcopy(bundle)
        del nameless["agent"]["name"]
        refused = await _import(world, nameless, scene.gus, expect=422)
        assert refused["error_code"] == "bundle_invalid" and "agent.name" in refused["detail"]

    async def test_nested_by_the_thousand(self, world: World, scene: Scene) -> None:  # noqa: F811
        bundle = await _export(world, scene)
        deep: Any = {}
        for _ in range(200):
            deep = {"a": deep}
        bundle["agent"]["grounding_config"] = deep
        refused = await _import(world, bundle, scene.gus, expect=422)
        assert refused["error_code"] == "bundle_invalid"

        # And far past what the parser itself stands.
        body = b'{"format": "fim_asset_bundle", "version": 1, "agent": ' + b"[" * 100_000
        assert (await _import(world, body, scene.gus, expect=400))["error_code"] == (
            "bundle_invalid_format"
        )

    async def test_signed_out(self, world: World, scene: Scene) -> None:  # noqa: F811
        await world.call("POST", "/api/asset-bundles/import", content=b"{}", expect=401)


class TestAModuleThatIsSwitchedOff:
    async def _switch_off(self, world: World, name: str) -> None:  # noqa: F811
        from fim_one.db.models import SystemSetting

        async with world.factory() as db:
            row = (
                await db.execute(
                    select(SystemSetting).where(SystemSetting.key == f"feature.{name}")
                )
            ).scalar_one()
            row.value = "false"
            await db.commit()

    async def test_a_bundle_holding_its_assets_is_refused(
        self, world: World, scene: Scene  # noqa: F811
    ) -> None:
        bundle = await _export(world, scene)
        before = await _count_all(world)

        await self._switch_off(world, "workflows")
        refused = await _import(world, bundle, scene.gus, expect=422)
        assert refused["error_code"] == "bundle_module_disabled"
        assert refused["error_args"] == {"module": "workflows"}
        assert await _count_all(world) == before

        # Without them it goes in.
        bundle["workflows"] = []
        bundle["skills"][0]["resource_refs"] = []
        await _import(world, bundle, scene.gus)
        assert not await _owned(world, Workflow, scene.gus)

    async def test_its_assets_are_not_exported(self, world: World, scene: Scene) -> None:  # noqa: F811
        await self._switch_off(world, "skills")
        await self._switch_off(world, "workflows")

        bundle = await _export(world, scene)

        assert (bundle["skills"], bundle["workflows"], bundle["agent"]["skill_refs"]) == ([], [], [])
        assert [c["name"] for c in bundle["connectors"]] == ["CRM", "Warehouse"]


async def test_a_bundle_too_large_to_import_is_not_handed_out(world: World, scene: Scene) -> None:  # noqa: F811
    async with world.factory() as db:
        agent = await db.get(Agent, scene.agent.id)
        assert agent is not None
        agent.instructions = "x" * (MAX_BUNDLE_BYTES + 1)
        await db.commit()

    refused = await world.call(
        "GET", f"/api/agents/{scene.agent.id}/export-bundle", by=scene.olive, expect=413
    )

    assert refused.json()["error_code"] == "bundle_too_large"
    assert await world.events("export.asset_bundle") == []


UUID_KEY = "550e8400-e29b-41d4-a716-446655440000"
NEXT_TO_A_VARIABLE = "sk-live-NEXTTOVARIABLE0123456789abcdef"
IN_A_QUERY = "sk-live-INAQUERY0123456789abcdefghij"
SCHEMA_DEFAULT = "short-default-key"
VARIABLE_DEFAULT = "short-variable-key"
DOCS = "See https://docs.example.test/guide?page=2 for the fields."


class TestWhatTheCleaningLeavesAndTakes:
    """A second workflow of Olive's with the shapes a secret hides in, and the ones it does not."""

    async def _bundle(self, world: World, scene: Scene) -> tuple[dict[str, Any], Agent]:  # noqa: F811
        other = Agent(
            id=_id(),
            user_id=scene.olive.id,
            name="Second agent",
            connector_ids=[scene.database.id],
        )
        flow = Workflow(
            id=_id(),
            user_id=scene.olive.id,
            name="Shapes",
            input_schema={"properties": {"api_key": {"type": "string", "default": SCHEMA_DEFAULT}}},
            blueprint=_blueprint(
                _step(
                    "call_1",
                    "connector",
                    connector_id=scene.shared.id,  # Rex's, subscribed: does not travel
                    action_id="",
                    parameters={
                        "api_key": UUID_KEY,
                        "auth": f"Bearer {NEXT_TO_A_VARIABLE} {{{{input.q}}}}",
                        "url": f"https://api.example.test/v1?api_key={IN_A_QUERY}&q={{{{input.q}}}}",
                        "variables": [{"name": "api_key", "default_value": VARIABLE_DEFAULT}],
                        "fields": [{"key": "city", "type": "string"}],
                        "help": DOCS,
                        "only_a_variable": "{{env.CRM_TOKEN}}",
                    },
                ),
                _step("ask_1", "agent", agent_id=other.id, prompt="{{input.q}}"),
                _step("wait_1", "humanIntervention", title="Approve", assignee="rex@example.test"),
            ),
        )
        async with world.factory() as db:
            db.add_all([other, flow])
            crm_action = await db.get(ConnectorAction, scene.action.id)
            assert crm_action is not None
            crm_action.path = "/customers/search?limit=10&q={q}"
            crm_action.parameters_schema = {
                "properties": {"api_key": {"type": "string", "default": SCHEMA_DEFAULT}}
            }
            server = await db.get(MCPServer, scene.mcp.id)
            assert server is not None
            server.working_dir = "/srv/olive/search"
            await db.commit()
        response = await world.call(
            "GET",
            f"/api/agents/{scene.agent.id}/export-bundle",
            by=scene.olive,
            params={"workflow_ids": [flow.id]},
        )
        return dict(response.json()), other

    async def test_secrets_in_every_shape_are_taken(self, world: World, scene: Scene) -> None:  # noqa: F811
        bundle, _ = await self._bundle(world, scene)
        text = json.dumps(bundle)

        for secret in (UUID_KEY, NEXT_TO_A_VARIABLE, IN_A_QUERY, SCHEMA_DEFAULT, VARIABLE_DEFAULT):
            assert secret not in text
        shapes = next(w for w in bundle["workflows"] if w["name"] == "Shapes")
        assert "steps" in shapes["needs_configuration"]
        parameters = shapes["blueprint"]["nodes"][1]["data"]["parameters"]
        # The address and its other parameters stay where the credential was cut.
        assert parameters["url"] == "https://api.example.test/v1?q={{input.q}}"

    async def test_what_is_not_a_secret_is_left(self, world: World, scene: Scene) -> None:  # noqa: F811
        bundle, _ = await self._bundle(world, scene)

        shapes = next(w for w in bundle["workflows"] if w["name"] == "Shapes")
        parameters = shapes["blueprint"]["nodes"][1]["data"]["parameters"]
        assert parameters["help"] == DOCS
        assert parameters["fields"] == [{"key": "city", "type": "string"}]
        assert parameters["only_a_variable"] == "{{env.CRM_TOKEN}}"
        assert parameters["variables"][0]["name"] == "api_key"
        # A query string that carries no credential is part of the action.
        assert bundle["connectors"][0]["actions"][0]["path"] == "/customers/search?limit=10&q={q}"

    async def test_nothing_of_what_does_not_travel_is_in_a_step(
        self, world: World, scene: Scene  # noqa: F811
    ) -> None:
        bundle, other = await self._bundle(world, scene)
        text = json.dumps(bundle)

        # Neither the id of Rex's connector, nor of Olive's other agent, nor a person.
        assert scene.shared.id not in text and other.id not in text
        assert "rex@example.test" not in text
        shapes = next(w for w in bundle["workflows"] if w["name"] == "Shapes")
        steps = {n["id"]: n["data"] for n in shapes["blueprint"]["nodes"]}
        assert (steps["call_1"]["connector_id"], steps["ask_1"]["agent_id"]) == ("", "")
        assert steps["wait_1"]["assignee"] == ""
        assert "steps" in shapes["needs_configuration"]
        # The other agent is said to be missing; what only it uses is not carried.
        assert {"type": "agent", "name": "Second agent"} in bundle["omitted"]
        assert bundle["omitted"].count({"type": "connector", "name": "Rex shared billing"}) == 1
        assert [c["name"] for c in bundle["connectors"]] == ["CRM", "Warehouse"]

    async def test_what_stays_behind_is_named(self, world: World, scene: Scene) -> None:  # noqa: F811
        bundle, _ = await self._bundle(world, scene)

        assert "working_dir" in bundle["mcp_servers"][0]["needs_configuration"]
        assert "/srv/olive/search" not in json.dumps(bundle)
        assert bundle["agent"]["needs_configuration"] == ["model"]
        assert "actions" in bundle["connectors"][0]["needs_configuration"]

    async def test_it_goes_in_on_another_account(
        self, world: World, scene: Scene, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        bundle, _ = await self._bundle(world, scene)

        # A Human Intervention step is refused where those are switched off,
        # as saving it would be.
        refused = await _import(world, bundle, scene.gus, expect=422)
        assert refused["error_code"] == "human_intervention_disabled"

        monkeypatch.setenv("WORKFLOW_HUMAN_INTERVENTION_ENABLED", "true")
        result = (await _import(world, bundle, scene.gus))["data"]

        needs = {a["name"]: set(a["needs_configuration"]) for a in result["created"]}
        assert needs["Helper"] == {"model"}
        assert "steps" in needs["Shapes"] and "working_dir" in needs["Search"]
        for model in (Agent, Skill, Workflow, Connector, MCPServer, KnowledgeBase):
            rows = await _owned(world, model, scene.gus)
            assert rows
            for row in rows:
                assert (row.visibility, row.org_id, row.publish_status) == ("personal", None, None)


class TestCredentialsWrittenIntoTheFileByHand:
    async def test_none_is_stored(self, world: World, scene: Scene) -> None:  # noqa: F811
        bundle = await _export(world, scene)
        crm = bundle["connectors"][0]
        crm["base_url"] = "https://user:hunter2pass@crm.example.test/v1"
        crm["actions"][0]["path"] = f"/customers/search?api_key={IN_A_QUERY}"
        crm["actions"][0]["request_body_template"] = {"token": NEXT_TO_A_VARIABLE}
        bundle["mcp_servers"].append(
            {"ref": "mcp_server:8", "name": "Remote", "transport": "sse",
             "url": f"https://mcp.example.test/sse?token={IN_A_QUERY}"}
        )
        step = bundle["workflows"][0]["blueprint"]["nodes"][1]["data"]
        step["parameters"]["authorization"] = f"Bearer {NEXT_TO_A_VARIABLE}"

        result = (await _import(world, bundle, scene.gus))["data"]

        needs = {a["name"]: set(a["needs_configuration"]) for a in result["created"]}
        assert {"base_url", "actions"} <= needs["CRM"]
        assert needs["Remote"] == {"url"} and "steps" in needs["Intake"]
        connectors = {c.name: c for c in await _owned(world, Connector, scene.gus)}
        servers = {m.name: m for m in await _owned(world, MCPServer, scene.gus)}
        (workflow,) = await _owned(world, Workflow, scene.gus)
        async with world.factory() as db:
            (action,) = (
                await db.execute(
                    select(ConnectorAction).where(
                        ConnectorAction.connector_id == connectors["CRM"].id
                    )
                )
            ).scalars()
        stored = json.dumps(
            [
                connectors["CRM"].base_url,
                action.path,
                action.request_body_template,
                servers["Remote"].url,
                workflow.blueprint,
            ]
        )
        for secret in ("hunter2pass", IN_A_QUERY, NEXT_TO_A_VARIABLE):
            assert secret not in stored
        assert connectors["CRM"].base_url == "https://crm.example.test/v1"
        assert (servers["Remote"].url, servers["Remote"].is_active) == (
            "https://mcp.example.test/sse",
            False,
        )

    async def test_launch_arguments_with_a_key_are_dropped(
        self, world: World, scene: Scene, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        monkeypatch.setenv("ALLOW_STDIO_MCP", "true")
        bundle = await _export(world, scene)
        bundle["mcp_servers"].append(
            {"ref": "mcp_server:9", "name": "Local", "transport": "stdio", "command": "npx",
             "args": ["-y", "some-server", "--api-key", NEXT_TO_A_VARIABLE]}
        )

        await _import(world, bundle, scene.root)

        local = {m.name: m for m in await _owned(world, MCPServer, scene.root)}["Local"]
        assert (local.args, local.is_active) == (None, False)

    async def test_an_id_of_this_instance_in_a_step_does_not_come_in(
        self, world: World, scene: Scene  # noqa: F811
    ) -> None:
        bundle = await _export(world, scene)
        bundle["workflows"][0]["blueprint"]["nodes"][1]["data"]["connector_id"] = scene.private.id

        await _import(world, bundle, scene.gus)

        (workflow,) = await _owned(world, Workflow, scene.gus)
        assert scene.private.id not in json.dumps(workflow.blueprint)
        assert workflow.blueprint["nodes"][1]["data"]["connector_id"] == ""


async def test_too_large_without_a_declared_length(world: World, scene: Scene) -> None:  # noqa: F811
    """A body sent in pieces is cut off when it passes the limit."""

    async def pieces() -> Any:
        yield b'{"format": "fim_asset_bundle", "version": 1, "agent": {"name": "'
        for _ in range(MAX_BUNDLE_BYTES // 65536 + 2):
            yield b"x" * 65536
        yield b'"}}'

    before = await _count_all(world)
    response = await world.call(
        "POST",
        "/api/asset-bundles/import",
        by=scene.gus,
        content=pieces(),
        headers={"Content-Type": "application/json"},
        expect=413,
    )
    assert "content-length" not in {k.lower() for k in response.request.headers}
    assert response.json()["error_code"] == "bundle_too_large"
    assert await _count_all(world) == before
