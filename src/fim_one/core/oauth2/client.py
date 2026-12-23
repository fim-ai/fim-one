"""The OAuth 2 client both connectors and MCP servers use.

Authorization code with PKCE (S256), token refresh and revocation
(RFC 7009), against endpoints from :class:`.config.OAuthClientConfig`.

Every request goes through the SSRF-safe client (each connection's address
is checked and DNS pinned), follows no redirect, is given
:data:`REQUEST_DEADLINE_SECONDS` in all and has its answer read up to
:data:`MAX_RESPONSE_BYTES`. No message raised from here, and nothing logged,
holds a token, a code, a verifier or a client secret: :class:`OAuth2Error`
carries an error code and the provider's ``error`` code, never its body.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote, urlencode, urlparse, urlunparse

import httpx

from fim_one.core.security.ssrf import get_safe_async_client

from .config import OAuthClientConfig, is_loopback_host

__all__ = [
    "MAX_RESPONSE_BYTES",
    "REQUEST_DEADLINE_SECONDS",
    "OAuth2Error",
    "TokenSet",
    "authorization_url",
    "exchange_code",
    "get_json",
    "new_pkce_pair",
    "post_json",
    "refresh_tokens",
    "revoke_token",
]

logger = logging.getLogger(__name__)

REQUEST_DEADLINE_SECONDS = 15.0
MAX_RESPONSE_BYTES = 1_000_000
_TIMEOUT = httpx.Timeout(10.0, connect=5.0)


class OAuth2Error(Exception):
    """An OAuth 2 exchange failed.

    ``code`` is one of ``oauth_provider_unreachable``, ``oauth_provider_error``
    (a malformed or unexpected answer), ``oauth_invalid_grant`` (the code or
    the refresh token was refused: authorize again) or ``oauth_not_configured``.
    ``provider_error`` is the provider's own ``error`` code, when it sent one.
    The message never quotes a token or a response body.
    """

    def __init__(self, code: str, message: str, *, provider_error: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.provider_error = provider_error


@dataclass(frozen=True)
class TokenSet:
    access_token: str
    refresh_token: str | None
    token_type: str | None
    scope: str | None
    expires_at: datetime | None


def new_pkce_pair() -> tuple[str, str]:
    """A code verifier and its S256 challenge (RFC 7636)."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _where(url: str) -> str:
    """*url* as it may be logged or shown: no query, no fragment, no user-info."""
    parsed = urlparse(url)
    host = parsed.hostname or ""
    if parsed.port:
        host = f"{host}:{parsed.port}"
    return urlunparse((parsed.scheme, host, parsed.path, "", "", ""))


