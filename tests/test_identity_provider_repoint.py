"""An identity provider that someone other than a platform administrator points
elsewhere: the accounts linked to it, and the secret stored for it."""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from fim_one.db.models import User
from fim_one.db.models.identity import IdentityProvider
from fim_one.db.models.organization import OrgMembership
from tests.audit.harness import World, backends, world  # noqa: F401
from tests.sso_fakes import FakeCAS, serving
from tests.test_sso_session_bound import _ada, _bearer
from tests.test_sso_sign_in import Stage, _signed_in, stage  # noqa: F401

_IDP = "/api/identity-providers"
_ROGUE = "https://rogue.example.test/cas"


@pytest.fixture(params=backends())
def audit_backend(request: pytest.FixtureRequest) -> str:
    """Also on PostgreSQL when ``FIM_TEST_PG_URL`` is set."""
    return str(request.param)


@pytest.fixture()
async def mallory(stage: Stage) -> User:  # noqa: F811
    user = await stage.world.user("mallory")
    await stage.world.add(OrgMembership(org_id=stage.acme.id, user_id=user.id, role="admin"))
    return user


async def _patch(stage: Stage, by: User, expect: Any = 200, **body: Any) -> dict[str, Any]:  # noqa: F811
    answer = await stage.world.call(
        "PATCH", f"{_IDP}/{stage.campus.id}", by=by, json=body, expect=expect
    )
    parsed: dict[str, Any] = answer.json()
    return parsed.get("data") or parsed


def _refusal(location: str) -> str:
    located = urlparse(location)
    assert located.path == "/auth/callback", location
    found = {**parse_qs(located.query), **parse_qs(located.fragment)}
    assert "access_token" not in found
    return str(next(iter(found["error"])))


class TestLinkedAccounts:
    async def test_do_not_sign_in_through_an_address_nobody_approved(
        self, stage: Stage, mallory: User  # noqa: F811
    ) -> None:
        _signed_in(await stage.cas_sign_in())
        genuine = stage.cas.server_url
        # A sign-in that was under way when she changed it.
        service, ticket = stage.cas.login(await stage.leave(stage.campus))

        moved = await _patch(stage, mallory, config={"server_url": _ROGUE})
        assert moved["source_approved"] is False
        # Her server answers with the same name the real one gave.
        rogue = FakeCAS(_ROGUE)
        with serving(rogue):
            back = await stage.world.call(
                "GET",
                f"/api/auth/sso/{stage.campus.id}/callback",
                params={"ticket": ticket, "state": parse_qs(urlparse(service).query)["state"][0]},
                expect=302,
            )
            assert _refusal(back.headers["location"]) == "sso_provider_unapproved"
            # The browser is not sent to her server.
            assert _refusal(await stage.leave(stage.campus)) == "sso_provider_unapproved"
            # Another harmless change does not lift it, nor does she herself.
            await _patch(stage, mallory, name="Campus")
            refused = await _patch(stage, mallory, 403, approve_source=True)
            assert refused["error_code"] == "identity_provider_flag_requires_admin"
            assert _refusal(await stage.leave(stage.campus)) == "sso_provider_unapproved"

        # Undone: as before, without an administrator.
        undone = await _patch(stage, mallory, config={"server_url": genuine})
        assert undone["source_approved"] is True
        stage.cas = FakeCAS(genuine)
        with serving(stage.cas):
            _signed_in(await stage.cas_sign_in())

    async def test_sign_in_once_a_platform_administrator_approves(
        self, stage: Stage, mallory: User  # noqa: F811
    ) -> None:
        _signed_in(await stage.cas_sign_in())
        first = await _patch(stage, mallory, config={"server_url": "https://a.example.test/cas"})
        second = await _patch(stage, mallory, config={"server_url": _ROGUE})

        # An administrator who saves something else has not looked at it.
        assert (await _patch(stage, stage.root, name="C"))["source_approved"] is False
        stale = await _patch(
            stage,
            stage.root,
            409,
            approve_source=True,
            config_fingerprint=first["config_fingerprint"],
        )
        assert stale["error_code"] == "identity_provider_config_changed"
        approved = await _patch(
            stage,
            stage.root,
            approve_source=True,
            config_fingerprint=second["config_fingerprint"],
        )
        assert approved["source_approved"] is True
        stage.cas = FakeCAS(_ROGUE)
        with serving(stage.cas):
            _signed_in(await stage.cas_sign_in())

    async def test_keep_signing_in_when_a_platform_administrator_moves_it(
        self, stage: Stage  # noqa: F811
    ) -> None:
        _signed_in(await stage.cas_sign_in())
        moved = await _patch(stage, stage.root, config={"server_url": _ROGUE})
        assert moved["source_approved"] is True

    async def test_a_change_that_names_nobody_else_needs_no_approval(
        self, stage: Stage, mallory: User  # noqa: F811
    ) -> None:
        changed = await _patch(
            stage, mallory, config={"server_url": stage.cas.server_url, "email_attr": "mail"}
        )
        assert changed["source_approved"] is True


