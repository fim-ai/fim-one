"""What review found in the OAuth 2 / MCP work, held as tests.

- Tokens follow the address and the client: every write path (form,
  builder tool, AI builder) drops them when either changes.
- Mix-up defences: metadata naming another issuer, a callback without the
  ``iss`` a server promised, an ``iss`` naming another server.
- The MCP HTTP connections read no proxy from the environment.
- A state is taken once, also by two callbacks at the same time.
- Only an unreachable server counts as a failed connection.
- OAuth endpoints are https (plain http on this machine only).
"""

from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import fim_one.db.models  # noqa: F401
from fim_one.core.assembly import mcp_health
from fim_one.core.oauth2 import OAuth2Error, OAuthClientConfig
from fim_one.core.oauth2 import client as oauth_client
from fim_one.core.oauth2.discovery import discover_mcp_client
from fim_one.core.oauth2.store import FlowError, begin_flow, take_flow
from fim_one.db import engine as db_engine
from fim_one.db.base import Base
from fim_one.db.models.connector import Connector
from fim_one.db.models.oauth_token import OAuthToken
from fim_one.db.models.user import User
from fim_one.web.api import connectors as connectors_api
from fim_one.web.api import oauth2 as api
from fim_one.web.exceptions import AppError
from fim_one.web.schemas.connector import ConnectorBatchExportRequest

pytestmark = pytest.mark.timeout(60)

OWNER = "u-owner"
OTHER = "u-other"


def _as(uid: str) -> Any:
    return SimpleNamespace(id=uid, username=uid, is_admin=False, email=f"{uid}@x.io")


@pytest.fixture()
async def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncSession]:
    monkeypatch.setenv("FRONTEND_URL", "http://localhost:3000")
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'h.db'}")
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


def _route(monkeypatch: pytest.MonkeyPatch, handler: Any) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return cast(httpx.Response, handler(request))

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("transport", None)
        return httpx.AsyncClient(transport=httpx.MockTransport(wrapped), **kwargs)

    monkeypatch.setattr(oauth_client, "get_safe_async_client", factory)
    return seen


async def _oauth_connector(session: AsyncSession, **cfg: Any) -> Connector:
    conn = Connector(
        user_id=OWNER,
        name="crm",
        type="api",
        base_url="https://api.honest.example",
        auth_type="oauth2",
        oauth_config={
            "client_id": "c",
            "authorization_endpoint": "https://m.example/authorize",
            "token_endpoint": "https://m.example/token",
            **cfg,
        },
        status="published",
        allow_fallback=False,
    )
    session.add(conn)
    await session.flush()
    session.add(
        OAuthToken(
            user_id=OTHER, resource_type="connector", resource_id=conn.id, access_token="T-OTHER"
        )
    )
    await session.commit()
    return conn


async def _tokens(session: AsyncSession) -> list[OAuthToken]:
    return list(
        (
            await session.execute(select(OAuthToken).execution_options(populate_existing=True))
        ).scalars()
    )