async def _send(
    method: str,
    url: str,
    *,
    data: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    auth: tuple[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """One request: status, the headers kept, and the body read under the limits."""
    sent = {"Accept": "application/json", "Accept-Encoding": "identity", **(headers or {})}
    parsed = urlparse(url)
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and is_loopback_host(parsed.hostname)
    ):
        # Tokens, codes and client secrets travel only encrypted, except to
        # this machine.
        raise OAuth2Error("oauth_provider_error", f"{method} {_where(url)}: not an https address")
    try:
        async with asyncio.timeout(REQUEST_DEADLINE_SECONDS):
            async with get_safe_async_client(timeout=_TIMEOUT, follow_redirects=False) as client:
                async with client.stream(
                    method,
                    url,
                    data=data,
                    json=json_body,
                    headers=sent,
                    auth=auth if auth is not None else httpx.USE_CLIENT_DEFAULT,
                ) as response:
                    encoding = response.headers.get("content-encoding", "identity").lower()
                    if encoding not in ("", "identity"):
                        raise OAuth2Error(
                            "oauth_provider_error", f"{method} {_where(url)}: compressed answer"
                        )
                    body = bytearray()
                    # Compressed answers are refused above, so bytes are what came.
                    async for chunk in response.aiter_bytes():
                        body += chunk
                        if len(body) > MAX_RESPONSE_BYTES:
                            raise OAuth2Error(
                                "oauth_provider_error", f"{method} {_where(url)}: answer too large"
                            )
                    kept = {
                        k.lower(): v
                        for k, v in response.headers.items()
                        if k.lower() in ("content-type", "www-authenticate", "location")
                    }
                    return response.status_code, kept, bytes(body)
    except OAuth2Error:
        raise
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise OAuth2Error(
            "oauth_provider_unreachable", f"{method} {_where(url)}: timed out"
        ) from exc
    except (httpx.HTTPError, ValueError) as exc:
        # ``ValueError``: the SSRF check refused the address.
        raise OAuth2Error(
            "oauth_provider_unreachable", f"{method} {_where(url)}: {type(exc).__name__}"
        ) from exc


def _json_object(body: bytes, what: str) -> dict[str, Any]:
    try:
        value = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise OAuth2Error("oauth_provider_error", f"{what}: not JSON") from exc
    if not isinstance(value, dict):
        raise OAuth2Error("oauth_provider_error", f"{what}: not a JSON object")
    return value


async def get_json(url: str, *, headers: dict[str, str] | None = None) -> tuple[int, dict[str, Any] | None, dict[str, str]]:
    """GET *url*: the status, the JSON object (``None`` when not one) and the kept headers."""
    status, kept, body = await _send("GET", url, headers=headers)
    try:
        return status, _json_object(body, _where(url)), kept
    except OAuth2Error:
        return status, None, kept


async def post_json(
    url: str, body: dict[str, Any], *, headers: dict[str, str] | None = None
) -> tuple[int, dict[str, Any] | None, dict[str, str]]:
    """POST *body* as JSON to *url*; as :func:`get_json`."""
    status, kept, raw = await _send("POST", url, json_body=body, headers=headers)
    try:
        return status, _json_object(raw, _where(url)), kept
    except OAuth2Error:
        return status, None, kept


def authorization_url(
    cfg: OAuthClientConfig, *, redirect_uri: str, state: str, code_challenge: str
) -> str:
    """Where the user's browser is sent to grant access."""
    if not cfg.ready or not cfg.authorization_endpoint or not cfg.client_id:
        raise OAuth2Error("oauth_not_configured", "the OAuth client is not configured")
    params: dict[str, str] = {
        "response_type": "code",
        "client_id": cfg.client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    if cfg.scope:
        params["scope"] = cfg.scope
    if cfg.resource:
        params["resource"] = cfg.resource
    separator = "&" if urlparse(cfg.authorization_endpoint).query else "?"
    return f"{cfg.authorization_endpoint}{separator}{urlencode(params, quote_via=quote)}"


def _client_auth(
    cfg: OAuthClientConfig, form: dict[str, str]
) -> tuple[dict[str, str], tuple[str, str] | None]:
    """The form and the HTTP basic credential a token-endpoint request goes with."""
    client_id = cfg.client_id or ""
    method = cfg.auth_method
    if method == "client_secret_basic" and cfg.client_secret:
        # RFC 6749 2.3.1: both parts form-encoded before they are joined.
        return form, (quote(client_id, safe=""), quote(cfg.client_secret, safe=""))
    form = {**form, "client_id": client_id}
    if method == "client_secret_post" and cfg.client_secret:
        form["client_secret"] = cfg.client_secret
    return form, None


def _expires_at(value: Any, now: datetime) -> datetime | None:
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return None
    if seconds <= 0:
        return None
    return now + timedelta(seconds=min(seconds, 10 * 365 * 24 * 3600))


# What a provider answers when the grant itself is no longer good: only
# authorizing again helps. ``bad_refresh_token`` is GitHub's.
_GRANT_GONE = ("invalid_grant", "invalid_token", "bad_refresh_token")


async def _token_request(cfg: OAuthClientConfig, form: dict[str, str], what: str) -> dict[str, Any]:
    if not cfg.token_endpoint or not cfg.client_id:
        raise OAuth2Error("oauth_not_configured", "the OAuth client is not configured")
    sent, auth = _client_auth(cfg, form)
    status, _, body = await _send("POST", cfg.token_endpoint, data=sent, auth=auth)
    where = f"{what} at {_where(cfg.token_endpoint)}"
    provider_error: str | None = None
    try:
        parsed = json.loads(body.decode("utf-8"))
        # Some providers (GitHub) refuse with status 200 and an error in the
        # body; an answer with a token is not a refusal.
        refused = isinstance(parsed, dict) and (status >= 400 or not parsed.get("access_token"))
        if refused and isinstance(parsed.get("error"), str):
            provider_error = parsed["error"][:100] or None
    except (UnicodeDecodeError, ValueError):
        pass
    if status >= 400 or provider_error:
        code = (
            "oauth_invalid_grant" if provider_error in _GRANT_GONE else "oauth_provider_error"
        )
        raise OAuth2Error(
            code, f"{where}: HTTP {status}" + (f" ({provider_error})" if provider_error else ""),
            provider_error=provider_error,
        )
    return _json_object(body, where)


def _token_set(answer: dict[str, Any], what: str, *, previous_refresh: str | None) -> TokenSet:
    access = answer.get("access_token")
    if not isinstance(access, str) or not access:
        raise OAuth2Error("oauth_provider_error", f"{what}: no access_token in the answer")
    refresh = answer.get("refresh_token")
    token_type = answer.get("token_type")
    scope = answer.get("scope")
    return TokenSet(
        access_token=access,
        # A refresh answer without a new refresh token keeps the old one.
        refresh_token=refresh if isinstance(refresh, str) and refresh else previous_refresh,
        token_type=token_type[:40] if isinstance(token_type, str) else None,
        scope=scope if isinstance(scope, str) else None,
        expires_at=_expires_at(answer.get("expires_in"), datetime.now(UTC)),
    )


async def exchange_code(
    cfg: OAuthClientConfig, *, code: str, redirect_uri: str, code_verifier: str
) -> TokenSet:
    """Trade an authorization code for tokens."""
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": code_verifier,
    }
    if cfg.resource:
        form["resource"] = cfg.resource
    answer = await _token_request(cfg, form, "code exchange")
    return _token_set(answer, "code exchange", previous_refresh=None)


async def refresh_tokens(cfg: OAuthClientConfig, refresh_token: str) -> TokenSet:
    """A new access token for *refresh_token*."""
    form = {"grant_type": "refresh_token", "refresh_token": refresh_token}
    if cfg.resource:
        form["resource"] = cfg.resource
    answer = await _token_request(cfg, form, "token refresh")
    return _token_set(answer, "token refresh", previous_refresh=refresh_token)


async def revoke_token(cfg: OAuthClientConfig, token: str, *, hint: str) -> bool:
    """Ask the provider to revoke *token* (RFC 7009); whether it said yes.

    ``False`` when there is no revocation endpoint or the request failed;
    never raises. The caller forgets the token either way.
    """
    if not cfg.revocation_endpoint or not cfg.client_id:
        return False
    sent, auth = _client_auth(cfg, {"token": token, "token_type_hint": hint})
    try:
        status, _, _ = await _send("POST", cfg.revocation_endpoint, data=sent, auth=auth)
    except OAuth2Error as exc:
        logger.info("OAuth revocation failed: %s", exc)
        return False
    if status >= 400:
        logger.info(
            "OAuth revocation at %s answered HTTP %d", _where(cfg.revocation_endpoint), status
        )
        return False
    return True