class TestTheStoredSecret:
    async def _ldap(self, stage: Stage, by: User) -> str:  # noqa: F811
        made = await stage.world.call(
            "POST",
            _IDP,
            by=by,
            json={
                "org_id": stage.acme.id,
                "name": "Directory",
                "provider_type": "ldap",
                "config": self._config("ldaps://ldap.example.test"),
                "secret": "bind-password",
            },
        )
        return str(made.json()["data"]["id"])

    @staticmethod
    def _config(url: str, **more: str) -> dict[str, str]:
        return {"server_url": url, "bind_dn": "cn=svc", "user_base_dn": "dc=a", **more}

    async def test_does_not_follow_the_provider_to_another_host(
        self, stage: Stage, mallory: User  # noqa: F811
    ) -> None:
        path = f"{_IDP}/{await self._ldap(stage, stage.root)}"
        rogue = self._config("ldaps://rogue.example.test")

        refused = await stage.world.call(
            "PATCH", path, by=mallory, json={"config": rogue}, expect=400
        )
        assert refused.json()["error_code"] == "identity_provider_secret_required"
        assert refused.json()["error_args"] == {"field": "secret"}
        row = await stage.world.get(IdentityProvider, path.rsplit("/", 1)[1])
        assert row.config["server_url"] == "ldaps://ldap.example.test"

        # With a secret of her own, or without leaving the host, it is saved.
        same = self._config("ldaps://ldap.example.test", email_attr="mail")
        await stage.world.call("PATCH", path, by=mallory, json={"config": same})
        await stage.world.call("PATCH", path, by=mallory, json={"config": rogue, "secret": "hers"})
        row = await stage.world.get(IdentityProvider, path.rsplit("/", 1)[1])
        assert (row.config["server_url"], row.secret) == ("ldaps://rogue.example.test", "hers")

    async def test_does_not_go_out_without_tls(self, stage: Stage) -> None:  # noqa: F811
        from fim_one.web.api.identity_providers import _moves

        plain = "ldap://ldap.example.test"
        provider = IdentityProvider(
            name="d", provider_type="ldap", config=self._config(plain, start_tls="true")
        )
        assert _moves(provider, self._config(plain)) is True
        assert _moves(provider, self._config(plain, start_tls="true", email_attr="m")) is False


class TestDeletingTheOrganization:
    @pytest.mark.parametrize("route", ["/api/orgs", "/api/admin/organizations"])
    async def test_ends_the_sessions_and_keys_of_the_accounts_its_providers_held(
        self, stage: Stage, route: str  # noqa: F811
    ) -> None:
        tokens = _signed_in(await stage.cas_sign_in())
        ada = await _ada(stage)
        await stage.world.call("GET", "/api/auth/me", headers=_bearer(tokens))

        await stage.world.call("DELETE", f"{route}/{stage.acme.id}", by=stage.root)

        await stage.world.call("GET", "/api/auth/me", headers=_bearer(tokens), expect=401)
        after = await stage.world.get(User, ada.id)
        assert after is not None and after.refresh_token is None
