"""Resubmitting for review takes the permission publishing takes.

Run against the real application on SQLite, and on PostgreSQL when
``FIM_TEST_PG_URL`` is set. An owner whose publish was rejected and who has
since left the organization, or lost ``resources.publish`` there, cannot
put the resource back in front of its reviewers.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from fim_one.db.models.agent import Agent
from fim_one.db.models.connector import Connector
from fim_one.db.models.mcp_server import MCPServer
from fim_one.db.models.organization import OrgRole
from fim_one.db.models.skill import Skill
from fim_one.db.models.workflow import Workflow
from tests.audit.harness import World, backends, world  # noqa: F401


@pytest.fixture(params=backends())
def audit_backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


def _rejected(kind: str, owner: Any, org_id: str) -> Any:
    common: dict[str, Any] = {
        "id": str(uuid.uuid4()), "user_id": owner.id, "name": f"{kind}-x",
        "visibility": "org", "org_id": org_id, "publish_status": "rejected", "is_active": True,
    }
    if kind == "agents":
        return Agent(**common)
    if kind == "connectors":
        return Connector(type="api", base_url="https://api.example.test", **common)
    if kind == "mcp-servers":
        return MCPServer(transport="streamable_http", url="https://mcp.example.test", **common)
    if kind == "skills":
        return Skill(content="x", **common)
    return Workflow(blueprint={"nodes": [], "edges": [], "viewport": {}}, **common)


KINDS = ("agents", "connectors", "mcp-servers", "skills", "workflows")


@pytest.mark.parametrize("kind", KINDS)
async def test_an_owner_who_left_cannot_resubmit(world: World, kind: str) -> None:
    boss, author = await world.user("boss"), await world.user("author")
    org = await world.org("Acme", boss, member=author)
    await world.enable_module("skills")
    await world.enable_module("workflows")
    row = _rejected(kind, author, org.id)
    await world.add(row)
    await world.call("DELETE", f"/api/orgs/{org.id}/members/{author.id}", by=boss)

    await world.call("POST", f"/api/{kind}/{row.id}/resubmit", by=author, expect=403)

    assert (await world.get(type(row), row.id)).publish_status == "rejected"


@pytest.mark.parametrize("kind", KINDS)
async def test_a_member_who_may_publish_resubmits(world: World, kind: str) -> None:
    boss, author = await world.user("boss"), await world.user("author")
    org = await world.org("Acme", boss, member=author)
    await world.enable_module("skills")
    await world.enable_module("workflows")
    row = _rejected(kind, author, org.id)
    await world.add(row)

    await world.call("POST", f"/api/{kind}/{row.id}/resubmit", by=author)

    assert (await world.get(type(row), row.id)).publish_status == "pending_review"


async def test_a_role_without_the_publish_point_cannot_resubmit(world: World) -> None:
    boss, author = await world.user("boss"), await world.user("author")
    org = await world.org("Acme", boss, member=author)
    role = OrgRole(id=str(uuid.uuid4()), org_id=org.id, name="Reader", permissions=[])
    await world.add(role)
    await world.call(
        "PATCH", f"/api/orgs/{org.id}/members/{author.id}", by=boss, json={"role_id": role.id}
    )
    row = _rejected("agents", author, org.id)
    await world.add(row)
    await world.call("POST", f"/api/agents/{row.id}/resubmit", by=author, expect=403)
