"""Organization tokens: a calling system acting as an organization.

An organization's administrators create a token naming some of the
organization's shared agents. The token reaches only the chat turn, its
conversations and its agents; it runs as its own account, placed in a
department when the token is; it stops the moment it is switched off,
rotated, deleted, or its organization is switched off or deleted; each
request counts against the token's and the organization's limits.
"""

from __future__ import annotations

import os
import tempfile
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from alembic.script import ScriptDirectory
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update

import fim_one
import fim_one.db.models  # noqa: F401
from fim_one.core import org_permissions as perms
from fim_one.core.agent import ReActAgent
from fim_one.db import create_session, init_db, shutdown_db
from fim_one.db.base import Base
from fim_one.db.models import (
    Agent,
    ApiKey,
    Conversation,
    Organization,
    OrgMembership,
    OrgToken,
    ResourceSubscription,
    User,
)
from fim_one.db.models.organization import OrgUnit, OrgUnitGrant
from fim_one.web import create_app
from fim_one.web.auth import create_access_token
from fim_one.web.org_tokens import (
    RequestLimiter,
    get_limiter,
    hash_org_token,
    org_token_routes_allow,
)
from fim_one.web.services.user_deletion import purge_user_data

from .fake_llm import NO_NATIVE_TOOLS, FakeLLM, json_answer

pytestmark = pytest.mark.timeout(120)

_BASE = "/api/org-tokens"

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture()
async def db_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AsyncIterator[None]:
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{path}")
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path / "uploads"))
    await init_db()
    from fim_one.db import engine as engine_mod

    assert engine_mod._engine is not None
    async with engine_mod._engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield
    finally:
        await shutdown_db()
        os.unlink(path)


@pytest.fixture(autouse=True)
def _fresh_limiter(monkeypatch: pytest.MonkeyPatch) -> None:
    from fim_one.web import org_tokens

    monkeypatch.setattr(org_tokens, "_limiter", RequestLimiter())


@pytest.fixture(scope="module")
def app() -> FastAPI:
    return create_app()


@pytest_asyncio.fixture()
async def client(app: FastAPI, db_env: None) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://api.test") as c:
        yield c


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _user(*, is_admin: bool = False) -> tuple[str, dict[str, str]]:
    uid = str(uuid.uuid4())
    async with create_session() as db:
        db.add(
            User(
                id=uid,
                email=f"{uid[:8]}@example.com",
                username=f"u_{uid[:8]}",
                password_hash="x",
                is_admin=is_admin,
            )
        )
        await db.commit()
    return uid, _bearer(create_access_token(uid, f"{uid[:8]}@example.com"))


async def _org(owner_id: str) -> str:
    org_id = str(uuid.uuid4())
    async with create_session() as db:
        db.add(Organization(id=org_id, name="Org", slug=f"org-{org_id[:6]}", owner_id=owner_id))
        await db.flush()
        db.add(OrgMembership(org_id=org_id, user_id=owner_id, role="owner"))
        await db.commit()
    return org_id


async def _member(org_id: str, user_id: str, role: str = "member") -> None:
    async with create_session() as db:
        db.add(OrgMembership(org_id=org_id, user_id=user_id, role=role))
        await db.commit()


async def _agent(owner_id: str, org_id: str | None, *, shared: bool = True) -> str:
    agent_id = str(uuid.uuid4())
    async with create_session() as db:
        db.add(
            Agent(
                id=agent_id,
                user_id=owner_id,
                name=f"agent-{agent_id[:4]}",
                instructions="AGENT-INSTRUCTIONS",
                visibility="org" if shared else "personal",
                org_id=org_id,
                status="published",
                is_active=True,
                tool_categories=["general"],
            )
        )
        await db.commit()
    return agent_id


async def _unit(org_id: str, name: str, parent: OrgUnit | None = None) -> OrgUnit:
    unit_id = str(uuid.uuid4())
    path = f"{parent.path}{unit_id}/" if parent else f"/{unit_id}/"
    row = OrgUnit(
        id=unit_id,
        org_id=org_id,
        parent_id=parent.id if parent else None,
        name=name,
        unit_type="department",
        path=path,
        depth=(parent.depth + 1) if parent else 1,
    )
    async with create_session() as db:
        db.add(row)
        await db.commit()
    return row


async def _limit_to(org_id: str, agent_id: str, unit: OrgUnit) -> None:
    async with create_session() as db:
        db.add(OrgUnitGrant(org_id=org_id, subject_type="agent", subject_id=agent_id, unit_id=unit.id))
        await db.commit()


class World:
    def __init__(self) -> None:
        self.owner = ""
        self.owner_h: dict[str, str] = {}
        self.admin = ""
        self.admin_h: dict[str, str] = {}
        self.org = ""
        self.agent = ""
        self.other_agent = ""


@pytest_asyncio.fixture()
async def world(client: AsyncClient) -> World:
    w = World()
    w.owner, w.owner_h = await _user()
    w.admin, w.admin_h = await _user(is_admin=True)
    w.org = await _org(w.owner)
    w.agent = await _agent(w.owner, w.org)
    w.other_agent = await _agent(w.owner, w.org)
    return w


async def _create(
    client: AsyncClient, w: World, *, by: dict[str, str] | None = None, **extra: Any
) -> dict[str, Any]:
    body = {"org_id": w.org, "name": "ERP", "agent_ids": [w.agent], **extra}
    resp = await client.post(_BASE, headers=by or w.owner_h, json=body)
    assert resp.status_code == 200, resp.text
    return dict(resp.json()["data"])


async def _account(token_id: str) -> str:
    async with create_session() as db:
        row = await db.get(OrgToken, token_id)
    assert row is not None
    return row.service_user_id


async def _conversation(client: AsyncClient, secret: str, agent_id: str) -> dict[str, Any]:
    resp = await client.post(
        "/api/conversations", headers=_bearer(secret), json={"mode": "react", "agent_id": agent_id}
    )
    assert resp.status_code in (200, 201), resp.text
    return dict(resp.json()["data"])


# ---------------------------------------------------------------------------
# Administration
# ---------------------------------------------------------------------------


