"""Stand-ins for an OpenID Connect provider and a CAS server.

They answer the requests ``fim_one.web.sso`` sends (patched in at its one
HTTP function), so the code under test runs its real checks: the ID token
is a real signed JWT, the CAS answer is real XML.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse
from xml.sax.saxutils import escape

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from fim_one.web import sso

_KEYS: dict[str, rsa.RSAPrivateKey] = {}


def from_sign_in_page() -> dict[str, str]:
    """The header a browser sends when the sign-in page's form starts a sign-in."""
    return {"Origin": os.environ.get("FRONTEND_URL", "http://localhost:3000")}


def signing_key(name: str = "main") -> rsa.RSAPrivateKey:
    if name not in _KEYS:
        _KEYS[name] = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return _KEYS[name]


def _jwk(key: rsa.RSAPrivateKey, kid: str) -> dict[str, Any]:
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    return {**jwk, "kid": kid, "use": "sig", "alg": "RS256"}


class FakeOIDC:
    """One OpenID Connect provider."""

    def __init__(self, issuer: str = "https://idp.example.test/realms/acme") -> None:
        self.issuer = issuer
        self.client_id = "fim-one"
        self.client_secret = "s3cret-of-the-client"
        self.kid = "k1"
        self.key = signing_key()
        # What the next token says, on top of the standard claims.
        self.claims: dict[str, Any] = {
            "sub": "kc-1001",
            "preferred_username": "ada",
            "email": "ada@example.test",
            "email_verified": True,
            "name": "Ada Lovelace",
            "sid": "sess-1",
        }
        self.codes: dict[str, dict[str, Any]] = {}
        self.requests: list[tuple[str, str]] = []
        # For each request: whether it was made for a provider that may be internal.
        self.internal_ok: list[bool] = []
        self.metadata_overrides: dict[str, Any] = {}
        self.token_overrides: dict[str, Any] = {}
        self.signed_with: Any = None
        self.algorithm = "RS256"

    # -- what the browser would do -------------------------------------------

    def authorize(self, location: str) -> str:
        """Follow the redirect to the authorization endpoint; return a code."""
        url = urlparse(location)
        assert f"{url.scheme}://{url.netloc}{url.path}" == f"{self.issuer}/auth"
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        assert query["response_type"] == "code" and query["client_id"] == self.client_id
        assert query["code_challenge_method"] == "S256"
        code = uuid.uuid4().hex
        self.codes[code] = query
        return code

    # -- what the provider answers ---------------------------------------------

    @property
    def metadata(self) -> dict[str, Any]:
        return {
            "issuer": self.issuer,
            "authorization_endpoint": f"{self.issuer}/auth",
            "token_endpoint": f"{self.issuer}/token",
            "jwks_uri": f"{self.issuer}/certs",
            "userinfo_endpoint": f"{self.issuer}/userinfo",
            "end_session_endpoint": f"{self.issuer}/logout",
            "token_endpoint_auth_methods_supported": ["client_secret_basic"],
            **self.metadata_overrides,
        }

    def token(self, **claims: Any) -> str:
        now = int(time.time())
        payload = {
            "iss": self.issuer,
            "aud": self.client_id,
            "iat": now,
            "exp": now + 300,
            **self.claims,
            **claims,
            **self.token_overrides,
        }
        payload = {k: v for k, v in payload.items() if v is not None}
        if self.algorithm == "HS256":
            return jwt.encode(payload, self.client_secret, algorithm="HS256")
        return jwt.encode(
            payload, self.signed_with or self.key, algorithm=self.algorithm, headers={"kid": self.kid}
        )

    def logout_token(self, typ: str | None = "logout+jwt", **claims: Any) -> str:
        """A back-channel logout token (OIDC Back-Channel Logout 1.0, 2.4).

        *typ* is the header's token type; ``None`` leaves the header out.
        """
        now = int(time.time())
        payload = {
            "iss": self.issuer,
            "aud": self.client_id,
            "iat": now,
            "exp": now + 120,
            "jti": uuid.uuid4().hex,
            "events": {"http://schemas.openid.net/event/backchannel-logout": {}},
            **claims,
        }
        payload = {k: v for k, v in payload.items() if v is not None}
        return jwt.encode(
            payload,
            self.signed_with or self.key,
            algorithm=self.algorithm,
            headers={"kid": self.kid, "typ": typ},
        )

    def handle(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        self.requests.append((method, url))
        self.internal_ok.append(bool(kwargs.get("internal_ok")))
        if url == f"{self.issuer}/.well-known/openid-configuration":
            return httpx.Response(200, json=self.metadata)
        if url == f"{self.issuer}/certs":
            return httpx.Response(200, json={"keys": [_jwk(self.key, self.kid)]})
        if url == f"{self.issuer}/token" and method == "POST":
            data = kwargs.get("data") or {}
            if kwargs.get("auth") != (self.client_id, self.client_secret):
                return httpx.Response(401, json={"error": "invalid_client"})
            started = self.codes.pop(data.get("code", ""), None)
            if started is None or data.get("redirect_uri") != started["redirect_uri"]:
                return httpx.Response(400, json={"error": "invalid_grant"})
            digest = hashlib.sha256(data.get("code_verifier", "").encode("ascii")).digest()
            challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
            if challenge != started["code_challenge"]:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(
                200,
                json={
                    "access_token": "at-1",
                    "token_type": "Bearer",
                    "id_token": self.token(nonce=started.get("nonce")),
                },
            )
        if url == f"{self.issuer}/userinfo":
            return httpx.Response(200, json={"sub": self.claims.get("sub")})
        return httpx.Response(404)


class FakeCAS:
    """One CAS 3.0 server."""

    def __init__(self, server_url: str = "https://cas.example.test/cas") -> None:
        self.server_url = server_url
        self.user = "ada"
        self.attributes: dict[str, str] = {"mail": "ada@example.test", "displayName": "Ada L"}
        self.tickets: dict[str, str] = {}
        self.requests: list[tuple[str, str]] = []
        self.internal_ok: list[bool] = []

    def login(self, location: str) -> tuple[str, str]:
        """Follow the redirect to ``/login``; return ``(service, ticket)``."""
        url = urlparse(location)
        assert f"{url.scheme}://{url.netloc}{url.path}" == f"{self.server_url}/login"
        service = parse_qs(url.query)["service"][0]
        ticket = f"ST-{uuid.uuid4().hex}"
        self.tickets[ticket] = service
        return service, ticket

    def handle(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        self.requests.append((method, url))
        self.internal_ok.append(bool(kwargs.get("internal_ok")))
        if url != f"{self.server_url}/p3/serviceValidate":
            return httpx.Response(404)
        params = kwargs.get("params") or {}
        service = self.tickets.pop(params.get("ticket", ""), None)
        if service is None or service != params.get("service"):
            body = (
                '<cas:serviceResponse xmlns:cas="http://www.yale.edu/tp/cas">'
                '<cas:authenticationFailure code="INVALID_TICKET">no</cas:authenticationFailure>'
                "</cas:serviceResponse>"
            )
            return httpx.Response(200, text=body)
        attrs = "".join(f"<cas:{k}>{escape(v)}</cas:{k}>" for k, v in self.attributes.items())
        body = (
            '<cas:serviceResponse xmlns:cas="http://www.yale.edu/tp/cas">'
            f"<cas:authenticationSuccess><cas:user>{escape(self.user)}</cas:user>"
            f"<cas:attributes>{attrs}</cas:attributes>"
            "</cas:authenticationSuccess></cas:serviceResponse>"
        )
        return httpx.Response(200, text=body)


@contextmanager
def serving(*servers: FakeOIDC | FakeCAS) -> Iterator[None]:
    """Answer the SSO module's HTTP requests from *servers*, and nothing else."""

    async def _request(method: str, url: str, **kwargs: Any) -> httpx.Response:
        for server in servers:
            base = server.issuer if isinstance(server, FakeOIDC) else server.server_url
            if url.startswith(base):
                return server.handle(method, url, **kwargs)
        raise sso.SSOError("sso_provider_error", f"no such server: {url}")

    sso.clear_discovery_cache()
    with patch.object(sso, "_request", _request):
        yield
    sso.clear_discovery_cache()
