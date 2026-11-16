"""Signing out: from here to the provider, and from the provider to here."""

from __future__ import annotations

import asyncio
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from httpx import Response
from sqlalchemy import select

from fim_one.db.models import User
from fim_one.db.models.identity import ExternalIdentity
from fim_one.web import sso
from tests.audit.harness import World, backends, world  # noqa: F401
from tests.test_sso_sign_in import Stage, _signed_in, stage  # noqa: F401

_SSO = "/api/auth/sso"


@pytest.fixture(params=backends())
def audit_backend(request: pytest.FixtureRequest) -> str:
    """These run on SQLite and, when a database is named, on PostgreSQL."""
    return str(request.param)


def _bearer(tokens: dict[str, str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {tokens['access_token']}"}


async def _me(world: World, tokens: dict[str, str], expect: Any = 200) -> Response:
    return await world.call("GET", "/api/auth/me", headers=_bearer(tokens), expect=expect)


async def _ada(stage: Stage) -> User:
    async with stage.world.factory() as db:
        return (await db.execute(select(User).where(User.username == "ada"))).scalar_one()


async def _link(stage: Stage) -> ExternalIdentity:
    async with stage.world.factory() as db:
        return (await db.execute(select(ExternalIdentity))).scalar_one()


def _logout_request(ticket: str) -> str:
    return (
        '<samlp:LogoutRequest xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol" '
        'xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion" ID="x" Version="2.0" '
        'IssueInstant="2026-01-01T00:00:00Z"><saml:NameID>ada</saml:NameID>'
        f"<samlp:SessionIndex>{ticket}</samlp:SessionIndex></samlp:LogoutRequest>"
    )


class TestSigningOutHere:
    async def test_oidc_the_session_ends_and_the_browser_is_sent_to_the_provider(
        self, stage: Stage
    ) -> None:
        tokens = _signed_in(await stage.oidc_sign_in())
        await _me(stage.world, tokens)
        id_token = (await _link(stage)).id_token_hint
        assert id_token

        result = (await stage.world.call("POST", f"{_SSO}/logout", headers=_bearer(tokens))).json()

        url = urlparse(result["logout_url"])
        assert f"{url.scheme}://{url.netloc}{url.path}" == f"{stage.idp.issuer}/logout"
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        assert query == {
            "client_id": "fim-one",
            "post_logout_redirect_uri": "http://localhost:3000/login",
            "id_token_hint": id_token,
        }
        # The session here is over, and so is the refresh token.
        await _me(stage.world, tokens, expect=401)
        await stage.world.call(
            "POST", "/api/auth/refresh", json={"refresh_token": tokens["refresh_token"]}, expect=401
        )
        link = await _link(stage)
        assert (link.session_ref, link.id_token_hint) == (None, None)
        ada = await _ada(stage)
        row = await stage.world.one("auth.sessions_revoke", actor=ada, target=("user", ada.id))
        assert row.detail == "signed out; provider=Keycloak"
        stage.world.assert_absent(row, id_token)

    async def test_an_id_token_from_the_issuer_before_is_not_handed_to_the_one_after(
        self, stage: Stage
    ) -> None:
        """The provider was pointed at another issuer since the sign-in. The
        new one gets the logout request, without the old one's ID token."""
        from fim_one.web import sso
        from tests.sso_fakes import FakeOIDC, serving

        tokens = _signed_in(await stage.oidc_sign_in())
        id_token = (await _link(stage)).id_token_hint
        assert id_token
        other = FakeOIDC("https://other-idp.example.test/realms/x")
        await stage.set(stage.oidc, config={"issuer": other.issuer, "client_id": other.client_id})

        with serving(other):
            result = (
                await stage.world.call("POST", f"{_SSO}/logout", headers=_bearer(tokens))
            ).json()
        sso.clear_discovery_cache()

        url = urlparse(result["logout_url"])
        assert f"{url.scheme}://{url.netloc}{url.path}" == f"{other.issuer}/logout"
        assert "id_token_hint" not in parse_qs(url.query)
        assert id_token not in result["logout_url"]
        await _me(stage.world, tokens, expect=401)

    async def test_cas_the_browser_is_sent_to_the_servers_logout(self, stage: Stage) -> None:
        tokens = _signed_in(await stage.cas_sign_in())

        result = (await stage.world.call("POST", f"{_SSO}/logout", headers=_bearer(tokens))).json()

        url = urlparse(result["logout_url"])
        assert f"{url.scheme}://{url.netloc}{url.path}" == f"{stage.cas.server_url}/logout"
        assert parse_qs(url.query) == {"service": ["http://localhost:3000/login"]}
        await _me(stage.world, tokens, expect=401)

    async def test_a_provider_without_a_logout_address_still_signs_out_here(
        self, stage: Stage
    ) -> None:
        tokens = _signed_in(await stage.oidc_sign_in())
        stage.idp.metadata_overrides["end_session_endpoint"] = None
        from fim_one.web import sso

        sso.clear_discovery_cache()

        result = (await stage.world.call("POST", f"{_SSO}/logout", headers=_bearer(tokens))).json()

        assert result == {"logout_url": None}
        await _me(stage.world, tokens, expect=401)

    async def test_an_account_that_never_used_a_provider(self, stage: Stage) -> None:
        result = (await stage.world.call("POST", f"{_SSO}/logout", by=stage.root)).json()
        assert result == {"logout_url": None}

    async def test_nobody_signed_in_and_api_keys_are_refused(self, stage: Stage) -> None:
        await stage.world.call("POST", f"{_SSO}/logout", expect=(401, 403))
        await stage.world.call(
            "POST",
            f"{_SSO}/logout",
            headers={"Authorization": "Bearer fim_not-a-session"},
            expect=(401, 403),
        )


class TestTheProviderSaysSignedOut:
    async def _notify(self, stage: Stage, token: str, expect: int = 200) -> Response:
        return await stage.world.call(
            "POST",
            f"{_SSO}/{stage.oidc.id}/backchannel-logout",
            data={"logout_token": token},
            expect=expect,
        )

    async def test_back_channel_logout_by_subject_ends_the_sessions(self, stage: Stage) -> None:
        tokens = _signed_in(await stage.oidc_sign_in())

        response = await self._notify(stage, stage.idp.logout_token(sub="kc-1001"))

        assert response.headers["cache-control"] == "no-store"
        await _me(stage.world, tokens, expect=401)
        ada = await _ada(stage)
        row = await stage.world.one(
            "auth.sso_logout", actor=None, target=("user", ada.id), ip=None
        )
        assert row.actor_kind == "system" and "back-channel logout" in (row.detail or "")
        assert (await _link(stage)).id_token_hint is None

    async def test_back_channel_logout_by_session_id(self, stage: Stage) -> None:
        tokens = _signed_in(await stage.oidc_sign_in())
        await self._notify(stage, stage.idp.logout_token(sid="sess-1"))
        await _me(stage.world, tokens, expect=401)

    async def test_someone_else_signing_out_leaves_this_session_alone(
        self, stage: Stage
    ) -> None:
        tokens = _signed_in(await stage.oidc_sign_in())
        await self._notify(stage, stage.idp.logout_token(sub="kc-someone-else"))
        await _me(stage.world, tokens)

    async def test_tokens_that_are_not_this_providers_logout_tokens_are_refused(
        self, stage: Stage
    ) -> None:
        from tests.sso_fakes import signing_key

        tokens = _signed_in(await stage.oidc_sign_in())
        idp = stage.idp
        refused = [
            # An ID token is not a logout token.
            idp.token(nonce=None),
            # A logout token carries no nonce.
            idp.logout_token(sub="kc-1001", nonce="n"),
            idp.logout_token(sub="kc-1001", aud="another-client"),
            idp.logout_token(sub="kc-1001", iss="https://someone-else.example.test"),
            idp.logout_token(sub="kc-1001", exp=1),
            # Neither a subject nor a session.
            idp.logout_token(),
            "not-a-token",
        ]
        idp.signed_with = signing_key("attacker")
        refused.append(idp.logout_token(sub="kc-1001"))

        for token in refused:
            await self._notify(stage, token, expect=400)
        await stage.world.call(
            "POST", f"{_SSO}/{stage.oidc.id}/backchannel-logout", data={}, expect=400
        )
        await stage.world.call(
            "POST",
            f"{_SSO}/{stage.campus.id}/backchannel-logout",
            data={"logout_token": "x"},
            expect=400,
        )
        await _me(stage.world, tokens)
        assert await stage.world.events("auth.sso_logout") == []

    async def test_a_logout_token_is_acted_on_once(self, stage: Stage) -> None:
        """Whoever captured a logout notice cannot sign the person out again
        after they have signed back in."""
        _signed_in(await stage.oidc_sign_in())
        notice = stage.idp.logout_token(sub="kc-1001")
        await self._notify(stage, notice)
        # Token times are whole seconds: see the last test of this class.
        await asyncio.sleep(1.1)

        tokens = _signed_in(await stage.oidc_sign_in())
        await self._notify(stage, notice, expect=400)

        await _me(stage.world, tokens)
        assert len(await stage.world.events("auth.sso_logout")) == 1
        # Another notice for the same person is a new one.
        await self._notify(stage, stage.idp.logout_token(sub="kc-1001"))
        await _me(stage.world, tokens, expect=401)

    async def test_a_logout_token_needs_an_id_of_its_own(self, stage: Stage) -> None:
        tokens = _signed_in(await stage.oidc_sign_in())

        await self._notify(stage, stage.idp.logout_token(sub="kc-1001", jti=None), expect=400)
        await self._notify(stage, stage.idp.logout_token(sub="kc-1001", jti=""), expect=400)

        await _me(stage.world, tokens)

    @pytest.mark.parametrize(
        ("typ", "taken"),
        [
            ("logout+jwt", True),
            ("LOGOUT+JWT", True),
            ("application/logout+jwt", True),
            # Unnamed, or the generic stamp of a signing library.
            (None, True),
            ("JWT", True),
            ("at+jwt", False),
            ("id_token+jwt", False),
            ("secevent+jwt", False),
        ],
    )
    async def test_a_token_typed_as_another_kind_is_not_a_logout_token(
        self, stage: Stage, typ: str | None, taken: bool
    ) -> None:
        tokens = _signed_in(await stage.oidc_sign_in())

        await self._notify(
            stage, stage.idp.logout_token(typ=typ, sub="kc-1001"), expect=200 if taken else 400
        )

        await _me(stage.world, tokens, expect=401 if taken else 200)

    async def test_a_logout_token_in_an_algorithm_the_key_is_not_for_is_refused(
        self, stage: Stage
    ) -> None:
        """Anyone can post here. A token that names the provider's RSA key
        and claims an elliptic-curve signature is a refusal, not a 500."""
        from cryptography.hazmat.primitives.asymmetric import ec

        tokens = _signed_in(await stage.oidc_sign_in())
        stage.idp.signed_with = ec.generate_private_key(ec.SECP256R1())
        stage.idp.algorithm = "ES256"

        await self._notify(stage, stage.idp.logout_token(sub="kc-1001"), expect=400)
        await _me(stage.world, tokens)

    async def test_cas_single_logout_by_ticket(self, stage: Stage) -> None:
        tokens = _signed_in(await stage.cas_sign_in())
        ticket = (await _link(stage)).session_ref
        assert ticket and ticket.startswith("ST-")

        # A ticket nobody signed in with ends nothing.
        await stage.world.call(
            "POST",
            f"{_SSO}/{stage.campus.id}/callback",
            data={"logoutRequest": _logout_request("ST-made-up")},
        )
        await _me(stage.world, tokens)

        await stage.world.call(
            "POST",
            f"{_SSO}/{stage.campus.id}/callback",
            data={"logoutRequest": _logout_request(ticket)},
        )

        await _me(stage.world, tokens, expect=401)
        ada = await _ada(stage)
        row = await stage.world.one(
            "auth.sso_logout", actor=None, org=stage.acme, target=("user", ada.id), ip=None
        )
        assert "CAS single logout" in (row.detail or "")

    async def test_a_cas_ticket_does_not_work_at_another_provider(self, stage: Stage) -> None:
        tokens = _signed_in(await stage.cas_sign_in())
        ticket = (await _link(stage)).session_ref
        assert ticket

        await stage.world.call(
            "POST",
            f"{_SSO}/{stage.oidc.id}/callback",
            data={"logoutRequest": _logout_request(ticket)},
        )
        await _me(stage.world, tokens)

    async def test_signing_in_again_works_after_an_upstream_logout(self, stage: Stage) -> None:
        _signed_in(await stage.oidc_sign_in())
        await self._notify(stage, stage.idp.logout_token(sub="kc-1001"))
        # A session issued in the very second of the logout counts as ended
        # with it (token times are whole seconds); a person takes longer.
        await asyncio.sleep(1.1)

        tokens = _signed_in(await stage.oidc_sign_in())
        await _me(stage.world, tokens)


class TestReplayMemoryIsPerIssuer:
    """One provider signing many logout tokens does not make another
    provider's used token usable again."""

    def test_a_full_bucket_does_not_push_out_another_issuers_tokens(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sso.clear_discovery_cache()
        monkeypatch.setattr(sso, "_MAX_SEEN_LOGOUT_TOKENS_PER_ISSUER", 3)
        later = time.time() + 3600
        assert sso._first_use_of_logout_token("https://good.example.test", "j-1", later)

        for n in range(50):
            assert sso._first_use_of_logout_token("https://noisy.example.test", f"n-{n}", later)

        assert not sso._first_use_of_logout_token("https://good.example.test", "j-1", later)
        assert len(sso._seen_logout_tokens["https://noisy.example.test"]) == 3
        sso.clear_discovery_cache()

    def test_within_one_issuer_the_oldest_goes_first_once_full(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sso.clear_discovery_cache()
        monkeypatch.setattr(sso, "_MAX_SEEN_LOGOUT_TOKENS_PER_ISSUER", 2)
        later = time.time() + 3600
        issuer = "https://idp.example.test"
        for token_id in ("a", "b", "c"):
            assert sso._first_use_of_logout_token(issuer, token_id, later)

        assert not sso._first_use_of_logout_token(issuer, "c", later)
        assert sso._first_use_of_logout_token(issuer, "a", later)
        sso.clear_discovery_cache()

    def test_an_expired_entry_makes_room_first(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sso.clear_discovery_cache()
        monkeypatch.setattr(sso, "_MAX_SEEN_LOGOUT_TOKENS_PER_ISSUER", 2)
        issuer = "https://idp.example.test"
        assert sso._first_use_of_logout_token(issuer, "old", time.time() - 3600)
        assert sso._first_use_of_logout_token(issuer, "kept", time.time() + 3600)
        assert sso._first_use_of_logout_token(issuer, "new", time.time() + 3600)

        assert not sso._first_use_of_logout_token(issuer, "kept", time.time() + 3600)
        sso.clear_discovery_cache()
