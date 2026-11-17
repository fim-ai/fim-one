"""Finding an MCP server's authorization server, and registering with it.

As the MCP authorization specification describes it:

1. The protected resource metadata (RFC 9728): the address named by
   ``resource_metadata`` in the ``WWW-Authenticate`` header of an
   unauthenticated request, else ``/.well-known/oauth-protected-resource``
   at the server's path, then at its root. It names the authorization
   server. A server that has none is taken to be its own authorization
   server (the 2025-03-26 revision).
2. The authorization server metadata (RFC 8414, then OpenID Connect
   discovery), at the well-known addresses derived from the issuer.
3. Dynamic client registration (RFC 7591) when the metadata has a
   ``registration_endpoint`` and no client id was configured.

Every request goes through :mod:`.client` (SSRF-safe, size and time limited).
"""

from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import urljoin, urlparse, urlunparse

from .client import OAuth2Error, get_json, post_json
from .config import OAuthClientConfig, check_endpoint, same_issuer

__all__ = ["canonical_resource", "discover_mcp_client", "register_client"]

logger = logging.getLogger(__name__)

_RESOURCE_METADATA = re.compile(r'resource_metadata\s*=\s*"([^"]+)"', re.IGNORECASE)
_INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 0,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "FIM One", "version": "1"},
    },
}


def _origin(url: str) -> str:
    parsed = urlparse(url)
    return urlunparse((parsed.scheme, parsed.netloc, "", "", "", ""))


def _path(url: str) -> str:
    return urlparse(url).path.rstrip("/")


def canonical_resource(url: str) -> str:
    """The MCP server's URL as its resource indicator: no query, no fragment."""
    parsed = urlparse(url)
    return urlunparse((parsed.scheme.lower(), parsed.netloc.lower(), parsed.path, "", "", ""))


async def _protected_resource_metadata(server_url: str) -> dict[str, Any] | None:
    candidates: list[str] = []
    try:
        status, _, headers = await post_json(
            server_url,
            _INITIALIZE,
            headers={"Accept": "application/json, text/event-stream"},
        )
    except (OAuth2Error, ValueError):
        status, headers = 0, {}
    if status == 401:
        match = _RESOURCE_METADATA.search(headers.get("www-authenticate", ""))
        if match:
            candidates.append(urljoin(server_url, match.group(1)))
    origin = _origin(server_url)
    path = _path(server_url)
    if path:
        candidates.append(f"{origin}/.well-known/oauth-protected-resource{path}")
    candidates.append(f"{origin}/.well-known/oauth-protected-resource")
    for candidate in dict.fromkeys(candidates):
        try:
            if check_endpoint(candidate, "resource metadata") is None:
                continue
        except ValueError:
            # Plain http away from this machine: not asked.
            continue
        try:
            status, body, _ = await get_json(candidate)
        except OAuth2Error:
            continue
        if status == 200 and body is not None:
            return body
    return None


def _as_metadata_candidates(issuer: str) -> list[str]:
    origin = _origin(issuer)
    path = _path(issuer)
    if path:
        return [
            f"{origin}/.well-known/oauth-authorization-server{path}",
            f"{origin}/.well-known/openid-configuration{path}",
            f"{origin}{path}/.well-known/openid-configuration",
        ]
    return [
        f"{origin}/.well-known/oauth-authorization-server",
        f"{origin}/.well-known/openid-configuration",
    ]


async def _authorization_server_metadata(issuer: str) -> dict[str, Any] | None:
    """The metadata *issuer* publishes about itself.

    RFC 8414 3.3: the ``issuer`` in the document must be the one it was
    fetched for. A document naming another server is refused (a server that
    lends its metadata to another is a mix-up in the making).
    """
    for candidate in _as_metadata_candidates(issuer):
        try:
            status, body, _ = await get_json(candidate)
        except OAuth2Error:
            continue
        if status == 200 and body is not None:
            if not same_issuer(body.get("issuer") if isinstance(body.get("issuer"), str) else None, issuer):
                raise OAuth2Error(
                    "oauth_discovery_failed",
                    "the authorization server metadata names another issuer",
                )
            return body
    return None


def _endpoint(metadata: dict[str, Any], key: str) -> str | None:
    value = metadata.get(key)
    if not isinstance(value, str):
        return None
    try:
        return check_endpoint(value, key)
    except ValueError:
        return None


