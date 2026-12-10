"""What an MCP server's owner controls beyond its address: which tools are
offered, how long a call may take, and the alert when it cannot be reached.
Also the import of server lists and the batch move of connectors."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import fim_one.db.models  # noqa: F401
from fim_one.core.assembly import mcp_health
from fim_one.core.assembly import toolset
from fim_one.core.assembly.principal import CallContext, provisional_principal
from fim_one.core.mcp.adapter import MCPToolAdapter
from fim_one.db import engine as db_engine
from fim_one.db.base import Base
from fim_one.db.models.connector import Connector
from fim_one.db.models.mcp_server import MCPServer
from fim_one.db.models.user import User
from fim_one.web.api import connectors as connectors_api
from fim_one.web.api import mcp_servers as mcp_api
from fim_one.web.exceptions import AppError
from fim_one.web.schemas.connector import (
    ConnectorBatchExportRequest,
    ConnectorBatchImportRequest,
    ConnectorCreate,
    ConnectorImportRequest,
)
from fim_one.web.schemas.mcp_server import MCPRegistryImportRequest, MCPServerUpdate
from fim_one.web.services.mcp_registry_import import parse_document

pytestmark = pytest.mark.timeout(60)

OWNER = "u-owner"
OTHER = "u-other"
ADMIN = "u-admin"


def _as(user_id: str) -> Any:
    return SimpleNamespace(id=user_id, username=user_id, is_admin=user_id == ADMIN)


@pytest.fixture()
async def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncSession]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'mcp.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_engine, "_engine", engine)
    monkeypatch.setattr(db_engine, "_session_factory", factory)
    async with factory() as s:
        for uid in (OWNER, OTHER, ADMIN):
            s.add(User(id=uid, email=f"{uid}@x.io", username=uid, is_admin=uid == ADMIN))
        await s.commit()
        yield s
    await engine.dispose()


async def _server(session: AsyncSession, **fields: Any) -> MCPServer:
    values: dict[str, Any] = {
        "user_id": OWNER,
        "name": "remote",
        "transport": "streamable_http",
        "url": "https://mcp.example.com/mcp",
        "is_active": True,
    }
    values.update(fields)
    server = MCPServer(**values)
    session.add(server)
    await session.commit()
    return server


def _adapters(server: MCPServer, call: AsyncMock, *names: str) -> list[MCPToolAdapter]:
    return [
        MCPToolAdapter(
            server_name=server.name,
            tool_def={"name": name, "description": name, "inputSchema": {"type": "object"}},
            call_fn=call,
        )
        for name in names
    ]


def _ctx() -> CallContext:
    return CallContext(principal=provisional_principal(OWNER), binding=None, entry="chat")


class TestToolSwitches:
    async def test_switched_off_tools_are_not_offered(self, session: AsyncSession) -> None:
        server = await _server(session, disabled_tools=["delete_all"])
        call = AsyncMock()
        with patch.object(
            toolset,
            "_connect_mcp_server",
            AsyncMock(return_value=_adapters(server, call, "search", "delete_all")),
        ):
            tools, client = await toolset.mcp_tools(_ctx(), [server], mode="legacy")
        assert [getattr(t, "original_name", None) for t in tools] == ["search"]
        assert client is not None

    async def test_the_meta_tool_offers_only_the_enabled_ones(self, session: AsyncSession) -> None:
        server = await _server(session, disabled_tools=["delete_all"])
        call = AsyncMock()
        with patch.object(
            toolset,
            "_connect_mcp_server",
            AsyncMock(return_value=_adapters(server, call, "search", "delete_all")),
        ):
            tools, _ = await toolset.mcp_tools(_ctx(), [server], mode="progressive")
        (meta,) = tools
        assert "delete_all" not in meta.description
        assert "search" in meta.description

    async def test_the_owner_edits_the_switches_without_a_review(self, session: AsyncSession) -> None:
        server = await _server(session)
        updated = await mcp_api.update_mcp_server(
            server.id,
            MCPServerUpdate(disabled_tools=["delete_all", " delete_all ", ""]),
            current_user=_as(OWNER),
            db=session,
        )
        assert updated.data["disabled_tools"] == ["delete_all"]
        assert "publish_status_reverted" not in updated.data

    async def test_the_tool_list_shows_every_tool_with_its_switch(self, session: AsyncSession) -> None:
        server = await _server(session, disabled_tools=["delete_all"])
        call = AsyncMock()
        with patch.object(
            mcp_api,
            "_open_as_owner",
            AsyncMock(return_value=_adapters(server, call, "search", "delete_all")),
        ):
            listed = await mcp_api.list_mcp_server_tools(
                server.id, current_user=_as(OWNER), db=session
            )
        assert listed.data["tools"] == [
            {"name": "search", "description": "search", "enabled": True},
            {"name": "delete_all", "description": "delete_all", "enabled": False},
        ]
        with pytest.raises(AppError):
            await mcp_api.list_mcp_server_tools(server.id, current_user=_as(OTHER), db=session)


class TestTimeout:
    async def test_the_server_limit_is_passed_to_each_call(self, session: AsyncSession) -> None:
        server = await _server(session, tool_timeout_seconds=7)
        call = AsyncMock(return_value=SimpleNamespace(content=[], is_error=False))
        with patch.object(
            toolset, "_connect_mcp_server", AsyncMock(return_value=_adapters(server, call, "search"))
        ):
            (tool,), _ = await toolset.mcp_tools(_ctx(), [server], mode="legacy")
        await tool.run(q="x")
        call.assert_awaited_once_with("search", {"q": "x"}, read_timeout_seconds=7.0)

    async def test_no_limit_calls_as_before(self) -> None:
        call = AsyncMock(return_value=SimpleNamespace(content=[], is_error=False))
        (tool,) = _adapters(MCPServer(name="s"), call, "search")
        tool.limit_call_time(None)
        await tool.run()
        call.assert_awaited_once_with("search", {})

    async def test_a_call_that_times_out_is_recorded_as_failed(self) -> None:
        call = AsyncMock(side_effect=TimeoutError("timed out"))
        recorded = AsyncMock()
        (tool,) = _adapters(MCPServer(name="s"), call, "search")
        tool.record_calls(recorded, server_id="sid")
        tool.limit_call_time(1)
        with pytest.raises(TimeoutError):
            await tool.run()
        assert recorded.await_args is not None
        assert recorded.await_args.kwargs["success"] is False


class TestTimeoutInTheAgentLoop:
    """The loop's backstop (``REACT_TOOL_TIMEOUT``) used to cut every MCP call
    at 180 seconds: the server's own limit reached the SDK only, so a limit
    above the backstop was never reached."""

    def test_the_loop_waits_for_the_servers_own_limit(self) -> None:
        from fim_one.core.agent.react import _TOOL_TIMEOUT_SECONDS, ReActAgent

        call = AsyncMock()
        (tool,) = _adapters(MCPServer(name="s"), call, "slow")
        assert tool.timeout_seconds is None
        assert ReActAgent._tool_time_limit(tool) == _TOOL_TIMEOUT_SECONDS
        tool.limit_call_time(900)
        # A little longer than the SDK's read timeout, which ends it first.
        assert tool.timeout_seconds == 905.0
        assert ReActAgent._tool_time_limit(tool) == 905.0

    def test_the_meta_tool_waits_for_the_longest_limit_behind_it(self) -> None:
        from fim_one.core.mcp.meta_tool import _loop_backstop_seconds, build_mcp_meta_tool

        call = AsyncMock()
        (slow,) = _adapters(MCPServer(name="slow"), call, "work")
        (plain,) = _adapters(MCPServer(name="plain"), call, "work")
        assert build_mcp_meta_tool({"slow": [slow], "plain": [plain]}).timeout_seconds is None
        slow.limit_call_time(900)
        assert build_mcp_meta_tool({"slow": [slow], "plain": [plain]}).timeout_seconds == 905.0
        # A limit under the backstop does not shorten the others' wait.
        slow.limit_call_time(10)
        assert build_mcp_meta_tool(
            {"slow": [slow], "plain": [plain]}
        ).timeout_seconds == _loop_backstop_seconds()

    async def test_behind_the_meta_tool_a_server_without_a_limit_keeps_the_backstop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import asyncio

        from fim_one.core.mcp.meta_tool import build_mcp_meta_tool

        monkeypatch.setenv("REACT_TOOL_TIMEOUT", "0.05")

        async def sleepy(*_args: Any, **_kwargs: Any) -> Any:
            await asyncio.sleep(0.3)
            return SimpleNamespace(content=[], is_error=False)

        (slow,) = _adapters(MCPServer(name="slow"), AsyncMock(side_effect=sleepy), "work")
        (plain,) = _adapters(MCPServer(name="plain"), AsyncMock(side_effect=sleepy), "work")
        slow.limit_call_time(900)
        meta = build_mcp_meta_tool({"slow": [slow], "plain": [plain]})

        # The server allowed 900 seconds is not cut at the backstop ...
        assert not (await meta.run(subcommand="call", server="slow", tool="work")).startswith(
            "[Error]"
        )
        # ... the one with no limit of its own is, and the loop sees a timeout.
        with pytest.raises(TimeoutError):
            await meta.run(subcommand="call", server="plain", tool="work")

    async def test_with_no_backstop_a_server_without_a_limit_stays_unlimited(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import asyncio

        from fim_one.core.mcp.meta_tool import build_mcp_meta_tool

        # REACT_TOOL_TIMEOUT=0: the loop sets no limit.
        monkeypatch.setenv("REACT_TOOL_TIMEOUT", "0")

        async def sleepy(*_args: Any, **_kwargs: Any) -> Any:
            await asyncio.sleep(0.2)
            return SimpleNamespace(content=[], is_error=False)

        (limited,) = _adapters(MCPServer(name="limited"), AsyncMock(side_effect=sleepy), "work")
        (plain,) = _adapters(MCPServer(name="plain"), AsyncMock(side_effect=sleepy), "work")
        # A limit far below the call's duration would cut the plain server
        # if it were applied to it.
        limited.limit_call_time(0.05)
        meta = build_mcp_meta_tool({"limited": [limited], "plain": [plain]})

        assert meta.timeout_seconds is None
        result = await meta.run(subcommand="call", server="plain", tool="work")
        assert not result.startswith("[Error]")

    async def test_a_timeout_inside_the_call_is_still_a_failed_call(self) -> None:
        from fim_one.core.mcp.meta_tool import build_mcp_meta_tool

        (tool,) = _adapters(
            MCPServer(name="s"), AsyncMock(side_effect=TimeoutError("read timed out")), "work"
        )
        tool.limit_call_time(900)
        result = await build_mcp_meta_tool({"s": [tool]}).run(
            subcommand="call", server="s", tool="work"
        )
        assert result.startswith("[Error] MCP call failed")


class TestUnreachable:
    async def test_failures_in_a_row_raise_the_alert_and_a_success_resets(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(mcp_health.THRESHOLD_ENV, "2")
        server = await _server(session)
        failing = AsyncMock(side_effect=ConnectionError("refused"))
        with (
            patch.object(toolset, "_connect_mcp_server", failing),
            patch("fim_one.core.alerts.emit_alert") as emitted,
        ):
            await toolset.mcp_tools(_ctx(), [server], mode="legacy")
            assert not emitted.called
            await toolset.mcp_tools(_ctx(), [server], mode="legacy")
        await session.refresh(server)
        assert server.connect_failures == 2
        (args, kwargs) = emitted.call_args
        assert args == ("mcp_unreachable",)
        assert kwargs["subject_id"] == server.id
        assert kwargs["details"]["consecutive_failures"] == 2
        assert kwargs["details"]["failure_kind"] == "ConnectionError"
        assert "mcp.example.com" not in str(kwargs)

        with patch.object(
            toolset, "_connect_mcp_server", AsyncMock(return_value=_adapters(server, AsyncMock(), "a"))
        ):
            await toolset.mcp_tools(_ctx(), [server], mode="legacy")
        await session.refresh(server)
        assert server.connect_failures == 0

    async def test_a_refusal_is_not_a_connection_failure(self, session: AsyncSession) -> None:
        # Another user's server, fallback off: refused before connecting.
        server = await _server(session, user_id=OTHER)
        with patch.object(toolset, "_connect_mcp_server", AsyncMock()) as connect:
            await toolset.mcp_tools(_ctx(), [server], mode="legacy")
        assert not connect.called
        await session.refresh(server)
        assert server.connect_failures == 0

    def test_the_threshold_reads_the_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(mcp_health.THRESHOLD_ENV, raising=False)
        assert mcp_health.failure_threshold() == 3
        monkeypatch.setenv(mcp_health.THRESHOLD_ENV, "0")
        assert mcp_health.failure_threshold() == 1
        monkeypatch.setenv(mcp_health.THRESHOLD_ENV, "x")
        assert mcp_health.failure_threshold() == 3


REGISTRY_ENTRY = {
    "$schema": "https://static.modelcontextprotocol.io/schemas/2025-09-29/server.schema.json",
    "name": "io.example/weather",
    "title": "Weather",
    "description": "Forecasts",
    "version": "1.0.0",
    "remotes": [
        {
            "type": "streamable-http",
            "url": "https://weather.example.com/mcp",
            "headers": [
                {"name": "X-Api-Key", "isRequired": True, "isSecret": True},
                {"name": "X-Region", "value": "eu"},
            ],
        }
    ],
}


class TestRegistryImport:
    def test_the_three_shapes(self) -> None:
        servers, skipped = parse_document(
            [
                REGISTRY_ENTRY,
                {"servers": [{"server": {**REGISTRY_ENTRY, "title": "Wrapped"}}]},
                {
                    "mcpServers": {
                        "files": {"command": "npx", "args": ["-y", "pkg"], "env": {"ROOT": "/x"}},
                        "sse": {"url": "https://h.example.com/sse"},
                        "bad": 3,
                    }
                },
            ]
        )
        names = [(s.name, s.transport) for s in servers]
        assert names == [
            ("Weather", "streamable_http"),
            ("Wrapped", "streamable_http"),
            ("files", "stdio"),
            ("sse", "sse"),
        ]
        weather = servers[0]
        # A secret header's value is never filled in; its name is declared.
        assert weather.headers == {"X-Api-Key": "", "X-Region": "eu"}
        assert weather.needs == ["X-Api-Key"]
        assert [(s.name, s.reason) for s in skipped] == [("bad", "not_an_object")]

    def test_a_package_entry_becomes_a_command(self) -> None:
        (server,), _ = parse_document(
            {
                "name": "io.example/fs",
                "packages": [
                    {
                        "registryType": "npm",
                        "identifier": "@example/fs",
                        "version": "2.1.0",
                        "transport": {"type": "stdio"},
                        "environmentVariables": [{"name": "TOKEN", "isSecret": True}],
                    }
                ],
            }
        )
        assert (server.command, server.args) == ("npx", ["-y", "@example/fs@2.1.0"])
        assert server.env == {"TOKEN": ""}

    def test_too_many_is_refused(self) -> None:
        with pytest.raises(ValueError):
            parse_document({"mcpServers": {str(i): {"url": "https://x.example.com"} for i in range(51)}})

    async def test_imported_servers_are_off_and_stdio_is_for_administrators(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ALLOW_STDIO_MCP", "true")
        document = {
            "mcpServers": {
                "remote": {"url": "https://h.example.com/mcp", "headers": {"Authorization": "x"}},
                "local": {"command": "python3", "args": ["-m", "srv"]},
            }
        }
        with patch.object(mcp_api, "_validate_mcp_url"):
            done = await mcp_api.import_mcp_servers(
                MCPRegistryImportRequest(document=document), current_user=_as(OWNER), db=session
            )
        assert [s["name"] for s in done.data["created"]] == ["remote"]
        assert done.data["created"][0]["is_active"] is False
        assert done.data["skipped"] == [{"name": "local", "reason": "stdio_mcp_admin_only"}]

        with patch.object(mcp_api, "_validate_mcp_url"):
            by_admin = await mcp_api.import_mcp_servers(
                MCPRegistryImportRequest(document=document), current_user=_as(ADMIN), db=session
            )
        assert sorted(s["name"] for s in by_admin.data["created"]) == ["local", "remote"]

    async def test_a_blocked_address_is_skipped(self, session: AsyncSession) -> None:
        done = await mcp_api.import_mcp_servers(
            MCPRegistryImportRequest(document={"mcpServers": {"x": {"url": "http://127.0.0.1:9/mcp"}}}),
            current_user=_as(OWNER),
            db=session,
        )
        assert done.data["created"] == []
        assert done.data["skipped"] == [{"name": "x", "reason": "mcp_url_blocked"}]


class TestConnectorBatch:
    async def _create(self, session: AsyncSession, name: str, user: str = OWNER) -> str:
        with patch.object(connectors_api, "validate_url"):
            created = await connectors_api.create_connector(
                ConnectorCreate(
                    name=name,
                    base_url="https://api.example.com",
                    auth_type="bearer",
                    auth_config={"default_token": "tok-secret", "token_prefix": "Bearer"},
                ),
                current_user=_as(user),
                db=session,
            )
        return str(created.data["id"])

    async def test_export_all_then_import_all_without_credentials(self, session: AsyncSession) -> None:
        await self._create(session, "a")
        await self._create(session, "b")
        exported = await connectors_api.export_connectors(
            ConnectorBatchExportRequest(), current_user=_as(OWNER), db=session
        )
        files = exported.data["connectors"]
        assert [c["name"] for c in files] == ["a", "b"]
        assert "tok-secret" not in str(exported.data)

        imported = await connectors_api.import_connectors(
            ConnectorBatchImportRequest(
                connectors=[ConnectorImportRequest(**c) for c in files]
            ),
            current_user=_as(OTHER),
            db=session,
        )
        made = imported.data["imported"]
        assert [m["connector"]["name"] for m in made] == ["a", "b"]
        assert all(m["warnings"] == ["credentials"] for m in made)
        rows = (
            await session.execute(select(Connector).where(Connector.user_id == OTHER))
        ).scalars().all()
        assert {r.status for r in rows} == {"draft"}

    async def test_exporting_someone_elses_connector_is_refused(self, session: AsyncSession) -> None:
        mine = await self._create(session, "mine")
        theirs = await self._create(session, "theirs", user=OTHER)
        with pytest.raises(AppError) as caught:
            await connectors_api.export_connectors(
                ConnectorBatchExportRequest(connector_ids=[mine, theirs]),
                current_user=_as(OWNER),
                db=session,
            )
        assert caught.value.status_code == 403
        with pytest.raises(AppError) as missing:
            await connectors_api.export_connectors(
                ConnectorBatchExportRequest(connector_ids=[mine, "nope"]),
                current_user=_as(OWNER),
                db=session,
            )
        assert missing.value.status_code == 404

    async def test_an_oauth_client_secret_does_not_travel(self, session: AsyncSession) -> None:
        imported = await connectors_api.import_connectors(
            ConnectorBatchImportRequest(
                connectors=[
                    ConnectorImportRequest(
                        name="o",
                        connector_type="api",
                        base_url="https://api.example.com",
                        auth_type="oauth2",
                        oauth_config={
                            "client_id": "cid",
                            "client_secret": "hand-written",
                            "token_endpoint": "https://auth.example.com/token",
                        },
                    )
                ]
            ),
            current_user=_as(OWNER),
            db=session,
        )
        (made,) = imported.data["imported"]
        assert made["warnings"] == ["oauth_client"]
        row = await session.get(Connector, made["connector"]["id"])
        assert row is not None and "client_secret" not in row.oauth_config
