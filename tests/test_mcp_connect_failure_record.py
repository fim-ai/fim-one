"""A server that cannot be connected leaves a failed call record.

The MCP hub derives a server's state from its latest call record. A
server that could not be connected never got as far as a tool call, so it
left no record and stayed ``unknown`` however often it failed. Opening a
server for a run (``mcp_tools``, the one path every chat, agent and
workflow step takes) now records a failed connection as a failed call of
that server, at most one per server every
:data:`~fim_one.core.assembly.toolset.CONNECT_FAILURE_RECORD_INTERVAL_SECONDS`
until a connection works again. The ``mcp_unreachable`` alert is raised as
before, and the record does not raise ``call_failures`` for the same
outage as well.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

import fim_one.db.models  # noqa: F401
from fim_one.core import alerts
from fim_one.core.assembly import toolset
from fim_one.core.assembly.principal import CallContext, provisional_principal
from fim_one.core.assembly.toolset import mcp_tools
from fim_one.core.mcp import MCPConnectionError
from fim_one.core.mcp.adapter import MCPToolAdapter
from fim_one.db.base import Base
from fim_one.db.models.connector_call_log import ConnectorCallLog
from fim_one.db.models.mcp_server import MCPServer
from fim_one.db.models.user import User
from fim_one.web.services.mcp_hub import list_mcp_hub

pytestmark = pytest.mark.timeout(60)

OWNER = "u-owner"
SERVER = "srv-down"


@pytest.fixture()
async def engine() -> AsyncIterator[AsyncEngine]:
    sqlite = create_async_engine(
        "sqlite+aiosqlite:///:memory:", connect_args={"check_same_thread": False}
    )

    @event.listens_for(sqlite.sync_engine, "connect")
    def _enforce_foreign_keys(dbapi_conn: Any, _record: Any) -> None:
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    async with sqlite.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield sqlite
    await sqlite.dispose()


@pytest.fixture()
async def factory(engine: AsyncEngine) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    maker = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def _create_session() -> AsyncIterator[AsyncSession]:
        async with maker() as s:
            yield s

    with patch("fim_one.db.create_session", _create_session):
        yield maker


@pytest.fixture(autouse=True)
def _fresh_coalescing() -> Iterator[None]:
    toolset._connect_failure_recorded.clear()
    yield
    toolset._connect_failure_recorded.clear()


@pytest.fixture()
def raised() -> Iterator[list[tuple[str, dict[str, Any]]]]:
    """Alerts raised, with every category wanted."""
    seen: list[tuple[str, dict[str, Any]]] = []
    alerts.set_alert_sink(lambda category, **fields: seen.append((category, fields)),
                          wants=lambda _c, _s: True)
    yield seen
    alerts.set_alert_sink(None)


async def _server(factory: async_sessionmaker[AsyncSession]) -> MCPServer:
    async with factory() as s:
        s.add(User(id=OWNER, email="owner@x.io", username="owner", is_admin=True))
        await s.flush()
        s.add(
            MCPServer(
                id=SERVER,
                user_id=OWNER,
                name="search",
                transport="streamable_http",
                url="https://mcp.test/mcp?key=secret-in-url",
                is_active=True,
            )
        )
        await s.commit()
    return await _reload(factory)


async def _reload(factory: async_sessionmaker[AsyncSession]) -> MCPServer:
    async with factory() as s:
        return (await s.execute(select(MCPServer).where(MCPServer.id == SERVER))).scalar_one()


def _ctx() -> CallContext:
    return CallContext(
        principal=provisional_principal(OWNER),
        binding=None,
        entry="workflow_node",
        workflow_run_id="run-1",
    )


class _DownClient:
    """A client for which the server refuses the connection."""

    last_status: int | None = None

    async def connect_streamable_http(self, *, name: str, **_: Any) -> list[Any]:
        raise MCPConnectionError(name, "ConnectError")

    def last_http_status(self, _name: str) -> int | None:
        return self.last_status

    async def disconnect_all(self) -> None:
        return None


class _UpClient(_DownClient):
    async def connect_streamable_http(self, *, name: str, **_: Any) -> list[Any]:
        async def _call(_tool: str, _args: dict[str, Any], **_kw: Any) -> Any:
            raise AssertionError("not called")

        return [MCPToolAdapter(server_name=name, tool_def={"name": "echo"}, call_fn=_call)]


async def _open(
    factory: async_sessionmaker[AsyncSession], client: type, *, strict: bool = True
) -> None:
    server = await _reload(factory)
    with patch("fim_one.core.mcp.MCPClient", client):
        if strict:
            with pytest.raises(MCPConnectionError):
                await mcp_tools(_ctx(), [server], mode="legacy", strict=True)
        else:
            await mcp_tools(_ctx(), [server], mode="legacy")


async def _records(factory: async_sessionmaker[AsyncSession]) -> list[ConnectorCallLog]:
    async with factory() as s:
        return list(
            (await s.execute(select(ConnectorCallLog).order_by(ConnectorCallLog.created_at)))
            .scalars()
            .all()
        )


async def _health(factory: async_sessionmaker[AsyncSession]) -> str:
    async with factory() as s:
        page = await list_mcp_hub(s, since=datetime.now(UTC) - timedelta(days=1))
    (row,) = page.items
    return row.health


class TestAFailedConnectionIsAFailedCall:
    async def test_the_hub_shows_the_server_failing(
        self, factory: async_sessionmaker[AsyncSession]
    ) -> None:
        await _server(factory)
        assert await _health(factory) == "unknown"

        await _open(factory, _DownClient)

        (record,) = await _records(factory)
        assert record.mcp_server_id == SERVER
        assert record.resource_kind == "mcp"
        assert record.success is False
        assert record.workflow_run_id == "run-1"
        assert record.error_message is not None
        assert "ConnectError" in record.error_message
        assert len(record.error_message) <= 500
        assert "secret-in-url" not in (record.error_message + record.request_url)
        assert await _health(factory) == "failing"

    async def test_also_when_the_caller_goes_on_without_the_server(
        self, factory: async_sessionmaker[AsyncSession]
    ) -> None:
        await _server(factory)
        await _open(factory, _DownClient, strict=False)

        (record,) = await _records(factory)
        assert record.success is False

    async def test_a_refused_credential_is_a_failed_call_too(
        self, factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Not an outage (no ``connect_failures``), but the server cannot be used."""
        await _server(factory)

        class _Refused(_DownClient):
            last_status = 401

        await _open(factory, _Refused)

        (record,) = await _records(factory)
        assert record.success is False
        assert (await _reload(factory)).connect_failures == 0


