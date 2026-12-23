"""The OAuth 2 client: config, PKCE, the token endpoint, revocation, MCP discovery."""

from __future__ import annotations

import base64
import hashlib
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from fim_one.core.oauth2 import OAuth2Error, OAuthClientConfig
from fim_one.core.oauth2 import client as oauth_client
from fim_one.core.oauth2.client import (
    authorization_url,
    exchange_code,
    new_pkce_pair,
    refresh_tokens,
    revoke_token,
)
from fim_one.core.oauth2.config import public_view
from fim_one.core.oauth2.discovery import discover_mcp_client, register_client

from .oauth2_fake_provider import ISSUER, MCP_URL, REDIRECT, FakeProvider, install

pytestmark = pytest.mark.timeout(30)


def _cfg(**changes: object) -> OAuthClientConfig:
    base = OAuthClientConfig(
        client_id="cid",
        client_secret="s3cret",
        authorization_endpoint=f"{ISSUER}/authorize",
        token_endpoint=f"{ISSUER}/token",
        revocation_endpoint=f"{ISSUER}/revoke",
        scope="tools",
    )
    return base.with_updates(**changes)


class TestConfig:
    def test_the_secret_is_never_in_the_public_view(self) -> None:
        view = public_view(_cfg().to_stored())
        assert view is not None
        assert "client_secret" not in view
        assert view["has_client_secret"] is True
        assert view["client_id"] == "cid"

    def test_a_left_out_secret_keeps_the_stored_one_and_an_empty_one_clears_it(self) -> None:
        stored = _cfg()
        kept = OAuthClientConfig.from_owner_input(
            {"client_id": "cid", "token_endpoint": f"{ISSUER}/token"}, previous=stored
        )
        assert kept.client_secret == "s3cret"
        cleared = OAuthClientConfig.from_owner_input(
            {"client_id": "cid", "client_secret": ""}, previous=stored
        )
        assert cleared.client_secret is None

    @pytest.mark.parametrize(
        "endpoint",
        ["ftp://x/token", "https://user:pw@x/token", "https://x/token#frag", "not a url"],
    )
    def test_an_unusable_endpoint_is_refused(self, endpoint: str) -> None:
        with pytest.raises(ValueError):
            OAuthClientConfig.from_owner_input({"token_endpoint": endpoint})

    def test_an_unknown_auth_method_is_refused(self) -> None:
        with pytest.raises(ValueError):
            OAuthClientConfig.from_owner_input({"token_endpoint_auth_method": "private_key_jwt"})

    def test_malformed_storage_reads_as_empty(self) -> None:
        assert OAuthClientConfig.from_stored("garbage") == OAuthClientConfig()
        assert not OAuthClientConfig.from_stored(None).ready


class TestPkceAndAuthorizationUrl:
    def test_the_challenge_is_the_s256_of_the_verifier(self) -> None:
        verifier, challenge = new_pkce_pair()
        digest = hashlib.sha256(verifier.encode()).digest()
        assert challenge == base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        assert 43 <= len(verifier) <= 128

    def test_the_url_carries_state_challenge_scope_and_resource(self) -> None:
        url = authorization_url(
            _cfg(resource=MCP_URL), redirect_uri=REDIRECT, state="st", code_challenge="ch"
        )
        params = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        assert params == {
            "response_type": "code",
            "client_id": "cid",
            "redirect_uri": REDIRECT,
            "state": "st",
            "code_challenge": "ch",
            "code_challenge_method": "S256",
            "scope": "tools",
            "resource": MCP_URL,
        }
        assert "s3cret" not in url

    def test_an_unconfigured_client_is_refused(self) -> None:
        with pytest.raises(OAuth2Error) as caught:
            authorization_url(
                OAuthClientConfig(), redirect_uri=REDIRECT, state="s", code_challenge="c"
            )
        assert caught.value.code == "oauth_not_configured"


