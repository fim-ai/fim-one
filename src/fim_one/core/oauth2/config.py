"""The OAuth 2 client of one connector or MCP server, as stored on its row.

``oauth_config`` (an encrypted JSON column) holds:

- ``client_id`` / ``client_secret``: typed in by the owner, or obtained by
  dynamic client registration (``registered`` is then true);
- ``authorization_endpoint``, ``token_endpoint``, ``revocation_endpoint``;
- ``scope``: space-separated, sent with the authorization request;
- ``token_endpoint_auth_method``: ``client_secret_basic``,
  ``client_secret_post`` or ``none`` (a public client, PKCE only);
- ``resource``: the RFC 8707 resource indicator sent with the authorization
  and token requests (an MCP server's URL);
- ``issuer``: the authorization server the endpoints were discovered from,
  or that the owner typed in; a callback's ``iss`` must match it;
- ``iss_supported``: the server's metadata says its answers carry ``iss``
  (RFC 9207), so a callback without one is refused.

An MCP server may leave the endpoints and the client empty: they are
discovered and, where the authorization server allows it, registered the
first time somebody authorizes (:mod:`.discovery`). A connector's owner
fills them in.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import urlparse

__all__ = [
    "AUTH_METHODS",
    "OAuthClientConfig",
    "check_endpoint",
    "is_loopback_host",
    "origin_of",
    "public_view",
    "same_issuer",
]

AUTH_METHODS = ("client_secret_basic", "client_secret_post", "none")
_MAX_FIELD = 2000


_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})


def is_loopback_host(host: str | None) -> bool:
    """Whether *host* is this machine, the one place plain http is accepted."""
    return (host or "").lower().strip("[]") in _LOOPBACK


def origin_of(url: str) -> str:
    """``scheme://host[:port]`` of *url*, lower-cased."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if ":" in host:
        host = f"[{host}]"
    port = f":{parsed.port}" if parsed.port else ""
    return f"{parsed.scheme.lower()}://{host}{port}"


def same_issuer(a: str | None, b: str | None) -> bool:
    """Whether two issuer identifiers name the same server (a trailing slash aside)."""
    return bool(a) and bool(b) and (a or "").rstrip("/") == (b or "").rstrip("/")


def check_endpoint(url: str | None, what: str) -> str | None:
    """*url* stripped, or ``None`` when blank; :class:`ValueError` when it is not usable.

    An endpoint must be an https address (plain http only on this machine:
    ``localhost``, ``127.0.0.1``, ``::1``) with a host and no user-info or
    fragment. Whether its host may be reached is decided when it is called
    (the SSRF-safe client).
    """
    if url is None:
        return None
    url = url.strip()
    if not url:
        return None
    if len(url) > _MAX_FIELD:
        raise ValueError(f"{what} is too long")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"{what} must be an http or https address")
    if parsed.scheme == "http" and not is_loopback_host(parsed.hostname):
        raise ValueError(f"{what} must be an https address")
    if parsed.username or parsed.password:
        raise ValueError(f"{what} may not carry user credentials")
    if parsed.fragment:
        raise ValueError(f"{what} may not have a fragment")
    return url


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text[:_MAX_FIELD] or None


