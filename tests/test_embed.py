"""The embedded chat: embed keys, embed tokens, and what a token can reach.

A host system's backend exchanges its embed key secret and a user's stable
id for a short-lived embed token. The token works only for the embedded
chat's routes and the ReAct endpoint, only with the key's agents, only on
the account's own conversations; it stops working when the key is switched
off or deleted. Accounts for host users are created only when a platform
administrator allowed it, never matched by address, and under the same
host id but another key are another person.

The migration ``t08e1a2b3c4d`` runs up, down and up on SQLite and (with
``FIM_TEST_PG_URL``) on PostgreSQL.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import tempfile
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import pytest
import pytest_asyncio
import sqlalchemy as sa
from alembic.script import ScriptDirectory
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

import fim_one
import fim_one.db.models  # noqa: F401
from fim_one.core.agent import ReActAgent
from fim_one.core.agent.context.host_page import METADATA_KEY
from fim_one.db import create_session, init_db, shutdown_db
from fim_one.db.base import Base
from fim_one.db.models import (
    Agent,
    ApiKey,
    AuditLog,
    Connector,
    ConnectorAction,
    Conversation,
    EmbedGrant,
    EmbedKey,
    ExternalIdentity,
    IdentityProvider,
    Message,
    Organization,
    OrgMembership,
    ResourceSubscription,
    UsageLedger,
    User,
)
from fim_one.web import create_app
from fim_one.web.auth import create_access_token
from fim_one.web.services.user_deletion import purge_user_data

from .fake_llm import NO_NATIVE_TOOLS, FakeLLM, json_answer

pytestmark = pytest.mark.timeout(120)

HOST = "https://host.example.com"
REF = "HT-2026-0042"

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


async def _agent(
    owner_id: str,
    org_id: str | None,
    *,
    shared: bool = True,
    connector_ids: list[str] | None = None,
    tool_categories: list[str] | None = None,
) -> str:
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
                connector_ids=connector_ids,
                tool_categories=tool_categories or ["general"],
            )
        )
        await db.commit()
    return agent_id


async def _connector(owner_id: str) -> tuple[str, str, str]:
    """An API connector with two actions: ``(connector id, ping id, wipe id)``."""
    conn_id, ping_id, wipe_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    async with create_session() as db:
        db.add(
            Connector(
                id=conn_id,
                user_id=owner_id,
                name="crm",
                type="api",
                base_url="https://crm.example.test",
                auth_type="none",
                status="published",
                is_active=True,
            )
        )
        db.add(ConnectorAction(id=ping_id, connector_id=conn_id, name="ping", method="GET", path="/p"))
        db.add(ConnectorAction(id=wipe_id, connector_id=conn_id, name="wipe", method="POST", path="/w"))
        await db.commit()
    return conn_id, ping_id, wipe_id


class World:
    """An organization with an administrator, a platform admin and agents."""

    def __init__(self) -> None:
        self.owner = ""
        self.owner_h: dict[str, str] = {}
        self.admin = ""
        self.admin_h: dict[str, str] = {}
        self.org = ""
        self.agent = ""
        self.other_agent = ""
        self.connector = ""
        self.ping = ""
        self.wipe = ""


@pytest_asyncio.fixture()
async def world(client: AsyncClient) -> World:
    w = World()
    w.owner, w.owner_h = await _user()
    w.admin, w.admin_h = await _user(is_admin=True)
    w.org = await _org(w.owner)
    w.connector, w.ping, w.wipe = await _connector(w.owner)
    w.agent = await _agent(w.owner, w.org, connector_ids=[w.connector])
    w.other_agent = await _agent(w.owner, w.org)
    return w


async def _key(
    client: AsyncClient,
    w: World,
    *,
    signup: bool = True,
    agents: list[str] | None = None,
    origins: list[str] | None = None,
) -> dict[str, Any]:
    resp = await client.post(
        "/api/embed-keys",
        headers=w.owner_h,
        json={
            "org_id": w.org,
            "name": "Contracts",
            "agent_ids": agents or [w.agent],
            "allowed_origins": origins or [HOST],
        },
    )
    assert resp.status_code == 200, resp.text
    key = resp.json()["data"]
    if signup:
        resp = await client.patch(
            f"/api/embed-keys/{key['id']}", headers=w.admin_h,
            json={"allow_signup": True, "config_fingerprint": key["config_fingerprint"]},
        )
        assert resp.status_code == 200, resp.text
    return dict(key)


async def _token(
    client: AsyncClient, secret: str, host_user: str = "alice", **extra: Any
) -> dict[str, Any]:
    resp = await client.post(
        "/api/embed/token", headers=_bearer(secret), json={"user_id": host_user, **extra}
    )
    assert resp.status_code == 200, resp.text
    return dict(resp.json())


async def _embed_user(token_resp: dict[str, Any]) -> str:
    async with create_session() as db:
        grant_key = token_resp["embed_key_id"]
        rows = (
            await db.execute(select(EmbedGrant.user_id).where(EmbedGrant.embed_key_id == grant_key))
        ).scalars().all()
    return str(rows[-1])


# ---------------------------------------------------------------------------
# Administration
# ---------------------------------------------------------------------------


class TestEmbedKeyAdministration:
    async def test_the_secret_is_shown_once_and_stored_as_a_hash(
        self, client: AsyncClient, world: World
    ) -> None:
        key = await _key(client, world, signup=False)
        assert key["secret"].startswith("femb_")
        assert key["allow_signup"] is False
        listed = (await client.get(f"/api/embed-keys?org_id={world.org}", headers=world.owner_h)).json()["data"]
        assert [k["id"] for k in listed] == [key["id"]]
        assert "secret" not in listed[0]
        async with create_session() as db:
            row = await db.get(EmbedKey, key["id"])
            assert row is not None
            assert row.key_hash == hashlib.sha256(key["secret"].encode()).hexdigest()
            assert key["secret"] not in json.dumps([row.key_prefix, row.key_hash])
            logged = (
                await db.execute(select(AuditLog).where(AuditLog.target_id == key["id"]))
            ).scalars().all()
        assert [a.action for a in logged] == ["embed_key.create"]
        assert key["secret"] not in json.dumps([a.changes for a in logged])

    async def test_only_a_platform_admin_allows_new_accounts(
        self, client: AsyncClient, world: World
    ) -> None:
        resp = await client.post(
            "/api/embed-keys",
            headers=world.owner_h,
            json={
                "org_id": world.org,
                "name": "k",
                "agent_ids": [world.agent],
                "allowed_origins": [HOST],
                "allow_signup": True,
            },
        )
        assert resp.status_code == 403
        key = await _key(client, world, signup=False)
        resp = await client.patch(
            f"/api/embed-keys/{key['id']}", headers=world.owner_h, json={"allow_signup": True}
        )
        assert resp.status_code == 403
        await client.patch(
            f"/api/embed-keys/{key['id']}", headers=world.admin_h,
            json={"allow_signup": True, "config_fingerprint": key["config_fingerprint"]},
        )
        # Switching it off is anyone's who manages the key.
        resp = await client.patch(
            f"/api/embed-keys/{key['id']}", headers=world.owner_h, json={"allow_signup": False}
        )
        assert resp.status_code == 200 and resp.json()["data"]["allow_signup"] is False

    async def test_only_agents_shared_in_the_organization_can_be_bound(
        self, client: AsyncClient, world: World
    ) -> None:
        personal = await _agent(world.owner, world.org, shared=False)
        stranger, _ = await _user()
        foreign = await _agent(stranger, await _org(stranger))
        for agent in (personal, foreign, "missing"):
            resp = await client.post(
                "/api/embed-keys",
                headers=world.owner_h,
                json={"org_id": world.org, "name": "k", "agent_ids": [agent], "allowed_origins": [HOST]},
            )
            assert resp.status_code == 422, agent
            assert resp.json()["error_code"] == "embed_key_agents_invalid"
        bindable = (
            await client.get(f"/api/embed-keys/agents?org_id={world.org}", headers=world.owner_h)
        ).json()["data"]
        assert {a["id"] for a in bindable} == {world.agent, world.other_agent}

    @pytest.mark.parametrize(
        "origin",
        ["*", "https://*.example.com", "ftp://host", "https://host/path", "https://u:p@host", "host.com", ""],
    )
    async def test_an_origin_is_scheme_host_and_port_only(
        self, client: AsyncClient, world: World, origin: str
    ) -> None:
        resp = await client.post(
            "/api/embed-keys",
            headers=world.owner_h,
            json={"org_id": world.org, "name": "k", "agent_ids": [world.agent], "allowed_origins": [origin]},
        )
        assert resp.status_code == 422, origin

    async def test_origins_are_normalized(self, client: AsyncClient, world: World) -> None:
        key = await _key(
            client, world, origins=["HTTPS://Host.Example.com:443/", "http://localhost:5173"]
        )
        assert key["allowed_origins"] == [HOST, "http://localhost:5173"]

    async def test_changing_agents_or_origins_withdraws_the_approval(
        self, client: AsyncClient, world: World
    ) -> None:
        key = await _key(client, world)
        resp = await client.patch(
            f"/api/embed-keys/{key['id']}", headers=world.owner_h,
            json={"allowed_origins": [HOST, "https://new.example.com"]},
        )
        assert resp.status_code == 200 and resp.json()["data"]["allow_signup"] is False
        async with create_session() as db:
            row = (
                await db.execute(
                    select(AuditLog)
                    .where(AuditLog.action == "embed_key.update", AuditLog.actor_id == world.owner)
                )
            ).scalars().all()[-1]
        assert row.changes["allow_signup"] == {"from": True, "to": False}
        # The name alone does not.
        fresh = await _key(client, world)
        resp = await client.patch(f"/api/embed-keys/{fresh['id']}", headers=world.owner_h, json={"name": "x"})
        assert resp.json()["data"]["allow_signup"] is True

    async def test_an_approval_names_the_configuration_it_approves(
        self, client: AsyncClient, world: World
    ) -> None:
        key = await _key(client, world, signup=False)
        stale = key["config_fingerprint"]
        for body in ({"allow_signup": True}, {"allow_signup": True, "config_fingerprint": "0" * 64}):
            resp = await client.patch(f"/api/embed-keys/{key['id']}", headers=world.admin_h, json=body)
            assert resp.status_code == 409, body
        await client.patch(
            f"/api/embed-keys/{key['id']}", headers=world.owner_h, json={"agent_ids": [world.agent, world.other_agent]}
        )
        resp = await client.patch(
            f"/api/embed-keys/{key['id']}", headers=world.admin_h,
            json={"allow_signup": True, "config_fingerprint": stale},
        )
        assert resp.status_code == 409
        assert resp.json()["error_code"] == "embed_key_config_changed"

    async def test_another_organizations_admin_cannot_touch_the_key(
        self, client: AsyncClient, world: World
    ) -> None:
        key = await _key(client, world)
        other, other_h = await _user()
        await _org(other)
        assert (await client.get(f"/api/embed-keys?org_id={world.org}", headers=other_h)).status_code == 403
        assert (await client.get("/api/embed-keys", headers=other_h)).status_code == 403
        resp = await client.patch(f"/api/embed-keys/{key['id']}", headers=other_h, json={"is_active": False})
        assert resp.status_code == 404
        assert (await client.delete(f"/api/embed-keys/{key['id']}", headers=other_h)).status_code == 404
        resp = await client.post(
            "/api/embed-keys",
            headers=other_h,
            json={"org_id": world.org, "name": "k", "agent_ids": [world.agent], "allowed_origins": [HOST]},
        )
        assert resp.status_code == 403
        # A plain member of the organization cannot either.
        member, member_h = await _user()
        await _member(world.org, member)
        assert (await client.get(f"/api/embed-keys?org_id={world.org}", headers=member_h)).status_code == 403
        resp = await client.patch(f"/api/embed-keys/{key['id']}", headers=member_h, json={"is_active": False})
        assert resp.status_code == 404

    @pytest.mark.parametrize("scopes", [None, "admin", "chat", "chat,agents,kb,connectors,admin"])
    async def test_no_api_key_manages_embed_keys(
        self, client: AsyncClient, world: World, scopes: str | None
    ) -> None:
        raw = "fim_" + secrets.token_hex(16)
        async with create_session() as db:
            db.add(
                ApiKey(
                    user_id=world.admin,
                    name="k",
                    key_prefix=raw[:8],
                    key_hash=hashlib.sha256(raw.encode()).hexdigest(),
                    scopes=scopes,
                )
            )
            await db.commit()
        assert (await client.get("/api/embed-keys", headers=_bearer(raw))).status_code == 403
        resp = await client.post(
            "/api/embed-keys",
            headers=_bearer(raw),
            json={"org_id": world.org, "name": "k", "agent_ids": [world.agent], "allowed_origins": [HOST]},
        )
        assert resp.status_code == 403
        # Nor reaches the embedded chat's routes.
        assert (await client.get("/api/embed/session", headers=_bearer(raw))).status_code == 403

    async def test_the_key_provider_is_not_offered_for_sign_in_or_listed_as_a_provider(
        self, client: AsyncClient, world: World
    ) -> None:
        await _key(client, world)
        slug = (await client.get(f"/api/embed-keys?org_id={world.org}", headers=world.owner_h)).json()
        assert slug
        async with create_session() as db:
            org = await db.get(Organization, world.org)
            assert org is not None
            org_slug = org.slug
        offered = (await client.get(f"/api/auth/sso/providers?org={org_slug}")).json()["providers"]
        assert offered == []
        listed = (await client.get("/api/identity-providers", headers=world.admin_h)).json()["data"]
        assert listed == []

    async def test_deleting_a_key_ends_its_tokens_and_links(
        self, client: AsyncClient, world: World
    ) -> None:
        key = await _key(client, world)
        token = (await _token(client, key["secret"]))["token"]
        assert (await client.get("/api/embed/session", headers=_bearer(token))).status_code == 200
        resp = await client.delete(f"/api/embed-keys/{key['id']}", headers=world.owner_h)
        assert resp.status_code == 200
        assert (await client.get("/api/embed/session", headers=_bearer(token))).status_code == 401
        assert (
            await client.post("/api/embed/token", headers=_bearer(key["secret"]), json={"user_id": "alice"})
        ).status_code == 401
        async with create_session() as db:
            assert (await db.execute(select(func_count(EmbedGrant)))).scalar_one() == 0
            assert (await db.execute(select(func_count(ExternalIdentity)))).scalar_one() == 0
            assert (await db.execute(select(func_count(IdentityProvider)))).scalar_one() == 0


def func_count(model: Any) -> Any:
    return sa.func.count().select().select_from(model).scalar_subquery()


# ---------------------------------------------------------------------------
# Exchanging a host user for a token
# ---------------------------------------------------------------------------


class TestTokenExchange:
    async def test_only_a_valid_switched_on_key_issues_tokens(
        self, client: AsyncClient, world: World
    ) -> None:
        key = await _key(client, world)
        for headers in ({}, _bearer("femb_nope"), _bearer("x"), {"Authorization": key["secret"]}):
            resp = await client.post("/api/embed/token", headers=headers, json={"user_id": "a"})
            assert resp.status_code == 401, headers
        await client.patch(f"/api/embed-keys/{key['id']}", headers=world.owner_h, json={"is_active": False})
        resp = await client.post("/api/embed/token", headers=_bearer(key["secret"]), json={"user_id": "a"})
        assert resp.status_code == 401
        assert resp.json()["error_code"] == "embed_key_invalid"

    async def test_switching_the_key_off_ends_tokens_already_issued(
        self, client: AsyncClient, world: World
    ) -> None:
        key = await _key(client, world)
        token = (await _token(client, key["secret"]))["token"]
        await client.patch(f"/api/embed-keys/{key['id']}", headers=world.owner_h, json={"is_active": False})
        resp = await client.get("/api/embed/session", headers=_bearer(token))
        assert resp.status_code == 401
        await client.patch(f"/api/embed-keys/{key['id']}", headers=world.owner_h, json={"is_active": True})
        assert (await client.get("/api/embed/session", headers=_bearer(token))).status_code == 200

    async def test_a_stranger_is_refused_while_new_accounts_are_not_allowed(
        self, client: AsyncClient, world: World
    ) -> None:
        key = await _key(client, world, signup=False)
        resp = await client.post("/api/embed/token", headers=_bearer(key["secret"]), json={"user_id": "bob"})
        assert resp.status_code == 403
        assert resp.json()["error_code"] == "embed_signup_disabled"
        async with create_session() as db:
            assert (await db.execute(select(func_count(User)))).scalar_one() == 2

    async def test_a_new_host_user_gets_a_member_account_without_a_password(
        self, client: AsyncClient, world: World
    ) -> None:
        key = await _key(client, world)
        issued = await _token(client, key["secret"], "alice", display_name="Alice")
        assert issued["expires_in"] == 900
        uid = await _embed_user(issued)
        again = await _token(client, key["secret"], "alice")
        assert await _embed_user(again) == uid
        async with create_session() as db:
            user = await db.get(User, uid)
            assert user is not None
            assert user.password_hash is None
            assert user.email.endswith("@embed.invalid") and not user.email_verified
            assert user.display_name == "Alice" and not user.is_admin
            role = (
                await db.execute(
                    select(OrgMembership.role).where(
                        OrgMembership.user_id == uid, OrgMembership.org_id == world.org
                    )
                )
            ).scalar_one()
            assert role == "member"
            subs = (
                await db.execute(
                    select(ResourceSubscription.resource_id).where(ResourceSubscription.user_id == uid)
                )
            ).scalars().all()
            assert list(subs) == [world.agent]
            signup = (
                await db.execute(select(AuditLog).where(AuditLog.action == "auth.embed_signup"))
            ).scalar_one()
            assert signup.credential_ref == key["id"] and signup.auth_method == "embed"
            assert signup.org_id == world.org
        # The account cannot sign in on the site.
        resp = await client.post(
            "/api/auth/login", json={"email": user.email, "password": "anything"}
        )
        assert resp.status_code in (400, 401, 403, 422)

    @pytest.mark.parametrize(
        "name",
        ["\u5c71\u7530\u3000\u592a\u90ce", "Ana\u00a0Lima", "a\U0001f468\u200d\U0001f469", "Ann Lee"],
    )
    async def test_ordinary_display_names_are_accepted(
        self, client: AsyncClient, world: World, name: str
    ) -> None:
        key = await _key(client, world)
        resp = await client.post(
            "/api/embed/token", headers=_bearer(key["secret"]), json={"user_id": "u-1", "display_name": name}
        )
        assert resp.status_code == 200, resp.text

    @pytest.mark.parametrize(
        "body",
        [
            {"user_id": "ali\x00ce"},
            {"user_id": "ali\nce"},
            {"user_id": "alice", "display_name": "A\x1b[31m"},
            {"user_id": "alice", "display_name": "evil\u202egnp.exe"},
        ],
    )
    async def test_control_characters_in_the_host_user_are_refused(
        self, client: AsyncClient, world: World, body: dict[str, Any]
    ) -> None:
        key = await _key(client, world)
        resp = await client.post("/api/embed/token", headers=_bearer(key["secret"]), json=body)
        assert resp.status_code == 422

    async def test_a_paid_only_instance_does_not_create_accounts(
        self, client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fim_one.web.api import embed as embed_api

        async def _paid_only(_db: Any) -> str:
            return "paid_only"

        key = await _key(client, world)
        await _token(client, key["secret"], "existing")
        monkeypatch.setattr(embed_api, "get_access_model", _paid_only)
        resp = await client.post("/api/embed/token", headers=_bearer(key["secret"]), json={"user_id": "new"})
        assert resp.status_code == 403
        assert resp.json()["error_code"] == "embed_signup_paid_only"
        # An account that exists already still gets its token.
        await _token(client, key["secret"], "existing")

    async def test_accounts_per_organization_are_capped_across_keys(
        self, client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fim_one.web.api import embed as embed_api

        monkeypatch.setattr(embed_api, "EMBED_ACCOUNTS_PER_ORG", 2)
        first, second = await _key(client, world), await _key(client, world)
        await _token(client, first["secret"], "a")
        await _token(client, second["secret"], "b")
        resp = await client.post("/api/embed/token", headers=_bearer(second["secret"]), json={"user_id": "c"})
        assert resp.status_code == 429
        await _token(client, first["secret"], "a")
        async with create_session() as db:
            limited = (
                await db.execute(select(AuditLog).where(AuditLog.action == "auth.embed_signup_limited"))
            ).scalars().all()
        assert len(limited) == 1 and "organization" in (limited[0].detail or "")

    async def test_the_same_host_id_under_two_keys_is_two_people(
        self, client: AsyncClient, world: World
    ) -> None:
        first = await _key(client, world)
        second = await _key(client, world)
        a = await _embed_user(await _token(client, first["secret"], "alice"))
        b = await _embed_user(await _token(client, second["secret"], "alice"))
        assert a != b

    async def test_an_existing_account_is_never_matched_by_address(
        self, client: AsyncClient, world: World
    ) -> None:
        key = await _key(client, world)
        async with create_session() as db:
            owner = await db.get(User, world.owner)
            assert owner is not None
            owner_email = owner.email
        issued = await _token(client, key["secret"], owner_email, display_name=owner_email)
        assert await _embed_user(issued) != world.owner
        resp = await client.post(
            "/api/embed/token",
            headers=_bearer(key["secret"]),
            json={"user_id": "x", "email": owner_email},
        )
        assert resp.status_code == 422

    async def test_new_accounts_per_key_are_capped_per_hour(
        self, client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fim_one.web.api import embed as embed_api

        monkeypatch.setattr(embed_api, "SIGNUPS_PER_KEY_HOUR", 2)
        key = await _key(client, world)
        await _token(client, key["secret"], "u1")
        await _token(client, key["secret"], "u2")
        resp = await client.post("/api/embed/token", headers=_bearer(key["secret"]), json={"user_id": "u3"})
        assert resp.status_code == 429
        # Those already linked carry on.
        await _token(client, key["secret"], "u1")
        async with create_session() as db:
            limited = (
                await db.execute(select(AuditLog).where(AuditLog.action == "auth.embed_signup_limited"))
            ).scalars().all()
        assert len(limited) == 1 and limited[0].target_id == key["id"]

    async def test_a_disabled_account_or_ended_sessions_stop_the_token(
        self, client: AsyncClient, world: World
    ) -> None:
        key = await _key(client, world)
        issued = await _token(client, key["secret"])
        uid = await _embed_user(issued)
        async with create_session() as db:
            user = await db.get(User, uid)
            assert user is not None
            user.tokens_invalidated_at = datetime.now(UTC) + timedelta(seconds=1)
            await db.commit()
        assert (await client.get("/api/embed/session", headers=_bearer(issued["token"]))).status_code == 401
        async with create_session() as db:
            user = await db.get(User, uid)
            assert user is not None
            user.tokens_invalidated_at = None
            user.is_active = False
            await db.commit()
        assert (await client.get("/api/embed/session", headers=_bearer(issued["token"]))).status_code == 403
        resp = await client.post("/api/embed/token", headers=_bearer(key["secret"]), json={"user_id": "alice"})
        assert resp.status_code == 403

    async def test_an_expired_grant_is_refused(self, client: AsyncClient, world: World) -> None:
        key = await _key(client, world)
        issued = await _token(client, key["secret"])
        async with create_session() as db:
            for grant in (await db.execute(select(EmbedGrant))).scalars():
                grant.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await db.commit()
        # The JWT itself still has its own expiry; the grant decides first.
        assert (await client.get("/api/embed/session", headers=_bearer(issued["token"]))).status_code == 401

    async def test_a_token_cannot_be_forged_for_another_key_or_user(
        self, client: AsyncClient, world: World
    ) -> None:
        import jwt

        from fim_one.web.auth import ALGORITHM, SECRET_KEY

        key = await _key(client, world)
        issued = await _token(client, key["secret"])
        claims = jwt.decode(issued["token"], SECRET_KEY, algorithms=[ALGORITHM])
        for change in ({"sub": world.owner}, {"ek": "other"}, {"gid": "other"}):
            forged = jwt.encode({**claims, **change}, SECRET_KEY, algorithm=ALGORITHM)
            resp = await client.get("/api/embed/session", headers=_bearer(forged))
            assert resp.status_code == 401, change
        # An embed token is not an access token anywhere a session is decoded.
        resp = await client.post("/api/auth/refresh", json={"refresh_token": issued["token"]})
        assert resp.status_code == 401


# ---------------------------------------------------------------------------
# What an embed token reaches
# ---------------------------------------------------------------------------


class TestTokenConfinement:
    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("GET", "/api/conversations"),
            ("POST", "/api/conversations"),
            ("GET", "/api/agents"),
            ("GET", "/api/auth/me"),
            ("POST", "/api/chat/ticket"),
            ("GET", "/api/knowledge-bases"),
            ("GET", "/api/connectors"),
            ("GET", "/api/embed-keys"),
            ("POST", "/api/me/api-keys"),
            ("GET", "/api/admin/users"),
            ("GET", "/api/files"),
        ],
    )
    async def test_routes_outside_the_embedded_chat_refuse_it(
        self, client: AsyncClient, world: World, method: str, path: str
    ) -> None:
        key = await _key(client, world)
        token = (await _token(client, key["secret"]))["token"]
        resp = await client.request(method, path, headers=_bearer(token), json={})
        assert resp.status_code in (401, 403, 404, 405), (path, resp.status_code, resp.text)
        assert resp.status_code != 200

    async def test_the_other_chat_endpoints_refuse_it(self, client: AsyncClient, world: World) -> None:
        key = await _key(client, world)
        token = (await _token(client, key["secret"]))["token"]
        for endpoint in ("/api/dag", "/api/auto"):
            resp = await client.post(endpoint, json={"q": "hi", "agent_id": world.agent, "token": token})
            assert resp.status_code == 401, endpoint

    async def test_a_session_token_does_not_reach_the_embedded_routes(
        self, client: AsyncClient, world: World
    ) -> None:
        resp = await client.get("/api/embed/session", headers=world.owner_h)
        assert resp.status_code == 403
        assert resp.json()["error_code"] == "embed_token_required"


# ---------------------------------------------------------------------------
# Conversations and the business reference
# ---------------------------------------------------------------------------


async def _new(client: AsyncClient, token: str, agent_id: str, ref: str | None) -> dict[str, Any]:
    resp = await client.post(
        "/api/embed/conversations",
        headers=_bearer(token),
        json={"agent_id": agent_id, "business_ref": ref},
    )
    assert resp.status_code == 200, resp.text
    return dict(resp.json()["data"])


async def _say(conversation_id: str, role: str, text: str, at: datetime) -> None:
    async with create_session() as db:
        db.add(
            Message(
                conversation_id=conversation_id,
                role=role,
                content=text,
                message_type="text",
                created_at=at,
            )
        )
        await db.commit()


class TestEmbeddedConversations:
    async def test_session_lists_only_the_keys_usable_agents(
        self, client: AsyncClient, world: World
    ) -> None:
        key = await _key(client, world)
        token = (await _token(client, key["secret"]))["token"]
        data = (await client.get("/api/embed/session", headers=_bearer(token))).json()["data"]
        assert [a["id"] for a in data["agents"]] == [world.agent]
        assert data["permissions_declared"] is False

    async def test_only_the_keys_agents_start_conversations(
        self, client: AsyncClient, world: World
    ) -> None:
        key = await _key(client, world)
        token = (await _token(client, key["secret"]))["token"]
        resp = await client.post(
            "/api/embed/conversations", headers=_bearer(token), json={"agent_id": world.other_agent}
        )
        assert resp.status_code == 404
        # Even when the account happens to be subscribed to it.
        uid = await _embed_user({"embed_key_id": key["id"]})
        async with create_session() as db:
            db.add(
                ResourceSubscription(
                    user_id=uid, resource_type="agent", resource_id=world.other_agent, org_id=world.org
                )
            )
            await db.commit()
        resp = await client.post(
            "/api/embed/conversations", headers=_bearer(token), json={"agent_id": world.other_agent}
        )
        assert resp.status_code == 404

    async def test_filter_resume_new_and_clear_by_business_reference(
        self, client: AsyncClient, world: World
    ) -> None:
        key = await _key(client, world)
        token = (await _token(client, key["secret"]))["token"]
        h = _bearer(token)
        now = datetime.now(UTC)
        older = await _new(client, token, world.agent, REF)
        newer = await _new(client, token, world.agent, REF)
        other = await _new(client, token, world.agent, "HT-OTHER")
        loose = await _new(client, token, world.agent, None)
        # The older one was talked in last: it is the one to resume.
        await _say(newer["id"], "user", "x", now - timedelta(hours=2))
        await _say(older["id"], "user", "y", now - timedelta(minutes=1))

        listed = (await client.get("/api/embed/conversations", headers=h, params={"business_ref": REF})).json()
        assert [c["id"] for c in listed["items"]] == [older["id"], newer["id"]]
        latest = (
            await client.get("/api/embed/conversations/latest", headers=h, params={"business_ref": REF})
        ).json()["data"]
        assert latest["id"] == older["id"]
        assert (
            await client.get(
                "/api/embed/conversations/latest", headers=h, params={"business_ref": "NONE-1"}
            )
        ).json()["data"] is None
        # A new conversation started under the reference carries it.
        fresh = await _new(client, token, world.agent, f"  {REF} ")
        assert fresh["business_ref"] == REF
        # Cleared: every conversation of this entry.
        everything = (await client.get("/api/embed/conversations", headers=h)).json()
        assert {c["id"] for c in everything["items"]} == {
            older["id"], newer["id"], other["id"], loose["id"], fresh["id"]
        }

    async def test_another_users_and_other_agents_conversations_are_out_of_reach(
        self, client: AsyncClient, world: World
    ) -> None:
        key = await _key(client, world)
        alice = (await _token(client, key["secret"], "alice"))["token"]
        bob = (await _token(client, key["secret"], "bob"))["token"]
        alices = await _new(client, alice, world.agent, REF)
        assert (
            await client.get(f"/api/embed/conversations/{alices['id']}", headers=_bearer(bob))
        ).status_code == 404
        assert (await client.get("/api/embed/conversations", headers=_bearer(bob))).json()["items"] == []
        # The owner's own site conversation is not reachable with any embed token.
        site = str(uuid.uuid4())
        async with create_session() as db:
            db.add(Conversation(id=site, user_id=world.owner, mode="react", agent_id=world.agent))
            await db.commit()
        assert (
            await client.get(f"/api/embed/conversations/{site}", headers=_bearer(alice))
        ).status_code == 404
        # The account's conversation with an agent not on the key is not either.
        alice_id = (
            await client.get("/api/embed/session", headers=_bearer(alice))
        ).status_code
        assert alice_id == 200
        async with create_session() as db:
            uid = (
                await db.execute(select(Conversation.user_id).where(Conversation.id == alices["id"]))
            ).scalar_one()
            stray = Conversation(user_id=uid, mode="react", agent_id=world.other_agent, business_ref=REF)
            db.add(stray)
            await db.commit()
            stray_id = stray.id
        assert (
            await client.get(f"/api/embed/conversations/{stray_id}", headers=_bearer(alice))
        ).status_code == 404
        listed = (
            await client.get("/api/embed/conversations", headers=_bearer(alice), params={"business_ref": REF})
        ).json()
        assert [c["id"] for c in listed["items"]] == [alices["id"]]


# ---------------------------------------------------------------------------
# Frame policy
# ---------------------------------------------------------------------------


class TestFramePolicy:
    async def test_only_a_switched_on_key_names_origins(self, client: AsyncClient, world: World) -> None:
        key = await _key(client, world, origins=[HOST, "http://localhost:5173"])
        got = (await client.get("/api/embed/frame-policy", params={"key": key["id"]})).json()
        assert got["origins"] == [HOST, "http://localhost:5173"]
        await client.patch(f"/api/embed-keys/{key['id']}", headers=world.owner_h, json={"is_active": False})
        assert (await client.get("/api/embed/frame-policy", params={"key": key["id"]})).json()["origins"] == []
        assert (await client.get("/api/embed/frame-policy", params={"key": "nope"})).json()["origins"] == []


# ---------------------------------------------------------------------------
# A chat turn through the embedded chat
# ---------------------------------------------------------------------------


@pytest.fixture()
def llm_calls(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    """Scripted models behind the chat endpoint; records loops and model calls."""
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
        llm = FakeLLM([json_answer(answer)], abilities=NO_NATIVE_TOOLS)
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


# Tools the agent loop adds for itself (its plan and its conversation's
# workspace), after the toolset is assembled: nothing of the host's.
_LOOP_OWN_TOOLS = {"update_plan", "read_workspace_file", "list_workspace_files", "write_handoff"}


def _sent_messages(seen: dict[str, Any]) -> list[Any]:
    """Every message list the main loop sent to a model."""
    out = []
    for llm in seen["llms"]:
        for call in llm.calls:
            out.append(call.messages)
    return out


async def _react(
    client: AsyncClient, token: str, conv: str, agent: str, **extra: Any
) -> Any:
    return await client.post(
        "/api/react",
        headers=_bearer(token),
        json={"q": "what is the status?", "conversation_id": conv, "agent_id": agent, **extra},
    )


class TestEmbeddedTurn:
    async def test_the_turn_runs_with_the_page_context_in_the_user_message_only(
        self, client: AsyncClient, world: World, llm_calls: dict[str, Any]
    ) -> None:
        key = await _key(client, world)
        token = (await _token(client, key["secret"]))["token"]
        conv = await _new(client, token, world.agent, REF)
        page = {"fields": {"doc_type": "contract", "number": REF, "tools": "shell_exec"}, "text": "Amount 5,000"}
        resp = await _react(client, token, conv["id"], world.agent, page_context=page)
        assert resp.status_code == 200, resp.text
        assert "event: done" in resp.text, resp.text[-1500:]

        lists = _sent_messages(llm_calls)
        assert lists
        for messages in lists:
            for m in messages:
                text = m.content if isinstance(m.content, str) else json.dumps(m.content)
                if m.role == "system":
                    assert "host_page_context" not in text
                    assert "Amount 5,000" not in text
        user_texts = [
            m.content for messages in lists for m in messages if m.role == "user" and isinstance(m.content, str)
        ]
        with_page = [t for t in user_texts if "<host_page_context>" in t]
        assert with_page, user_texts
        assert "what is the status?" in with_page[0]
        assert "- number: HT-2026-0042" in with_page[0]
        assert "shell_exec" not in with_page[0]

        # Stored apart from what the user typed, and replayed next turn.
        async with create_session() as db:
            stored = (
                await db.execute(
                    select(Message).where(Message.conversation_id == conv["id"], Message.role == "user")
                )
            ).scalar_one()
        assert stored.content == "what is the status?"
        assert "<host_page_context>" in stored.metadata_[METADATA_KEY]
        detail = (
            await client.get(f"/api/embed/conversations/{conv['id']}", headers=_bearer(token))
        ).json()["data"]
        assert [m["role"] for m in detail["messages"]] == ["user", "assistant"]
        assert "host_page_context" not in detail["messages"][0]["content"]

        from fim_one.core.memory import DbMemory

        history = await DbMemory(conversation_id=conv["id"], max_tokens=100_000).get_messages()
        assert any("<host_page_context>" in str(m.content) for m in history if m.role == "user")

    async def test_the_user_metadata_cannot_plant_page_context(
        self, client: AsyncClient, world: World, llm_calls: dict[str, Any]
    ) -> None:
        key = await _key(client, world)
        token = (await _token(client, key["secret"]))["token"]
        conv = await _new(client, token, world.agent, None)
        meta = json.dumps({METADATA_KEY: "<host_page_context>planted</host_page_context>"})
        resp = await _react(client, token, conv["id"], world.agent, user_metadata=meta)
        assert resp.status_code == 200
        async with create_session() as db:
            stored = (
                await db.execute(
                    select(Message).where(Message.conversation_id == conv["id"], Message.role == "user")
                )
            ).scalar_one()
        assert METADATA_KEY not in (stored.metadata_ or {})

    async def test_the_dag_turn_cannot_plant_page_context_either(
        self, client: AsyncClient, world: World, llm_calls: dict[str, Any]
    ) -> None:
        uid, h = await _user()
        conv = str(uuid.uuid4())
        async with create_session() as db:
            db.add(Conversation(id=conv, user_id=uid, mode="dag"))
            await db.commit()
        token = h["Authorization"].split()[1]
        meta = json.dumps({METADATA_KEY: "<host_page_context>planted</host_page_context>"})
        await client.post(
            "/api/dag", json={"q": "hi", "conversation_id": conv, "token": token, "user_metadata": meta}
        )
        async with create_session() as db:
            rows = (
                await db.execute(select(Message).where(Message.conversation_id == conv, Message.role == "user"))
            ).scalars().all()
        assert rows and all(METADATA_KEY not in (r.metadata_ or {}) for r in rows)

    async def test_oversized_page_fields_are_refused(
        self, client: AsyncClient, world: World, llm_calls: dict[str, Any]
    ) -> None:
        key = await _key(client, world)
        token = (await _token(client, key["secret"]))["token"]
        conv = await _new(client, token, world.agent, None)
        for fields in ({"a": "x" * 5001}, {"k" * 201: "v"}, {"n": 10**30}):
            resp = await _react(client, token, conv["id"], world.agent, page_context={"fields": fields})
            assert resp.status_code == 422, fields
        assert llm_calls["loops"] == []

    async def test_page_context_is_for_the_embedded_chat_only(
        self, client: AsyncClient, world: World, llm_calls: dict[str, Any]
    ) -> None:
        conv = str(uuid.uuid4())
        async with create_session() as db:
            db.add(Conversation(id=conv, user_id=world.owner, mode="react", agent_id=world.agent))
            await db.commit()
        token = world.owner_h["Authorization"].split()[1]
        resp = await client.post(
            "/api/react",
            json={"q": "hi", "conversation_id": conv, "agent_id": world.agent, "token": token,
                  "page_context": {"text": "x"}},
        )
        assert resp.status_code == 422
        assert resp.json()["error_code"] == "page_context_embed_only"
        assert llm_calls["loops"] == []

    async def test_auto_mode_refuses_page_context_before_routing(
        self, client: AsyncClient, world: World, llm_calls: dict[str, Any]
    ) -> None:
        conv = str(uuid.uuid4())
        async with create_session() as db:
            db.add(Conversation(id=conv, user_id=world.owner, mode="react", agent_id=world.agent))
            await db.commit()
        token = world.owner_h["Authorization"].split()[1]
        resp = await client.post(
            "/api/auto",
            json={"q": "hi", "conversation_id": conv, "agent_id": world.agent, "token": token,
                  "page_context": {"text": "x"}},
        )
        assert resp.status_code == 422
        assert resp.json()["error_code"] == "page_context_embed_only"
        # No classification call, no loop.
        assert llm_calls["loops"] == []
        assert all(not llm.calls for llm in llm_calls["llms"])

    async def test_page_context_goes_through_the_sensitive_word_check(
        self, client: AsyncClient, world: World, llm_calls: dict[str, Any]
    ) -> None:
        from fim_one.db.models.sensitive_word import SensitiveWord

        async with create_session() as db:
            db.add(SensitiveWord(word="forbiddenword", is_active=True))
            await db.commit()
        key = await _key(client, world)
        token = (await _token(client, key["secret"]))["token"]
        conv = await _new(client, token, world.agent, None)
        for page in ({"text": "please forbiddenword"}, {"fields": {"note": "forbiddenword"}}):
            resp = await _react(client, token, conv["id"], world.agent, page_context=page)
            assert resp.status_code == 400, page
            assert resp.json()["error_code"] == "sensitive_word_blocked"
        assert llm_calls["loops"] == []

    async def test_an_embedded_turn_cannot_keep_running_past_its_connection(
        self, client: AsyncClient, world: World, llm_calls: dict[str, Any]
    ) -> None:
        key = await _key(client, world)
        token = (await _token(client, key["secret"]))["token"]
        conv = await _new(client, token, world.agent, None)
        resp = await _react(client, token, conv["id"], world.agent, keep_running=True)
        assert resp.status_code == 422, resp.text
        assert resp.json()["error_code"] == "embed_keep_running_unsupported"
        assert llm_calls["loops"] == []
        async with create_session() as db:
            from fim_one.db.models import ChatTurnRun

            recorded = (
                await db.execute(
                    select(ChatTurnRun.id).where(ChatTurnRun.conversation_id == conv["id"])
                )
            ).all()
        assert recorded == []
        # Without it the turn runs as before.
        resp = await _react(client, token, conv["id"], world.agent)
        assert resp.status_code == 200, resp.text

    async def test_an_agent_republished_to_another_organization_leaves_the_key(
        self, client: AsyncClient, world: World, llm_calls: dict[str, Any]
    ) -> None:
        key = await _key(client, world)
        token = (await _token(client, key["secret"]))["token"]
        conv = await _new(client, token, world.agent, None)
        other_owner, _ = await _user()
        other_org = await _org(other_owner)
        async with create_session() as db:
            agent = await db.get(Agent, world.agent)
            assert agent is not None
            agent.org_id = other_org
            await db.commit()
        data = (await client.get("/api/embed/session", headers=_bearer(token))).json()["data"]
        assert data["agents"] == []
        assert (await _react(client, token, conv["id"], world.agent)).status_code in (404, 409)
        assert llm_calls["loops"] == []

    async def test_an_unbound_agent_or_no_agent_or_another_agents_conversation_is_refused(
        self, client: AsyncClient, world: World, llm_calls: dict[str, Any]
    ) -> None:
        key = await _key(client, world)
        token = (await _token(client, key["secret"]))["token"]
        conv = await _new(client, token, world.agent, None)
        assert (await _react(client, token, conv["id"], world.other_agent)).status_code == 404
        resp = await client.post(
            "/api/react", headers=_bearer(token), json={"q": "hi", "conversation_id": conv["id"]}
        )
        assert resp.status_code == 404
        resp = await client.post(
            "/api/react", headers=_bearer(token), json={"q": "hi", "agent_id": world.agent}
        )
        assert resp.status_code == 422
        # Somebody else's conversation, even with the right agent.
        site = str(uuid.uuid4())
        async with create_session() as db:
            db.add(Conversation(id=site, user_id=world.owner, mode="react", agent_id=world.agent))
            await db.commit()
        assert (await _react(client, token, site, world.agent)).status_code == 404
        assert llm_calls["loops"] == []

    async def test_declared_permissions_only_narrow(
        self, client: AsyncClient, world: World, llm_calls: dict[str, Any]
    ) -> None:
        key = await _key(client, world)
        declared = {
            "tools": [
                f"connector:{world.connector}:ping",
                "calculator",
                # Not among the agent's tools: still not there.
                "shell_exec",
                "call_agent",
            ]
        }
        token = (await _token(client, key["secret"], permissions=declared))["token"]
        conv = await _new(client, token, world.agent, None)
        resp = await _react(client, token, conv["id"], world.agent)
        assert resp.status_code == 200, resp.text
        (loop,) = llm_calls["loops"]
        tools = {t.name: t for t in loop["tools"].list_tools()}
        assert "connector" in tools
        assert "shell_exec" not in tools and "call_agent" not in tools
        assert "web_search" not in tools
        assert set(tools) - _LOOP_OWN_TOOLS <= {"connector", "calculator"}
        description = tools["connector"].description
        assert "ping" in description and "wipe" not in description

    async def test_no_declaration_keeps_the_agents_tools(
        self, client: AsyncClient, world: World, llm_calls: dict[str, Any]
    ) -> None:
        key = await _key(client, world)
        token = (await _token(client, key["secret"]))["token"]
        conv = await _new(client, token, world.agent, None)
        assert (await _react(client, token, conv["id"], world.agent)).status_code == 200
        (loop,) = llm_calls["loops"]
        tools = {t.name: t for t in loop["tools"].list_tools()}
        assert "connector" in tools and "wipe" in tools["connector"].description
        # The embedded chat cannot answer a question card.
        assert "ask_user_question" not in tools

    async def test_an_empty_declaration_leaves_no_tool(
        self, client: AsyncClient, world: World, llm_calls: dict[str, Any]
    ) -> None:
        key = await _key(client, world)
        token = (await _token(client, key["secret"], permissions={"tools": []}))["token"]
        conv = await _new(client, token, world.agent, None)
        assert (await _react(client, token, conv["id"], world.agent)).status_code == 200
        (loop,) = llm_calls["loops"]
        assert {t.name for t in loop["tools"].list_tools()} - _LOOP_OWN_TOOLS == set()

    def test_usage_is_the_keys_organizations(self) -> None:
        from fim_one.core.assembly.principal import (
            AuthMethod,
            Binding,
            CallContext,
            HostGrant,
            Principal,
        )
        from fim_one.core.usage.meter import scope_from_context

        grant = HostGrant(embed_key_id="k", org_id="org-of-key", agent_ids=frozenset({"a"}))
        principal = Principal(
            user_id="u", org_ids=frozenset(), is_admin=False, auth=AuthMethod.EMBED, host_grant=grant
        )
        ctx = CallContext(
            principal=principal,
            binding=Binding(kind="agent", id="a", owner_id="o", org_id="org-of-agent"),
            entry="chat",
            agent_id="a",
        )
        scope = scope_from_context(ctx, source_type="conversation", source_id="c", entry="chat")
        assert (scope.user_id, scope.org_id) == ("u", "org-of-key")


class TestDatabaseConnectorsUnderADeclaration:
    async def test_an_action_level_declaration_gives_only_those_operations(
        self, client: AsyncClient, world: World
    ) -> None:
        from sqlalchemy.orm import selectinload

        from fim_one.core.assembly.principal import AuthMethod, CallContext, HostGrant, Principal
        from fim_one.core.assembly.toolset import database_tools

        db_id = str(uuid.uuid4())
        async with create_session() as db:
            db.add(
                Connector(
                    id=db_id,
                    user_id=world.owner,
                    name="ledger",
                    type="database",
                    db_config={"driver": "sqlite", "database": ":memory:"},
                    status="published",
                    is_active=True,
                )
            )
            await db.commit()

        def ctx(tools: set[str] | None) -> CallContext:
            grant = HostGrant(
                embed_key_id="k", org_id=world.org, agent_ids=frozenset({world.agent}),
                tools=frozenset(tools) if tools is not None else None,
            )
            principal = Principal(
                user_id=world.owner, org_ids=frozenset(), is_admin=False,
                auth=AuthMethod.EMBED, host_grant=grant,
            )
            return CallContext(principal=principal, binding=None, entry="chat")

        async def names(tools: set[str] | None, mode: Literal["progressive", "legacy"]) -> list[str]:
            from fim_one.db.models.database_schema import DatabaseSchema

            async with create_session() as db:
                conn = (
                    await db.execute(
                        select(Connector)
                        .options(selectinload(Connector.database_schemas).selectinload(DatabaseSchema.columns))
                        .where(Connector.id == db_id)
                    )
                ).scalar_one()
                built = await database_tools(db, ctx(tools), [conn], mode=mode)
            return sorted(t.name for t in built)

        modes: tuple[Literal["progressive", "legacy"], ...] = ("progressive", "legacy")
        for mode in modes:
            listed = await names({f"connector:{db_id}:list_tables"}, mode)
            assert len(listed) == 1 and "list_tables" in listed[0], (mode, listed)
            assert not any("query" in n for n in listed)
            assert await names({"web_search"}, mode) == []
        assert len(await names({f"connector:{db_id}"}, "legacy")) == 3
        assert len(await names(None, "progressive")) == 1


# ---------------------------------------------------------------------------
# Account deletion
# ---------------------------------------------------------------------------


class TestDeletion:
    async def test_deleting_the_account_leaves_no_embed_rows(
        self, client: AsyncClient, world: World
    ) -> None:
        key = await _key(client, world)
        token = (await _token(client, key["secret"]))["token"]
        await _new(client, token, world.agent, REF)
        uid = await _embed_user({"embed_key_id": key["id"]})
        async with create_session() as db:
            purged = await purge_user_data(db, uid)
            await db.commit()
        purged.remove_files()
        async with create_session() as db:
            for model, column in (
                (EmbedGrant, EmbedGrant.user_id),
                (ExternalIdentity, ExternalIdentity.user_id),
                (Conversation, Conversation.user_id),
                (ResourceSubscription, ResourceSubscription.user_id),
                (OrgMembership, OrgMembership.user_id),
            ):
                left = (await db.execute(select(model).where(column == uid))).scalars().all()
                assert left == [], model
        assert (await client.get("/api/embed/session", headers=_bearer(token))).status_code == 401
        # The host's user comes back as a new account.
        again = await _token(client, key["secret"])
        assert await _embed_user(again) != uid

    async def test_deleting_the_keys_creator_keeps_the_key(
        self, client: AsyncClient, world: World
    ) -> None:
        creator, creator_h = await _user()
        await _member(world.org, creator, role="admin")
        resp = await client.post(
            "/api/embed-keys",
            headers=creator_h,
            json={"org_id": world.org, "name": "k", "agent_ids": [world.agent], "allowed_origins": [HOST]},
        )
        key_id = resp.json()["data"]["id"]
        async with create_session() as db:
            purged = await purge_user_data(db, creator)
            await db.commit()
        purged.remove_files()
        async with create_session() as db:
            row = await db.get(EmbedKey, key_id)
            assert row is not None and row.created_by is None


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------


def test_the_migration_chains_on_the_single_line() -> None:
    script = ScriptDirectory(str(Path(fim_one.__file__).parent / "migrations"))
    (head,) = script.get_heads()
    revision = script.get_revision("t08e1a2b3c4d")
    assert revision is not None and revision.down_revision == "t04m5a1b2c3d"
    assert "t08e1a2b3c4d" in {r.revision for r in script.iterate_revisions(head, "base")}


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
    from sqlalchemy import make_url, text

    if request.param == "sqlite":
        url = f"sqlite:///{tmp_path / 'fim.db'}"
        monkeypatch.setenv("DATABASE_URL", url)
        yield url
        return
    assert _PG is not None
    base = make_url(_PG).set(drivername="postgresql+psycopg2")
    schema = f"t08_{uuid.uuid4().hex[:12]}"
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


def _tables(url: str) -> set[str]:
    engine = sa.create_engine(url)
    try:
        return set(sa.inspect(engine).get_table_names()) & {"embed_keys", "embed_grants"}
    finally:
        engine.dispose()


def test_the_migration_runs_up_again_down_and_up(database_url: str) -> None:
    _alembic("upgrade", "head")
    assert _tables(database_url) == {"embed_keys", "embed_grants"}
    _alembic("upgrade", "head")
    _alembic("downgrade", "t04m5a1b2c3d")
    assert _tables(database_url) == set()
    _alembic("upgrade", "head")
    assert _tables(database_url) == {"embed_keys", "embed_grants"}


def test_the_model_and_the_migration_agree() -> None:
    keys = Base.metadata.tables["embed_keys"]
    grants = Base.metadata.tables["embed_grants"]
    assert {fk.target_fullname for fk in keys.foreign_keys} == {
        "organizations.id",
        "identity_providers.id",
        "users.id",
    }
    assert {fk.target_fullname: fk.ondelete for fk in grants.foreign_keys} == {
        "embed_keys.id": "CASCADE",
        "users.id": "CASCADE",
    }


class TestTheOrganizationLock:
    async def test_a_lock_in_use_is_never_replaced(self) -> None:
        import gc

        from fim_one.web.api import embed as embed_api

        held = embed_api._org_lock("org-a")
        async with held:
            for i in range(20_000):
                embed_api._org_lock(f"org-{i}")
            gc.collect()
            assert embed_api._org_lock("org-a") is held
        del held
        gc.collect()
        # Nobody holds or waits on it any more: it is gone.
        assert "org-a" not in embed_api._ORG_LOCKS