class TestAdministration:
    async def test_the_secret_is_shown_once_and_stored_as_a_hash(
        self, client: AsyncClient, world: World
    ) -> None:
        created = await _create(client, world)
        secret = created["secret"]
        assert secret.startswith("fimorg_") and created["key_prefix"] == secret[:13]
        async with create_session() as db:
            row = await db.get(OrgToken, created["id"])
        assert row is not None and row.key_hash == hash_org_token(secret)
        listed = (await client.get(_BASE, headers=world.owner_h, params={"org_id": world.org})).json()
        assert [t["id"] for t in listed["data"]] == [created["id"]]
        assert "secret" not in listed["data"][0]
        assert secret not in str(listed)

    async def test_owners_and_admins_hold_the_point_and_members_do_not(self) -> None:
        assert perms.ORG_TOKENS_MANAGE in perms.BUILTIN_ROLES["owner"]
        assert perms.ORG_TOKENS_MANAGE in perms.BUILTIN_ROLES["admin"]
        assert perms.ORG_TOKENS_MANAGE not in perms.BUILTIN_ROLES["member"]
        assert perms.ORG_TOKENS_MANAGE in perms.ALL_PERMISSIONS

    async def test_a_member_or_another_organization_is_refused(
        self, client: AsyncClient, world: World
    ) -> None:
        member, member_h = await _user()
        await _member(world.org, member)
        resp = await client.post(
            _BASE, headers=member_h, json={"org_id": world.org, "name": "x", "agent_ids": [world.agent]}
        )
        assert resp.status_code == 403
        created = await _create(client, world)
        stranger, stranger_h = await _user()
        await _org(stranger)
        for method, path in (
            ("PATCH", f"{_BASE}/{created['id']}"),
            ("POST", f"{_BASE}/{created['id']}/rotate"),
            ("DELETE", f"{_BASE}/{created['id']}"),
        ):
            resp = await client.request(method, path, headers=stranger_h, json={"is_active": False} if method == "PATCH" else None)
            assert resp.status_code == 404, (method, resp.text)
        # A platform administrator manages any.
        resp = await client.patch(f"{_BASE}/{created['id']}", headers=world.admin_h, json={"name": "ERP 2"})
        assert resp.status_code == 200

    async def test_a_custom_role_with_the_point_manages_tokens(
        self, client: AsyncClient, world: World
    ) -> None:
        from fim_one.db.models.organization import OrgRole

        holder, holder_h = await _user()
        role_id = str(uuid.uuid4())
        async with create_session() as db:
            db.add(OrgRole(id=role_id, org_id=world.org, name="Integrations", permissions=[perms.ORG_TOKENS_MANAGE]))
            await db.flush()
            db.add(OrgMembership(org_id=world.org, user_id=holder, role="member", role_id=role_id))
            await db.commit()
        await _create(client, world, by=holder_h)

    async def test_no_api_key_and_no_token_manages_tokens(
        self, client: AsyncClient, world: World
    ) -> None:
        raw = "fim_" + uuid.uuid4().hex
        async with create_session() as db:
            db.add(
                ApiKey(user_id=world.owner, name="k", key_prefix=raw[:8], key_hash=hash_org_token(raw))
            )
            await db.commit()
        resp = await client.post(
            _BASE, headers=_bearer(raw), json={"org_id": world.org, "name": "x", "agent_ids": [world.agent]}
        )
        assert resp.status_code == 403
        created = await _create(client, world)
        resp = await client.get(_BASE, headers=_bearer(created["secret"]), params={"org_id": world.org})
        assert resp.status_code == 403
        assert resp.json()["error_code"] == "org_token_route_denied"

    async def test_only_shared_agents_of_the_organization_are_named(
        self, client: AsyncClient, world: World
    ) -> None:
        personal = await _agent(world.owner, world.org, shared=False)
        elsewhere_owner, _ = await _user()
        elsewhere = await _agent(elsewhere_owner, await _org(elsewhere_owner))
        for agent in (personal, elsewhere, "missing"):
            resp = await client.post(
                _BASE, headers=world.owner_h, json={"org_id": world.org, "name": "x", "agent_ids": [agent]}
            )
            assert resp.status_code == 422, agent
            assert resp.json()["error_code"] == "org_token_agents_invalid"
        # Nothing half-made is left behind.
        async with create_session() as db:
            assert (await db.execute(select(OrgToken))).scalars().all() == []
            names = (await db.execute(select(User.username))).scalars().all()
        assert not [n for n in names if n and n.startswith("orgtoken_")]

    async def test_a_department_limited_agent_needs_the_tokens_department(
        self, client: AsyncClient, world: World
    ) -> None:
        sales = await _unit(world.org, "Sales")
        east = await _unit(world.org, "East", sales)
        ops = await _unit(world.org, "Ops")
        await _limit_to(world.org, world.agent, sales)
        body = {"org_id": world.org, "name": "x", "agent_ids": [world.agent]}
        assert (await client.post(_BASE, headers=world.owner_h, json=body)).status_code == 422
        assert (
            await client.post(_BASE, headers=world.owner_h, json={**body, "unit_id": ops.id})
        ).status_code == 422
        created = await _create(client, world, unit_id=east.id)
        assert created["unit_name"] == "East"
        # Moving it out of reach is refused; clearing the agent list is not allowed.
        resp = await client.patch(f"{_BASE}/{created['id']}", headers=world.owner_h, json={"unit_id": ops.id})
        assert resp.status_code == 422
        resp = await client.patch(
            f"{_BASE}/{created['id']}", headers=world.owner_h,
            json={"unit_id": ops.id, "agent_ids": [world.other_agent]},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["unit_id"] == ops.id
        async with create_session() as db:
            subs = (
                await db.execute(
                    select(ResourceSubscription.resource_id).where(
                        ResourceSubscription.user_id
                        == select(OrgToken.service_user_id).where(OrgToken.id == created["id"]).scalar_subquery()
                    )
                )
            ).scalars().all()
        assert subs == [world.other_agent]

    async def test_only_a_department_is_a_placement(
        self, client: AsyncClient, world: World
    ) -> None:
        sales = await _unit(world.org, "Sales")
        group = await _unit(world.org, "On call")
        space = await _unit(world.org, "Launch", sales)
        async with create_session() as db:
            await db.execute(update(OrgUnit).where(OrgUnit.id == group.id).values(unit_type="group"))
            await db.execute(
                update(OrgUnit).where(OrgUnit.id == space.id).values(unit_type="workspace")
            )
            await db.commit()
        body = {"org_id": world.org, "name": "x", "agent_ids": [world.agent]}

        for unit in (group, space):
            resp = await client.post(_BASE, headers=world.owner_h, json={**body, "unit_id": unit.id})
            assert resp.status_code == 400, resp.text
            assert resp.json()["error_code"] == "unit_not_a_department"
        created = await _create(client, world, unit_id=sales.id)
        resp = await client.patch(
            f"{_BASE}/{created['id']}", headers=world.owner_h, json={"unit_id": group.id}
        )
        assert resp.status_code == 400 and resp.json()["error_code"] == "unit_not_a_department"
        # Only departments are offered.
        options = (
            await client.get(f"{_BASE}/options", headers=world.owner_h, params={"org_id": world.org})
        ).json()["data"]
        assert [u["name"] for u in options["units"]] == ["Sales"]

    async def test_a_token_already_placed_in_a_group_works_until_its_placement_is_edited(
        self, client: AsyncClient, world: World
    ) -> None:
        sales = await _unit(world.org, "Sales")
        group = await _unit(world.org, "On call")
        created = await _create(client, world)
        account = await _account(created["id"])
        async with create_session() as db:
            await db.execute(update(OrgUnit).where(OrgUnit.id == group.id).values(unit_type="group"))
            await db.execute(
                update(OrgMembership)
                .where(OrgMembership.user_id == account)
                .values(unit_id=group.id)
            )
            await db.commit()

        # It signs in, and an edit that leaves the placement alone goes through.
        assert (await client.get("/api/agents", headers=_bearer(created["secret"]))).status_code == 200
        renamed = await client.patch(
            f"{_BASE}/{created['id']}", headers=world.owner_h, json={"name": "renamed"}
        )
        assert renamed.status_code == 200 and renamed.json()["data"]["unit_id"] == group.id
        # Sending the placement again, unchanged, is refused; a department
        # or none is accepted.
        again = await client.patch(
            f"{_BASE}/{created['id']}", headers=world.owner_h, json={"unit_id": group.id}
        )
        assert again.status_code == 400
        for placement in (sales.id, None):
            fixed = await client.patch(
                f"{_BASE}/{created['id']}", headers=world.owner_h, json={"unit_id": placement}
            )
            assert fixed.status_code == 200 and fixed.json()["data"]["unit_id"] == placement

    async def test_another_organizations_department_is_not_found(
        self, client: AsyncClient, world: World
    ) -> None:
        other_owner, _ = await _user()
        foreign = await _unit(await _org(other_owner), "X")
        resp = await client.post(
            _BASE, headers=world.owner_h,
            json={"org_id": world.org, "name": "x", "agent_ids": [world.agent], "unit_id": foreign.id},
        )
        assert resp.status_code == 404

    async def test_limits_cannot_exceed_the_organizations_ceiling(
        self, client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ORG_TOKEN_ORG_RPM", "100")
        monkeypatch.setenv("ORG_TOKEN_ORG_CONCURRENCY", "4")
        body = {"org_id": world.org, "name": "x", "agent_ids": [world.agent]}
        resp = await client.post(_BASE, headers=world.owner_h, json={**body, "rate_limit_per_minute": 101})
        assert resp.status_code == 422 and resp.json()["error_code"] == "org_token_limit_too_high"
        resp = await client.post(_BASE, headers=world.owner_h, json={**body, "max_concurrent": 5})
        assert resp.status_code == 422
        created = await _create(client, world, rate_limit_per_minute=100, max_concurrent=4)
        assert (created["effective_rate_limit_per_minute"], created["effective_max_concurrent"]) == (100, 4)

    async def test_the_tokens_account_is_not_listed_as_a_member(
        self, client: AsyncClient, world: World
    ) -> None:
        await _create(client, world)
        members = (await client.get(f"/api/orgs/{world.org}/members", headers=world.owner_h)).json()["data"]
        assert [m["user_id"] for m in members] == [world.owner]

    async def test_options_list_agents_departments_limits_and_routes(
        self, client: AsyncClient, world: World
    ) -> None:
        await _unit(world.org, "Sales")
        data = (
            await client.get(f"{_BASE}/options", headers=world.owner_h, params={"org_id": world.org})
        ).json()["data"]
        assert {a["id"] for a in data["agents"]} == {world.agent, world.other_agent}
        assert [u["name"] for u in data["units"]] == ["Sales"]
        assert data["limits"]["default_rate_limit_per_minute"] == 60
        assert {"method": "POST", "path": "/api/react"} in data["routes"]


# ---------------------------------------------------------------------------
# Calling as the organization
# ---------------------------------------------------------------------------


class TestCalling:
    async def test_the_token_sees_only_its_agents(self, client: AsyncClient, world: World) -> None:
        created = await _create(client, world)
        resp = await client.get("/api/agents", headers=_bearer(created["secret"]))
        assert resp.status_code == 200, resp.text
        assert [a["id"] for a in resp.json()["items"]] == [world.agent]

    async def test_conversations_belong_to_the_tokens_account(
        self, client: AsyncClient, world: World
    ) -> None:
        created = await _create(client, world)
        conv = await _conversation(client, created["secret"], world.agent)
        async with create_session() as db:
            row = await db.get(Conversation, conv["id"])
            token = await db.get(OrgToken, created["id"])
        assert row is not None and token is not None and row.user_id == token.service_user_id
        # The organization's owner does not see it as theirs.
        resp = await client.get(f"/api/conversations/{conv['id']}", headers=world.owner_h)
        assert resp.status_code == 404

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("GET", "/api/orgs"),
            ("GET", "/api/org-tokens/options"),
            ("POST", "/api/agents"),
            ("PUT", "/api/agents/x"),
            ("GET", "/api/admin/users"),
            ("POST", "/api/chat/ticket"),
            ("POST", "/api/chat/inject"),
            ("GET", "/api/knowledge-bases"),
            ("GET", "/api/connectors"),
            ("POST", "/api/me/api-keys"),
            ("GET", "/api/auth/me"),
            ("POST", "/api/embed-keys"),
        ],
    )
    async def test_management_routes_refuse_it(
        self, client: AsyncClient, world: World, method: str, path: str
    ) -> None:
        created = await _create(client, world)
        resp = await client.request(method, path, headers=_bearer(created["secret"]))
        assert resp.status_code == 403, resp.text
        assert resp.json()["error_code"] == "org_token_route_denied"

    def test_the_route_list_is_the_chat_surface(self) -> None:
        assert org_token_routes_allow("POST", "/api/react")
        assert org_token_routes_allow("HEAD", "/api/agents")
        assert org_token_routes_allow("GET", "/api/conversations/{conversation_id}/events")
        assert org_token_routes_allow("POST", "/api/chat/stop")
        assert not org_token_routes_allow("POST", "/api/dag")
        # Concrete paths are not templates: only what FastAPI matched counts.
        assert not org_token_routes_allow("GET", "/api/conversations/abc/events")
        assert not org_token_routes_allow("DELETE", "/api/conversations/batch")

    def test_every_listed_route_exists(self, app: FastAPI) -> None:
        from fim_one.web.org_tokens import org_token_routes

        from tests.audit.coverage import all_routes

        declared = {route for route, _endpoint in all_routes(app)}
        assert set(org_token_routes()) <= declared

    async def test_batch_delete_is_not_let_in_by_the_conversation_template(
        self, client: AsyncClient, world: World
    ) -> None:
        created = await _create(client, world)
        conv = await _conversation(client, created["secret"], world.agent)
        resp = await client.request(
            "DELETE", "/api/conversations/batch", headers=_bearer(created["secret"]),
            json={"ids": [conv["id"]]},
        )
        assert resp.status_code == 403, resp.text
        assert resp.json()["error_code"] == "org_token_route_denied"

    async def test_its_own_turns_can_be_seen_stopped_and_resumed(
        self, client: AsyncClient, world: World
    ) -> None:
        created = await _create(client, world)
        h = _bearer(created["secret"])
        conv = await _conversation(client, created["secret"], world.agent)
        resp = await client.get(f"/api/conversations/{conv['id']}/active-turn", headers=h)
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["running"] is False
        resp = await client.post("/api/chat/stop", headers=h, json={"conversation_id": conv["id"]})
        assert resp.status_code == 404 and resp.json()["error_code"] == "no_active_execution"
        # Someone else's conversation is not found.
        other = (
            await client.post("/api/conversations", headers=world.owner_h, json={"mode": "react"})
        ).json()["data"]
        for method, path, body in (
            ("GET", f"/api/conversations/{other['id']}/active-turn", None),
            ("POST", "/api/chat/stop", {"conversation_id": other["id"]}),
            ("POST", "/api/chat/resume", {"conversation_id": other["id"], "cursor": 0}),
        ):
            resp = await client.request(method, path, headers=h, json=body)
            assert resp.status_code == 404, (path, resp.text)

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("POST", "/api/v1/agents/{agent}/invoke"),
            ("POST", "/api/v1/agents/{agent}/invoke/async"),
            ("POST", "/api/v1/agents/{agent}/invoke/stream"),
            ("POST", "/api/v1/workflows/x/invoke"),
            ("GET", "/api/v1/runs/x"),
            ("POST", "/api/v1/runs/x/cancel"),
            ("POST", "/api/mcp"),
            ("GET", "/api/mcp"),
            ("GET", "/api/tasks"),
            ("POST", "/api/tasks/x/stop"),
            ("POST", "/api/oauth2/mcp_server/x/authorize"),
            ("GET", "/api/oauth2/mcp_server/x/status"),
            ("PUT", "/api/knowledge-bases/x/documents/y/access"),
        ],
    )
    async def test_the_newer_call_surfaces_refuse_it(
        self, client: AsyncClient, world: World, method: str, path: str
    ) -> None:
        from fim_one.db.models import SystemSetting

        # With the Workflows module on: off, its routes answer 404 to anyone.
        async with create_session() as db:
            db.add(SystemSetting(key="feature.workflows", value="true"))
            await db.commit()
        created = await _create(client, world)
        resp = await client.request(
            method, path.format(agent=world.agent), headers=_bearer(created["secret"]),
            json={"input": "hi"},
        )
        assert resp.status_code in (401, 403), (path, resp.status_code, resp.text[:300])
        assert resp.status_code != 200

    async def test_no_sse_ticket_for_a_token(self, client: AsyncClient, world: World) -> None:
        created = await _create(client, world)
        resp = await client.post("/api/chat/ticket", headers=_bearer(created["secret"]))
        assert resp.status_code == 403
        assert resp.json()["error_code"] == "org_token_route_denied"

    async def test_optional_authentication_passes_a_429_on(
        self, client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fastapi import HTTPException
        from fastapi.security import HTTPAuthorizationCredentials

        from fim_one.web import auth as auth_mod
        from fim_one.web.exceptions import AppError

        async def _limited(*_a: Any, **_k: Any) -> Any:
            raise AppError("org_token_rate_limited", status_code=429, headers={"Retry-After": "5"})

        monkeypatch.setattr(auth_mod, "_authenticate_org_token_request", _limited)
        monkeypatch.setattr(auth_mod, "enforce_org_token_routes", lambda _r: None)
        creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials="fimorg_x")
        nothing: Any = object()
        with pytest.raises(HTTPException) as caught:
            await auth_mod.get_current_user_optional(nothing, creds, nothing)
        assert caught.value.status_code == 429

        async def _invalid(*_a: Any, **_k: Any) -> Any:
            raise AppError("org_token_invalid", status_code=401)

        monkeypatch.setattr(auth_mod, "_authenticate_org_token_request", _invalid)
        assert await auth_mod.get_current_user_optional(nothing, creds, nothing) is None

    async def test_the_other_chat_endpoints_refuse_it(self, client: AsyncClient, world: World) -> None:
        created = await _create(client, world)
        for path in ("/api/dag", "/api/auto"):
            resp = await client.post(path, headers=_bearer(created["secret"]), json={"q": "hi", "token": created["secret"]})
            assert resp.status_code == 403, (path, resp.text)

    async def test_switching_off_rotating_and_deleting_take_effect_at_once(
        self, client: AsyncClient, world: World
    ) -> None:
        created = await _create(client, world)
        secret = created["secret"]
        assert (await client.get("/api/agents", headers=_bearer(secret))).status_code == 200
        await client.patch(f"{_BASE}/{created['id']}", headers=world.owner_h, json={"is_active": False})
        resp = await client.get("/api/agents", headers=_bearer(secret))
        assert resp.status_code == 401 and resp.json()["error_code"] == "org_token_invalid"
        await client.patch(f"{_BASE}/{created['id']}", headers=world.owner_h, json={"is_active": True})
        assert (await client.get("/api/agents", headers=_bearer(secret))).status_code == 200

        rotated = (await client.post(f"{_BASE}/{created['id']}/rotate", headers=world.owner_h)).json()["data"]
        assert rotated["secret"] != secret and rotated["rotated_at"]
        assert (await client.get("/api/agents", headers=_bearer(secret))).status_code == 401
        assert (await client.get("/api/agents", headers=_bearer(rotated["secret"]))).status_code == 200

        await client.delete(f"{_BASE}/{created['id']}", headers=world.owner_h)
        assert (await client.get("/api/agents", headers=_bearer(rotated["secret"]))).status_code == 401

    async def test_a_switched_off_organization_stops_its_tokens(
        self, client: AsyncClient, world: World
    ) -> None:
        created = await _create(client, world)
        async with create_session() as db:
            org = await db.get(Organization, world.org)
            assert org is not None
            org.is_active = False
            await db.commit()
        assert (await client.get("/api/agents", headers=_bearer(created["secret"]))).status_code == 401

    async def test_a_wrong_or_unknown_secret_says_nothing(
        self, client: AsyncClient, world: World
    ) -> None:
        created = await _create(client, world)
        wrong = created["secret"][:-2] + ("AA" if not created["secret"].endswith("AA") else "BB")
        resp = await client.get("/api/agents", headers=_bearer(wrong))
        assert resp.status_code == 401
        assert wrong not in resp.text and created["secret"] not in resp.text

    async def test_the_token_outlives_its_creator(
        self, client: AsyncClient, world: World
    ) -> None:
        """It stays, signs in and reads; turns need the creator's quota
        (``tests/usage/test_org_token_quota.py``)."""
        creator, creator_h = await _user()
        await _member(world.org, creator, role="admin")
        created = await _create(client, world, by=creator_h)
        async with create_session() as db:
            user = await db.get(User, creator)
            assert user is not None
            user.is_active = False
            await db.commit()
        assert (await client.get("/api/agents", headers=_bearer(created["secret"]))).status_code == 200
        async with create_session() as db:
            purged = await purge_user_data(db, creator)
            await db.commit()
        purged.remove_files()
        assert (await client.get("/api/agents", headers=_bearer(created["secret"]))).status_code == 200
        async with create_session() as db:
            row = await db.get(OrgToken, created["id"])
        assert row is not None and row.created_by is None

    async def test_use_is_counted(self, client: AsyncClient, world: World) -> None:
        created = await _create(client, world)
        for _ in range(3):
            await client.get("/api/agents", headers=_bearer(created["secret"]))
        # Counted in memory; the background loop's write is what stores it.
        from fim_one.web import api_key_usage

        await api_key_usage.flush()
        listed = (await client.get(_BASE, headers=world.owner_h, params={"org_id": world.org})).json()["data"]
        assert listed[0]["total_requests"] == 3 and listed[0]["last_used_at"]


