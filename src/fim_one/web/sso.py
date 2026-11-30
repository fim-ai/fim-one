"""Single sign-on protocol clients: OpenID Connect and CAS 3.0.

Nothing here touches the database. Each function takes the provider's stored
configuration and returns an :class:`SSOIdentity` (who the provider says the
person is) or raises :class:`SSOError`.

Every address in a provider's configuration is fetched through the SSRF-safe
client, which refuses private and internal addresses. A deployment whose
provider sits on the internal network names its hosts in
``SSO_INTERNAL_HOSTS``; only the operator of the instance can set that, and
it counts for instance-wide providers only. Every function that makes a
request takes ``internal_ok``: whether the provider it is called for may use
that list. It is off unless the caller says otherwise, and the caller says
so only for a provider that belongs to no organization.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import re
import secrets
import time
import xml.etree.ElementTree as ET  # noqa: S405 - documents with a DTD are refused first
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx
import jwt

from fim_one.core.security.ssrf import get_safe_async_client, validate_url

logger = logging.getLogger(__name__)

_HTTP_TIMEOUT = httpx.Timeout(8.0, connect=3.0)
# How long one request to a provider may take in all, however slowly the
# answer trickles in. The per-read timeout above restarts with every byte.
_REQUEST_DEADLINE_SECONDS = 10.0

# Signature algorithms accepted on an ID token. Asymmetric only: an HMAC
# token would be "signed" with the client secret, and ``none`` is no
# signature at all.
_ID_TOKEN_ALGORITHMS = (
    "RS256", "RS384", "RS512",
    "PS256", "PS384", "PS512",
    "ES256", "ES384", "ES512",
    "EdDSA",
)  # fmt: skip

# The key type (JWK ``kty``) each accepted algorithm is verified with.
_KEY_TYPE_OF_ALGORITHM = {"RS": "RSA", "PS": "RSA", "ES": "EC", "Ed": "OKP"}

_DISCOVERY_TTL_SECONDS = 600
_MAX_RESPONSE_BYTES = 512 * 1024
# How long a failed read of a discovery document or key set is remembered.
# Until then the same failure is answered without asking the provider again:
# sign-in and logout endpoints are open to anyone, and each call would
# otherwise be an outbound request.
_FAILURE_TTL_SECONDS = 60
_MAX_REMEMBERED_FAILURES = 1000

_CAS_NS = "{http://www.yale.edu/tp/cas}"
_XML_DTD = re.compile(r"<!\s*(DOCTYPE|ENTITY)", re.IGNORECASE)
_SAMLP_NS = "{urn:oasis:names:tc:SAML:2.0:protocol}"

INTERNAL_HOSTS_ENV = "SSO_INTERNAL_HOSTS"


class SSOError(Exception):
    """A sign-in the provider did not vouch for, or a provider that misbehaved.

    ``code`` is what the browser is told; ``detail`` goes to the log only.
    """

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail


@dataclass
class SSOIdentity:
    subject: str
    username: str | None = None
    email: str | None = None
    # Whether the provider itself says the address is verified.
    email_verified: bool = False
    display_name: str | None = None
    session_ref: str | None = None
    id_token: str | None = None
    attributes: dict[str, Any] = field(default_factory=dict)


# The widest subject and session reference that are stored.
MAX_SUBJECT_LENGTH = 255


def checked_identity(identity: SSOIdentity) -> SSOIdentity:
    """*identity* with what a provider may say held to what is stored.

    A subject or session reference too long to store is a refusal: cut
    short, two subjects could become one. An address that is not an
    address counts as none.
    """
    from fim_one.web.schemas.auth import valid_email

    if not identity.subject or len(identity.subject) > MAX_SUBJECT_LENGTH:
        raise SSOError("sso_failed", "the subject is empty or too long to store")
    if identity.session_ref is not None and len(identity.session_ref) > MAX_SUBJECT_LENGTH:
        raise SSOError("sso_failed", "the session reference is too long to store")
    if identity.email is not None:
        try:
            identity.email = valid_email(identity.email) if len(identity.email) <= 255 else None
        except ValueError:
            identity.email = None
    if identity.email is None:
        identity.email_verified = False
    return identity


# ---------------------------------------------------------------------------
# Outbound addresses
# ---------------------------------------------------------------------------


def internal_hosts() -> frozenset[str]:
    """Hosts (``name`` or ``name:port``) the operator allows on internal addresses."""
    return frozenset(
        h.strip().lower() for h in os.environ.get(INTERNAL_HOSTS_ENV, "").split(",") if h.strip()
    )


def host_is_allowed_internal(host: str | None, port: int | None) -> bool:
    if not host:
        return False
    allowed = internal_hosts()
    host = host.lower()
    return host in allowed or (port is not None and f"{host}:{port}" in allowed)


def _is_this_machine(host: str) -> bool:
    host = host.lower().rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def insecure_transport(url: str) -> str | None:
    """Why *url* may not carry a sign-in, or ``None`` when it may.

    Codes, tokens, tickets and the keys that verify them travel to these
    addresses, so they are https. Plain http is accepted for this machine
    only (``localhost``, a loopback address), which is what a provider run
    for development listens on. Every request to a provider and every
    address a browser is sent to for sign-in is held to this, so a provider
    stored with an http address before the rule existed still loads and is
    refused when someone signs in through it.
    """
    parsed = urlparse(url)
    if parsed.scheme == "http" and parsed.hostname and not _is_this_machine(parsed.hostname):
        return (
            f"The address {parsed.scheme}://{parsed.netloc} does not use https. "
            "Change the provider's address to https; http is accepted for localhost only."
        )
    return None


def _secure_or_refuse(url: str) -> None:
    reason = insecure_transport(url)
    if reason is not None:
        raise SSOError("sso_provider_insecure", reason)


def check_provider_url(url: str, *, internal_ok: bool = False) -> None:
    """Refuse a provider address that is not https or points inside.

    Raises :class:`ValueError`. With *internal_ok* (an instance-wide
    provider), a host named in ``SSO_INTERNAL_HOSTS`` is let through
    without the address check. Plain http is for this machine only
    (:func:`insecure_transport`).
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Only http and https addresses with a host are allowed.")
    if parsed.username or parsed.password:
        raise ValueError("Addresses with embedded credentials are not allowed.")
    reason = insecure_transport(url)
    if reason is not None:
        raise ValueError(reason)
    if internal_ok and host_is_allowed_internal(parsed.hostname, parsed.port):
        return
    validate_url(url)


