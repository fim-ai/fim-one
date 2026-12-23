"""Tests for the MCP (Model Context Protocol) client integration."""

from __future__ import annotations

import asyncio
import sys
import types
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from fim_one.core.mcp.adapter import (
    CANCELLED_MESSAGE,
    CUT_OFF_MESSAGE,
    MCPCallError,
    MCPCallTimeoutError,
    MCPToolAdapter,
)
from fim_one.core.mcp.client import MCPClient
from fim_one.core.tool import Tool, ToolRegistry

# ---------------------------------------------------------------------------
# Fake MCP result types for testing the adapter
# ---------------------------------------------------------------------------


@dataclass
class FakeTextContent:
    type: str = "text"
    text: str = "hello world"


@dataclass
class FakeBinaryContent:
    type: str = "image"
    data: bytes = b"\x89PNG"


@dataclass
class FakeCallToolResult:
    content: list[Any] = field(default_factory=lambda: [FakeTextContent()])
    isError: bool = False  # noqa: N815  # MCP 1.x attribute name


# ======================================================================
# MCPToolAdapter
# ======================================================================


class TestMCPToolAdapter:
    """Tests for the ``MCPToolAdapter`` class."""

    @pytest.fixture()
    def mock_call_fn(self) -> AsyncMock:
        call_fn = AsyncMock()
        call_fn.return_value = FakeCallToolResult()
        return call_fn

    @pytest.fixture()
    def adapter(self, mock_call_fn: AsyncMock) -> MCPToolAdapter:
        return MCPToolAdapter(
            server_name="test_server",
            tool_def={
                "name": "read_file",
                "description": "Read a file from disk.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "File path."},
                    },
                    "required": ["path"],
                },
            },
            call_fn=mock_call_fn,
        )

    def test_name_is_prefixed(self, adapter: MCPToolAdapter) -> None:
        assert adapter.name == "test_server__read_file"

    def test_description(self, adapter: MCPToolAdapter) -> None:
        assert adapter.description == "Read a file from disk."

    def test_parameters_schema(self, adapter: MCPToolAdapter) -> None:
        schema = adapter.parameters_schema
        assert schema["type"] == "object"
        assert "path" in schema["properties"]

    def test_implements_tool_protocol(self, adapter: MCPToolAdapter) -> None:
        assert isinstance(adapter, Tool)

    async def test_run_calls_mcp_server(
        self, adapter: MCPToolAdapter, mock_call_fn: AsyncMock
    ) -> None:
        result = await adapter.run(path="/tmp/test.txt")
        mock_call_fn.assert_awaited_once_with("read_file", {"path": "/tmp/test.txt"})
        assert result == "hello world"

    async def test_run_with_error_result(
        self, adapter: MCPToolAdapter, mock_call_fn: AsyncMock
    ) -> None:
        mock_call_fn.return_value = FakeCallToolResult(
            content=[FakeTextContent(text="file not found")],
            isError=True,
        )
        result = await adapter.run(path="/nonexistent")
        assert result.startswith("[MCP Error]")
        assert "file not found" in result

    async def test_run_with_mcp2_error_flag(
        self, adapter: MCPToolAdapter, mock_call_fn: AsyncMock
    ) -> None:
        """mcp 2.x renamed the tool-error flag from ``isError`` to ``is_error``."""
        mock_call_fn.return_value = types.SimpleNamespace(
            content=[FakeTextContent(text="rejected")],
            is_error=True,
        )
        result = await adapter.run(path="/nope")
        assert result.startswith("[MCP Error]")
        assert "rejected" in result

    async def test_run_with_binary_content(
        self, adapter: MCPToolAdapter, mock_call_fn: AsyncMock
    ) -> None:
        mock_call_fn.return_value = FakeCallToolResult(
            content=[FakeBinaryContent()],
            isError=False,
        )
        result = await adapter.run(path="/image.png")
        assert "[image:" in result
        assert "bytes]" in result

    async def test_run_with_mixed_content(
        self, adapter: MCPToolAdapter, mock_call_fn: AsyncMock
    ) -> None:
        mock_call_fn.return_value = FakeCallToolResult(
            content=[
                FakeTextContent(text="line 1"),
                FakeTextContent(text="line 2"),
            ],
            isError=False,
        )
        result = await adapter.run(path="/multi.txt")
        assert "line 1" in result
        assert "line 2" in result
        assert result == "line 1\nline 2"

    async def test_run_with_empty_content(
        self, adapter: MCPToolAdapter, mock_call_fn: AsyncMock
    ) -> None:
        mock_call_fn.return_value = FakeCallToolResult(content=[], isError=False)
        result = await adapter.run(path="/empty")
        assert result == ""

    def test_default_schema_when_missing(self, mock_call_fn: AsyncMock) -> None:
        adapter = MCPToolAdapter(
            server_name="s",
            tool_def={"name": "bare_tool"},
            call_fn=mock_call_fn,
        )
        assert adapter.parameters_schema == {"type": "object", "properties": {}}

    def test_default_description_when_missing(self, mock_call_fn: AsyncMock) -> None:
        adapter = MCPToolAdapter(
            server_name="s",
            tool_def={"name": "bare_tool"},
            call_fn=mock_call_fn,
        )
        assert adapter.description == ""

    def test_repr(self, adapter: MCPToolAdapter) -> None:
        r = repr(adapter)
        assert "test_server__read_file" in r
        assert "read_file" in r


