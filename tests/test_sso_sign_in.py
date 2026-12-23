"""Signing in through a configured identity provider (OIDC, CAS)."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlparse

import pyotp
import pytest
from httpx import Response
from sqlalchemy import select

from fim_one.db.models import User
from fim_one.db.models.identity import ExternalIdentity, IdentityProvider
from fim_one.db.models.organization import Organization, OrgMembership
from fim_one.web import sso
from fim_one.web.services.address_lock import lock_address
from tests.audit.harness import World, world  # noqa: F401
from tests.sso_fakes import FakeCAS, FakeOIDC, from_sign_in_page, serving, signing_key
from tests.totp import current_code

_SSO = "/api/auth/sso"


@dataclass
class Stage:
    world: World
    root: User
    acme: Organization
    idp: FakeOIDC
    cas: FakeCAS
    oidc: IdentityProvider
    campus: IdentityProvider

    async def set(self, provider: IdentityProvider, **fields: Any) -> None:
        async with self.world.factory() as db:
            row = await db.get(IdentityProvider, provider.id)
            assert row is not None
            for key, value in fields.items():
                setattr(row, key, value)
            await db.commit()

    async def leave(self, provider: IdentityProvider) -> str:
        """Start a sign-in; return where the browser is sent."""
        response = await self.world.call("POST", f"{_SSO}/{provider.id}/authorize", headers=from_sign_in_page(), expect=303)
        return str(response.headers["location"])

    async def oidc_sign_in(self, **callback: Any) -> Response:
        location = await self.leave(self.oidc)
        code = self.idp.authorize(location)
        state = parse_qs(urlparse(location).query)["state"][0]
        params = {"code": code, "state": state, **callback}
        return await self.world.call(
            "GET", f"{_SSO}/{self.oidc.id}/callback", params=params, expect=302
        )

    async def cas_sign_in(self) -> Response:
        service, ticket = self.cas.login(await self.leave(self.campus))
        state = parse_qs(urlparse(service).query)["state"][0]
        return await self.world.call(
            "GET",
            f"{_SSO}/{self.campus.id}/callback",
            params={"ticket": ticket, "state": state},
            expect=302,
        )

    async def links(self) -> list[tuple[str, str, str]]:
        async with self.world.factory() as db:
            rows = (await db.execute(select(ExternalIdentity))).scalars().all()
            return [(r.provider_id, r.subject, r.user_id) for r in rows]

    async def users(self) -> list[User]:
        async with self.world.factory() as db:
            return list((await db.execute(select(User))).scalars().all())


@pytest.fixture()
async def stage(world: World) -> AsyncIterator[Stage]:
    root = await world.user("root", admin=True)
    acme = await world.org("Acme", root)
    idp, cas = FakeOIDC(), FakeCAS()
    oidc = IdentityProvider(
        org_id=None,
        name="Keycloak",
        provider_type="oidc",
        config={"issuer": idp.issuer, "client_id": idp.client_id},
        secret=idp.client_secret,
        allow_signup=True,
    )
    campus = IdentityProvider(
        org_id=acme.id,
        name="Campus CAS",
        provider_type="cas",
        config={"server_url": cas.server_url},
        allow_signup=True,
    )
    await world.add(oidc, campus)
    with serving(idp, cas):
        yield Stage(world, root, acme, idp, cas, oidc, campus)


def _signed_in(response: Response) -> dict[str, str]:
    location = urlparse(response.headers["location"])
    assert location.path == "/auth/callback" and not location.query, response.headers["location"]
    return {k: v[0] for k, v in parse_qs(location.fragment).items()}


def _refused(response: Response) -> str:
    location = urlparse(response.headers["location"])
    assert location.path == "/auth/callback" and not location.fragment
    return parse_qs(location.query)["error"][0]


def _login(row: Any) -> tuple[Any, ...]:
    return (row.user_id, row.email, row.method, row.success, row.failure_reason)


class TestProvidersOnTheSignInPage:
    async def test_instance_providers_always_an_organizations_by_its_slug(
        self, stage: Stage
    ) -> None:
        plain = (await stage.world.call("GET", f"{_SSO}/providers")).json()["providers"]
        for_acme = (await stage.world.call("GET", f"{_SSO}/providers?org=acme")).json()
        unknown = (await stage.world.call("GET", f"{_SSO}/providers?org=nope")).json()

        assert plain == [{"id": stage.oidc.id, "name": "Keycloak", "type": "oidc"}]
        assert [p["name"] for p in for_acme["providers"]] == ["Keycloak", "Campus CAS"]
        assert unknown["providers"] == plain

    async def test_a_provider_switched_off_is_not_offered_and_does_not_sign_in(
        self, stage: Stage
    ) -> None:
        await stage.set(stage.oidc, is_active=False)

        listed = (await stage.world.call("GET", f"{_SSO}/providers")).json()["providers"]
        response = await stage.world.call("POST", f"{_SSO}/{stage.oidc.id}/authorize", headers=from_sign_in_page(), expect=303)

        assert listed == []
        assert _refused(response) == "sso_provider_unavailable"

    async def test_an_unknown_or_built_in_provider_id_goes_nowhere(self, stage: Stage) -> None:
        from fim_one.web.services.identity import ensure_builtin_provider

        async with stage.world.factory() as db:
            github = await ensure_builtin_provider(db, "github")
            await db.commit()
        for provider_id in ("no-such-id", github.id):
            response = await stage.world.call(
                "POST", f"{_SSO}/{provider_id}/authorize", headers=from_sign_in_page(), expect=303
            )
            assert _refused(response) == "sso_provider_unavailable"


class TestOidcSignIn:
    async def test_first_sign_in_creates_the_account_and_the_link(self, stage: Stage) -> None:
        location = await stage.leave(stage.oidc)
        query = {k: v[0] for k, v in parse_qs(urlparse(location).query).items()}
        assert query["redirect_uri"] == f"http://localhost:8000{_SSO}/{stage.oidc.id}/callback"
        assert query["scope"] == "openid profile email"
        assert query["nonce"] and query["code_challenge"] and query["state"]

        tokens = _signed_in(
            await stage.world.call(
                "GET",
                f"{_SSO}/{stage.oidc.id}/callback",
                params={"code": stage.idp.authorize(location), "state": query["state"]},
                expect=302,
            )
        )

        assert tokens["access_token"] and tokens["refresh_token"]
        ada = next(u for u in await stage.users() if u.username == "ada")
        assert (ada.email, ada.display_name, ada.password_hash) == (
            "ada@example.test",
            "Ada Lovelace",
            None,
        )
        # The provider is not trusted for addresses: the address is unproven.
        assert ada.email_verified is False
        assert await stage.links() == [(stage.oidc.id, "kc-1001", ada.id)]
        (row,) = await stage.world.logins()
        assert _login(row) == (ada.id, "ada@example.test", "sso:oidc", True, None)
        await stage.world.one("auth.sso_signup", actor=ada, target=("user", ada.id))

        me = await stage.world.call(
            "GET", "/api/auth/me", headers={"Authorization": f"Bearer {tokens['access_token']}"}
        )
        (binding,) = me.json()["data"]["oauth_bindings"]
        assert binding["provider"] == stage.oidc.id

    async def test_the_second_sign_in_is_the_same_account(self, stage: Stage) -> None:
        _signed_in(await stage.oidc_sign_in())
        stage.idp.claims.update(email="changed@example.test", preferred_username="other")
        _signed_in(await stage.oidc_sign_in())

        assert len(await stage.links()) == 1
        assert sorted(u.username or "" for u in await stage.users()) == ["ada", "root"]
        # The account's own address does not follow the provider.
        ada = next(u for u in await stage.users() if u.username == "ada")
        assert ada.email == "ada@example.test"

    async def test_without_signup_an_unknown_subject_is_refused(self, stage: Stage) -> None:
        await stage.set(stage.oidc, allow_signup=False)

        assert _refused(await stage.oidc_sign_in()) == "sso_account_not_found"
        assert await stage.links() == []
        assert [u.username for u in await stage.users()] == ["root"]
        (row,) = await stage.world.logins()
        assert _login(row) == (None, "ada@example.test", "sso:oidc", False, "sso_account_not_found")

    async def test_no_address_no_account(self, stage: Stage) -> None:
        stage.idp.claims.update(email=None, email_verified=None)
        assert _refused(await stage.oidc_sign_in()) == "sso_email_required"
        assert [u.username for u in await stage.users()] == ["root"]

    async def test_a_disabled_account_does_not_sign_in(self, stage: Stage) -> None:
        _signed_in(await stage.oidc_sign_in())
        async with stage.world.factory() as db:
            ada = (await db.execute(select(User).where(User.username == "ada"))).scalar_one()
            ada.is_active = False
            await db.commit()

        assert _refused(await stage.oidc_sign_in()) == "account_disabled"
        last = (await stage.world.logins())[-1]
        assert _login(last)[2:] == ("sso:oidc", False, "account_disabled")

    async def test_the_second_factor_is_still_asked_for(self, stage: Stage) -> None:
        _signed_in(await stage.oidc_sign_in())
        secret = pyotp.random_base32()
        async with stage.world.factory() as db:
            ada = (await db.execute(select(User).where(User.username == "ada"))).scalar_one()
            ada.totp_enabled, ada.totp_secret = True, secret
            await db.commit()

        handed = _signed_in(await stage.oidc_sign_in())

        assert handed.keys() == {"requires_2fa", "temp_token"}
        pending = (await stage.world.logins())[-1]
        assert _login(pending)[2:] == ("sso:oidc", False, "2fa_pending")
        done = await stage.world.call(
            "POST",
            "/api/auth/login/verify-2fa",
            json={"temp_token": handed["temp_token"], "code": current_code(secret)},
        )
        assert done.json()["access_token"]
        assert _login((await stage.world.logins())[-1])[2:] == ("sso:oidc", True, None)


class TestWhatAProviderSaysIsHeldToWhatIsStored:
    @pytest.mark.parametrize("claim", ["sub", "sid"])
    async def test_a_subject_or_session_too_long_to_store_is_refused(
        self, stage: Stage, claim: str
    ) -> None:
        stage.idp.claims[claim] = "x" * 256

        assert _refused(await stage.oidc_sign_in()) == "sso_failed"
        assert await stage.links() == []
        assert [u.username for u in await stage.users()] == ["root"]

    async def test_the_longest_subject_that_fits_signs_in(self, stage: Stage) -> None:
        stage.idp.claims.update(sub="s" * 255, sid="t" * 255)

        _signed_in(await stage.oidc_sign_in())

        ((_, subject, _),) = await stage.links()
        assert subject == "s" * 255

    @pytest.mark.parametrize(
        "address", ["not an email <script>", "ada@", "@example.test", "a@b", "x" * 250 + "@e.test"]
    )
    async def test_an_address_that_is_not_one_counts_as_none(
        self, stage: Stage, address: str
    ) -> None:
        stage.idp.claims["email"] = address

        assert _refused(await stage.oidc_sign_in()) == "sso_email_required"
        assert [u.username for u in await stage.users()] == ["root"]

    async def test_an_address_is_stored_the_way_every_other_is(self, stage: Stage) -> None:
        stage.idp.claims["email"] = "  Ada.L@Example.Test. "

        _signed_in(await stage.oidc_sign_in())

        created = next(u for u in await stage.users() if u.username == "ada")
        assert created.email == "ada.l@example.test"

    @pytest.mark.parametrize("wanted", ["admin", "Administrator", "ROOT", "system", "support"])
    async def test_a_name_that_reads_as_the_instances_own_is_not_given(
        self, stage: Stage, wanted: str
    ) -> None:
        stage.idp.claims["preferred_username"] = wanted

        _signed_in(await stage.oidc_sign_in())

        assert sorted(u.username for u in await stage.users()) == ["oidc_user", "root"]

    async def test_cas_attributes_are_held_to_the_same(self, stage: Stage) -> None:
        stage.cas.attributes["mail"] = "nobody home"
        assert _refused(await stage.cas_sign_in()) == "sso_email_required"

        stage.cas.attributes["mail"] = "ada@example.test"
        stage.cas.user = "u" * 256
        assert _refused(await stage.cas_sign_in()) == "sso_failed"

        stage.cas.user = "admin"
        _signed_in(await stage.cas_sign_in())
        assert sorted(u.username for u in await stage.users()) == ["cas_user", "root"]


class TestAddressMatching:
    """An address links a sign-in to an existing account only when the provider
    says it is verified and a platform administrator trusts the provider for it."""

    async def test_untrusted_provider_never_matches_by_address(self, stage: Stage) -> None:
        ada = await stage.world.user("ada")
        stage.idp.claims["email"] = ada.email

        _signed_in(await stage.oidc_sign_in())

        ((_, _, linked_user),) = await stage.links()
        assert linked_user != ada.id
        created = next(u for u in await stage.users() if u.id == linked_user)
        assert created.email == ada.email and created.email_verified is False

    async def test_trusted_provider_and_verified_address_match(self, stage: Stage) -> None:
        ada = await stage.world.user("ada")
        stage.idp.claims["email"] = ada.email.upper()
        await stage.set(stage.oidc, email_trusted=True, allow_signup=False)

        _signed_in(await stage.oidc_sign_in())

        assert await stage.links() == [(stage.oidc.id, "kc-1001", ada.id)]
        assert len(await stage.users()) == 2

    async def test_trusted_provider_but_unverified_address_does_not_match(
        self, stage: Stage
    ) -> None:
        ada = await stage.world.user("ada")
        stage.idp.claims.update(email=ada.email, email_verified=False)
        await stage.set(stage.oidc, email_trusted=True, allow_signup=False)

        assert _refused(await stage.oidc_sign_in()) == "sso_account_not_found"
        assert await stage.links() == []

    async def test_an_unproven_local_address_is_not_a_match(self, stage: Stage) -> None:
        ada = await stage.world.user("ada")
        async with stage.world.factory() as db:
            row = await db.get(User, ada.id)
            assert row is not None
            row.email_verified = False
            await db.commit()
        stage.idp.claims["email"] = ada.email
        await stage.set(stage.oidc, email_trusted=True, allow_signup=False)

        assert _refused(await stage.oidc_sign_in()) == "sso_account_not_found"

    async def test_an_account_already_another_subject_of_the_provider_is_not_taken(
        self, stage: Stage
    ) -> None:
        ada = await stage.world.user("ada")
        await stage.world.add(
            ExternalIdentity(user_id=ada.id, provider_id=stage.oidc.id, subject="kc-original")
        )
        stage.idp.claims["email"] = ada.email
        await stage.set(stage.oidc, email_trusted=True)

        assert _refused(await stage.oidc_sign_in()) == "sso_account_conflict"
        assert await stage.links() == [(stage.oidc.id, "kc-original", ada.id)]


class TestASignInStartsOnTheSignInPage:
    """Leaving for the provider is a POST from the frontend. A link, or a form
    on another site, starts nothing and sets no cookie."""

    async def _start(self, stage: Stage, provider: IdentityProvider, **headers: str) -> Response:
        return await stage.world.call(
            "POST", f"{_SSO}/{provider.id}/authorize", headers=headers, expect=303
        )

    @pytest.mark.parametrize("which", ["oidc", "campus"])
    async def test_a_link_does_not_start_a_sign_in(self, stage: Stage, which: str) -> None:
        provider: IdentityProvider = getattr(stage, which)
        response = await stage.world.call(
            "GET", f"{_SSO}/{provider.id}/authorize", headers=from_sign_in_page(), expect=405
        )
        assert "set-cookie" not in response.headers
        assert stage.idp.requests == [] and stage.cas.requests == []

    @pytest.mark.parametrize(
        "headers",
        [
            {},
            {"Origin": "https://evil.example.test"},
            {"Origin": "null"},
            {"Origin": "null", "Referer": "http://localhost:3000/login"},
            {"Origin": "https://evil.example.test", "Referer": "http://localhost:3000/login"},
            {"Referer": "https://evil.example.test/?http://localhost:3000/"},
            {"Origin": "http://localhost:3000.evil.example.test"},
            {"Origin": "http://localhost:3000@evil.example.test"},
            {"Origin": "https://localhost:3000"},
            {"Origin": "http://localhost:3001"},
        ],
    )
    @pytest.mark.parametrize("which", ["oidc", "campus"])
    async def test_a_request_from_elsewhere_is_turned_back(
        self, stage: Stage, which: str, headers: dict[str, str]
    ) -> None:
        response = await self._start(stage, getattr(stage, which), **headers)

        assert _refused(response) == "sso_origin_refused"
        assert "fim_sso_flow=ey" not in response.headers.get("set-cookie", "")
        assert "fim_sso_flow=gAAAA" not in response.headers.get("set-cookie", "")
        # Nothing was asked of the provider either.
        assert stage.idp.requests == [] and stage.cas.requests == []

    @pytest.mark.parametrize(
        "headers",
        [
            {"Origin": "http://localhost:3000"},
            {"Origin": "HTTP://LOCALHOST:3000"},
            {"Referer": "http://localhost:3000/login?org=acme"},
        ],
    )
    async def test_the_sign_in_page_starts_one(
        self, stage: Stage, headers: dict[str, str]
    ) -> None:
        response = await self._start(stage, stage.oidc, **headers)

        assert response.headers["location"].startswith(f"{stage.idp.issuer}/auth?")
        assert "fim_sso_flow=" in response.headers["set-cookie"]

    async def test_another_origin_the_operator_named_for_the_frontend(
        self, stage: Stage, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CORS_ORIGINS", "https://app.example.test, https://other.example.test/")
        response = await self._start(stage, stage.campus, Origin="https://other.example.test")
        assert response.headers["location"].startswith(f"{stage.cas.server_url}/login?")

        refused = await self._start(stage, stage.campus, Origin="https://third.example.test")
        assert _refused(refused) == "sso_origin_refused"


class TestTheReturnBelongsToTheBrowserThatLeft:
    async def test_no_cookie_no_sign_in(self, stage: Stage) -> None:
        location = await stage.leave(stage.oidc)
        code = stage.idp.authorize(location)
        state = parse_qs(urlparse(location).query)["state"][0]
        stage.world.client.cookies.clear()

        response = await stage.world.call(
            "GET",
            f"{_SSO}/{stage.oidc.id}/callback",
            params={"code": code, "state": state},
            expect=302,
        )

        assert _refused(response) == "sso_failed"
        assert await stage.links() == []
        # The code was never sent on.
        assert not [r for r in stage.idp.requests if r[1].endswith("/token")]

    async def test_another_state_no_sign_in(self, stage: Stage) -> None:
        code = stage.idp.authorize(await stage.leave(stage.oidc))
        response = await stage.world.call(
            "GET",
            f"{_SSO}/{stage.oidc.id}/callback",
            params={"code": code, "state": "made-up"},
            expect=302,
        )
        assert _refused(response) == "sso_failed"

    async def test_a_flow_started_for_one_provider_does_not_finish_at_another(
        self, stage: Stage
    ) -> None:
        location = await stage.leave(stage.oidc)
        state = parse_qs(urlparse(location).query)["state"][0]
        _, ticket = stage.cas.login(await _other_browser_leaves(stage))

        response = await stage.world.call(
            "GET",
            f"{_SSO}/{stage.campus.id}/callback",
            params={"ticket": ticket, "state": state},
            expect=302,
        )
        assert _refused(response) == "sso_failed"

    async def test_the_cookie_is_http_only_and_scoped(self, stage: Stage) -> None:
        response = await stage.world.call("POST", f"{_SSO}/{stage.oidc.id}/authorize", headers=from_sign_in_page(), expect=303)
        cookie = response.headers["set-cookie"].lower()
        assert "httponly" in cookie and "samesite=lax" in cookie and "path=/api/auth/sso" in cookie
        # Nothing the provider needs to keep secret is readable in it.
        assert "verifier" not in cookie and "nonce" not in cookie

    async def test_the_provider_reporting_an_error_signs_nobody_in(self, stage: Stage) -> None:
        response = await stage.oidc_sign_in(error="access_denied")
        assert _refused(response) == "sso_failed"

    async def test_where_the_session_lands_is_not_up_to_the_request(self, stage: Stage) -> None:
        response = await stage.oidc_sign_in(
            redirect="https://evil.example.test/", redirect_uri="https://evil.example.test/"
        )
        assert response.headers["location"].startswith("http://localhost:3000/auth/callback#")


async def _other_browser_leaves(stage: Stage) -> str:
    """A second browser starts a CAS sign-in; its cookie is not ours."""
    kept = dict(stage.world.client.cookies)
    location = await stage.leave(stage.campus)
    stage.world.client.cookies.clear()
    for name, value in kept.items():
        stage.world.client.cookies.set(name, value, path="/api/auth/sso")
    return location


class TestIdTokenChecks:
    """Each of these tokens is refused, and nobody is signed in."""

    async def _expect_refused(self, stage: Stage) -> None:
        assert _refused(await stage.oidc_sign_in()) == "sso_failed"
        assert await stage.links() == []
        assert [u.username for u in await stage.users()] == ["root"]

    async def test_signed_by_another_key(self, stage: Stage) -> None:
        stage.idp.signed_with = signing_key("attacker")
        await self._expect_refused(stage)

    async def test_signed_with_the_client_secret(self, stage: Stage) -> None:
        stage.idp.algorithm = "HS256"
        await self._expect_refused(stage)

    async def test_an_algorithm_the_providers_key_is_not_for(self, stage: Stage) -> None:
        """ES256 under the key id of the provider's RSA key: refused, not an error."""
        from cryptography.hazmat.primitives.asymmetric import ec

        stage.idp.signed_with = ec.generate_private_key(ec.SECP256R1())
        stage.idp.algorithm = "ES256"
        await self._expect_refused(stage)

    async def test_another_issuer(self, stage: Stage) -> None:
        stage.idp.token_overrides["iss"] = "https://someone-else.example.test"
        await self._expect_refused(stage)

    async def test_another_audience(self, stage: Stage) -> None:
        stage.idp.token_overrides["aud"] = "another-client"
        await self._expect_refused(stage)

    async def test_several_audiences_and_not_the_authorized_party(self, stage: Stage) -> None:
        stage.idp.token_overrides.update(aud=["fim-one", "other"], azp="other")
        await self._expect_refused(stage)

    async def test_one_audience_and_another_authorized_party(self, stage: Stage) -> None:
        stage.idp.token_overrides["azp"] = "another-client"
        await self._expect_refused(stage)

    async def test_this_client_as_the_authorized_party_signs_in(self, stage: Stage) -> None:
        stage.idp.token_overrides["azp"] = "fim-one"
        _signed_in(await stage.oidc_sign_in())

        stage.idp.token_overrides.update(aud=["fim-one", "other"], azp="fim-one")
        _signed_in(await stage.oidc_sign_in())

    async def test_several_audiences_and_no_authorized_party(self, stage: Stage) -> None:
        stage.idp.token_overrides["aud"] = ["fim-one", "other"]
        await self._expect_refused(stage)

    async def test_expired(self, stage: Stage) -> None:
        stage.idp.token_overrides["exp"] = int(time.time()) - 3600
        await self._expect_refused(stage)

    async def test_another_nonce(self, stage: Stage) -> None:
        stage.idp.token_overrides["nonce"] = "replayed-from-elsewhere"
        await self._expect_refused(stage)

    async def test_a_sign_in_without_a_nonce_matches_no_token(self, stage: Stage) -> None:
        """A token with no nonce is not a match for a flow that lost its own."""
        meta = await sso.oidc_discover(stage.idp.issuer, internal_ok=True)
        token = stage.idp.token(nonce=None)

        with pytest.raises(sso.SSOError, match="nonce"):
            await sso._verify_id_token(meta, "fim-one", token, nonce="", internal_ok=True)
        claims = await sso._verify_id_token(meta, "fim-one", token, nonce=None, internal_ok=True)
        assert claims["sub"] == "kc-1001"

    async def test_no_subject(self, stage: Stage) -> None:
        stage.idp.token_overrides["sub"] = None
        await self._expect_refused(stage)

    async def test_discovery_for_another_issuer(self, stage: Stage) -> None:
        stage.idp.metadata_overrides["issuer"] = "https://someone-else.example.test"
        response = await stage.world.call("POST", f"{_SSO}/{stage.oidc.id}/authorize", headers=from_sign_in_page(), expect=303)
        assert _refused(response) == "sso_provider_error"

    async def test_discovery_pointing_inside(self, stage: Stage) -> None:
        stage.idp.metadata_overrides["token_endpoint"] = "http://169.254.169.254/token"
        response = await stage.world.call("POST", f"{_SSO}/{stage.oidc.id}/authorize", headers=from_sign_in_page(), expect=303)
        assert _refused(response) == "sso_provider_error"