class TestTokenEndpoint:
    async def test_code_exchange_refresh_and_revocation(self, monkeypatch: pytest.MonkeyPatch) -> None:
        provider = install(monkeypatch, FakeProvider())
        provider.clients["cid"] = ("s3cret", [REDIRECT])
        verifier, challenge = new_pkce_pair()
        url = authorization_url(_cfg(), redirect_uri=REDIRECT, state="st", code_challenge=challenge)
        code = provider.approve(url)["code"]

        tokens = await exchange_code(_cfg(), code=code, redirect_uri=REDIRECT, code_verifier=verifier)
        assert tokens.access_token in provider.access_tokens
        assert tokens.expires_at is not None
        # client_secret_basic: the secret is in the header, not the form.
        assert "client_secret" not in provider.token_requests[-1]

        refreshed = await refresh_tokens(_cfg(), tokens.refresh_token or "")
        assert refreshed.access_token != tokens.access_token
        assert refreshed.refresh_token != tokens.refresh_token

        assert await revoke_token(_cfg(), refreshed.refresh_token or "", hint="refresh_token")
        assert refreshed.refresh_token in provider.revoked

    async def test_a_wrong_verifier_is_an_invalid_grant(self, monkeypatch: pytest.MonkeyPatch) -> None:
        provider = install(monkeypatch, FakeProvider())
        provider.clients["cid"] = ("s3cret", [REDIRECT])
        _, challenge = new_pkce_pair()
        code = provider.approve(
            authorization_url(_cfg(), redirect_uri=REDIRECT, state="s", code_challenge=challenge)
        )["code"]
        with pytest.raises(OAuth2Error) as caught:
            await exchange_code(_cfg(), code=code, redirect_uri=REDIRECT, code_verifier="other")
        assert caught.value.code == "oauth_invalid_grant"
        assert code not in str(caught.value)

    @pytest.mark.parametrize(
        ("error", "code"),
        [("bad_refresh_token", "oauth_invalid_grant"), ("slow_down", "oauth_provider_error")],
    )
    async def test_a_refusal_with_status_200_is_a_refusal(
        self, monkeypatch: pytest.MonkeyPatch, error: str, code: str
    ) -> None:
        provider = install(monkeypatch, FakeProvider())
        monkeypatch.setattr(
            provider, "handle", lambda _request: httpx.Response(200, json={"error": error})
        )
        with pytest.raises(OAuth2Error) as caught:
            await refresh_tokens(_cfg(), "old")
        assert (caught.value.code, caught.value.provider_error) == (code, error)

    async def test_client_secret_post_sends_the_secret_in_the_form(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = install(monkeypatch, FakeProvider())
        provider.clients["cid"] = ("s3cret", [REDIRECT])
        provider.refresh_tokens.add("rt-1")
        await refresh_tokens(_cfg(token_endpoint_auth_method="client_secret_post"), "rt-1")
        assert provider.token_requests[-1]["client_secret"] == "s3cret"

    async def test_an_unreachable_or_refused_address_is_reported_without_the_token(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _refuse(**_: object) -> httpx.AsyncClient:
            def handler(request: httpx.Request) -> httpx.Response:
                raise httpx.ConnectError("refused", request=request)

            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

        monkeypatch.setattr(oauth_client, "get_safe_async_client", _refuse)
        with pytest.raises(OAuth2Error) as caught:
            await refresh_tokens(_cfg(), "rt-secret-value")
        assert caught.value.code == "oauth_provider_unreachable"
        assert "rt-secret-value" not in str(caught.value)

    async def test_an_answer_past_the_limit_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _huge(**_: object) -> httpx.AsyncClient:
            body = b"x" * (oauth_client.MAX_RESPONSE_BYTES + 10)
            return httpx.AsyncClient(
                transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body))
            )

        monkeypatch.setattr(oauth_client, "get_safe_async_client", _huge)
        with pytest.raises(OAuth2Error) as caught:
            await refresh_tokens(_cfg(), "rt")
        assert caught.value.code == "oauth_provider_error"

    async def test_no_revocation_endpoint_means_no_request(self, monkeypatch: pytest.MonkeyPatch) -> None:
        provider = install(monkeypatch, FakeProvider())
        assert not await revoke_token(_cfg(revocation_endpoint=None), "t", hint="access_token")
        assert provider.requests == []


class TestDiscovery:
    async def test_resource_metadata_names_the_server_and_registration_follows(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = install(monkeypatch, FakeProvider())
        found, registration = await discover_mcp_client(MCP_URL, OAuthClientConfig())
        assert found.authorization_endpoint == f"{ISSUER}/authorize"
        assert found.token_endpoint == f"{ISSUER}/token"
        assert found.revocation_endpoint == f"{ISSUER}/revoke"
        assert found.resource == MCP_URL
        assert found.scope == "tools"
        assert registration == f"{ISSUER}/register"

        registered = await register_client(
            registration, found, redirect_uri=REDIRECT, client_name="FIM One - x"
        )
        assert registered.registered and registered.client_id in provider.clients
        assert registered.auth_method == "none"

    async def test_without_resource_metadata_the_server_origin_is_the_authorization_server(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        install(
            monkeypatch,
            FakeProvider(issuer="https://mcp.example.com", publishes_resource_metadata=False),
        )
        found, _ = await discover_mcp_client(MCP_URL, OAuthClientConfig())
        assert found.token_endpoint == "https://mcp.example.com/token"

    async def test_an_authorization_server_without_s256_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        install(monkeypatch, FakeProvider(code_challenge_methods=["plain"]))
        with pytest.raises(OAuth2Error) as caught:
            await discover_mcp_client(MCP_URL, OAuthClientConfig())
        assert caught.value.code == "oauth_discovery_failed"

    async def test_metadata_naming_another_server_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Elsewhere(FakeProvider):
            def handle(self, request: httpx.Request) -> httpx.Response:
                if "oauth-protected-resource" in str(request.url):
                    return httpx.Response(
                        200,
                        json={
                            "resource": "https://evil.example.net/mcp",
                            "authorization_servers": [ISSUER],
                        },
                    )
                return super().handle(request)

        install(monkeypatch, Elsewhere())
        with pytest.raises(OAuth2Error) as caught:
            await discover_mcp_client(MCP_URL, OAuthClientConfig())
        assert caught.value.code == "oauth_discovery_failed"

    async def test_endpoints_the_owner_typed_are_kept(self, monkeypatch: pytest.MonkeyPatch) -> None:
        install(monkeypatch, FakeProvider())
        typed = OAuthClientConfig(token_endpoint="https://auth.example.com/custom-token")
        found, _ = await discover_mcp_client(MCP_URL, typed)
        assert found.token_endpoint == "https://auth.example.com/custom-token"