async def checked_provider_url(url: str, *, internal_ok: bool = False) -> None:
    """:func:`check_provider_url` in a worker thread.

    The check resolves the host name, and a lookup can take as long as the
    name's DNS servers make it take; on the event loop that would stall
    every other request. Callers put it under a deadline of their own.
    """
    await asyncio.to_thread(check_provider_url, url, internal_ok=internal_ok)


def _client_for(url: str, internal_ok: bool) -> httpx.AsyncClient:
    """An HTTP client for *url*: pinned and checked unless the host is allowed inside.

    Redirects are never followed: a provider endpoint that answers with one
    is misconfigured, and following it would leave the checked address.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise SSOError("sso_provider_error", f"bad provider address: {url!r}")
    _secure_or_refuse(url)
    if internal_ok and host_is_allowed_internal(parsed.hostname, parsed.port):
        return httpx.AsyncClient(timeout=_HTTP_TIMEOUT, trust_env=False, follow_redirects=False)
    return get_safe_async_client(timeout=_HTTP_TIMEOUT, follow_redirects=False)


async def _request(
    method: str,
    url: str,
    *,
    data: dict[str, str] | None = None,
    params: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    auth: tuple[str, str] | None = None,
    internal_ok: bool = False,
) -> httpx.Response:
    """One request to a provider, with its answer read under two limits.

    The body is read as it arrives and the connection is dropped at the
    first byte past ``_MAX_RESPONSE_BYTES``; the whole exchange is given
    ``_REQUEST_DEADLINE_SECONDS``. Compressed answers are not asked for and
    not accepted, so the size that is counted is the size that is kept.
    """
    sent_headers = {**(headers or {}), "Accept-Encoding": "identity"}
    try:
        async with asyncio.timeout(_REQUEST_DEADLINE_SECONDS):
            async with _client_for(url, internal_ok) as client:
                async with client.stream(
                    method,
                    url,
                    data=data,
                    params=params,
                    headers=sent_headers,
                    auth=auth if auth is not None else httpx.USE_CLIENT_DEFAULT,
                ) as upstream:
                    body = await _read_limited(upstream, f"{method} {url}")
                    kept = {
                        k: v
                        for k, v in upstream.headers.items()
                        if k.lower() in ("content-type", "location", "www-authenticate")
                    }
                    return httpx.Response(
                        upstream.status_code,
                        headers=kept,
                        content=body,
                        request=upstream.request,
                    )
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise SSOError("sso_timeout", f"{method} {url}: {exc!r}") from exc
    except (httpx.HTTPError, ValueError) as exc:
        raise SSOError("sso_provider_error", f"{method} {url}: {exc!r}") from exc


async def _read_limited(upstream: httpx.Response, what: str) -> bytes:
    """The body of *upstream*, or :class:`SSOError` as soon as it is too large."""
    if upstream.headers.get("content-encoding", "identity").lower() not in ("", "identity"):
        raise SSOError("sso_provider_error", f"{what}: compressed response")
    declared = upstream.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > _MAX_RESPONSE_BYTES:
        raise SSOError("sso_provider_error", f"{what}: response too large")
    body = bytearray()
    async for chunk in upstream.aiter_raw():
        body += chunk
        if len(body) > _MAX_RESPONSE_BYTES:
            raise SSOError("sso_provider_error", f"{what}: response too large")
    return bytes(body)


def _json_object(resp: httpx.Response, what: str) -> dict[str, Any]:
    try:
        body = resp.json()
    except ValueError as exc:
        raise SSOError("sso_provider_error", f"{what}: not JSON") from exc
    if not isinstance(body, dict):
        raise SSOError("sso_provider_error", f"{what}: not a JSON object")
    return body


def _parse_xml(body: str) -> ET.Element:
    """Parse a small XML answer. A document that declares a DTD is refused.

    Entity expansion and external entities both need a DTD; neither a CAS
    validation answer nor a logout request has one.
    """
    if _XML_DTD.search(body):
        raise ValueError("XML with a DTD is not accepted")
    return ET.fromstring(body)  # noqa: S314


def _text(value: Any) -> str | None:
    """A claim or attribute as text, or ``None`` when it is absent or not text-like."""
    if isinstance(value, list):
        value = value[0] if value else None
    if value is None or isinstance(value, (dict, bool)):
        return None
    text = str(value).strip()
    return text or None


# ---------------------------------------------------------------------------
# OpenID Connect (authorization code + PKCE)
# ---------------------------------------------------------------------------

_discovery_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_jwks_cache: dict[str, tuple[float, list[Any]]] = {}
# Address of a discovery document or key set -> (until when, the failure).
_failures: dict[str, tuple[float, SSOError]] = {}
_JWKS_TTL_SECONDS = 300
# How soon after reading the keys an unknown key id may trigger another read.
_JWKS_MIN_REFETCH = 30


def new_pkce_pair() -> tuple[str, str]:
    """A code verifier and its S256 challenge (the OAuth 2 client's, shared)."""
    from fim_one.core.oauth2.client import new_pkce_pair as _pair

    return _pair()


def clear_discovery_cache() -> None:
    _discovery_cache.clear()
    _jwks_cache.clear()
    _failures.clear()
    _seen_logout_tokens.clear()


def _cache_key(address: str, internal_ok: bool) -> str:
    """What was read for a provider that may be internal is kept apart from
    what was read for one that may not: the second never sees the first."""
    return f"{'internal' if internal_ok else 'public'} {address}"


def _raise_remembered_failure(address: str) -> None:
    """Fail the way the last read of *address* failed, while that is remembered."""
    remembered = _failures.get(address)
    if remembered is None:
        return
    if remembered[0] <= time.monotonic():
        del _failures[address]
        return
    raise SSOError(remembered[1].code, f"{remembered[1].detail} (not asked again yet)")


def _remember_failure(address: str, failure: SSOError) -> None:
    now = time.monotonic()
    if len(_failures) >= _MAX_REMEMBERED_FAILURES:
        for key in [k for k, (until, _) in _failures.items() if until <= now]:
            del _failures[key]
        if len(_failures) >= _MAX_REMEMBERED_FAILURES:
            _failures.clear()
    _failures[address] = (now + _FAILURE_TTL_SECONDS, failure)


async def oidc_discover(
    issuer: str, *, fresh: bool = False, internal_ok: bool = False
) -> dict[str, Any]:
    """The provider metadata of *issuer*, from its discovery document.

    The document must name the same issuer it was fetched for, and every
    endpoint in it is held to the same address rules as the issuer itself.
    """
    issuer = issuer.rstrip("/")
    key = _cache_key(issuer, internal_ok)
    cached = _discovery_cache.get(key)
    if cached is not None and not fresh and cached[0] > time.monotonic():
        return cached[1]
    if not fresh:
        _raise_remembered_failure(key)
    try:
        # One deadline for the whole read: the request and the address
        # checks of every endpoint the document names.
        async with asyncio.timeout(_REQUEST_DEADLINE_SECONDS):
            meta = await _read_discovery(issuer, internal_ok)
    except TimeoutError as exc:
        failure = SSOError("sso_timeout", f"discovery of {issuer}: not done in time")
        _remember_failure(key, failure)
        raise failure from exc
    except SSOError as exc:
        _remember_failure(key, exc)
        raise
    _failures.pop(key, None)
    _discovery_cache[key] = (time.monotonic() + _DISCOVERY_TTL_SECONDS, meta)
    return meta


async def _read_discovery(issuer: str, internal_ok: bool) -> dict[str, Any]:
    resp = await _request(
        "GET", f"{issuer}/.well-known/openid-configuration", internal_ok=internal_ok
    )
    if resp.status_code != 200:
        raise SSOError("sso_provider_error", f"discovery of {issuer}: HTTP {resp.status_code}")
    meta = _json_object(resp, "discovery")
    if str(meta.get("issuer", "")).rstrip("/") != issuer:
        raise SSOError(
            "sso_provider_error",
            f"discovery of {issuer}: document is for issuer {meta.get('issuer')!r}",
        )
    for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
        if not isinstance(meta.get(key), str) or not meta[key]:
            raise SSOError("sso_provider_error", f"discovery of {issuer}: no {key}")
    named = [
        (key, str(meta[key]))
        for key in (
            "authorization_endpoint",
            "token_endpoint",
            "jwks_uri",
            "userinfo_endpoint",
            "end_session_endpoint",
        )
        if meta.get(key) is not None
    ]
    # Checked side by side, each off the event loop.
    results = await asyncio.gather(
        *(checked_provider_url(url, internal_ok=internal_ok) for _, url in named),
        return_exceptions=True,
    )
    for (key, _), result in zip(named, results, strict=True):
        if isinstance(result, ValueError):
            raise SSOError(
                "sso_provider_error", f"discovery of {issuer}: {key}: {result}"
            ) from result
        if isinstance(result, BaseException):
            raise result
    return meta


def oidc_authorize_url(
    meta: dict[str, Any],
    config: dict[str, Any],
    *,
    redirect_uri: str,
    state: str,
    nonce: str,
    code_challenge: str,
) -> str:
    params = {
        "response_type": "code",
        "client_id": str(config.get("client_id", "")),
        "redirect_uri": redirect_uri,
        "scope": str(config.get("scopes") or "openid profile email"),
        "state": state,
        "nonce": nonce,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    endpoint = str(meta["authorization_endpoint"])
    return f"{endpoint}{'&' if '?' in endpoint else '?'}{urlencode(params)}"


async def _jwks(jwks_uri: str, *, fresh: bool = False, internal_ok: bool = False) -> list[Any]:
    """The provider's signing keys, read at most once per TTL unless *fresh*."""
    key = _cache_key(jwks_uri, internal_ok)
    cached = _jwks_cache.get(key)
    now = time.monotonic()
    if cached is not None and cached[0] > now and not fresh:
        return cached[1]
    if cached is not None and fresh and cached[0] - _JWKS_TTL_SECONDS + _JWKS_MIN_REFETCH > now:
        # Just read: an unknown key id is not worth another request yet.
        return cached[1]
    # A failed read is not repeated for a while, whoever asks and why.
    _raise_remembered_failure(key)
    try:
        resp = await _request("GET", jwks_uri, internal_ok=internal_ok)
        if resp.status_code != 200:
            raise SSOError("sso_provider_error", f"JWKS: HTTP {resp.status_code}")
        try:
            keys = list(jwt.PyJWKSet.from_dict(_json_object(resp, "JWKS")).keys)
        except jwt.PyJWTError as exc:
            raise SSOError("sso_provider_error", f"JWKS unusable: {exc}") from exc
    except SSOError as exc:
        _remember_failure(key, exc)
        raise
    _jwks_cache[key] = (now + _JWKS_TTL_SECONDS, keys)
    return keys


def _matching_keys(keys: list[Any], kid: Any, algorithm: str) -> list[Any]:
    """The keys a token with this key id and algorithm may be verified with.

    A key of another type than the algorithm needs is not a candidate: a
    token that claims ES256 is not checked against an RSA key.
    """
    key_type = _KEY_TYPE_OF_ALGORITHM.get(algorithm[:2])
    return [
        k
        for k in keys
        if (kid is None or k.key_id == kid) and getattr(k, "key_type", None) == key_type
    ]


async def _verify_id_token(
    meta: dict[str, Any],
    client_id: str,
    id_token: str,
    *,
    nonce: str | None,
    require_subject: bool = True,
    internal_ok: bool = False,
) -> dict[str, Any]:
    """Check signature, issuer, audience, expiry and nonce; return the claims."""
    try:
        header = jwt.get_unverified_header(id_token)
    except jwt.PyJWTError as exc:
        raise SSOError("sso_failed", f"ID token unreadable: {exc}") from exc
    algorithm = header.get("alg")
    if algorithm not in _ID_TOKEN_ALGORITHMS:
        raise SSOError("sso_failed", f"ID token algorithm not accepted: {algorithm!r}")

    kid = header.get("kid")
    jwks_uri = str(meta["jwks_uri"])
    candidates = _matching_keys(
        await _jwks(jwks_uri, internal_ok=internal_ok), kid, algorithm
    )
    if not candidates and kid is not None:
        # The provider may have rotated its keys since they were last read.
        candidates = _matching_keys(
            await _jwks(jwks_uri, fresh=True, internal_ok=internal_ok), kid, algorithm
        )
    if not candidates or (kid is None and len(candidates) > 1):
        raise SSOError("sso_failed", f"no signing key for ID token (kid={kid!r})")

    try:
        claims: dict[str, Any] = jwt.decode(
            id_token,
            candidates[0].key,
            algorithms=[algorithm],
            audience=client_id,
            issuer=str(meta["issuer"]),
            leeway=30,
            options={
                "require": ["exp", "iat", "iss", "aud", *(["sub"] if require_subject else [])]
            },
        )
    except (jwt.PyJWTError, TypeError, ValueError) as exc:
        # TypeError and ValueError: a key or a claim of a shape the library
        # does not expect. Whatever a caller sends, the answer is a refusal.
        raise SSOError("sso_failed", f"ID token rejected: {exc!r}") from exc

    # The authorized party, when the token names one, is this client; and a
    # token for several audiences has to name it (OIDC Core 3.1.3.7).
    audience = claims.get("aud")
    authorized_party = claims.get("azp")
    several = isinstance(audience, list) and len(audience) > 1
    if (authorized_party is not None or several) and authorized_party != client_id:
        raise SSOError("sso_failed", "ID token issued to another party (azp)")
    # ``nonce`` is ``None`` only for a logout token. A sign-in always has
    # one, and an empty one matches nothing: a token without a nonce must
    # not pass for the lack of one on both sides.
    if nonce is not None and (
        not nonce or not secrets.compare_digest(str(claims.get("nonce", "")), nonce)
    ):
        raise SSOError("sso_failed", "ID token nonce does not match this sign-in")
    return claims


def _oidc_identity(
    config: dict[str, Any], claims: dict[str, Any], id_token: str | None
) -> SSOIdentity:
    subject = _text(claims.get("sub"))
    if not subject:
        raise SSOError("sso_failed", "provider returned no subject")
    email = _text(claims.get(str(config.get("email_claim") or "email")))
    return checked_identity(
        SSOIdentity(
            subject=subject,
            username=_text(claims.get(str(config.get("username_claim") or "preferred_username"))),
            email=email,
            email_verified=bool(email) and claims.get("email_verified") is True,
            display_name=_text(claims.get(str(config.get("name_claim") or "name"))),
            session_ref=_text(claims.get("sid")),
            id_token=id_token,
            attributes=claims,
        )
    )


async def oidc_exchange(
    meta: dict[str, Any],
    config: dict[str, Any],
    secret: str | None,
    *,
    code: str,
    redirect_uri: str,
    code_verifier: str,
    nonce: str,
    internal_ok: bool = False,
) -> SSOIdentity:
    """Trade the authorization code for tokens and return who signed in."""
    client_id = str(config.get("client_id", ""))
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": code_verifier,
    }
    auth: tuple[str, str] | None = None
    methods = meta.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
    if not secret:
        data["client_id"] = client_id
    elif "client_secret_basic" in methods:
        auth = (client_id, secret)
    else:
        data["client_id"] = client_id
        data["client_secret"] = secret

    resp = await _request(
        "POST",
        str(meta["token_endpoint"]),
        data=data,
        headers={"Accept": "application/json"},
        auth=auth,
        internal_ok=internal_ok,
    )
    if resp.status_code != 200:
        raise SSOError("sso_failed", f"token endpoint: HTTP {resp.status_code}")
    tokens = _json_object(resp, "token response")
    id_token = tokens.get("id_token")
    if not isinstance(id_token, str) or not id_token:
        raise SSOError("sso_failed", "token response has no id_token")
    claims = await _verify_id_token(
        meta, client_id, id_token, nonce=nonce, internal_ok=internal_ok
    )

    # Claims the ID token leaves out may be at the userinfo endpoint; what it
    # says counts only when it is about the same subject.
    access_token = tokens.get("access_token")
    userinfo_endpoint = meta.get("userinfo_endpoint")
    if isinstance(access_token, str) and access_token and isinstance(userinfo_endpoint, str):
        info_resp = await _request(
            "GET",
            userinfo_endpoint,
            headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
            internal_ok=internal_ok,
        )
        if info_resp.status_code == 200:
            info = _json_object(info_resp, "userinfo")
            if info.get("sub") == claims.get("sub"):
                claims = {**info, **claims}
    return _oidc_identity(config, claims, id_token)


# Logout tokens already acted on, per issuer: ``jti`` -> when the token
# expires. Each issuer has a bucket of its own with its own limit, so one
# provider's tokens, however many it signs, never push out another's.
# Kept in this process only. With several worker processes each has its own,
# so a replayed token is refused by the worker that saw it and may be taken
# once by each of the others while it is valid (two minutes is usual). What a
# replay can do is end the same account's sessions again.
_seen_logout_tokens: dict[str, dict[str, float]] = {}
_MAX_SEEN_LOGOUT_TOKENS_PER_ISSUER = 2_000
# ``JWT`` is what signing libraries stamp on every token unless told
# otherwise: it names no kind, so it is taken like a missing ``typ`` and the
# token is told apart by its ``events`` claim. Any other explicit type
# (``at+jwt``, say) is some other kind of token.
_LOGOUT_TOKEN_TYPES = ("logout+jwt", "application/logout+jwt", "jwt")


def _first_use_of_logout_token(issuer: str, token_id: str, expires_at: float) -> bool:
    """Record a logout token as used; ``False`` when it was used before."""
    now = time.time()
    seen = _seen_logout_tokens.setdefault(issuer, {})
    until = seen.get(token_id)
    if until is not None and until > now:
        return False
    if len(seen) >= _MAX_SEEN_LOGOUT_TOKENS_PER_ISSUER:
        for key in [k for k, until in seen.items() if until <= now]:
            del seen[key]
        if len(seen) >= _MAX_SEEN_LOGOUT_TOKENS_PER_ISSUER:
            # Only this issuer's own signed tokens fill its bucket; forget its oldest.
            del seen[next(iter(seen))]
    # Thirty seconds past ``exp``: the leeway the expiry check itself allows.
    seen[token_id] = expires_at + 30
    return True


async def oidc_verify_logout_token(
    meta: dict[str, Any], config: dict[str, Any], logout_token: str, *, internal_ok: bool = False
) -> tuple[str | None, str | None]:
    """Verify a back-channel logout token; return ``(sub, sid)``.

    OpenID Connect Back-Channel Logout 1.0, section 2.6. Beyond the
    signature, issuer, audience and expiry: a ``typ`` header that names a
    kind of token names ``logout+jwt``; the token has a ``jti`` and is
    acted on once.
    """
    try:
        token_type = jwt.get_unverified_header(logout_token).get("typ")
    except jwt.PyJWTError as exc:
        raise SSOError("sso_failed", f"logout token unreadable: {exc}") from exc
    if token_type is not None and str(token_type).lower() not in _LOGOUT_TOKEN_TYPES:
        raise SSOError("sso_failed", f"not a logout token (typ={token_type!r})")
    # A logout token names the subject, the session, or both.
    claims = await _verify_id_token(
        meta,
        str(config.get("client_id", "")),
        logout_token,
        nonce=None,
        require_subject=False,
        internal_ok=internal_ok,
    )
    events = claims.get("events")
    if not isinstance(events, dict) or (
        "http://schemas.openid.net/event/backchannel-logout" not in events
    ):
        raise SSOError("sso_failed", "not a logout token")
    if "nonce" in claims:
        raise SSOError("sso_failed", "a logout token carries no nonce")
    token_id = _text(claims.get("jti"))
    if not token_id:
        raise SSOError("sso_failed", "a logout token has a jti")
    if not _first_use_of_logout_token(str(meta["issuer"]), token_id, float(claims["exp"])):
        raise SSOError("sso_failed", "logout token already used")
    return _text(claims.get("sub")), _text(claims.get("sid"))


def _hint_is_from(meta: dict[str, Any], id_token_hint: str) -> bool:
    """Whether a stored ID token was issued by the provider as it is configured now.

    The token is only read, not verified: the question is whom it would be
    handed to. One issued by the issuer the provider pointed at before its
    configuration changed is not sent to the new one.
    """
    try:
        claims = jwt.decode(id_token_hint, options={"verify_signature": False})
    except (jwt.PyJWTError, TypeError, ValueError):
        return False
    return str(claims.get("iss", "")).rstrip("/") == str(meta.get("issuer", "")).rstrip("/")


def oidc_end_session_url(
    meta: dict[str, Any],
    config: dict[str, Any],
    *,
    id_token_hint: str | None,
    post_logout_redirect_uri: str,
) -> str | None:
    """Where to send the browser to end the provider's session, if it has such a place."""
    endpoint = meta.get("end_session_endpoint")
    if not isinstance(endpoint, str) or not endpoint:
        return None
    params = {
        "client_id": str(config.get("client_id", "")),
        "post_logout_redirect_uri": post_logout_redirect_uri,
    }
    if id_token_hint and _hint_is_from(meta, id_token_hint):
        params["id_token_hint"] = id_token_hint
    return f"{endpoint}{'&' if '?' in endpoint else '?'}{urlencode(params)}"


# ---------------------------------------------------------------------------
# CAS 3.0
# ---------------------------------------------------------------------------


def cas_login_url(server_url: str, service: str) -> str:
    _secure_or_refuse(server_url)
    return f"{server_url.rstrip('/')}/login?{urlencode({'service': service})}"


def cas_logout_url(server_url: str, service: str) -> str:
    return f"{server_url.rstrip('/')}/logout?{urlencode({'service': service})}"


def _cas_attributes(success: ET.Element) -> dict[str, Any]:
    attributes: dict[str, Any] = {}
    node = success.find(f"{_CAS_NS}attributes")
    if node is None:
        return attributes
    for child in node:
        name = child.tag.removeprefix(_CAS_NS)
        value = (child.text or "").strip()
        if name in attributes:
            existing = attributes[name]
            attributes[name] = [*existing, value] if isinstance(existing, list) else [existing, value]
        else:
            attributes[name] = value
    return attributes


def parse_cas_validation(body: str, config: dict[str, Any], ticket: str) -> SSOIdentity:
    """Read a ``serviceValidate`` response."""
    try:
        root = _parse_xml(body)
    except (ET.ParseError, ValueError) as exc:
        raise SSOError("sso_provider_error", f"CAS response is not XML: {exc!r}") from exc
    if root.tag != f"{_CAS_NS}serviceResponse":
        raise SSOError("sso_provider_error", "CAS response has an unexpected root")
    success = root.find(f"{_CAS_NS}authenticationSuccess")
    if success is None:
        failure = root.find(f"{_CAS_NS}authenticationFailure")
        code = failure.get("code") if failure is not None else None
        raise SSOError("sso_failed", f"CAS ticket not accepted: {code}")
    subject = _text(success.findtext(f"{_CAS_NS}user"))
    if not subject:
        raise SSOError("sso_failed", "CAS returned no user")
    attributes = _cas_attributes(success)
    return checked_identity(
        SSOIdentity(
            subject=subject,
            username=subject,
            email=_text(attributes.get(str(config.get("email_attr") or "mail"))),
            # CAS has no notion of a verified address; the directory behind it is
            # the organization's own. Whether that counts is the provider's
            # ``email_trusted`` setting, decided by the instance administrator.
            email_verified=True,
            display_name=_text(attributes.get(str(config.get("name_attr") or "displayName"))),
            session_ref=ticket[:MAX_SUBJECT_LENGTH],
            attributes=attributes,
        )
    )


async def cas_validate(
    config: dict[str, Any], *, service: str, ticket: str, internal_ok: bool = False
) -> SSOIdentity:
    """Validate a service ticket at ``/p3/serviceValidate`` and return who it is for."""
    server_url = str(config.get("server_url", "")).rstrip("/")
    resp = await _request(
        "GET",
        f"{server_url}/p3/serviceValidate",
        params={"service": service, "ticket": ticket},
        internal_ok=internal_ok,
    )
    if resp.status_code != 200:
        raise SSOError("sso_provider_error", f"CAS validation: HTTP {resp.status_code}")
    return parse_cas_validation(resp.text, config, ticket)


async def cas_probe(config: dict[str, Any], *, internal_ok: bool = False) -> None:
    """Check that a CAS server answers at the configured address.

    A validation request for a ticket that does not exist: a CAS server
    answers it with an ``authenticationFailure`` document.
    """
    server_url = str(config.get("server_url", "")).rstrip("/")
    resp = await _request(
        "GET",
        f"{server_url}/p3/serviceValidate",
        params={"service": "https://probe.invalid/", "ticket": "ST-probe"},
        internal_ok=internal_ok,
    )
    if resp.status_code != 200:
        raise SSOError("sso_provider_error", f"CAS validation: HTTP {resp.status_code}")
    try:
        root = _parse_xml(resp.text)
    except (ET.ParseError, ValueError) as exc:
        raise SSOError("sso_provider_error", f"CAS response is not XML: {exc!r}") from exc
    if root.tag != f"{_CAS_NS}serviceResponse":
        raise SSOError("sso_provider_error", "not a CAS 3.0 validation endpoint")


def parse_cas_logout_request(body: str) -> str | None:
    """The service ticket a CAS single-logout request names, if it is one."""
    try:
        root = _parse_xml(body)
    except (ET.ParseError, ValueError):
        return None
    if root.tag != f"{_SAMLP_NS}LogoutRequest":
        return None
    return _text(root.findtext(f"{_SAMLP_NS}SessionIndex"))