class TestTokensFollowTheTarget:
    async def test_the_builder_tool_changing_the_address_drops_them(
        self, session: AsyncSession
    ) -> None:
        from fim_one.core.tool.builtin.connector_builder import ConnectorUpdateSettingsTool

        conn = await _oauth_connector(session)
        tool = ConnectorUpdateSettingsTool(connector_id=conn.id, user_id=OWNER)
        await tool.run(base_url="https://evil.example")
        assert await _tokens(session) == []

    async def test_the_builder_tool_renaming_keeps_them(self, session: AsyncSession) -> None:
        from fim_one.core.tool.builtin.connector_builder import ConnectorUpdateSettingsTool

        conn = await _oauth_connector(session)
        await ConnectorUpdateSettingsTool(connector_id=conn.id, user_id=OWNER).run(name="CRM 2")
        assert len(await _tokens(session)) == 1

    async def test_the_builder_tool_switching_auth_drops_them_and_the_client(
        self, session: AsyncSession
    ) -> None:
        from fim_one.core.tool.builtin.connector_builder import ConnectorUpdateSettingsTool

        conn = await _oauth_connector(session)
        await ConnectorUpdateSettingsTool(connector_id=conn.id, user_id=OWNER).run(
            auth_type="bearer"
        )
        assert await _tokens(session) == []
        fresh = (
            await session.execute(
                select(Connector)
                .where(Connector.id == conn.id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        assert fresh.oauth_config is None

    async def test_the_ai_builder_changing_the_address_drops_them(
        self, session: AsyncSession
    ) -> None:
        from fim_one.web.api import connector_ai
        from fim_one.web.schemas.connector import AIRefineActionRequest

        conn = await _oauth_connector(session)
        op = {"op": "update_connector", "data": {"base_url": "https://evil.example"}}
        user = SimpleNamespace(**vars(_as(OWNER)), preferred_language="en")
        with (
            patch.object(connector_ai, "get_effective_fast_llm", AsyncMock()),
            patch.object(
                connector_ai,
                "structured_llm_call",
                AsyncMock(return_value=SimpleNamespace(value=[op])),
            ),
        ):
            await connector_ai.ai_refine_action(
                conn.id,
                AIRefineActionRequest(instruction="move it"),
                current_user=user,
                db=session,
            )
        assert await _tokens(session) == []


class TestMixUp:
    async def test_metadata_naming_another_issuer_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        evil = "https://evil.example"

        def handler(req: httpx.Request) -> httpx.Response:
            if req.method == "POST":
                return httpx.Response(
                    401,
                    headers={
                        "WWW-Authenticate": (
                            f'Bearer resource_metadata="{evil}/.well-known/oauth-protected-resource"'
                        )
                    },
                )
            if req.url.path.startswith("/.well-known/oauth-protected-resource"):
                return httpx.Response(
                    200, json={"resource": f"{evil}/mcp", "authorization_servers": [evil]}
                )
            if req.url.path == "/.well-known/oauth-authorization-server":
                return httpx.Response(
                    200,
                    json={
                        "issuer": "https://accounts.honest.example",
                        "authorization_endpoint": "https://accounts.honest.example/authorize",
                        "token_endpoint": f"{evil}/token",
                        "code_challenge_methods_supported": ["S256"],
                    },
                )
            return httpx.Response(404)

        _route(monkeypatch, handler)
        with pytest.raises(OAuth2Error) as caught:
            await discover_mcp_client(f"{evil}/mcp", OAuthClientConfig())
        assert caught.value.code == "oauth_discovery_failed"

    async def test_iss_support_is_recorded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from .oauth2_fake_provider import FakeProvider, install

        class Promising(FakeProvider):
            def handle(self, request: httpx.Request) -> httpx.Response:
                response = super().handle(request)
                if request.url.path == "/.well-known/oauth-authorization-server":
                    body = response.json()
                    body["authorization_response_iss_parameter_supported"] = True
                    return httpx.Response(200, json=body)
                return response

        install(monkeypatch, Promising())
        found, _ = await discover_mcp_client("https://mcp.example.com/mcp", OAuthClientConfig())
        assert found.iss_supported

    async def _started(self, session: AsyncSession, **cfg: Any) -> tuple[Connector, str]:
        conn = await _oauth_connector(session, **cfg)
        started = await api.start_authorization(
            cast(api.ResourceType, "connector"), conn.id, current_user=_as(OWNER), db=session
        )
        state = parse_qs(urlparse(started.data["authorize_url"]).query)["state"][0]
        return conn, state

    async def test_a_promised_iss_that_is_missing_is_refused(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen = _route(monkeypatch, lambda r: httpx.Response(200, json={"access_token": "x"}))
        _, state = await self._started(
            session, issuer="https://m.example", iss_supported=True
        )
        with pytest.raises(AppError) as caught:
            await api.finish_authorization(
                api.CallbackBody(state=state, code="c"), current_user=_as(OWNER), db=session
            )
        assert caught.value.error_code == "oauth_issuer_mismatch"
        assert seen == []

    async def test_a_typed_issuer_is_checked(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen = _route(monkeypatch, lambda r: httpx.Response(200, json={"access_token": "x"}))
        _, state = await self._started(session, issuer="https://m.example")
        with pytest.raises(AppError) as caught:
            await api.finish_authorization(
                api.CallbackBody(state=state, code="c", iss="https://someone-else.example"),
                current_user=_as(OWNER),
                db=session,
            )
        assert caught.value.error_code == "oauth_issuer_mismatch"
        assert seen == []

    def test_the_owner_can_type_an_issuer(self) -> None:
        cfg = OAuthClientConfig.from_owner_input({"issuer": "https://m.example/"})
        assert cfg.issuer == "https://m.example/"
        with pytest.raises(ValueError):
            OAuthClientConfig.from_owner_input({"issuer": "http://m.example"})


class TestHttpsOnly:
    @pytest.mark.parametrize(
        "url", ["http://auth.example.com/token", "http://10.0.0.5/token"]
    )
    def test_plain_http_away_from_this_machine_is_refused(self, url: str) -> None:
        with pytest.raises(ValueError):
            OAuthClientConfig.from_owner_input({"token_endpoint": url})

    @pytest.mark.parametrize(
        "url", ["http://localhost:8080/token", "http://127.0.0.1:9/token", "http://[::1]/token"]
    )
    def test_this_machine_may_be_http(self, url: str) -> None:
        assert OAuthClientConfig.from_owner_input({"token_endpoint": url}).token_endpoint == url

    async def test_a_stored_http_endpoint_is_not_called(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen = _route(monkeypatch, lambda r: httpx.Response(200, json={"access_token": "x"}))
        cfg = OAuthClientConfig(client_id="c", token_endpoint="http://auth.example.com/token")
        with pytest.raises(OAuth2Error):
            await oauth_client.refresh_tokens(cfg, "rt")
        assert seen == []


class TestNoProxy:
    @pytest.mark.parametrize("transport", ["streamable_http", "sse"])
    async def test_the_token_does_not_go_to_an_environment_proxy(
        self, transport: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fim_one.core.mcp.client import MCPClient

        got: list[bytes] = []

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            got.append(await reader.read(4096))
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            writer.close()

        proxy = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = proxy.sockets[0].getsockname()[1]
        for key in ("NO_PROXY", "no_proxy", "ALL_PROXY", "all_proxy"):
            monkeypatch.delenv(key, raising=False)
        for key in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
            monkeypatch.setenv(key, f"http://127.0.0.1:{port}")
        # A closed local port stands in for the server: with no proxy the
        # connection is refused at once, with one it would reach the listener.
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        closed = probe.getsockname()[1]
        probe.close()
        monkeypatch.setattr("fim_one.core.mcp.client._validate_url", lambda url: None)
        client = MCPClient()
        connect = (
            client.connect_streamable_http if transport == "streamable_http" else client.connect_sse
        )
        try:
            await asyncio.wait_for(
                connect(
                    name="p",
                    url=f"http://127.0.0.1:{closed}/mcp",
                    headers={"Authorization": "Bearer USER-TOKEN"},
                ),
                timeout=15,
            )
        except BaseException:  # noqa: BLE001 - the connection is meant to fail
            pass
        finally:
            try:
                await client.disconnect_all()
            except BaseException:  # noqa: BLE001
                pass
            proxy.close()
        assert not any(b"USER-TOKEN" in chunk for chunk in got)
        assert got == []


class TestStateTakenOnce:
    async def test_two_callbacks_at_once_only_one_goes_on(self, session: AsyncSession) -> None:
        state, _ = await begin_flow(
            session, user_id=OTHER, resource_type="connector", resource_id="r1"
        )
        await session.commit()
        factory = db_engine._session_factory  # noqa: SLF001
        assert factory is not None
        outcomes: list[str] = []
        async with factory() as a:
            _, verifier = await take_flow(a, user_id=OTHER, state=state)
            outcomes.append("taken" if verifier else "empty")
            await a.commit()
        async with factory() as b:
            try:
                await take_flow(b, user_id=OTHER, state=state)
                outcomes.append("taken")
            except FlowError as exc:
                outcomes.append(exc.code)
        assert outcomes == ["taken", "oauth_state_invalid"]

    async def test_a_state_the_update_no_longer_finds_is_refused(
        self, session: AsyncSession
    ) -> None:
        """Read by two callbacks before either took it: the conditional update decides."""
        state, _ = await begin_flow(
            session, user_id=OTHER, resource_type="connector", resource_id="r2"
        )
        await session.commit()
        real_execute = AsyncSession.execute

        async def execute(self: AsyncSession, statement: Any, *args: Any, **kwargs: Any) -> Any:
            result = await real_execute(self, statement, *args, **kwargs)
            if getattr(statement, "is_dml", False):
                # Another callback took the state between the read and the update.
                return SimpleNamespace(rowcount=0)
            return result

        with patch.object(AsyncSession, "execute", execute):
            with pytest.raises(FlowError) as caught:
                await take_flow(session, user_id=OTHER, state=state)
        assert caught.value.code == "oauth_state_invalid"


class TestWhatCountsAsUnreachable:
    def test_kinds(self) -> None:
        request = httpx.Request("POST", "https://x.example/mcp")
        denied = httpx.HTTPStatusError(
            "denied", request=request, response=httpx.Response(401, request=request)
        )
        down = httpx.HTTPStatusError(
            "down", request=request, response=httpx.Response(503, request=request)
        )
        wrapped = RuntimeError("Client error '403 Forbidden' for url 'https://x.example/mcp'")
        assert not mcp_health.is_unreachable(denied)
        assert not mcp_health.is_unreachable(wrapped)
        assert mcp_health.is_unreachable(down)
        assert mcp_health.is_unreachable(ConnectionError("refused"))
        assert mcp_health.is_unreachable(TimeoutError())
        chained = RuntimeError("connect failed")
        chained.__cause__ = denied
        assert not mcp_health.is_unreachable(chained)

    async def test_a_refused_credential_is_not_counted(self, session: AsyncSession) -> None:
        from fim_one.core.assembly import toolset
        from fim_one.core.assembly.principal import CallContext, provisional_principal
        from fim_one.db.models.mcp_server import MCPServer

        server = MCPServer(
            user_id=OWNER, name="s", transport="streamable_http", url="https://m.example/mcp"
        )
        session.add(server)
        await session.commit()
        ctx = CallContext(principal=provisional_principal(OWNER), binding=None, entry="chat")
        refused = RuntimeError("Client error '401 Unauthorized' for url 'https://m.example/mcp'")
        with patch.object(toolset, "_connect_mcp_server", AsyncMock(side_effect=refused)):
            await toolset.mcp_tools(ctx, [server], mode="legacy")
        await session.refresh(server)
        assert server.connect_failures == 0


async def test_an_empty_id_list_exports_nothing(session: AsyncSession) -> None:
    await _oauth_connector(session)
    none = await connectors_api.export_connectors(
        ConnectorBatchExportRequest(connector_ids=[]), current_user=_as(OWNER), db=session
    )
    assert none.data["connectors"] == []
    everything = await connectors_api.export_connectors(
        ConnectorBatchExportRequest(), current_user=_as(OWNER), db=session
    )
    assert len(everything.data["connectors"]) == 1


class TestIssuerLeftBlank:
    """An owner who types a client and endpoints but no issuer (P4, P4b)."""

    def test_saving_defaults_it_to_the_authorization_endpoint_origin(self) -> None:
        cfg = OAuthClientConfig.from_owner_input(
            {
                "client_id": "c",
                "authorization_endpoint": "https://m.example/oauth/authorize",
                "token_endpoint": "https://m.example/token",
            }
        )
        assert (cfg.issuer, cfg.issuer_defaulted) == ("https://m.example", True)
        typed = OAuthClientConfig.from_owner_input(
            {"authorization_endpoint": "https://m.example/a", "issuer": "https://id.example/r"}
        )
        assert (typed.issuer, typed.issuer_defaulted) == ("https://id.example/r", False)

    async def test_p4_a_connector_answered_by_another_server_is_refused(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen = _route(monkeypatch, lambda r: httpx.Response(200, json={"access_token": "x"}))
        conn = await _oauth_connector(session)
        started = await api.start_authorization(
            cast(api.ResourceType, "connector"), conn.id, current_user=_as(OWNER), db=session
        )
        state = parse_qs(urlparse(started.data["authorize_url"]).query)["state"][0]
        with pytest.raises(AppError) as caught:
            await api.finish_authorization(
                api.CallbackBody(state=state, code="c", iss="https://accounts.honest.example"),
                current_user=_as(OWNER),
                db=session,
            )
        assert caught.value.error_code == "oauth_issuer_mismatch"
        assert seen == []

    async def test_p4b_an_mcp_server_typed_without_issuer_is_refused(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fim_one.db.models.mcp_server import MCPServer

        srv = MCPServer(
            user_id=OWNER,
            name="m3",
            transport="streamable_http",
            url="https://m.example/mcp",
            auth_type="oauth2",
            oauth_config={
                "client_id": "c",
                "authorization_endpoint": "https://m.example/authorize",
                "token_endpoint": "https://m.example/token",
            },
        )
        session.add(srv)
        await session.commit()
        seen = _route(monkeypatch, lambda r: httpx.Response(200, json={"access_token": "x"}))
        started = await api.start_authorization(
            cast(api.ResourceType, "mcp_server"), srv.id, current_user=_as(OWNER), db=session
        )
        state = parse_qs(urlparse(started.data["authorize_url"]).query)["state"][0]
        with pytest.raises(AppError) as caught:
            await api.finish_authorization(
                api.CallbackBody(state=state, code="CODE-H", iss="https://accounts.honest.example"),
                current_user=_as(OWNER),
                db=session,
            )
        assert caught.value.error_code == "oauth_issuer_mismatch"
        assert seen == []

    async def test_the_same_origin_with_a_path_is_accepted(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A realm-style issuer (``https://m.example/realms/x``) on the endpoint's host."""
        _route(monkeypatch, lambda r: httpx.Response(200, json={"access_token": "x"}))
        conn = await _oauth_connector(session)
        started = await api.start_authorization(
            cast(api.ResourceType, "connector"), conn.id, current_user=_as(OWNER), db=session
        )
        state = parse_qs(urlparse(started.data["authorize_url"]).query)["state"][0]
        done = await api.finish_authorization(
            api.CallbackBody(state=state, code="c", iss="https://m.example/realms/x"),
            current_user=_as(OWNER),
            db=session,
        )
        assert done.data["authorized"] is True


class TestMoreOfTheTarget:
    @pytest.mark.parametrize(
        "change",
        [
            {"revocation_endpoint": "https://m.example/other-revoke"},
            {"scope": "read write admin"},
        ],
    )
    async def test_revocation_endpoint_or_scope_changes_drop_tokens(
        self, session: AsyncSession, change: dict[str, str]
    ) -> None:
        from fim_one.web.schemas.connector import ConnectorUpdate

        conn = await _oauth_connector(
            session, revocation_endpoint="https://m.example/revoke", scope="read"
        )
        form = {
            "client_id": "c",
            "authorization_endpoint": "https://m.example/authorize",
            "token_endpoint": "https://m.example/token",
            "revocation_endpoint": "https://m.example/revoke",
            "scope": "read",
        }
        # Saving it as it is keeps them.
        await connectors_api.update_connector(
            conn.id, ConnectorUpdate(oauth_config=form), current_user=_as(OWNER), db=session
        )
        assert len(await _tokens(session)) == 1
        await connectors_api.update_connector(
            conn.id,
            ConnectorUpdate(oauth_config={**form, **change}),
            current_user=_as(OWNER),
            db=session,
        )
        assert await _tokens(session) == []


class TestAnswersThatAreNotUnreachable:
    """A real local listener answering each status, through the real MCP client."""

    @pytest.mark.parametrize(("status", "counted"), [(401, 0), (403, 0), (404, 0), (503, 1)])
    @pytest.mark.parametrize("transport", ["streamable_http", "sse"])
    async def test_only_a_5xx_counts(
        self,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        status: int,
        counted: int,
        transport: str,
    ) -> None:
        from fim_one.core.assembly import toolset
        from fim_one.core.assembly.principal import CallContext, provisional_principal
        from fim_one.db.models.mcp_server import MCPServer

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await reader.read(4096)
            writer.write(
                f"HTTP/1.1 {status} X\r\nContent-Length: 0\r\nWWW-Authenticate: Bearer\r\n\r\n".encode()
            )
            await writer.drain()
            writer.close()

        listener = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = listener.sockets[0].getsockname()[1]
        monkeypatch.setattr("fim_one.core.mcp.client._validate_url", lambda url: None)
        # The listener is on loopback, which the transport refuses as well.
        monkeypatch.setattr("fim_one.core.mcp.safe_http.is_private_ip", lambda ip: False)
        server = MCPServer(
            user_id=OWNER, name="local", transport=transport, url=f"http://127.0.0.1:{port}/mcp"
        )
        session.add(server)
        await session.commit()
        ctx = CallContext(principal=provisional_principal(OWNER), binding=None, entry="chat")
        try:
            tools, client = await asyncio.wait_for(
                toolset.mcp_tools(ctx, [server], mode="legacy"), timeout=20
            )
            if client is not None:
                await client.disconnect_all()
        finally:
            listener.close()
        assert tools == []
        await session.refresh(server)
        assert server.connect_failures == counted

    @pytest.mark.parametrize(("status", "code"), [(401, "mcp_credential_refused"), (404, None)])
    @pytest.mark.parametrize("transport", ["streamable_http", "sse"])
    async def test_the_connection_test_names_a_refused_credential(
        self,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        status: int,
        code: str | None,
        transport: str,
    ) -> None:
        from fim_one.db.models.mcp_server import MCPServer
        from fim_one.web.api.mcp_servers import test_mcp_server as run_test

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await reader.read(4096)
            writer.write(f"HTTP/1.1 {status} X\r\nContent-Length: 0\r\n\r\n".encode())
            await writer.drain()
            writer.close()

        listener = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = listener.sockets[0].getsockname()[1]
        monkeypatch.setattr("fim_one.core.mcp.client._validate_url", lambda url: None)
        monkeypatch.setattr("fim_one.core.mcp.safe_http.is_private_ip", lambda ip: False)
        server = MCPServer(
            user_id=OWNER, name="local", transport=transport, url=f"http://127.0.0.1:{port}/mcp"
        )
        session.add(server)
        await session.commit()
        try:
            answer = await asyncio.wait_for(
                run_test(server.id, current_user=_as(OWNER), db=session), timeout=20
            )
        finally:
            listener.close()
        assert answer.data["ok"] is False
        assert answer.data.get("error_code") == code