# ---------------------------------------------------------------------------
# Limits
# ---------------------------------------------------------------------------


class TestLimits:
    async def test_over_the_tokens_rate_is_429_with_retry_after(
        self, client: AsyncClient, world: World
    ) -> None:
        created = await _create(client, world, rate_limit_per_minute=2)
        h = _bearer(created["secret"])
        assert (await client.get("/api/agents", headers=h)).status_code == 200
        assert (await client.get("/api/agents", headers=h)).status_code == 200
        resp = await client.get("/api/agents", headers=h)
        assert resp.status_code == 429
        assert resp.json()["error_code"] == "org_token_rate_limited"
        assert 1 <= int(resp.headers["Retry-After"]) <= 60
        # Another token of the organization has its own count.
        other = await _create(client, world, rate_limit_per_minute=2)
        assert (await client.get("/api/agents", headers=_bearer(other["secret"]))).status_code == 200

    async def test_the_organizations_rate_covers_all_its_tokens(
        self, client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ORG_TOKEN_ORG_RPM", "3")
        a = await _create(client, world)
        b = await _create(client, world)
        codes = [
            (await client.get("/api/agents", headers=_bearer(t["secret"]))).status_code
            for t in (a, b, a, b)
        ]
        assert codes == [200, 200, 200, 429]

    async def test_a_refused_route_does_not_count(self, client: AsyncClient, world: World) -> None:
        created = await _create(client, world, rate_limit_per_minute=1)
        h = _bearer(created["secret"])
        for _ in range(3):
            assert (await client.get("/api/orgs", headers=h)).status_code == 403
        assert (await client.get("/api/agents", headers=h)).status_code == 200

    async def test_a_finished_request_frees_its_slot(self, client: AsyncClient, world: World) -> None:
        created = await _create(client, world, max_concurrent=1)
        h = _bearer(created["secret"])
        for _ in range(3):
            assert (await client.get("/api/agents", headers=h)).status_code == 200
        from fim_one.web import org_tokens

        assert org_tokens.get_limiter().active(f"token:{created['id']}") == 0
        assert org_tokens.get_limiter().active(f"org:{world.org}") == 0

    def test_concurrency_is_refused_while_a_slot_is_held(self) -> None:
        now = [100.0]
        limiter = RequestLimiter(clock=lambda: now[0])
        keys = [("token:t", 10, 1), ("org:o", 10, 5)]
        assert limiter.admit(keys) is None
        assert limiter.admit(keys) == ("concurrency", 1)
        # All or nothing: the organization was not counted for the refusal.
        assert limiter.active("org:o") == 1
        limiter.release(["token:t", "org:o"])
        assert limiter.admit(keys) is None

    def test_the_window_slides(self) -> None:
        now = [0.0]
        limiter = RequestLimiter(clock=lambda: now[0])
        keys = [("k", 2, 100)]
        assert limiter.admit(keys) is None
        now[0] = 10.0
        assert limiter.admit(keys) is None
        now[0] = 30.0
        assert limiter.admit(keys) == ("rate", 30)
        now[0] = 60.5
        assert limiter.admit(keys) is None

    def test_the_default_limiter_is_shared(self) -> None:
        assert get_limiter() is get_limiter()


# ---------------------------------------------------------------------------
# The chat turn
# ---------------------------------------------------------------------------


@pytest.fixture()
def llm_calls(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    """Scripted models behind the chat endpoint (as in ``test_embed.py``)."""
    from fim_one.core.planner.checkpoint import DAGCheckpoint
    from fim_one.web.api import chat as chat_mod

    seen: dict[str, Any] = {"loops": [], "llms": []}

    class _Recording(ReActAgent):
        def __init__(self, **kwargs: Any) -> None:
            seen["loops"].append(kwargs)
            super().__init__(**kwargs)

    answer = {
        "type": "final_answer",
        "reasoning": "done",
        "answer": "pong",
        "achieved": True,
        "confidence": 1.0,
    }

    def _fake() -> FakeLLM:
        usage = {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}
        llm = FakeLLM([json_answer(answer, usage=usage)], abilities=NO_NATIVE_TOOLS)
        seen["llms"].append(llm)
        return llm

    async def _llm(_cfg: Any, _db: Any) -> FakeLLM:
        return _fake()

    class _Registry:
        def get_default(self) -> FakeLLM:
            return _fake()

        def get_by_role(self, _role: str) -> FakeLLM:
            return _fake()

    async def _registry(_db: Any) -> _Registry:
        return _Registry()

    async def _no_network(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a chat turn under test reached for a real model")

    monkeypatch.setattr(
        chat_mod,
        "_conversation_sandbox_root",
        lambda cid: tmp_path / "sandbox" / cid if cid else None,
    )
    monkeypatch.setattr(chat_mod, "DAGCheckpoint", lambda: DAGCheckpoint(str(tmp_path / "dag")))
    monkeypatch.setattr(chat_mod, "ReActAgent", _Recording)
    monkeypatch.setattr(chat_mod, "_resolve_llm", _llm)
    monkeypatch.setattr(chat_mod, "_resolve_fast_llm", _llm)
    monkeypatch.setattr(chat_mod, "get_model_registry_with_group", _registry)
    monkeypatch.setattr("fim_one.web.deps.get_model_registry_with_group", _registry)
    monkeypatch.setattr("litellm.acompletion", _no_network)
    monkeypatch.setattr("litellm.aresponses", _no_network)
    return seen


class TestTurn:
    async def test_a_turn_runs_as_the_organization(
        self, client: AsyncClient, world: World, llm_calls: dict[str, Any]
    ) -> None:
        created = await _create(client, world)
        conv = await _conversation(client, created["secret"], world.agent)
        resp = await client.post(
            "/api/react",
            headers=_bearer(created["secret"]),
            json={"q": "status?", "conversation_id": conv["id"], "agent_id": world.agent},
        )
        assert resp.status_code == 200, resp.text
        assert "event: done" in resp.text, resp.text[-1500:]
        (loop,) = llm_calls["loops"]
        assert loop is not None
        from fim_one.web import org_tokens

        # The streamed response gave its slot back.
        assert org_tokens.get_limiter().active(f"token:{created['id']}") == 0


    async def test_the_list_shows_this_months_model_tokens(
        self, client: AsyncClient, world: World
    ) -> None:
        from datetime import UTC, datetime, timedelta

        from fim_one.db.models import UsageLedger

        created = await _create(client, world)
        account = await _account(created["id"])
        now = datetime.now(UTC)
        last_month = now.replace(day=1) - timedelta(days=1)
        async with create_session() as db:
            for at, tokens in ((now, 30), (now, 12), (last_month, 1000)):
                db.add(
                    UsageLedger(
                        user_id=account, org_id=world.org, source_type="conversation",
                        entry="chat", total_tokens=tokens, created_at=at,
                    )
                )
            await db.commit()
        listed = (await client.get(_BASE, headers=world.owner_h, params={"org_id": world.org})).json()
        assert listed["data"][0]["tokens_this_month"] == 42
        # An update and a rotation answer with the same figure as the list.
        updated = await client.patch(
            f"{_BASE}/{created['id']}", headers=world.owner_h, json={"name": "renamed"}
        )
        assert updated.json()["data"]["tokens_this_month"] == 42
        rotated = await client.post(f"{_BASE}/{created['id']}/rotate", headers=world.owner_h)
        assert rotated.json()["data"]["tokens_this_month"] == 42
        assert created["tokens_this_month"] == 0

    async def test_moving_the_token_out_of_an_agents_department_stops_the_agent(
        self, client: AsyncClient, world: World, llm_calls: dict[str, Any]
    ) -> None:
        sales = await _unit(world.org, "Sales")
        ops = await _unit(world.org, "Ops")
        await _limit_to(world.org, world.agent, sales)
        created = await _create(client, world, unit_id=sales.id)
        conv = await _conversation(client, created["secret"], world.agent)
        account = await _account(created["id"])
        async with create_session() as db:
            membership = (
                await db.execute(select(OrgMembership).where(OrgMembership.user_id == account))
            ).scalar_one()
            membership.unit_id = ops.id
            await db.commit()
        resp = await client.post(
            "/api/react",
            headers=_bearer(created["secret"]),
            json={"q": "hi", "conversation_id": conv["id"], "agent_id": world.agent},
        )
        assert resp.status_code == 409, resp.text
        assert llm_calls["loops"] == []

    async def test_the_token_in_the_body_is_accepted_too(
        self, client: AsyncClient, world: World, llm_calls: dict[str, Any]
    ) -> None:
        created = await _create(client, world)
        conv = await _conversation(client, created["secret"], world.agent)
        resp = await client.post(
            "/api/react",
            json={
                "q": "status?",
                "conversation_id": conv["id"],
                "agent_id": world.agent,
                "token": created["secret"],
            },
        )
        assert resp.status_code == 200, resp.text

    async def test_an_agent_not_named_or_no_conversation_is_refused(
        self, client: AsyncClient, world: World, llm_calls: dict[str, Any]
    ) -> None:
        created = await _create(client, world)
        h = _bearer(created["secret"])
        conv = await _conversation(client, created["secret"], world.agent)
        resp = await client.post(
            "/api/react", headers=h,
            json={"q": "hi", "conversation_id": conv["id"], "agent_id": world.other_agent},
        )
        assert resp.status_code == 404
        resp = await client.post("/api/react", headers=h, json={"q": "hi", "agent_id": world.agent})
        assert resp.status_code == 422
        assert llm_calls["loops"] == []

    async def test_an_agent_taken_off_the_organization_stops_running(
        self, client: AsyncClient, world: World, llm_calls: dict[str, Any]
    ) -> None:
        created = await _create(client, world)
        conv = await _conversation(client, created["secret"], world.agent)
        async with create_session() as db:
            agent = await db.get(Agent, world.agent)
            assert agent is not None
            agent.visibility = "personal"
            await db.commit()
        resp = await client.post(
            "/api/react",
            headers=_bearer(created["secret"]),
            json={"q": "hi", "conversation_id": conv["id"], "agent_id": world.agent},
        )
        assert resp.status_code == 409
        assert resp.json()["error_code"] == "agent_unavailable"
        assert llm_calls["loops"] == []

    def test_usage_is_the_tokens_organizations(self) -> None:
        from fim_one.core.assembly.principal import (
            AuthMethod,
            Binding,
            CallContext,
            Principal,
        )
        from fim_one.core.usage.meter import scope_from_context
        from fim_one.web.org_tokens import OrgTokenSession

        session = OrgTokenSession(
            token_id="t",
            org_id="org-of-token",
            service_user_id="u",
            agent_ids=frozenset({"a"}),
            rate_limit_per_minute=None,
            max_concurrent=None,
        )
        principal = Principal(
            user_id="u",
            org_ids=frozenset(),
            is_admin=False,
            auth=AuthMethod.ORG_TOKEN,
            host_grant=session.host_grant(),
        )
        ctx = CallContext(
            principal=principal,
            binding=Binding(kind="agent", id="a", owner_id="o", org_id="org-of-agent"),
            entry="chat",
            agent_id="a",
        )
        scope = scope_from_context(ctx, source_type="conversation", source_id="c", entry="chat")
        assert (scope.user_id, scope.org_id) == ("u", "org-of-token")


class TestKeepRunning:
    async def test_a_token_cannot_keep_a_turn_running_past_its_request(
        self, client: AsyncClient, world: World, llm_calls: dict[str, Any]
    ) -> None:
        """A turn kept running would hold no slot among the token's requests
        at once: three of them would run with a limit of one."""
        from fim_one.web import org_tokens

        created = await _create(client, world, max_concurrent=1)
        h = _bearer(created["secret"])
        for _ in range(3):
            conv = await _conversation(client, created["secret"], world.agent)
            resp = await client.post(
                "/api/react",
                headers=h,
                json={
                    "q": "hi",
                    "conversation_id": conv["id"],
                    "agent_id": world.agent,
                    "keep_running": True,
                },
            )
            assert resp.status_code == 422, resp.text
            assert resp.json()["error_code"] == "org_token_keep_running_unsupported"
        assert llm_calls["loops"] == []
        assert org_tokens.get_limiter().active(f"token:{created['id']}") == 0


# ---------------------------------------------------------------------------
# What a manager may hand a token
# ---------------------------------------------------------------------------


async def _holder(world: World, unit: OrgUnit | None, *, builtin: str | None = None) -> dict[str, str]:
    """A member with ``org_tokens.manage`` and ``embed_keys.manage`` through
    a custom role (or the built-in *builtin* role), placed in *unit*."""
    from fim_one.db.models.organization import OrgRole

    holder, holder_h = await _user()
    role_id = None
    async with create_session() as db:
        if builtin is None:
            role_id = str(uuid.uuid4())
            db.add(
                OrgRole(
                    id=role_id, org_id=world.org, name=f"Integrations {role_id[:4]}",
                    permissions=[perms.ORG_TOKENS_MANAGE, perms.EMBED_KEYS_MANAGE],
                )
            )
            await db.flush()
        db.add(
            OrgMembership(
                org_id=world.org, user_id=holder, role=builtin or "member", role_id=role_id,
                unit_id=unit.id if unit else None,
            )
        )
        await db.commit()
    return holder_h


class TestManagerReach:
    async def test_a_custom_role_hands_out_only_what_its_holder_sees(
        self, client: AsyncClient, world: World
    ) -> None:
        a = await _unit(world.org, "A")
        a1 = await _unit(world.org, "A1", a)
        b = await _unit(world.org, "B")
        hidden = await _agent(world.owner, world.org)
        await _limit_to(world.org, hidden, b)
        h = await _holder(world, a)

        options = (
            await client.get(f"{_BASE}/options", headers=h, params={"org_id": world.org})
        ).json()["data"]
        assert hidden not in [x["id"] for x in options["agents"]]
        assert world.agent in [x["id"] for x in options["agents"]]
        assert [u["name"] for u in options["units"]] == ["A", "A1"]

        body = {"org_id": world.org, "name": "x", "agent_ids": [hidden], "unit_id": b.id}
        resp = await client.post(_BASE, headers=h, json=body)
        assert resp.status_code == 422
        assert resp.json()["error_code"] == "org_token_unit_out_of_reach"
        resp = await client.post(_BASE, headers=h, json={**body, "unit_id": None})
        assert resp.status_code == 422
        assert resp.json()["error_code"] == "org_token_agents_invalid"
        created = await _create(client, world, by=h, unit_id=a1.id)
        resp = await client.patch(f"{_BASE}/{created['id']}", headers=h, json={"unit_id": b.id})
        assert resp.status_code == 422
        resp = await client.patch(
            f"{_BASE}/{created['id']}", headers=h, json={"agent_ids": [hidden]}
        )
        assert resp.status_code == 422

    async def test_a_holder_in_no_department_can_place_a_token_in_none(
        self, client: AsyncClient, world: World
    ) -> None:
        a = await _unit(world.org, "A")
        h = await _holder(world, None)
        options = (
            await client.get(f"{_BASE}/options", headers=h, params={"org_id": world.org})
        ).json()["data"]
        assert options["units"] == []
        resp = await client.post(
            _BASE, headers=h,
            json={"org_id": world.org, "name": "x", "agent_ids": [world.agent], "unit_id": a.id},
        )
        assert resp.status_code == 422
        await _create(client, world, by=h)

    async def test_owner_builtin_admin_and_platform_admin_are_not_limited(
        self, client: AsyncClient, world: World
    ) -> None:
        b = await _unit(world.org, "B")
        hidden = await _agent(world.owner, world.org)
        await _limit_to(world.org, hidden, b)
        admin_h = await _holder(world, None, builtin="admin")
        for h in (world.owner_h, admin_h, world.admin_h):
            await _create(client, world, by=h, agent_ids=[hidden], unit_id=b.id)

    async def test_embed_keys_offer_a_holder_only_what_they_see(
        self, client: AsyncClient, world: World
    ) -> None:
        b = await _unit(world.org, "B")
        hidden = await _agent(world.owner, world.org)
        await _limit_to(world.org, hidden, b)
        h = await _holder(world, None)
        listed = (
            await client.get("/api/embed-keys/agents", headers=h, params={"org_id": world.org})
        ).json()["data"]
        assert hidden not in [a["id"] for a in listed]
        resp = await client.post(
            "/api/embed-keys", headers=h,
            json={
                "org_id": world.org, "name": "k", "agent_ids": [hidden],
                "allowed_origins": ["https://host.example.com"],
            },
        )
        assert resp.status_code == 422
        resp = await client.post(
            "/api/embed-keys", headers=h,
            json={
                "org_id": world.org, "name": "k", "agent_ids": [world.agent],
                "allowed_origins": ["https://host.example.com"],
            },
        )
        assert resp.status_code == 200, resp.text

    async def test_a_token_out_of_the_holders_reach_is_listed_and_nothing_more(
        self, client: AsyncClient, world: World
    ) -> None:
        a = await _unit(world.org, "A")
        b = await _unit(world.org, "B")
        hidden = await _agent(world.owner, world.org)
        await _limit_to(world.org, hidden, b)
        h = await _holder(world, a)
        # Out of reach by its agent, and by its department alone.
        by_agent = await _create(client, world, agent_ids=[hidden], unit_id=b.id)
        by_unit = await _create(client, world, unit_id=b.id)

        listed = (await client.get(_BASE, headers=h, params={"org_id": world.org})).json()
        assert {t["id"] for t in listed["data"]} == {by_agent["id"], by_unit["id"]}
        for token in (by_agent, by_unit):
            url = f"{_BASE}/{token['id']}"
            attempts = [
                await client.post(f"{url}/rotate", headers=h),
                await client.patch(url, headers=h, json={"is_active": False}),
                await client.patch(url, headers=h, json={"is_active": True}),
                await client.patch(url, headers=h, json={"name": "mine now"}),
                await client.patch(url, headers=h, json={"unit_id": a.id}),
                await client.delete(url, headers=h),
            ]
            for resp in attempts:
                assert resp.status_code == 403, resp.text
                assert resp.json()["error_code"] == "org_token_out_of_reach"
                assert "secret" not in resp.text
            # Untouched: the secret it was created with still works.
            resp = await client.get("/api/agents", headers=_bearer(token["secret"]))
            assert resp.status_code == 200, resp.text
        async with create_session() as db:
            row = await db.get(OrgToken, by_agent["id"])
        assert row is not None and row.rotated_at is None and row.name == "ERP"

    async def test_the_list_names_only_the_tokens_within_reach(
        self, client: AsyncClient, world: World
    ) -> None:
        a = await _unit(world.org, "A")
        a1 = await _unit(world.org, "A1", a)
        b = await _unit(world.org, "B")
        hidden = await _agent(world.owner, world.org)
        await _limit_to(world.org, hidden, b)
        h = await _holder(world, a)
        admin_h = await _holder(world, None, builtin="admin")
        by_agent = await _create(client, world, agent_ids=[hidden], unit_id=b.id)
        by_unit = await _create(client, world, unit_id=b.id)
        mine = await _create(client, world, unit_id=a1.id)
        nowhere = await _create(client, world)

        async def listed(headers: dict[str, str]) -> dict[str, dict[str, Any]]:
            data = (await client.get(_BASE, headers=headers, params={"org_id": world.org})).json()
            return {t["id"]: t for t in data["data"]}

        seen = await listed(h)
        for token in (by_agent, by_unit):
            row = seen[token["id"]]
            assert row["out_of_reach"] is True
            assert row["name"] is None and row["unit_name"] is None
            # Prefix and status stay.
            assert row["key_prefix"] == token["key_prefix"] and row["is_active"] is True
            assert "ERP" not in str(row) and '"B"' not in str(row)
        assert seen[mine["id"]]["out_of_reach"] is False
        assert seen[mine["id"]]["name"] == "ERP" and seen[mine["id"]]["unit_name"] == "A1"
        assert seen[nowhere["id"]]["name"] == "ERP" and seen[nowhere["id"]]["unit_name"] is None
        # The owner, an organization administrator and a platform
        # administrator see every name and department.
        for headers in (world.owner_h, admin_h, world.admin_h):
            everything = await listed(headers)
            assert {row["name"] for row in everything.values()} == {"ERP"}
            assert not any(row["out_of_reach"] for row in everything.values())
            assert everything[by_unit["id"]]["unit_name"] == "B"

    async def test_the_embed_key_list_names_only_the_keys_within_reach(
        self, client: AsyncClient, world: World
    ) -> None:
        b = await _unit(world.org, "B")
        h = await _holder(world, None)
        admin_h = await _holder(world, None, builtin="admin")
        body = {"org_id": world.org, "allowed_origins": ["https://host.example.com"]}
        out = (
            await client.post(
                "/api/embed-keys", headers=world.owner_h,
                json={**body, "name": "Back office", "agent_ids": [world.other_agent]},
            )
        ).json()["data"]  # fmt: skip
        # Its agent is limited to a department afterwards (a key can only
        # be bound to an agent open to the whole organization).
        await _limit_to(world.org, world.other_agent, b)
        within = (
            await client.post(
                "/api/embed-keys", headers=world.owner_h,
                json={**body, "name": "Front desk", "agent_ids": [world.agent]},
            )
        ).json()["data"]  # fmt: skip

        async def listed(headers: dict[str, str], **params: str) -> dict[str, dict[str, Any]]:
            data = (await client.get("/api/embed-keys", headers=headers, params=params)).json()
            return {k["id"]: k for k in data["data"]}

        seen = await listed(h, org_id=world.org)
        assert seen[out["id"]]["name"] is None and seen[out["id"]]["out_of_reach"] is True
        assert seen[out["id"]]["key_prefix"] == out["key_prefix"]
        assert seen[out["id"]]["is_active"] is True
        assert "Back office" not in str(seen)
        assert seen[within["id"]]["name"] == "Front desk"
        assert seen[within["id"]]["out_of_reach"] is False
        for headers in (world.owner_h, admin_h, world.admin_h):
            everything = await listed(headers, org_id=world.org)
            assert {k["name"] for k in everything.values()} == {"Back office", "Front desk"}
        # The list of every key is the platform administrators'.
        assert {k["name"] for k in (await listed(world.admin_h)).values()} == {
            "Back office",
            "Front desk",
        }

    async def test_a_holder_manages_a_token_within_reach(
        self, client: AsyncClient, world: World
    ) -> None:
        a = await _unit(world.org, "A")
        a1 = await _unit(world.org, "A1", a)
        h = await _holder(world, a)
        # Made by the owner, in the holder's own sub-department, with an agent they see.
        token = await _create(client, world, unit_id=a1.id)
        url = f"{_BASE}/{token['id']}"
        resp = await client.post(f"{url}/rotate", headers=h)
        assert resp.status_code == 200 and resp.json()["data"]["secret"] != token["secret"]
        assert (await client.patch(url, headers=h, json={"is_active": False})).status_code == 200
        assert (await client.delete(url, headers=h)).status_code == 200

    async def test_a_deleted_agent_does_not_lock_the_holder_out(
        self, client: AsyncClient, world: World
    ) -> None:
        h = await _holder(world, None)
        gone = await _agent(world.owner, world.org)
        token = await _create(client, world, by=h, agent_ids=[world.agent, gone])
        async with create_session() as db:
            agent = await db.get(Agent, gone)
            await db.delete(agent)
            await db.commit()
        assert (await client.delete(f"{_BASE}/{token['id']}", headers=h)).status_code == 200

    async def test_unlimited_managers_still_manage_every_token(
        self, client: AsyncClient, world: World
    ) -> None:
        b = await _unit(world.org, "B")
        hidden = await _agent(world.owner, world.org)
        await _limit_to(world.org, hidden, b)
        admin_h = await _holder(world, None, builtin="admin")
        for h in (world.owner_h, admin_h, world.admin_h):
            token = await _create(client, world, agent_ids=[hidden], unit_id=b.id)
            resp = await client.post(f"{_BASE}/{token['id']}/rotate", headers=h)
            assert resp.status_code == 200, resp.text

    async def test_an_embed_key_out_of_the_holders_reach_cannot_be_changed(
        self, client: AsyncClient, world: World
    ) -> None:
        b = await _unit(world.org, "B")
        h = await _holder(world, None)
        body = {
            "org_id": world.org, "name": "k", "agent_ids": [world.agent],
            "allowed_origins": ["https://host.example.com"],
        }
        key = (await client.post("/api/embed-keys", headers=world.owner_h, json=body)).json()["data"]
        url = f"/api/embed-keys/{key['id']}"
        # Within reach while the agent is open to the whole organization.
        assert (await client.patch(url, headers=h, json={"name": "k2"})).status_code == 200
        # The agent is limited to a department afterwards: the key is no longer theirs.
        await _limit_to(world.org, world.agent, b)
        attempts = [
            await client.patch(url, headers=h, json={"is_active": False}),
            await client.patch(url, headers=h, json={"allowed_origins": ["https://evil.example.com"]}),
            await client.delete(url, headers=h),
        ]
        for resp in attempts:
            assert resp.status_code == 403, resp.text
            assert resp.json()["error_code"] == "embed_key_out_of_reach"
        resp = await client.patch(url, headers=world.owner_h, json={"is_active": False})
        assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# The token's account
# ---------------------------------------------------------------------------


class TestTheTokensAccount:
    async def test_platform_admins_cannot_turn_it_into_a_person(
        self, client: AsyncClient, world: World
    ) -> None:
        created = await _create(client, world)
        account = await _account(created["id"])
        for method, path, body in (
            ("POST", f"/api/admin/users/{account}/reset-password", {"new_password": "longenough1"}),
            ("PATCH", f"/api/admin/users/{account}/admin", {"is_admin": True}),
            ("PATCH", f"/api/admin/users/{account}", {"email": "someone@example.com"}),
        ):
            resp = await client.request(method, path, headers=world.admin_h, json=body)
            assert resp.status_code == 409, (path, resp.text)
            assert resp.json()["error_code"] == "org_token_account_locked"
        async with create_session() as db:
            user = await db.get(User, account)
        assert user is not None and user.password_hash is None and not user.is_admin

    async def test_it_is_marked_in_the_admin_user_list(
        self, client: AsyncClient, world: World
    ) -> None:
        created = await _create(client, world)
        account = await _account(created["id"])
        resp = await client.get("/api/admin/users", headers=world.admin_h, params={"size": 100})
        assert resp.status_code == 200, resp.text
        flags = {u["id"]: u["is_org_token_account"] for u in resp.json()["items"]}
        assert flags[account] is True and flags[world.owner] is False

    async def test_its_role_membership_and_department_cannot_be_changed_as_a_member(
        self, client: AsyncClient, world: World
    ) -> None:
        unit = await _unit(world.org, "A")
        group = await _unit(world.org, "Reviewers")
        async with create_session() as db:
            row = await db.get(OrgUnit, group.id)
            assert row is not None
            row.unit_type = "group"
            await db.commit()
        created = await _create(client, world)
        account = await _account(created["id"])
        for method, path, body in (
            ("PATCH", f"/api/orgs/{world.org}/members/{account}", {"role": "admin"}),
            ("DELETE", f"/api/orgs/{world.org}/members/{account}", None),
            ("PUT", f"/api/orgs/{world.org}/members/{account}/unit", {"unit_id": unit.id}),
            ("PUT", f"/api/orgs/{world.org}/units/{group.id}/members/{account}", None),
            ("DELETE", f"/api/orgs/{world.org}/units/{group.id}/members/{account}", None),
        ):
            resp = await client.request(method, path, headers=world.owner_h, json=body)
            assert resp.status_code == 409, (path, resp.text)
            assert resp.json()["error_code"] == "org_token_account_locked"


# ---------------------------------------------------------------------------
# Deletion
# ---------------------------------------------------------------------------


class TestDeletion:
    async def test_deleting_a_token_deletes_its_account_and_conversations(
        self, client: AsyncClient, world: World
    ) -> None:
        created = await _create(client, world)
        conv = await _conversation(client, created["secret"], world.agent)
        account = await _account(created["id"])
        assert (await client.delete(f"{_BASE}/{created['id']}", headers=world.owner_h)).status_code == 200
        async with create_session() as db:
            assert await db.get(User, account) is None
            assert await db.get(Conversation, conv["id"]) is None
            assert await db.get(OrgToken, created["id"]) is None

    async def test_deleting_the_organization_deletes_its_tokens_and_accounts(
        self, client: AsyncClient, world: World
    ) -> None:
        created = await _create(client, world)
        account = await _account(created["id"])
        resp = await client.delete(f"/api/orgs/{world.org}", headers=world.owner_h)
        assert resp.status_code == 200, resp.text
        async with create_session() as db:
            assert await db.get(OrgToken, created["id"]) is None
            assert await db.get(User, account) is None
        assert (await client.get("/api/agents", headers=_bearer(created["secret"]))).status_code == 401

    async def test_a_platform_admin_deleting_the_organization_does_the_same(
        self, client: AsyncClient, world: World
    ) -> None:
        created = await _create(client, world)
        resp = await client.delete(f"/api/admin/organizations/{world.org}", headers=world.admin_h)
        assert resp.status_code == 200, resp.text
        async with create_session() as db:
            assert (await db.execute(select(OrgToken))).scalars().all() == []
            names = (await db.execute(select(User.username))).scalars().all()
        assert not [n for n in names if n and n.startswith("orgtoken_")]
        assert created["id"]

    async def test_deleting_the_tokens_account_deletes_the_token(
        self, client: AsyncClient, world: World
    ) -> None:
        created = await _create(client, world)
        account = await _account(created["id"])
        async with create_session() as db:
            purged = await purge_user_data(db, account)
            await db.commit()
        purged.remove_files()
        async with create_session() as db:
            assert await db.get(OrgToken, created["id"]) is None


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------


def test_the_migration_chains_on_the_single_line() -> None:
    script = ScriptDirectory(str(Path(fim_one.__file__).parent / "migrations"))
    (head,) = script.get_heads()
    revision = script.get_revision("t11g4a1b2c3d")
    assert revision is not None and revision.down_revision == "m4p1u2b3l4s5"
    assert "t11g4a1b2c3d" in {r.revision for r in script.iterate_revisions(head, "base")}


_PG = os.environ.get("FIM_TEST_PG_URL")


def _db_params() -> list[Any]:
    return [
        pytest.param("sqlite", id="sqlite"),
        pytest.param(
            "postgresql",
            id="postgresql",
            marks=pytest.mark.skipif(not _PG, reason="FIM_TEST_PG_URL not set"),
        ),
    ]


@pytest.fixture(params=_db_params())
def database_url(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Any:
    import sqlalchemy as sa
    from sqlalchemy import make_url, text

    if request.param == "sqlite":
        url = f"sqlite:///{tmp_path / 'fim.db'}"
        monkeypatch.setenv("DATABASE_URL", url)
        yield url
        return
    assert _PG is not None
    base = make_url(_PG).set(drivername="postgresql+psycopg2")
    schema = f"t11g4_{uuid.uuid4().hex[:12]}"
    admin = sa.create_engine(base)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    rendered = base.update_query_dict({"options": f"-csearch_path={schema}"}).render_as_string(
        hide_password=False
    )
    monkeypatch.setenv("DATABASE_URL", rendered)
    try:
        yield rendered
    finally:
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def _alembic(direction: str, revision: str) -> None:
    from alembic import command
    from alembic.config import Config

    config = Config()
    config.set_main_option("script_location", str(Path(fim_one.__file__).parent / "migrations"))
    getattr(command, direction)(config, revision)


def _has_table(url: str) -> bool:
    import sqlalchemy as sa

    engine = sa.create_engine(url)
    try:
        return "org_tokens" in set(sa.inspect(engine).get_table_names())
    finally:
        engine.dispose()


def test_the_migration_runs_up_again_down_and_up(database_url: str) -> None:
    _alembic("upgrade", "head")
    assert _has_table(database_url)
    _alembic("upgrade", "head")
    _alembic("downgrade", "m4p1u2b3l4s5")
    assert not _has_table(database_url)
    _alembic("upgrade", "head")
    assert _has_table(database_url)


def test_the_model_and_the_migration_agree() -> None:
    table = Base.metadata.tables["org_tokens"]
    assert {(fk.parent.name, fk.target_fullname, fk.ondelete) for fk in table.foreign_keys} == {
        ("org_id", "organizations.id", "CASCADE"),
        ("service_user_id", "users.id", "CASCADE"),
        ("created_by", "users.id", "SET NULL"),
    }