class TestCasSignIn:
    async def test_first_sign_in_creates_the_account_in_the_organization(
        self, stage: Stage
    ) -> None:
        tokens = _signed_in(await stage.cas_sign_in())

        assert tokens["access_token"]
        ada = next(u for u in await stage.users() if u.username == "ada")
        assert (ada.email, ada.display_name, ada.email_verified) == (
            "ada@example.test",
            "Ada L",
            False,
        )
        assert await stage.links() == [(stage.campus.id, "ada", ada.id)]
        async with stage.world.factory() as db:
            role = (
                await db.execute(
                    select(OrgMembership.role).where(
                        OrgMembership.org_id == stage.acme.id, OrgMembership.user_id == ada.id
                    )
                )
            ).scalar_one()
        assert role == "member"
        (row,) = await stage.world.logins()
        assert _login(row) == (ada.id, "ada@example.test", "sso:cas", True, None)
        await stage.world.one(
            "auth.sso_signup", actor=ada, org=stage.acme, target=("user", ada.id)
        )

    async def test_the_ticket_is_validated_for_this_sign_ins_own_service(
        self, stage: Stage
    ) -> None:
        service, ticket = stage.cas.login(await stage.leave(stage.campus))
        assert service.startswith(f"http://localhost:8000{_SSO}/{stage.campus.id}/callback?state=")

        # A ticket issued for another service is not accepted for ours.
        stage.cas.tickets[ticket] = "https://another-service.example.test/"
        state = parse_qs(urlparse(service).query)["state"][0]
        response = await stage.world.call(
            "GET",
            f"{_SSO}/{stage.campus.id}/callback",
            params={"ticket": ticket, "state": state},
            expect=302,
        )
        assert _refused(response) == "sso_failed"
        assert await stage.links() == []

    async def test_an_organizations_provider_never_matches_an_account_by_address(
        self, stage: Stage
    ) -> None:
        """Not a member's, not with the trust flag stored on the row: the
        account with that address is not the organization's to sign in to."""
        ada = await stage.world.user("ada")
        await stage.world.add(OrgMembership(org_id=stage.acme.id, user_id=ada.id, role="member"))
        stage.cas.attributes["mail"] = ada.email.upper()
        await stage.set(stage.campus, email_trusted=True, allow_signup=True)

        assert _refused(await stage.cas_sign_in()) == "sso_email_taken"
        assert await stage.links() == []
        assert len(await stage.users()) == 2

        await stage.set(stage.campus, allow_signup=False)
        assert _refused(await stage.cas_sign_in()) == "sso_account_not_found"
        assert await stage.links() == []

    async def test_a_member_added_without_consent_is_not_signed_in_to(
        self, stage: Stage
    ) -> None:
        """The organization's administrator adds someone as a member, then
        has the provider assert their address: nobody is signed in."""
        owner = await stage.world.user("mallory")
        evil = await stage.world.org("Evil", owner)
        bob = await stage.world.user("bob")
        provider = IdentityProvider(
            org_id=evil.id,
            name="Evil CAS",
            provider_type="cas",
            config={"server_url": stage.cas.server_url},
            allow_signup=True,
            email_trusted=True,
        )
        await stage.world.add(provider)
        await stage.world.call(
            "POST",
            f"/api/orgs/{evil.id}/members",
            by=owner,
            json={"email": bob.email, "role": "member"},
        )
        stage.cas.attributes["mail"] = bob.email

        service, ticket = stage.cas.login(await stage.leave(provider))
        state = parse_qs(urlparse(service).query)["state"][0]
        response = await stage.world.call(
            "GET",
            f"{_SSO}/{provider.id}/callback",
            params={"ticket": ticket, "state": state},
            expect=302,
        )

        assert _refused(response) == "sso_email_taken"
        assert await stage.links() == []

    async def test_an_organizations_provider_refuses_an_address_held_unproven(
        self, stage: Stage
    ) -> None:
        ada = await stage.world.user("ada")
        async with stage.world.factory() as db:
            row = await db.get(User, ada.id)
            assert row is not None
            row.email_verified = False
            await db.commit()
        stage.cas.attributes["mail"] = ada.email

        assert _refused(await stage.cas_sign_in()) == "sso_email_taken"
        assert len(await stage.users()) == 2

    async def test_an_address_being_registered_at_the_same_moment_is_taken(
        self, stage: Stage
    ) -> None:
        stage.cas.attributes["mail"] = "Ada@example.test"
        async with stage.world.factory() as registering:
            await lock_address(registering, "ada@example.test")
            registering.add(User(username="ada-r", email="ada@example.test"))
            await registering.flush()
            signing_in = asyncio.create_task(stage.cas_sign_in())
            await asyncio.sleep(0.5)
            await registering.commit()

        assert _refused(await signing_in) == "sso_email_taken"
        assert await stage.links() == []

    async def test_an_organizations_provider_signs_in_the_account_it_created(
        self, stage: Stage
    ) -> None:
        first = _signed_in(await stage.cas_sign_in())
        again = _signed_in(await stage.cas_sign_in())

        assert first["access_token"] and again["access_token"]
        ((_, subject, user_id),) = await stage.links()
        assert subject == "ada"
        created = next(u for u in await stage.users() if u.id == user_id)
        assert created.email_verified is False

    async def test_an_instance_provider_may_match_a_platform_administrator(
        self, stage: Stage
    ) -> None:
        stage.idp.claims["email"] = stage.root.email
        await stage.set(stage.oidc, email_trusted=True, allow_signup=False)

        _signed_in(await stage.oidc_sign_in())

        assert await stage.links() == [(stage.oidc.id, "kc-1001", stage.root.id)]

    async def test_deleting_the_organization_removes_its_providers_and_links(
        self, stage: Stage
    ) -> None:
        _signed_in(await stage.cas_sign_in())
        assert len(await stage.links()) == 1

        await stage.world.call("DELETE", f"/api/orgs/{stage.acme.id}", by=stage.root)

        assert await stage.links() == []
        assert await stage.world.get(IdentityProvider, stage.campus.id) is None
        assert await stage.world.get(IdentityProvider, stage.oidc.id) is not None

    async def test_an_organization_switched_off_takes_its_providers_with_it(
        self, stage: Stage
    ) -> None:
        async with stage.world.factory() as db:
            org = await db.get(Organization, stage.acme.id)
            assert org is not None
            org.is_active = False
            await db.commit()
        response = await stage.world.call(
            "POST", f"{_SSO}/{stage.campus.id}/authorize", headers=from_sign_in_page(), expect=303
        )
        assert _refused(response) == "sso_provider_unavailable"


