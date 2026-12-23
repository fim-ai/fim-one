"""SSRF-safe ``httpx2`` clients for the MCP SSE and Streamable HTTP transports.

The MCP SDK talks HTTP through ``httpx2``, not the ``httpx`` that
:func:`fim_one.core.security.get_safe_async_client` wraps. Checking the URL
once before connecting is not enough: the SDK resolves the host name again
for every new connection, so a name that answers with a public address for
the check and an internal one a moment later (DNS rebinding) would reach the
internal host. The transport here resolves the name itself on every request,
refuses any private or internal address, and connects to the address it
checked, the way :class:`fim_one.core.security.ssrf.SSRFSafeTransport` does
for ``httpx``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import httpx2

from fim_one.core.security.ssrf import _is_ip_literal, _resolve_and_pin, is_private_ip

__all__ = ["SSRFSafeHttpx2Transport", "safe_mcp_http_client"]

# The MCP SDK's own defaults (``mcp.shared._httpx_utils``): 30 s for
# connect/write/pool, 300 s to read, since a server may hold a stream open.
_DEFAULT_TIMEOUT = httpx2.Timeout(30.0, read=300.0)


class SSRFSafeHttpx2Transport(httpx2.AsyncHTTPTransport):
    """``httpx2`` transport that pins each request to an address it checked.

    The hostname is resolved on every request; if any address it resolves to
    is private or internal the request is refused, otherwise the request is
    sent to that address, with the original name kept for the ``Host``
    header and for TLS (SNI and certificate verification). An IP-literal host
    is checked against the same blocklist.
    """

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        host = request.url.host
        if host and _is_ip_literal(host):
            if is_private_ip(host):
                raise ValueError(f"SSRF blocked: '{host}' is a private/internal address")
        elif host:
            # getaddrinfo blocks; keep it off the event loop.
            ip = await asyncio.to_thread(_resolve_and_pin, host)
            request.url = request.url.copy_with(host=ip)
            request.extensions["sni_hostname"] = host
            if "host" not in request.headers:
                request.headers["host"] = host
        return await super().handle_async_request(request)


def safe_mcp_http_client(
    headers: dict[str, str] | None = None,
    timeout: httpx2.Timeout | None = None,
    auth: httpx2.Auth | None = None,
    *,
    on_response: Callable[[httpx2.Response], Awaitable[None]] | None = None,
) -> httpx2.AsyncClient:
    """An ``httpx2.AsyncClient`` for an MCP server at a user-supplied URL.

    Matches the SDK's ``McpHttpClientFactory`` signature, so it can be passed
    to ``sse_client(httpx_client_factory=...)`` as well as built directly for
    ``streamable_http_client(http_client=...)``.

    Proxy settings and ``.netrc`` credentials from the environment are not
    used (``trust_env=False``): a request sent through a proxy would be
    resolved by the proxy, past the address check. *on_response* is called
    with every response.
    """
    return httpx2.AsyncClient(
        transport=SSRFSafeHttpx2Transport(),
        trust_env=False,
        headers=headers or {},
        timeout=timeout if timeout is not None else _DEFAULT_TIMEOUT,
        auth=auth,
        event_hooks={"response": [on_response]} if on_response is not None else None,
    )
