"""Provider addresses carry sign-in codes, tokens and tickets: https, except
on this machine. A provider stored with an http address still loads and is
refused at sign-in."""

from __future__ import annotations

from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest

from fim_one.web import sso
from tests.audit.harness import World, world  # noqa: F401
from tests.sso_fakes import from_sign_in_page
from tests.test_sso_sign_in import Stage, stage  # noqa: F401

_SSO = "/api/auth/sso"
_PROVIDERS = "/api/identity-providers"
# The stage answers provider requests from fakes; these tests need the real
# path up to the point where it would open a connection.
_REAL_REQUEST = sso._request


class TestWhichAddressesMayCarryASignIn:
    @pytest.mark.parametrize(
        "url",
        [
            "https://idp.example.test/realms/x",
            "http://localhost:8080/realms/x",
            "http://keycloak.localhost/realms/x",
            "http://127.0.0.1:8080/realms/x",
            "http://127.8.9.10/cas",
            "http://[::1]:8443/cas",
        ],
    )
    def test_https_anywhere_and_http_on_this_machine(self, url: str) -> None:
        assert sso.insecure_transport(url) is None

    @pytest.mark.parametrize(
        "url",
        [
            "http://idp.example.test/realms/x",
            "http://203.0.113.7/cas",
            "http://10.0.0.5/realms/x",
            "http://localhost.example.test/realms/x",
            "http://keycloak.internal:8080/realms/x",
        ],
    )
    def test_http_elsewhere_is_refused(self, url: str) -> None:
        reason = sso.insecure_transport(url)
        assert reason is not None and "https" in reason
        with pytest.raises(ValueError, match="https"):
            sso.check_provider_url(url)
        # Also for a host the operator named as internal.
        with patch.dict("os.environ", {"SSO_INTERNAL_HOSTS": urlparse(url).netloc}):
            with pytest.raises(ValueError, match="https"):
                sso.check_provider_url(url, internal_ok=True)

    async def test_no_request_leaves_for_an_http_address(self) -> None:
        with pytest.raises(sso.SSOError) as refused:
            await _REAL_REQUEST("GET", "http://idp.example.test/realms/x/certs")
        assert refused.value.code == "sso_provider_insecure"
        with pytest.raises(sso.SSOError):
            sso.cas_login_url("http://cas.example.test/cas", "https://app.example.test/cb")


class TestSavingAProvider:
    @pytest.mark.parametrize(
        ("provider_type", "config"),
        [
            ("oidc", {"issuer": "http://idp.example.test/realms/x", "client_id": "fim-one"}),
            ("cas", {"server_url": "http://cas.example.test/cas"}),
        ],
    )
    async def test_an_http_address_is_not_saved(
        self, stage: Stage, provider_type: str, config: dict[str, str]  # noqa: F811
    ) -> None:
        body = {"name": "Plain", "provider_type": provider_type, "config": config, "secret": "s"}

        refused = await stage.world.call("POST", _PROVIDERS, by=stage.root, json=body, expect=400)

        assert refused.json()["error_code"] == "identity_provider_url_blocked"
        assert "https" in refused.json()["detail"]


class TestAProviderStoredWithAnHttpAddress:
    async def _refused(self, stage: Stage, provider_id: str) -> str:  # noqa: F811
        with patch.object(sso, "_request", _REAL_REQUEST):
            sso.clear_discovery_cache()
            response = await stage.world.call(
                "POST", f"{_SSO}/{provider_id}/authorize", headers=from_sign_in_page(), expect=303
            )
        location = urlparse(response.headers["location"])
        assert location.path == "/auth/callback"
        return parse_qs(location.query)["error"][0]

    async def test_oidc_still_loads_and_does_not_sign_in(self, stage: Stage) -> None:  # noqa: F811
        await stage.set(
            stage.oidc, config={"issuer": "http://idp.example.test/realms/acme", "client_id": "c"}
        )

        listed = (await stage.world.call("GET", f"{_SSO}/providers")).json()["providers"]
        managed = (await stage.world.call("GET", _PROVIDERS, by=stage.root)).json()["data"]

        assert [p["id"] for p in listed] == [stage.oidc.id]
        assert stage.oidc.id in [p["id"] for p in managed]
        assert await self._refused(stage, stage.oidc.id) == "sso_provider_insecure"
        # The administrator's Test button says why.
        with patch.object(sso, "_request", _REAL_REQUEST):
            tested = (
                await stage.world.call(
                    "POST", f"{_PROVIDERS}/{stage.oidc.id}/test", by=stage.root
                )
            ).json()["data"]
        assert tested["ok"] is False and tested["error"] == "sso_provider_insecure"
        assert "does not use https" in tested["detail"]

    async def test_cas_does_not_send_the_browser_there(self, stage: Stage) -> None:  # noqa: F811
        await stage.set(stage.campus, config={"server_url": "http://cas.example.test/cas"})

        assert await self._refused(stage, stage.campus.id) == "sso_provider_insecure"
        with patch.object(sso, "_request", _REAL_REQUEST):
            tested = (
                await stage.world.call(
                    "POST", f"{_PROVIDERS}/{stage.campus.id}/test", by=stage.root
                )
            ).json()["data"]
        assert tested["ok"] is False and tested["error"] == "sso_provider_insecure"