class TestRepeatedFailuresAreCoalesced:
    async def test_one_record_per_interval_until_a_connection_works(
        self, factory: async_sessionmaker[AsyncSession]
    ) -> None:
        await _server(factory)
        for _ in range(10):
            await _open(factory, _DownClient)
        assert len(await _records(factory)) == 1

        # A connection that works ends the outage; the next failure is recorded.
        await _open(factory, _UpClient, strict=False)
        await _open(factory, _DownClient)
        assert len(await _records(factory)) == 2

    async def test_a_new_record_once_the_interval_has_passed(
        self, factory: async_sessionmaker[AsyncSession]
    ) -> None:
        await _server(factory)
        await _open(factory, _DownClient)
        toolset._connect_failure_recorded[SERVER] -= (
            toolset.CONNECT_FAILURE_RECORD_INTERVAL_SECONDS + 1
        )
        await _open(factory, _DownClient)
        assert len(await _records(factory)) == 2


class TestTheUnreachableAlert:
    async def test_raised_and_no_second_alert_for_the_same_outage(
        self,
        factory: async_sessionmaker[AsyncSession],
        raised: list[tuple[str, dict[str, Any]]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("MCP_CONNECT_FAILURE_ALERT_THRESHOLD", "3")
        await _server(factory)
        for _ in range(alerts.CONSECUTIVE_CALL_FAILURES + 1):
            # Each outside the coalescing interval, so each is recorded.
            toolset._connect_failure_recorded.clear()
            await _open(factory, _DownClient)

        assert len(await _records(factory)) == alerts.CONSECUTIVE_CALL_FAILURES + 1
        categories = [category for category, _ in raised]
        assert alerts.MCP_UNREACHABLE in categories
        assert alerts.CALL_FAILURES not in categories
        (subject,) = {fields["subject_id"] for _, fields in raised}
        assert subject == SERVER


def _personal(monkeypatch: pytest.MonkeyPatch) -> None:
    """The caller connects with a credential of their own."""
    from fim_one.core.assembly.credentials import CredentialSource, ResolvedCredential

    async def _resolve(_db: Any, _principal: Any, servers: Any) -> list[Any]:
        return [
            ResolvedCredential(
                source=CredentialSource.PERSONAL, headers={"Authorization": "Bearer mine"}
            )
            for _ in servers
        ]

    monkeypatch.setattr(toolset, "resolve_credentials", _resolve)


class TestACallersOwnCredential:
    @pytest.mark.parametrize("status", [401, 403])
    async def test_refused_is_not_held_against_the_server(
        self,
        factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
        status: int,
    ) -> None:
        await _server(factory)
        _personal(monkeypatch)

        class _Refused(_DownClient):
            last_status = status

        await _open(factory, _Refused)

        assert await _records(factory) == []
        assert await _health(factory) == "unknown"

    async def test_a_server_that_is_down_still_counts(
        self, factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _server(factory)
        _personal(monkeypatch)

        await _open(factory, _DownClient)

        (record,) = await _records(factory)
        assert record.success is False


class TestTheCallFailureStreak:
    async def test_connection_failures_do_not_count_in_it(
        self,
        factory: async_sessionmaker[AsyncSession],
        raised: list[tuple[str, dict[str, Any]]],
    ) -> None:
        from fim_one.core.assembly.calls import call_recorder

        await _server(factory)
        for _ in range(alerts.CONSECUTIVE_CALL_FAILURES):
            toolset._connect_failure_recorded.clear()
            await _open(factory, _DownClient)
        raised.clear()

        # One failed tool call after the outage: a streak of one, not N + 1.
        record = call_recorder(_ctx(), kind="mcp")
        await record(
            mcp_server_id=SERVER,
            connector_name="search",
            action_name="echo",
            request_method="MCP",
            request_url="mcp://search/echo",
            success=False,
            error_message="boom",
        )
        assert [c for c, _ in raised if c == alerts.CALL_FAILURES] == []

        for _ in range(alerts.CONSECUTIVE_CALL_FAILURES - 1):
            await record(
                mcp_server_id=SERVER,
                connector_name="search",
                action_name="echo",
                request_method="MCP",
                request_url="mcp://search/echo",
                success=False,
                error_message="boom",
            )
        assert [c for c, _ in raised if c == alerts.CALL_FAILURES] == [alerts.CALL_FAILURES]