class TestAnAddressProvenLaterByAnEmailedCode:
    """An account an organization's provider created holds an address nobody
    proved. The first emailed code accepted for it hands the account to
    whoever holds the address, and removes every way in that was set up
    before, the provider link included: the person behind the link need not
    be the person behind the address."""

    async def _prove_by_code(self, stage: Stage, email: str) -> dict[str, Any]:
        from datetime import UTC, datetime, timedelta

        from fim_one.db.models import EmailVerification

        await stage.world.add(
            EmailVerification(
                email=email,
                code="424242",
                purpose="login",
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
            )
        )
        response = await stage.world.call(
            "POST", "/api/auth/login-with-code", json={"email": email, "code": "424242"}
        )
        body = response.json()
        assert isinstance(body, dict)
        return body

    async def test_the_link_is_removed_with_the_other_ways_in(self, stage: Stage) -> None:
        _signed_in(await stage.cas_sign_in())
        ((_, _, created),) = await stage.links()

        proven = await self._prove_by_code(stage, "ada@example.test")

        assert proven["user"]["id"] == created
        assert await stage.links() == []
        user = next(u for u in await stage.users() if u.id == created)
        assert user.email_verified is True

    async def test_an_instance_wide_providers_account_is_not_handed_over(
        self, stage: Stage
    ) -> None:
        """An instance-wide provider gives no organization to take back: what
        it gives is the account. A code does not open it; an administrator
        who manages the provider frees the address."""
        from datetime import UTC, datetime, timedelta

        from fim_one.db.models import EmailVerification

        _signed_in(await stage.oidc_sign_in())
        ((_, _, created),) = await stage.links()
        await stage.world.add(
            EmailVerification(email="ada@example.test", code="424242", purpose="login",
                              expires_at=datetime.now(UTC) + timedelta(minutes=5))
        )

        refused = await stage.world.call(
            "POST", "/api/auth/login-with-code",
            json={"email": "ada@example.test", "code": "424242"}, expect=403,
        )

        assert refused.json()["error_code"] == "account_held_by_provider"
        assert await stage.links() == [(stage.oidc.id, "kc-1001", created)]
        again = _signed_in(await stage.oidc_sign_in())
        assert json.loads(again["user"])["id"] == created

    async def test_an_organizations_provider_is_refused_instead(self, stage: Stage) -> None:
        """No second account: the address now belongs to the proven one."""
        _signed_in(await stage.cas_sign_in())
        ((_, _, created),) = await stage.links()
        await self._prove_by_code(stage, "ada@example.test")

        assert _refused(await stage.cas_sign_in()) == "sso_email_taken"

        assert await stage.links() == []
        assert [u.id for u in await stage.users() if u.email == "ada@example.test"] == [created]