@dataclass(frozen=True)
class OAuthClientConfig:
    client_id: str | None = None
    client_secret: str | None = None
    authorization_endpoint: str | None = None
    token_endpoint: str | None = None
    revocation_endpoint: str | None = None
    scope: str | None = None
    token_endpoint_auth_method: str | None = None
    resource: str | None = None
    issuer: str | None = None
    # The issuer was not given: it is the origin of the authorization
    # endpoint, and a callback's ``iss`` is held to that origin.
    issuer_defaulted: bool = False
    iss_supported: bool = False
    registered: bool = False

    @classmethod
    def from_stored(cls, value: Any) -> OAuthClientConfig:
        """Read a stored ``oauth_config``; anything malformed reads as empty."""
        if not isinstance(value, dict):
            return cls()
        method = _text(value.get("token_endpoint_auth_method"))
        return cls(
            client_id=_text(value.get("client_id")),
            client_secret=_text(value.get("client_secret")),
            authorization_endpoint=_text(value.get("authorization_endpoint")),
            token_endpoint=_text(value.get("token_endpoint")),
            revocation_endpoint=_text(value.get("revocation_endpoint")),
            scope=_text(value.get("scope")),
            token_endpoint_auth_method=method if method in AUTH_METHODS else None,
            resource=_text(value.get("resource")),
            issuer=_text(value.get("issuer")),
            issuer_defaulted=bool(value.get("issuer_defaulted")),
            iss_supported=bool(value.get("iss_supported")),
            registered=bool(value.get("registered")),
        )

    @classmethod
    def from_owner_input(
        cls, value: dict[str, Any] | None, *, previous: OAuthClientConfig | None = None
    ) -> OAuthClientConfig:
        """The config an owner submitted, checked; :class:`ValueError` names the bad field.

        ``client_secret`` left out (or ``None``) keeps the stored one; an
        empty string clears it. What discovery and registration filled in is
        kept unless the owner replaces it.
        """
        value = value or {}
        before = previous or cls()
        method = _text(value.get("token_endpoint_auth_method"))
        if method is not None and method not in AUTH_METHODS:
            raise ValueError("token_endpoint_auth_method is not supported")
        secret_in = value.get("client_secret")
        secret = before.client_secret if secret_in is None else _text(secret_in)
        client_id = _text(value.get("client_id"))
        # Typing a client id of one's own replaces a registered client.
        registered = before.registered and (client_id is None or client_id == before.client_id)
        authorization_endpoint = check_endpoint(
            value.get("authorization_endpoint"), "authorization_endpoint"
        )
        if "issuer" in value:
            issuer = check_endpoint(value.get("issuer"), "issuer")
            iss_supported = False
            defaulted = False
        else:
            issuer, iss_supported = before.issuer, before.iss_supported
            defaulted = before.issuer_defaulted
        if defaulted or issuer is None:
            # Nobody said which server issues the codes: the one the browser
            # is sent to does, and an answer naming another is refused.
            issuer = origin_of(authorization_endpoint) if authorization_endpoint else None
            defaulted = issuer is not None
        return cls(
            client_id=client_id or (before.client_id if before.registered else None),
            client_secret=secret,
            authorization_endpoint=authorization_endpoint,
            token_endpoint=check_endpoint(value.get("token_endpoint"), "token_endpoint"),
            revocation_endpoint=check_endpoint(
                value.get("revocation_endpoint"), "revocation_endpoint"
            ),
            scope=_text(value.get("scope")),
            token_endpoint_auth_method=method,
            resource=before.resource,
            # Typed in for a connector; an MCP server's is discovered, and its
            # form does not send one.
            issuer=issuer,
            issuer_defaulted=defaulted,
            iss_supported=iss_supported,
            registered=registered,
        )

    def to_stored(self) -> dict[str, Any]:
        stored: dict[str, Any] = {
            key: getattr(self, key)
            for key in (
                "client_id",
                "client_secret",
                "authorization_endpoint",
                "token_endpoint",
                "revocation_endpoint",
                "scope",
                "token_endpoint_auth_method",
                "resource",
                "issuer",
            )
            if getattr(self, key) is not None
        }
        if self.registered:
            stored["registered"] = True
        if self.iss_supported:
            stored["iss_supported"] = True
        if self.issuer_defaulted:
            stored["issuer_defaulted"] = True
        return stored

    @property
    def expected_issuer(self) -> tuple[str | None, bool]:
        """The issuer a callback's ``iss`` must name, and whether only its origin counts.

        A config stored before the issuer was defaulted falls back to the
        authorization endpoint's origin as well.
        """
        if self.issuer:
            return self.issuer, self.issuer_defaulted
        if self.authorization_endpoint:
            return origin_of(self.authorization_endpoint), True
        return None, False

    @property
    def ready(self) -> bool:
        """Whether an authorization can be started without discovery."""
        return bool(self.client_id and self.authorization_endpoint and self.token_endpoint)

    @property
    def auth_method(self) -> str:
        if self.token_endpoint_auth_method:
            return self.token_endpoint_auth_method
        return "client_secret_basic" if self.client_secret else "none"

    def with_updates(self, **changes: Any) -> OAuthClientConfig:
        return replace(self, **changes)


def public_view(value: Any) -> dict[str, Any] | None:
    """What of a stored ``oauth_config`` the owner is shown: everything but the secret."""
    if value is None:
        return None
    cfg = OAuthClientConfig.from_stored(value)
    view = cfg.to_stored()
    view.pop("client_secret", None)
    view["has_client_secret"] = bool(cfg.client_secret)
    view["registered"] = cfg.registered
    view["iss_supported"] = cfg.iss_supported
    view["issuer_defaulted"] = cfg.issuer_defaulted
    return view