async def discover_mcp_client(server_url: str, cfg: OAuthClientConfig) -> tuple[OAuthClientConfig, str | None]:
    """*cfg* with the endpoints the server's metadata names, and the registration endpoint.

    Endpoints the owner typed in are kept. Raises :class:`OAuth2Error`
    ``oauth_discovery_failed`` when no authorization server can be found
    and *cfg* does not name its endpoints itself.
    """
    resource = canonical_resource(server_url)
    prm = await _protected_resource_metadata(server_url)
    issuer: str | None = None
    if prm is not None:
        named = prm.get("resource")
        if isinstance(named, str) and named and _origin(named) != _origin(server_url):
            raise OAuth2Error(
                "oauth_discovery_failed",
                "the resource metadata names another server",
            )
        servers = prm.get("authorization_servers")
        if isinstance(servers, list):
            issuer = next((s for s in servers if isinstance(s, str) and s), None)
        if isinstance(named, str) and named:
            resource = named
    if issuer is None:
        issuer = _origin(server_url)
    try:
        check_endpoint(issuer, "authorization server")
    except ValueError as exc:
        raise OAuth2Error("oauth_discovery_failed", str(exc)) from exc

    metadata = await _authorization_server_metadata(issuer)
    if metadata is None:
        if prm is None and not cfg.authorization_endpoint:
            # The 2025-03-26 defaults: the server's origin serves all three.
            origin = _origin(server_url)
            metadata = {
                "authorization_endpoint": f"{origin}/authorize",
                "token_endpoint": f"{origin}/token",
                "registration_endpoint": f"{origin}/register",
            }
        else:
            metadata = {}
    methods = metadata.get("code_challenge_methods_supported")
    if isinstance(methods, list) and methods and "S256" not in methods:
        raise OAuth2Error(
            "oauth_discovery_failed", "the authorization server does not support PKCE S256"
        )
    found = cfg.with_updates(
        authorization_endpoint=cfg.authorization_endpoint
        or _endpoint(metadata, "authorization_endpoint"),
        token_endpoint=cfg.token_endpoint or _endpoint(metadata, "token_endpoint"),
        revocation_endpoint=cfg.revocation_endpoint or _endpoint(metadata, "revocation_endpoint"),
        resource=resource,
        issuer=metadata.get("issuer") if isinstance(metadata.get("issuer"), str) else issuer,
        issuer_defaulted=False,
        iss_supported=metadata.get("authorization_response_iss_parameter_supported") is True,
    )
    if not cfg.scope and prm is not None:
        scopes = prm.get("scopes_supported")
        if isinstance(scopes, list) and all(isinstance(s, str) for s in scopes) and scopes:
            found = found.with_updates(scope=" ".join(scopes)[:2000])
    if not found.authorization_endpoint or not found.token_endpoint:
        raise OAuth2Error(
            "oauth_discovery_failed", "no authorization server metadata was found"
        )
    return found, _endpoint(metadata, "registration_endpoint")


async def register_client(
    registration_endpoint: str,
    cfg: OAuthClientConfig,
    *,
    redirect_uri: str,
    client_name: str,
) -> OAuthClientConfig:
    """*cfg* with a client registered at *registration_endpoint* (RFC 7591)."""
    request: dict[str, Any] = {
        "client_name": client_name[:100],
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    if cfg.scope:
        request["scope"] = cfg.scope
    status, body, _ = await post_json(registration_endpoint, request)
    if status not in (200, 201) or body is None:
        raise OAuth2Error(
            "oauth_registration_failed", f"client registration answered HTTP {status}"
        )
    client_id = body.get("client_id")
    if not isinstance(client_id, str) or not client_id:
        raise OAuth2Error("oauth_registration_failed", "client registration gave no client_id")
    secret = body.get("client_secret")
    method = body.get("token_endpoint_auth_method")
    if method not in ("client_secret_basic", "client_secret_post", "none"):
        method = "client_secret_basic" if isinstance(secret, str) and secret else "none"
    return cfg.with_updates(
        client_id=client_id[:2000],
        client_secret=secret[:2000] if isinstance(secret, str) and secret else None,
        token_endpoint_auth_method=method,
        registered=True,
    )