class TestTheOperatorsListIsForInstanceWideProviders:
    async def test_every_request_says_whose_provider_it_is_for(self, stage: Stage) -> None:
        _signed_in(await stage.oidc_sign_in())
        stage.cas.attributes["mail"] = "ada@campus.example.test"
        _signed_in(await stage.cas_sign_in())

        # Discovery, token, keys, userinfo for the instance's provider;
        # ticket validation for the organization's.
        assert stage.idp.internal_ok and all(stage.idp.internal_ok)
        assert stage.cas.internal_ok and not any(stage.cas.internal_ok)

    async def test_an_organizations_oidc_provider_is_asked_as_a_public_one(
        self, stage: Stage
    ) -> None:
        await stage.set(stage.oidc, org_id=stage.acme.id)

        _signed_in(await stage.oidc_sign_in())

        assert stage.idp.internal_ok and not any(stage.idp.internal_ok)


class TestProtocolPieces:
    def test_a_cas_answer_with_an_entity_is_refused(self) -> None:
        body = (
            '<?xml version="1.0"?><!DOCTYPE r [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
            '<cas:serviceResponse xmlns:cas="http://www.yale.edu/tp/cas">'
            "<cas:authenticationSuccess><cas:user>&x;</cas:user></cas:authenticationSuccess>"
            "</cas:serviceResponse>"
        )
        with pytest.raises(sso.SSOError):
            sso.parse_cas_validation(body, {}, "ST-1")

    def test_a_cas_failure_is_a_refusal(self) -> None:
        body = (
            '<cas:serviceResponse xmlns:cas="http://www.yale.edu/tp/cas">'
            '<cas:authenticationFailure code="INVALID_TICKET"/></cas:serviceResponse>'
        )
        with pytest.raises(sso.SSOError) as refused:
            sso.parse_cas_validation(body, {}, "ST-1")
        assert refused.value.code == "sso_failed"

    def test_pkce_pair(self) -> None:
        import base64
        import hashlib

        verifier, challenge = sso.new_pkce_pair()
        digest = hashlib.sha256(verifier.encode()).digest()
        assert challenge == base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        assert 43 <= len(verifier) <= 128

    @pytest.mark.parametrize(
        "url", ["http://127.0.0.1/x", "ftp://idp.example.test/", "https://a:b@idp.example.test/"]
    )
    def test_provider_addresses_refused(self, url: str) -> None:
        with pytest.raises(ValueError):
            sso.check_provider_url(url)