class TestCallsThatEndWithoutAnAnswer:
    @staticmethod
    def _recorded(call_fn: Any) -> tuple[MCPToolAdapter, AsyncMock]:
        adapter = MCPToolAdapter(server_name="s", tool_def={"name": "slow"}, call_fn=call_fn)
        record = AsyncMock()
        adapter.record_calls(record, server_id="srv")
        return adapter, record

    @pytest.mark.parametrize("code", [-32001, 408])
    async def test_the_servers_time_limit_is_reported_as_a_timeout(self, code: int) -> None:
        exc = RuntimeError("Timed out while waiting for response")
        exc.error = types.SimpleNamespace(code=code)  # type: ignore[attr-defined]
        adapter, record = self._recorded(AsyncMock(side_effect=exc))
        with pytest.raises(MCPCallTimeoutError, match="Timed out") as caught:
            await adapter.run()
        assert caught.value.timed_out is True
        assert "Timed out" in record.await_args.kwargs["error_message"]

    async def test_a_servers_own_error_with_the_same_code_is_not_a_timeout(self) -> None:
        exc = RuntimeError("Session not found")
        exc.error = types.SimpleNamespace(code=-32001)  # type: ignore[attr-defined]
        adapter, _ = self._recorded(AsyncMock(side_effect=exc))
        with pytest.raises(RuntimeError, match="Session not found") as caught:
            await adapter.run()
        assert not isinstance(caught.value, MCPCallTimeoutError)

    async def test_another_error_is_not_a_timeout(self) -> None:
        exc = RuntimeError("no such tool")
        exc.error = types.SimpleNamespace(code=-32601)  # type: ignore[attr-defined]
        adapter, _ = self._recorded(AsyncMock(side_effect=exc))
        with pytest.raises(RuntimeError) as caught:
            await adapter.run()
        assert not isinstance(caught.value, MCPCallTimeoutError)
        assert MCPCallError.timed_out is False

    async def test_a_call_its_caller_stopped_is_recorded_as_that(self) -> None:
        started = asyncio.Event()

        async def hang(*_: Any, **__: Any) -> None:
            started.set()
            await asyncio.sleep(60)

        adapter, record = self._recorded(hang)
        task = asyncio.create_task(adapter.run())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert record.await_args.kwargs["error_message"] == CANCELLED_MESSAGE

    async def test_a_call_its_caller_stopped_raises_no_alert(self) -> None:
        adapter, record = self._recorded(AsyncMock(side_effect=asyncio.CancelledError))
        with pytest.raises(asyncio.CancelledError):
            await adapter.run()
        assert record.await_args.kwargs["alert_on_failure"] is False

    async def test_a_call_cut_off_by_the_agent_loops_limit_is_a_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fim_one.core.agent import react

        async def hang(*_: Any, **__: Any) -> None:
            await asyncio.sleep(60)

        adapter, record = self._recorded(hang)
        monkeypatch.setattr(react, "_TOOL_TIMEOUT_SECONDS", 0.1)
        with pytest.raises(TimeoutError):
            await react.ReActAgent._run_tool_guarded(adapter, "s__slow", {})
        assert record.await_args.kwargs["error_message"] == CUT_OFF_MESSAGE
        assert "alert_on_failure" not in record.await_args.kwargs

    async def test_the_meta_tool_passes_a_timeout_on(self) -> None:
        from fim_one.core.mcp.meta_tool import MCPServerMetaTool, MCPServerStub, MCPToolStub

        exc = RuntimeError("Timed out while waiting for response")
        exc.error = types.SimpleNamespace(code=-32001)  # type: ignore[attr-defined]
        adapter, _ = self._recorded(AsyncMock(side_effect=exc))
        stub = MCPServerStub(
            name="s", description="", tool_count=1, tools=[MCPToolStub(name="slow", description="", input_schema={})]
        )
        tool = MCPServerMetaTool(stubs=[stub], adapters={"s": {"slow": adapter}})
        with pytest.raises(MCPCallTimeoutError):
            await tool.run(subcommand="call", server="s", tool="slow", parameters={})


