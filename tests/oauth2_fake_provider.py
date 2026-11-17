"""An OAuth 2 authorization server and a protected MCP endpoint, in memory.

Served through ``httpx.MockTransport``; :func:`install` makes the OAuth
client's SSRF-safe client factory return a client bound to it, so no socket
is opened. It checks what a real server checks: the PKCE verifier against
the challenge, the redirect URI, the client, the resource indicator, and a
refresh token that has been revoked or rotated away.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

MCP_URL = "https://mcp.example.com/mcp"
ISSUER = "https://auth.example.com"
REDIRECT = "http://localhost:3000/oauth2/callback"


@dataclass
class FakeProvider:
    issuer: str = ISSUER
    mcp_url: str = MCP_URL
    # Whether the server answers the protected-resource metadata request.
    publishes_resource_metadata: bool = True
    supports_registration: bool = True
    supports_revocation: bool = True
    code_challenge_methods: list[str] = field(default_factory=lambda: ["S256"])
    expires_in: int = 3600
    rotate_refresh_tokens: bool = True
    # client_id -> (secret or None, redirect uris)
    clients: dict[str, tuple[str | None, list[str]]] = field(default_factory=dict)
    # code -> (client_id, challenge, redirect_uri, resource)
    codes: dict[str, tuple[str, str, str, str | None]] = field(default_factory=dict)
    access_tokens: set[str] = field(default_factory=set)
    refresh_tokens: set[str] = field(default_factory=set)
    revoked: list[str] = field(default_factory=list)
    requests: list[httpx.Request] = field(default_factory=list)
    token_requests: list[dict[str, str]] = field(default_factory=list)

    # -- what a browser would do ------------------------------------------------

    def approve(self, authorize_url: str) -> dict[str, str]:
        """The user approves at *authorize_url*: the query the provider redirects back with."""
        parsed = urlparse(authorize_url)
        assert f"{parsed.scheme}://{parsed.netloc}" == self.issuer
        params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        assert params["response_type"] == "code"
        assert params["code_challenge_method"] == "S256"
        client_id = params["client_id"]
        assert client_id in self.clients, "unknown client"
        assert params["redirect_uri"] in self.clients[client_id][1]
        code = secrets.token_urlsafe(16)
        self.codes[code] = (
            client_id,
            params["code_challenge"],
            params["redirect_uri"],
            params.get("resource"),
        )
        return {"code": code, "state": params["state"]}

    # -- the HTTP side ------------------------------------------------------------

    def _client_of(self, request: httpx.Request, form: dict[str, str]) -> str | None:
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("basic "):
            raw = base64.b64decode(auth[6:]).decode()
            client_id, _, secret = raw.partition(":")
            stored = self.clients.get(client_id)
            if stored is None or stored[0] != secret:
                return None
            return client_id
        client_id = form.get("client_id", "")
        stored = self.clients.get(client_id)
        if stored is None:
            return None
        if stored[0] is not None and form.get("client_secret") != stored[0]:
            return None
        return client_id

    def _issue(self) -> dict[str, Any]:
        access = "at-" + secrets.token_urlsafe(12)
        refresh = "rt-" + secrets.token_urlsafe(12)
        self.access_tokens.add(access)
        self.refresh_tokens.add(refresh)
        return {
            "access_token": access,
            "refresh_token": refresh,
            "token_type": "Bearer",
            "expires_in": self.expires_in,
            "scope": "tools",
        }

    def _token(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.token_requests.append(form)
        client_id = self._client_of(request, form)
        if client_id is None:
            return httpx.Response(401, json={"error": "invalid_client"})
        if form.get("grant_type") == "authorization_code":
            entry = self.codes.pop(form.get("code", ""), None)
            if entry is None or entry[0] != client_id:
                return httpx.Response(400, json={"error": "invalid_grant"})
            _, challenge, redirect_uri, resource = entry
            verifier = form.get("code_verifier", "")
            digest = hashlib.sha256(verifier.encode()).digest()
            if base64.urlsafe_b64encode(digest).rstrip(b"=").decode() != challenge:
                return httpx.Response(400, json={"error": "invalid_grant"})
            if form.get("redirect_uri") != redirect_uri or form.get("resource") != resource:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json=self._issue())
        if form.get("grant_type") == "refresh_token":
            token = form.get("refresh_token", "")
            if token not in self.refresh_tokens:
                return httpx.Response(400, json={"error": "invalid_grant"})
            answer = self._issue()
            if self.rotate_refresh_tokens:
                self.refresh_tokens.discard(token)
            else:
                self.refresh_tokens.discard(answer["refresh_token"])
                answer.pop("refresh_token")
            return httpx.Response(200, json=answer)
        return httpx.Response(400, json={"error": "unsupported_grant_type"})

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url).split("?")[0]
        mcp = urlparse(self.mcp_url)
        mcp_origin = f"{mcp.scheme}://{mcp.netloc}"
        if url == self.mcp_url:
            bearer = request.headers.get("authorization", "")[7:]
            if bearer in self.access_tokens:
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": 0, "result": {}})
            challenge = 'Bearer error="invalid_token"'
            if self.publishes_resource_metadata:
                challenge += (
                    f', resource_metadata="{mcp_origin}/.well-known/oauth-protected-resource{mcp.path}"'
                )
            return httpx.Response(401, headers={"WWW-Authenticate": challenge})
        if url.startswith(f"{mcp_origin}/.well-known/oauth-protected-resource"):
            if not self.publishes_resource_metadata:
                return httpx.Response(404)
            return httpx.Response(
                200,
                json={
                    "resource": self.mcp_url,
                    "authorization_servers": [self.issuer],
                    "scopes_supported": ["tools"],
                },
            )
        if url == f"{self.issuer}/.well-known/oauth-authorization-server":
            metadata: dict[str, Any] = {
                "issuer": self.issuer,
                "authorization_endpoint": f"{self.issuer}/authorize",
                "token_endpoint": f"{self.issuer}/token",
                "code_challenge_methods_supported": self.code_challenge_methods,
            }
            if self.supports_registration:
                metadata["registration_endpoint"] = f"{self.issuer}/register"
            if self.supports_revocation:
                metadata["revocation_endpoint"] = f"{self.issuer}/revoke"
            return httpx.Response(200, json=metadata)
        if url == f"{self.issuer}/register" and self.supports_registration:
            body = json.loads(request.content)
            client_id = "dyn-" + secrets.token_hex(4)
            self.clients[client_id] = (None, list(body["redirect_uris"]))
            return httpx.Response(
                201, json={"client_id": client_id, "token_endpoint_auth_method": "none"}
            )
        if url == f"{self.issuer}/token":
            return self._token(request)
        if url == f"{self.issuer}/revoke" and self.supports_revocation:
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            token = form.get("token", "")
            self.revoked.append(token)
            self.access_tokens.discard(token)
            self.refresh_tokens.discard(token)
            return httpx.Response(200)
        return httpx.Response(404)


def install(monkeypatch: pytest.MonkeyPatch, provider: FakeProvider) -> FakeProvider:
    """Route the OAuth client's requests to *provider*."""
    from fim_one.core.oauth2 import client as oauth_client

    def _factory(**kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("transport", None)
        return httpx.AsyncClient(transport=httpx.MockTransport(provider.handle), **kwargs)

    monkeypatch.setattr(oauth_client, "get_safe_async_client", _factory)
    return provider
