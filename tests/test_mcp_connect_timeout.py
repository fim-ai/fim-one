"""A server that accepts a request and never answers does not hang the connect.

``initialize`` and ``tools/list`` had no time limit of their own: the connect
call, and the chat turn that made it, waited for as long as the server stayed
silent.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

pytest.importorskip("mcp")

import mcp
from mcp.client import sse, stdio, streamable_http
from mcp.types import ListToolsResult, PaginatedRequestParams, Tool

from fim_one.core.mcp import MCPClient
from fim_one.core.mcp import client as client_module


class _Transport:
    async def __aenter__(self) -> tuple[None, None]:
        return None, None

    async def __aexit__(self, *exc: object) -> None:
        return None


def _serve(monkeypatch: pytest.MonkeyPatch, *, silent_on: str, closed: list[str]) -> None:
    """A server that never answers *silent_on* (``initialize``, ``first`` or ``second``)."""

    class _Session:
        def __init__(self, read: Any, write: Any) -> None:
            pass

        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *exc: object) -> None:
            closed.append("session")

        async def initialize(self) -> None:
            if silent_on == "initialize":
                await asyncio.Event().wait()

        async def list_tools(
            self, *, params: PaginatedRequestParams | None = None
        ) -> ListToolsResult:
            page = "second" if params else "first"
            if silent_on == page:
                await asyncio.Event().wait()
            return ListToolsResult(
                tools=[Tool(name=page, input_schema={"type": "object"})],
                next_cursor=None if params else "next",
            )

        async def call_tool(self, *args: object, **kwargs: object) -> None:
            return None

    monkeypatch.setattr(mcp, "ClientSession", _Session)
    for module, name in (
        (stdio, "stdio_client"),
        (sse, "sse_client"),
        (streamable_http, "streamable_http_client"),
    ):
        monkeypatch.setattr(module, name, lambda *args, **kwargs: _Transport())
    monkeypatch.setattr(client_module, "_validate_url", lambda url: None)


async def _connect(client: MCPClient, transport: str) -> list[str]:
    if transport == "stdio":
        tools = await client.connect_stdio("srv", "npx")
    elif transport == "sse":
        tools = await client.connect_sse("srv", "https://mcp.example.com/sse")
    else:
        tools = await client.connect_streamable_http("srv", "https://mcp.example.com/mcp")
    return [tool.name for tool in tools]


@pytest.mark.parametrize("transport", ["stdio", "sse", "streamable_http"])
@pytest.mark.parametrize(
    ("silent_on", "what"),
    [("initialize", "initialize"), ("first", "tools/list"), ("second", "tools/list")],
)
async def test_a_silent_server_ends_the_connect_with_a_timeout(
    monkeypatch: pytest.MonkeyPatch, transport: str, silent_on: str, what: str
) -> None:
    closed: list[str] = []
    _serve(monkeypatch, silent_on=silent_on, closed=closed)
    monkeypatch.setenv("MCP_CONNECT_TIMEOUT", "0.05")

    async with MCPClient() as client:
        with pytest.raises(TimeoutError, match=f"did not answer {what} within 0.05s"):
            await asyncio.wait_for(_connect(client, transport), timeout=5)

        # What the attempt opened is closed, and the turn is not left cancelled.
        assert closed == ["session"]
        assert "srv" not in client._sessions
        task = asyncio.current_task()
        assert task is not None and task.cancelling() == 0


async def test_a_server_that_answers_in_time_is_connected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve(monkeypatch, silent_on="never", closed=[])
    monkeypatch.setenv("MCP_CONNECT_TIMEOUT", "5")

    async with MCPClient() as client:
        assert await _connect(client, "sse") == ["srv__first", "srv__second"]


class TestConnectTimeoutSetting:
    def test_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("MCP_CONNECT_TIMEOUT", raising=False)
        assert client_module._connect_timeout() == 120.0

    def test_zero_means_no_limit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MCP_CONNECT_TIMEOUT", "0")
        assert client_module._connect_timeout() is None

    def test_not_a_number_falls_back_to_the_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MCP_CONNECT_TIMEOUT", "soon")
        assert client_module._connect_timeout() == 120.0

    async def test_no_limit_waits_for_the_server(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _serve(monkeypatch, silent_on="first", closed=[])
        monkeypatch.setenv("MCP_CONNECT_TIMEOUT", "0")

        async with MCPClient() as client:
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(_connect(client, "sse"), timeout=0.2)