# ======================================================================
# MCPToolAdapter + ToolRegistry integration
# ======================================================================


class TestMCPToolRegistryIntegration:
    """Verify MCP tool adapters integrate correctly with the ToolRegistry."""

    async def test_register_and_lookup(self) -> None:
        call_fn = AsyncMock(return_value=FakeCallToolResult())
        adapter = MCPToolAdapter(
            server_name="fs",
            tool_def={
                "name": "list_dir",
                "description": "List directory contents.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                },
            },
            call_fn=call_fn,
        )
        registry = ToolRegistry()
        registry.register(adapter)

        assert "fs__list_dir" in registry
        tool = registry.get("fs__list_dir")
        assert tool is not None
        assert tool.name == "fs__list_dir"

    async def test_openai_tools_format(self) -> None:
        call_fn = AsyncMock(return_value=FakeCallToolResult())
        adapter = MCPToolAdapter(
            server_name="db",
            tool_def={
                "name": "query",
                "description": "Run a SQL query.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"sql": {"type": "string"}},
                    "required": ["sql"],
                },
            },
            call_fn=call_fn,
        )
        registry = ToolRegistry()
        registry.register(adapter)

        openai_tools = registry.to_openai_tools()
        assert len(openai_tools) == 1
        func = openai_tools[0]["function"]
        assert func["name"] == "db__query"
        assert func["description"] == "Run a SQL query."
        assert "sql" in func["parameters"]["properties"]

    async def test_multiple_servers_no_collision(self) -> None:
        call_fn = AsyncMock(return_value=FakeCallToolResult())
        adapter_a = MCPToolAdapter(
            server_name="server_a",
            tool_def={"name": "run", "description": "A", "inputSchema": {}},
            call_fn=call_fn,
        )
        adapter_b = MCPToolAdapter(
            server_name="server_b",
            tool_def={"name": "run", "description": "B", "inputSchema": {}},
            call_fn=call_fn,
        )
        registry = ToolRegistry()
        registry.register(adapter_a)
        registry.register(adapter_b)

        assert len(registry) == 2
        assert "server_a__run" in registry
        assert "server_b__run" in registry


# ======================================================================
# MCPClient
# ======================================================================


