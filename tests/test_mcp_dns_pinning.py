"""MCP SSE / Streamable HTTP connections are pinned to an address that was checked.

``validate_url`` resolves the server's name once before connecting; the MCP
SDK then resolves it again for every connection. A name that answers with a
public address first and an internal one next (DNS rebinding) must not reach
the internal address.
"""

from __future__ import annotations

import socket
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import patch

import httpx2
import pytest

from fim_one.core.mcp.client import MCPClient
from fim_one.core.mcp.safe_http import SSRFSafeHttpx2Transport, safe_mcp_http_client

PUBLIC = "93.184.216.34"
METADATA = "169.254.169.254"


def _answers(*ips: str) -> Any:
    """``getaddrinfo`` that gives each successive call the next address."""
    queue = list(ips)

    def _getaddrinfo(host: str, *_args: Any, **_kwargs: Any) -> list[Any]:
        ip = queue.pop(0) if len(queue) > 1 else queue[0]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))]

    return _getaddrinfo


class _Sent:
    """Stands in for the network: records where each request would go."""

    def __init__(self) -> None:
        self.requests: list[httpx2.Request] = []

    @property
    def handler(self) -> Any:
        async def _handle(_transport: Any, request: httpx2.Request) -> httpx2.Response:
            self.requests.append(request)
            return httpx2.Response(200, request=request)

        return _handle


class TestSafeTransport:
    async def test_a_name_that_rebinds_to_an_internal_address_is_refused(self) -> None:
        sent = _Sent()
        with (
            patch("fim_one.core.security.ssrf.socket.getaddrinfo", _answers(PUBLIC, METADATA)),
            patch.object(httpx2.AsyncHTTPTransport, "handle_async_request", sent.handler),
        ):
            async with safe_mcp_http_client() as client:
                await client.post("https://rebind.example.test/mcp", json={})
                with pytest.raises(ValueError, match="public address"):
                    await client.post("https://rebind.example.test/mcp", json={})

        assert len(sent.requests) == 1
        first = sent.requests[0]
        assert first.url.host == PUBLIC
        assert first.headers["host"] == "rebind.example.test"
        assert first.extensions["sni_hostname"] == "rebind.example.test"

    async def test_an_internal_ip_literal_is_refused(self) -> None:
        sent = _Sent()
        with patch.object(httpx2.AsyncHTTPTransport, "handle_async_request", sent.handler):
            async with safe_mcp_http_client() as client:
                with pytest.raises(ValueError, match="private/internal"):
                    await client.get(f"http://{METADATA}/latest/meta-data/")
        assert sent.requests == []

    def test_the_client_ignores_environment_proxies(self) -> None:
        client = safe_mcp_http_client(headers={"Authorization": "Bearer t"})
        assert client.trust_env is False
        assert isinstance(client._transport, SSRFSafeHttpx2Transport)
        assert client.headers["Authorization"] == "Bearer t"


class TestMcpClientUsesThePinnedClient:
    async def test_sse_passes_the_safe_factory_to_the_sdk(self) -> None:
        seen: dict[str, Any] = {}

        @asynccontextmanager
        async def _sse_client(url: str, **kwargs: Any) -> Any:
            seen.update(kwargs)
            raise ConnectionError("stop here")
            yield  # pragma: no cover

        client = MCPClient()
        with (
            patch("mcp.client.sse.sse_client", _sse_client),
            patch("fim_one.core.mcp.client._validate_url"),
            pytest.raises(ConnectionError),
        ):
            await client.connect_sse(name="remote", url="https://mcp.example.test/sse")
        await client.disconnect_all()

        assert seen["httpx_client_factory"].func is safe_mcp_http_client

    async def test_streamable_http_uses_the_pinned_transport(self) -> None:
        seen: dict[str, Any] = {}

        @asynccontextmanager
        async def _transport(url: str, *, http_client: Any = None, **_kw: Any) -> Any:
            seen["client"] = http_client
            raise ConnectionError("stop here")
            yield  # pragma: no cover

        client = MCPClient()
        with (
            patch("mcp.client.streamable_http.streamable_http_client", _transport),
            patch("fim_one.core.mcp.client._validate_url"),
            pytest.raises(ConnectionError),
        ):
            await client.connect_streamable_http(
                name="remote", url="https://mcp.example.test/mcp"
            )
        await client.disconnect_all()

        assert isinstance(seen["client"]._transport, SSRFSafeHttpx2Transport)
        assert seen["client"].trust_env is False


class TestEndToEnd:
    async def test_after_the_check_passes_a_rebound_name_never_reaches_loopback(self) -> None:
        """The URL check saw a public address; the connection then resolves to loopback."""
        import asyncio

        hits: list[bool] = []

        async def _server(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            hits.append(True)
            writer.close()

        server = await asyncio.start_server(_server, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        client = MCPClient()
        try:
            with (
                # The check before connecting got the public answer and passed.
                patch("fim_one.core.mcp.client._validate_url"),
                # Every later lookup gets the internal one.
                patch("fim_one.core.security.ssrf.socket.getaddrinfo", _answers("127.0.0.1")),
                pytest.raises(Exception),  # noqa: B017 - any refusal; the point is no request
            ):
                await asyncio.wait_for(
                    client.connect_streamable_http(
                        name="rebind", url=f"http://rebind.example.test:{port}/mcp"
                    ),
                    15,
                )
        finally:
            await client.disconnect_all()
            server.close()
            await server.wait_closed()

        assert hits == []
