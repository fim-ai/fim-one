"""Authorizing a connector or an MCP server with OAuth 2, per user.

Through the API handlers against a SQLite file and the in-memory provider of
``oauth2_fake_provider``: discovery and registration, the callback bound to
the user who started it, tokens encrypted at rest and never returned,
refresh when due, revocation, and what the credential resolver sends.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import fim_one.db.models  # noqa: F401
from fim_one.core.assembly.credentials import CredentialSource, resolve_credentials
from fim_one.core.assembly.errors import OAUTH_AUTHORIZATION_REQUIRED, AssemblyRefusal
from fim_one.core.assembly.principal import provisional_principal
from fim_one.db import engine as db_engine
from fim_one.db.base import Base
from fim_one.db.models.audit_log import AuditLog
from fim_one.db.models.connector import Connector
from fim_one.db.models.mcp_server import MCPServer
from fim_one.db.models.oauth_token import OAuthToken
from fim_one.db.models.user import User
from fim_one.web.api import connectors as connectors_api
from fim_one.web.api import mcp_servers as mcp_api
from fim_one.web.api import oauth2 as api
from fim_one.web.exceptions import AppError
from fim_one.web.schemas.connector import ConnectorCreate, ConnectorUpdate
from fim_one.web.schemas.mcp_server import MCPServerCreate, MCPServerUpdate

from .oauth2_fake_provider import ISSUER, MCP_URL, REDIRECT, FakeProvider, install

pytestmark = pytest.mark.timeout(60)

OWNER = "u-owner"
OTHER = "u-other"


def _as(user_id: str) -> Any:
    return SimpleNamespace(id=user_id, username=user_id, is_admin=False, email=f"{user_id}@x.io")


@pytest.fixture()
async def session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[AsyncSession]:
    monkeypatch.setenv("FRONTEND_URL", "http://localhost:3000")
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'oauth.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_engine, "_engine", engine)
    monkeypatch.setattr(db_engine, "_session_factory", factory)
    async with factory() as s:
        for uid in (OWNER, OTHER):
            s.add(User(id=uid, email=f"{uid}@x.io", username=uid))
        await s.commit()
        yield s
    await engine.dispose()


@pytest.fixture()
def provider(monkeypatch: pytest.MonkeyPatch) -> FakeProvider:
    # The provider's hosts are made-up names: their addresses are not looked up.
    return install(monkeypatch, FakeProvider())


async def _mcp_server(session: AsyncSession, **fields: Any) -> MCPServer:
    body = MCPServerCreate(
        name="remote", transport="streamable_http", url=MCP_URL, auth_type="oauth2", **fields
    )
    from unittest.mock import patch

    with patch.object(mcp_api, "_validate_mcp_url"):
        created = await mcp_api.create_mcp_server(body, current_user=_as(OWNER), db=session)
    server = await session.get(MCPServer, created.data["id"])
    assert server is not None
    return server


async def _authorize(
    session: AsyncSession, provider: FakeProvider, resource_type: str, resource_id: str, user: str
) -> dict[str, Any]:
    started = await api.start_authorization(
        cast(api.ResourceType, resource_type),
        resource_id,
        current_user=_as(user),
        db=session,
    )
    return provider.approve(started.data["authorize_url"])


async def _callback(session: AsyncSession, user: str, **answer: Any) -> Any:
    return await api.finish_authorization(
        api.CallbackBody(**answer), current_user=_as(user), db=session
    )


async def _token_row(session: AsyncSession, user: str, resource_id: str) -> OAuthToken | None:
    return (
        await session.execute(
            select(OAuthToken)
            .where(OAuthToken.user_id == user, OAuthToken.resource_id == resource_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


class TestMcpServer:
    async def test_discovery_registration_callback_and_what_is_sent(
        self, session: AsyncSession, provider: FakeProvider
    ) -> None:
        server = await _mcp_server(session)
        answer = await _authorize(session, provider, "mcp_server", server.id, OWNER)

        # Discovered and registered once, for every user of the server.
        await session.refresh(server)
        assert server.oauth_config["registered"] is True
        assert server.oauth_config["resource"] == MCP_URL
        assert len(provider.clients) == 1

        done = await _callback(session, OWNER, **answer)
        assert done.data == {
            "resource_type": "mcp_server",
            "resource_id": server.id,
            "name": "remote",
            "authorized": True,
        }

        row = await _token_row(session, OWNER, server.id)
        assert row is not None and row.access_token in provider.access_tokens
        assert row.flow_state_hash is None and row.flow_verifier is None
        # Encrypted at rest.
        raw = (
            await session.execute(
                text("SELECT access_token, refresh_token FROM oauth_tokens WHERE id = :id"),
                {"id": row.id},
            )
        ).one()
        assert row.access_token not in raw[0] and (row.refresh_token or "") not in raw[1]

        (credential,) = await resolve_credentials(
            session, provisional_principal(OWNER), [server]
        )
        assert not isinstance(credential, AssemblyRefusal)
        assert credential.headers == {"Authorization": f"Bearer {row.access_token}"}
        assert credential.source == CredentialSource.OWNER

        status = await api.authorization_status(
            "mcp_server", server.id, current_user=_as(OWNER), db=session
        )
        assert status.data["authorized"] is True
        assert row.access_token not in str(status.data)

        # The listing says so too, and never shows a token.
        listed = await mcp_api.get_mcp_server(server.id, current_user=_as(OWNER), db=session)
        assert listed.data["my_oauth_authorized"] is True
        assert "client_secret" not in listed.data["oauth_config"]

        audited = (await session.execute(select(AuditLog.action))).scalars().all()
        assert "oauth.authorize" in audited

    async def test_a_state_is_accepted_once_and_only_from_whoever_started_it(
        self, session: AsyncSession, provider: FakeProvider
    ) -> None:
        server = await _mcp_server(session)
        answer = await _authorize(session, provider, "mcp_server", server.id, OWNER)

        with pytest.raises(AppError) as caught:
            await _callback(session, OTHER, **answer)
        assert caught.value.error_code == "oauth_state_invalid"
        assert await _token_row(session, OTHER, server.id) is None

        await _callback(session, OWNER, **answer)
        with pytest.raises(AppError) as again:
            await _callback(session, OWNER, **answer)
        assert again.value.error_code == "oauth_state_invalid"

    async def test_an_expired_or_denied_flow_stores_nothing(
        self, session: AsyncSession, provider: FakeProvider
    ) -> None:
        server = await _mcp_server(session)
        answer = await _authorize(session, provider, "mcp_server", server.id, OWNER)
        row = await _token_row(session, OWNER, server.id)
        assert row is not None
        row.flow_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
        with pytest.raises(AppError) as caught:
            await _callback(session, OWNER, **answer)
        assert caught.value.error_code == "oauth_state_expired"

        answer = await _authorize(session, provider, "mcp_server", server.id, OWNER)
        with pytest.raises(AppError) as denied:
            await _callback(session, OWNER, state=answer["state"], error="access_denied")
        assert denied.value.error_code == "oauth_denied"
        row = await _token_row(session, OWNER, server.id)
        assert row is not None and row.access_token is None

    async def test_another_user_authorizes_for_themselves_or_is_refused(
        self, session: AsyncSession, provider: FakeProvider
    ) -> None:
        server = await _mcp_server(session)
        await _callback(session, OWNER, **await _authorize(session, provider, "mcp_server", server.id, OWNER))
        (refused,) = await resolve_credentials(session, provisional_principal(OTHER), [server])
        assert isinstance(refused, AssemblyRefusal)
        assert refused.error_code == OAUTH_AUTHORIZATION_REQUIRED

        # With fallback on, the owner's token is lent.
        server.allow_fallback = True
        await session.commit()
        (lent,) = await resolve_credentials(session, provisional_principal(OTHER), [server])
        assert not isinstance(lent, AssemblyRefusal)
        assert lent.source == CredentialSource.OWNER_FALLBACK

    async def test_a_token_due_is_refreshed_and_a_refused_refresh_forgets_it(
        self, session: AsyncSession, provider: FakeProvider
    ) -> None:
        server = await _mcp_server(session)
        await _callback(session, OWNER, **await _authorize(session, provider, "mcp_server", server.id, OWNER))
        row = await _token_row(session, OWNER, server.id)
        assert row is not None
        first = row.access_token
        row.expires_at = datetime.now(UTC) + timedelta(seconds=10)
        await session.commit()

        (credential,) = await resolve_credentials(session, provisional_principal(OWNER), [server])
        assert not isinstance(credential, AssemblyRefusal)
        row = await _token_row(session, OWNER, server.id)
        assert row is not None and row.access_token != first
        assert credential.headers == {"Authorization": f"Bearer {row.access_token}"}

        # The provider no longer knows the refresh token: authorize again.
        provider.refresh_tokens.clear()
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
        (refused,) = await resolve_credentials(session, provisional_principal(OWNER), [server])
        assert isinstance(refused, AssemblyRefusal)
        assert refused.error_code == OAUTH_AUTHORIZATION_REQUIRED

    async def test_refresh_on_demand_and_revocation(
        self, session: AsyncSession, provider: FakeProvider
    ) -> None:
        server = await _mcp_server(session)
        await _callback(session, OWNER, **await _authorize(session, provider, "mcp_server", server.id, OWNER))
        first_row = await _token_row(session, OWNER, server.id)
        assert first_row is not None
        before = first_row.access_token
        refreshed = await api.refresh_authorization(
            "mcp_server", server.id, current_user=_as(OWNER), db=session
        )
        assert refreshed.data["authorized"] is True
        row = await _token_row(session, OWNER, server.id)
        assert row is not None and row.access_token != before
        refresh = row.refresh_token

        revoked = await api.revoke_authorization(
            "mcp_server", server.id, current_user=_as(OWNER), db=session
        )
        assert revoked.data == {"revoked": True, "provider_revoked": True}
        assert refresh in provider.revoked
        assert await _token_row(session, OWNER, server.id) is None

    async def test_revocation_without_an_endpoint_forgets_locally(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = install(monkeypatch, FakeProvider(supports_revocation=False))
        server = await _mcp_server(session)
        await _callback(session, OWNER, **await _authorize(session, provider, "mcp_server", server.id, OWNER))
        revoked = await api.revoke_authorization(
            "mcp_server", server.id, current_user=_as(OWNER), db=session
        )
        assert revoked.data == {"revoked": True, "provider_revoked": False}
        assert await _token_row(session, OWNER, server.id) is None

    async def test_changing_the_address_or_deleting_the_server_forgets_every_token(
        self, session: AsyncSession, provider: FakeProvider
    ) -> None:
        from unittest.mock import patch

        server = await _mcp_server(session)
        await _callback(session, OWNER, **await _authorize(session, provider, "mcp_server", server.id, OWNER))
        with patch.object(mcp_api, "_validate_mcp_url"):
            await mcp_api.update_mcp_server(
                server.id,
                MCPServerUpdate(url="https://other.example.com/mcp"),
                current_user=_as(OWNER),
                db=session,
            )
        assert await _token_row(session, OWNER, server.id) is None
        await session.refresh(server)
        # The registration was for the old server.
        assert "client_id" not in server.oauth_config
        assert server.oauth_config["resource"] == "https://other.example.com/mcp"

        server2 = await _mcp_server(session)
        await _callback(session, OWNER, **await _authorize(session, provider, "mcp_server", server2.id, OWNER))
        await mcp_api.delete_mcp_server(server2.id, current_user=_as(OWNER), db=session)
        assert await _token_row(session, OWNER, server2.id) is None

    async def test_the_form_with_a_new_address_leaves_the_old_authorization_server(
        self, session: AsyncSession, provider: FakeProvider
    ) -> None:
        """The form sends back the endpoints it was shown; they were discovered
        for the old address, and so was the client registered there."""
        from unittest.mock import patch

        server = await _mcp_server(session)
        await _authorize(session, provider, "mcp_server", server.id, OWNER)
        shown = (await mcp_api.get_mcp_server(server.id, current_user=_as(OWNER), db=session)).data
        assert shown["oauth_config"]["token_endpoint"]
        form = {**shown["oauth_config"], "scope": "mine"}
        with patch.object(mcp_api, "_validate_mcp_url"):
            await mcp_api.update_mcp_server(
                server.id,
                MCPServerUpdate(
                    url="https://other.example.com/mcp", auth_type="oauth2", oauth_config=form
                ),
                current_user=_as(OWNER),
                db=session,
            )
        await session.refresh(server)
        assert server.oauth_config == {
            "scope": "mine",
            "resource": "https://other.example.com/mcp",
        }

    async def test_a_new_address_keeps_the_client_the_owner_entered(
        self, session: AsyncSession, provider: FakeProvider
    ) -> None:
        from unittest.mock import patch

        typed = {
            "client_id": "ours",
            "client_secret": "s3cret",
            "authorization_endpoint": "https://auth.example.com/authorize",
            "token_endpoint": "https://auth.example.com/token",
        }
        server = await _mcp_server(session, oauth_config=typed)
        form = {k: v for k, v in typed.items() if k != "client_secret"}
        with patch.object(mcp_api, "_validate_mcp_url"):
            await mcp_api.update_mcp_server(
                server.id,
                MCPServerUpdate(url="https://other.example.com/mcp", oauth_config=form),
                current_user=_as(OWNER),
                db=session,
            )
        await session.refresh(server)
        assert {k: server.oauth_config[k] for k in typed} == typed

    async def test_purging_a_resource_forgets_every_users_token(
        self, session: AsyncSession, provider: FakeProvider
    ) -> None:
        """What every deletion runs, an administrator's batch included."""
        from fim_one.web.api.market import purge_resource_subscriptions

        server = await _mcp_server(session)
        await _callback(session, OWNER, **await _authorize(session, provider, "mcp_server", server.id, OWNER))
        await purge_resource_subscriptions(
            session, resource_type="mcp_server", resource_id=server.id
        )
        assert await _token_row(session, OWNER, server.id) is None

    async def test_saving_the_form_unchanged_keeps_every_token(
        self, session: AsyncSession, provider: FakeProvider
    ) -> None:
        from unittest.mock import patch

        server = await _mcp_server(session)
        await _callback(session, OWNER, **await _authorize(session, provider, "mcp_server", server.id, OWNER))
        shown = (await mcp_api.get_mcp_server(server.id, current_user=_as(OWNER), db=session)).data
        # What the edit form sends back: the public view, the client id of a
        # registered client left out.
        form = {k: shown["oauth_config"].get(k) for k in ("authorization_endpoint", "token_endpoint", "revocation_endpoint", "scope")}
        with patch.object(mcp_api, "_validate_mcp_url"):
            await mcp_api.update_mcp_server(
                server.id,
                MCPServerUpdate(url=MCP_URL, auth_type="oauth2", oauth_config=form),
                current_user=_as(OWNER),
                db=session,
            )
        assert await _token_row(session, OWNER, server.id) is not None
        await session.refresh(server)
        assert server.oauth_config["registered"] is True

    async def test_oauth_is_for_http_servers_only(self) -> None:
        with pytest.raises(ValueError):
            MCPServerCreate(name="x", transport="stdio", command="python3", auth_type="oauth2")

    async def test_a_server_without_oauth_cannot_be_authorized(
        self, session: AsyncSession, provider: FakeProvider
    ) -> None:
        server = MCPServer(user_id=OWNER, name="plain", transport="streamable_http", url=MCP_URL)
        session.add(server)
        await session.commit()
        with pytest.raises(AppError) as caught:
            await api.start_authorization(
                "mcp_server", server.id, current_user=_as(OWNER), db=session
            )
        assert caught.value.error_code == "oauth_not_enabled"

    async def test_no_registration_and_no_client_id_asks_the_owner(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        install(monkeypatch, FakeProvider(supports_registration=False))
        server = await _mcp_server(session)
        with pytest.raises(AppError) as caught:
            await api.start_authorization(
                "mcp_server", server.id, current_user=_as(OWNER), db=session
            )
        assert caught.value.error_code == "oauth_client_required"

    async def test_a_server_the_user_cannot_see_is_not_found(
        self, session: AsyncSession, provider: FakeProvider
    ) -> None:
        server = await _mcp_server(session)
        with pytest.raises(AppError) as caught:
            await api.start_authorization(
                "mcp_server", server.id, current_user=_as(OTHER), db=session
            )
        assert caught.value.status_code == 404


class TestConnector:
    async def _connector(self, session: AsyncSession, provider: FakeProvider) -> Connector:
        provider.clients["manual"] = ("shh", [REDIRECT])
        created = await connectors_api.create_connector(
            ConnectorCreate(
                name="crm",
                base_url="https://api.example.com",
                auth_type="oauth2",
                oauth_config={
                    "client_id": "manual",
                    "client_secret": "shh",
                    "authorization_endpoint": f"{ISSUER}/authorize",
                    "token_endpoint": f"{ISSUER}/token",
                    "revocation_endpoint": f"{ISSUER}/revoke",
                    "scope": "read",
                },
            ),
            current_user=_as(OWNER),
            db=session,
        )
        assert "shh" not in str(created.data)
        assert created.data["oauth_config"]["has_client_secret"] is True
        connector = await session.get(Connector, created.data["id"])
        assert connector is not None
        return connector

    async def test_manual_client_flow_and_the_tool_header(
        self, session: AsyncSession, provider: FakeProvider
    ) -> None:
        connector = await self._connector(session, provider)
        answer = await _authorize(session, provider, "connector", connector.id, OWNER)
        await _callback(session, OWNER, **answer)
        row = await _token_row(session, OWNER, connector.id)
        assert row is not None and row.access_token

        (credential,) = await resolve_credentials(
            session, provisional_principal(OWNER), [connector]
        )
        assert not isinstance(credential, AssemblyRefusal)
        assert credential.connector == {"token": row.access_token}

        from fim_one.core.tool.connector.adapter import ConnectorToolAdapter

        # Built without its constructor, which resolves the host name.
        headers: dict[str, str] = {}
        adapter = object.__new__(ConnectorToolAdapter)
        adapter._auth_type = "oauth2"  # noqa: SLF001
        adapter._auth_config = {}  # noqa: SLF001
        adapter._auth_credentials = credential.connector or {}  # noqa: SLF001
        adapter._name = "crm__list"  # noqa: SLF001
        adapter._inject_auth(headers)  # noqa: SLF001
        assert headers == {"Authorization": f"Bearer {row.access_token}"}

    async def test_changing_the_client_forgets_the_tokens(
        self, session: AsyncSession, provider: FakeProvider
    ) -> None:
        connector = await self._connector(session, provider)
        await _callback(session, OWNER, **await _authorize(session, provider, "connector", connector.id, OWNER))
        await connectors_api.update_connector(
            connector.id,
            ConnectorUpdate(
                oauth_config={
                    "client_id": "another",
                    "authorization_endpoint": f"{ISSUER}/authorize",
                    "token_endpoint": f"{ISSUER}/token",
                }
            ),
            current_user=_as(OWNER),
            db=session,
        )
        assert await _token_row(session, OWNER, connector.id) is None
        await session.refresh(connector)
        # The secret was left out of the edit: it is kept.
        assert connector.oauth_config["client_secret"] == "shh"

    async def test_the_export_carries_no_secret(
        self, session: AsyncSession, provider: FakeProvider
    ) -> None:
        connector = await self._connector(session, provider)
        exported = await connectors_api.export_connector(
            connector.id, current_user=_as(OWNER), db=session
        )
        assert exported.data["oauth_config"]["client_id"] == "manual"
        assert "shh" not in str(exported.data)


async def test_deleting_a_user_removes_their_tokens_and_those_for_their_resources(
    session: AsyncSession, provider: FakeProvider
) -> None:
    from fim_one.web.services.user_deletion import purge_user_data

    server = await _mcp_server(session)
    # Another user's token for the owner's server, and the owner's own.
    session.add(
        OAuthToken(
            user_id=OTHER, resource_type="mcp_server", resource_id=server.id, access_token="a"
        )
    )
    await _callback(session, OWNER, **await _authorize(session, provider, "mcp_server", server.id, OWNER))
    assert await _token_row(session, OTHER, server.id) is not None

    await purge_user_data(session, OWNER)
    await session.commit()
    remaining = (await session.execute(select(OAuthToken))).scalars().all()
    assert remaining == []