class TestMCPClient:
    """Tests for the ``MCPClient`` class."""

    def test_initial_state(self) -> None:
        client = MCPClient()
        assert client.connected_servers == []
        assert "MCPClient" in repr(client)

    async def test_disconnect_all_on_empty_client(self) -> None:
        """disconnect_all should be safe to call even with no connections."""
        client = MCPClient()
        await client.disconnect_all()
        assert client.connected_servers == []

    async def test_context_manager(self) -> None:
        """The client should be usable as an async context manager."""
        async with MCPClient() as client:
            assert client.connected_servers == []
        # After exit, should be cleaned up
        assert client.connected_servers == []

    async def test_streamable_http_uses_mcp2_transport(self) -> None:
        """mcp 2 yields a 2-tuple and takes headers on an httpx2 client."""
        captured: dict[str, Any] = {}

        class _Session:
            def __init__(self, read: object, write: object) -> None:
                captured["streams"] = (read, write)

            async def __aenter__(self) -> _Session:
                return self

            async def __aexit__(self, *_exc: object) -> None:
                return None

            async def initialize(self) -> None:
                return None

            async def list_tools(self) -> Any:
                tool = types.SimpleNamespace(
                    name="echo",
                    description="Echo",
                    input_schema={
                        "type": "object",
                        "properties": {"q": {"type": "string"}},
                    },
                )
                return types.SimpleNamespace(tools=[tool])

            async def call_tool(self, *_args: object, **_kwargs: object) -> None:
                return None

        class _AsyncClient:
            def __init__(
                self,
                *,
                headers: dict[str, str] | None = None,
                timeout: object = None,
                trust_env: bool = True,
                event_hooks: object = None,
            ) -> None:
                self.headers = headers or {}
                self.timeout = timeout
                # No proxy from the environment (it would receive the headers).
                assert trust_env is False

            async def __aenter__(self) -> _AsyncClient:
                return self

            async def __aexit__(self, *_exc: object) -> None:
                return None

        class _Timeout:
            def __init__(self, *args: object, **kwargs: object) -> None:
                self.args = args
                self.kwargs = kwargs

        @asynccontextmanager
        async def _transport(
            url: str,
            *,
            http_client: _AsyncClient | None = None,
            **kwargs: object,
        ):
            captured["url"] = url
            captured["headers"] = dict(http_client.headers) if http_client is not None else None
            captured["kwargs"] = kwargs
            yield "read-stream", "write-stream"

        mcp_mod = types.ModuleType("mcp")
        mcp_mod.ClientSession = _Session
        client_mod = types.ModuleType("mcp.client")
        stream_mod = types.ModuleType("mcp.client.streamable_http")
        stream_mod.streamable_http_client = _transport
        httpx2_mod = types.ModuleType("httpx2")
        httpx2_mod.AsyncClient = _AsyncClient
        httpx2_mod.Timeout = _Timeout
        # The client for a user-supplied URL comes from the SSRF-safe factory.
        safe_mod = types.ModuleType("fim_one.core.mcp.safe_http")

        def _safe_client(
            headers: dict[str, str] | None = None,
            timeout: object = None,
            *,
            on_response: object = None,
        ) -> _AsyncClient:
            captured["safe_client"] = True
            return _AsyncClient(
                headers=headers,
                timeout=timeout,
                trust_env=False,
                event_hooks={"response": [on_response]},
            )

        safe_mod.safe_mcp_http_client = _safe_client

        client = MCPClient()
        with (
            patch.dict(
                sys.modules,
                {
                    "mcp": mcp_mod,
                    "mcp.client": client_mod,
                    "mcp.client.streamable_http": stream_mod,
                    "httpx2": httpx2_mod,
                    "fim_one.core.mcp.safe_http": safe_mod,
                },
            ),
            patch("fim_one.core.mcp.client._validate_url"),
        ):
            tools = await client.connect_streamable_http(
                name="remote",
                url="https://mcp.example.com/mcp",
                headers={"Authorization": "Bearer t"},
            )

        assert captured["url"] == "https://mcp.example.com/mcp"
        assert captured["headers"] == {"Authorization": "Bearer t"}
        assert captured["safe_client"] is True
        assert captured["streams"] == ("read-stream", "write-stream")
        assert "get_session_id" not in captured["kwargs"]
        assert len(tools) == 1
        assert tools[0].name == "remote__echo"
        assert tools[0].parameters_schema["properties"]["q"]["type"] == "string"
        await client.disconnect_all()

    async def test_sse_passes_the_pinned_client_factory(self) -> None:
        from fim_one.core.mcp.safe_http import safe_mcp_http_client

        captured: dict[str, Any] = {}

        @asynccontextmanager
        async def _sse(url: str, **kwargs: object):
            captured["url"] = url
            captured["factory"] = kwargs.get("httpx_client_factory")
            raise RuntimeError("stop after recording the factory")
            yield "read", "write"  # pragma: no cover

        mcp_mod = types.ModuleType("mcp")
        mcp_mod.ClientSession = object
        client_mod = types.ModuleType("mcp.client")
        sse_mod = types.ModuleType("mcp.client.sse")
        sse_mod.sse_client = _sse

        client = MCPClient()
        with (
            patch.dict(
                sys.modules,
                {"mcp": mcp_mod, "mcp.client": client_mod, "mcp.client.sse": sse_mod},
            ),
            patch("fim_one.core.mcp.client._validate_url"),
            pytest.raises(RuntimeError, match="stop after recording"),
        ):
            await client.connect_sse("remote", "https://mcp.example.com/sse")

        assert captured["url"] == "https://mcp.example.com/sse"
        assert captured["factory"].func is safe_mcp_http_client