class TestAccountsCreatedPerHourAreLimited:
    """A provider creates at most so many accounts an hour; people already
    linked keep signing in."""

    async def _as(self, stage: Stage, n: int) -> Response:
        stage.idp.claims = {
            **stage.idp.claims,
            "sub": f"kc-{n}",
            "email": f"person{n}@example.test",
            "preferred_username": f"person{n}",
        }
        return await stage.oidc_sign_in()

    async def test_past_the_limit_a_first_sign_in_is_refused_and_recorded(
        self, stage: Stage, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fim_one.web.api import sso as sso_api

        monkeypatch.setattr(sso_api, "SIGNUPS_PER_PROVIDER_HOUR", 2)
        _signed_in(await self._as(stage, 1))
        _signed_in(await self._as(stage, 2))

        assert _refused(await self._as(stage, 3)) == "sso_signup_limited"
        # Already linked: unaffected.
        _signed_in(await self._as(stage, 1))

        assert len(await stage.links()) == 2
        assert not [u for u in await stage.users() if u.email == "person3@example.test"]
        (row,) = await stage.world.events("auth.sso_signup_limited")
        assert row.target_id == stage.oidc.id and row.actor_id is None

    async def test_accounts_created_over_an_hour_ago_do_not_count(
        self, stage: Stage, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from datetime import UTC, datetime, timedelta

        from fim_one.web.api import sso as sso_api

        monkeypatch.setattr(sso_api, "SIGNUPS_PER_PROVIDER_HOUR", 1)
        _signed_in(await self._as(stage, 1))
        assert _refused(await self._as(stage, 2)) == "sso_signup_limited"
        async with stage.world.factory() as db:
            for user in (await db.execute(select(User))).scalars():
                if user.email == "person1@example.test":
                    user.created_at = datetime.now(UTC) - timedelta(hours=2)
            await db.commit()

        _signed_in(await self._as(stage, 2))

    async def test_the_limit_is_per_provider(
        self, stage: Stage, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fim_one.web.api import sso as sso_api

        monkeypatch.setattr(sso_api, "SIGNUPS_PER_PROVIDER_HOUR", 1)
        _signed_in(await self._as(stage, 1))

        _signed_in(await stage.cas_sign_in())
