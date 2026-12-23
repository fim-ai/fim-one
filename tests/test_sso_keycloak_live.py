"""OIDC sign-in against a real Keycloak. Skipped unless one is named.

    docker run -d --name kc -p 127.0.0.1:55462:8080 \\
        -e KC_BOOTSTRAP_ADMIN_USERNAME=admin -e KC_BOOTSTRAP_ADMIN_PASSWORD=admin \\
        quay.io/keycloak/keycloak:26.0 start-dev
    FIM_TEST_KEYCLOAK_URL=http://127.0.0.1:55462 pytest tests/test_sso_keycloak_live.py

The test creates its own realm, client and user through Keycloak's admin
API (``admin`` / ``admin``, or ``FIM_TEST_KEYCLOAK_ADMIN`` as ``user:password``)
and removes the realm afterwards. The browser is played by an HTTP client
that follows Keycloak's login form.
"""

from __future__ import annotations

import asyncio
import os
import re
import threading
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from html import unescape
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from sqlalchemy import select

from fim_one.db.models import User
from fim_one.db.models.identity import ExternalIdentity, IdentityProvider
from fim_one.web import sso
from tests.audit.harness import World, world  # noqa: F401
from tests.sso_fakes import from_sign_in_page

_KEYCLOAK = os.environ.get("FIM_TEST_KEYCLOAK_URL", "").rstrip("/")
pytestmark = [
    pytest.mark.skipif(not _KEYCLOAK, reason="FIM_TEST_KEYCLOAK_URL not set"),
    pytest.mark.timeout(120),
]

_SSO = "/api/auth/sso"
_PASSWORD = "correct horse battery staple"
_CAPTURE_PORT = int(os.environ.get("FIM_TEST_KEYCLOAK_CAPTURE_PORT", "55464"))


class _Capture:
    """Catches the back-channel logout notices Keycloak posts."""

    def __init__(self) -> None:
        self.bodies: list[str] = []
        capture = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                capture.bodies.append(self.rfile.read(length).decode("utf-8"))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args: Any) -> None:
                return

        self.server = HTTPServer(("0.0.0.0", _CAPTURE_PORT), Handler)  # noqa: S104
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> _Capture:
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.server.shutdown()
        self.server.server_close()

    async def wait(self) -> str:
        for _ in range(100):
            if self.bodies:
                return self.bodies[0]
            await asyncio.sleep(0.1)
        raise AssertionError("Keycloak sent no back-channel logout notice")


@dataclass
class Realm:
    name: str
    issuer: str
    client_secret: str
    admin: httpx.AsyncClient
    user_id: str

    async def set_user(self, **fields: Any) -> None:
        resp = await self.admin.put(f"/admin/realms/{self.name}/users/{self.user_id}", json=fields)
        resp.raise_for_status()

    async def sessions(self) -> list[dict[str, Any]]:
        resp = await self.admin.get(f"/admin/realms/{self.name}/users/{self.user_id}/sessions")
        resp.raise_for_status()
        return list(resp.json())


@pytest.fixture()
async def realm(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Realm]:
    host = urlparse(_KEYCLOAK)
    monkeypatch.setenv("SSO_INTERNAL_HOSTS", f"{host.hostname}:{host.port}")
    sso.clear_discovery_cache()
    admin_user, _, admin_password = os.environ.get(
        "FIM_TEST_KEYCLOAK_ADMIN", "admin:admin"
    ).partition(":")
    name = f"fim-{uuid.uuid4().hex[:8]}"
    async with httpx.AsyncClient(base_url=_KEYCLOAK, timeout=30) as admin:
        token = await admin.post(
            "/realms/master/protocol/openid-connect/token",
            data={
                "grant_type": "password",
                "client_id": "admin-cli",
                "username": admin_user,
                "password": admin_password,
            },
        )
        token.raise_for_status()
        admin.headers["Authorization"] = f"Bearer {token.json()['access_token']}"
        secret = uuid.uuid4().hex
        created = await admin.post(
            "/admin/realms",
            json={
                "realm": name,
                "enabled": True,
                "clients": [
                    {
                        "clientId": "fim-one",
                        "secret": secret,
                        "publicClient": False,
                        "standardFlowEnabled": True,
                        "redirectUris": ["http://localhost:8000/api/auth/sso/*"],
                        "attributes": {
                            "pkce.code.challenge.method": "S256",
                            "post.logout.redirect.uris": "http://localhost:3000/*",
                            # Keycloak runs in a container; the notice is
                            # caught on the host and handed to the app.
                            "backchannel.logout.url": (
                                f"http://host.docker.internal:{_CAPTURE_PORT}/logout"
                            ),
                            "backchannel.logout.session.required": "true",
                        },
                    }
                ],
                "users": [
                    {
                        "username": "ada",
                        "email": "ada@example.test",
                        "emailVerified": True,
                        "firstName": "Ada",
                        "lastName": "Lovelace",
                        "enabled": True,
                        "credentials": [
                            {"type": "password", "value": _PASSWORD, "temporary": False}
                        ],
                    }
                ],
            },
        )
        created.raise_for_status()
        try:
            users = await admin.get(f"/admin/realms/{name}/users", params={"username": "ada"})
            users.raise_for_status()
            yield Realm(name, f"{_KEYCLOAK}/realms/{name}", secret, admin, users.json()[0]["id"])
        finally:
            await admin.delete(f"/admin/realms/{name}")
            sso.clear_discovery_cache()


async def _provider(world: World, realm: Realm, **fields: Any) -> IdentityProvider:
    provider = IdentityProvider(
        name="Keycloak",
        provider_type="oidc",
        config={"issuer": realm.issuer, "client_id": "fim-one"},
        secret=realm.client_secret,
        allow_signup=True,
        **fields,
    )
    await world.add(provider)
    return provider


async def _through_keycloak(location: str, *, password: str = _PASSWORD) -> httpx.Response:
    """Play the browser at Keycloak: open the login page, post the form."""
    async with httpx.AsyncClient(timeout=30) as browser:
        page = await browser.get(location)
        assert page.status_code == 200, page.text[:500]
        action = re.search(r'<form[^>]*id="kc-form-login"[^>]*action="([^"]+)"', page.text)
        assert action is not None, page.text[:2000]
        # Keycloak marks its cookies Secure; a browser sends them to
        # localhost over plain http, an HTTP client's cookie jar does not.
        cookies = "; ".join(
            header.split(";", 1)[0] for header in page.headers.get_list("set-cookie")
        )
        return await browser.post(
            unescape(action.group(1)),
            data={"username": "ada", "password": password},
            headers={"Cookie": cookies},
        )


async def _sign_in(world: World, provider: IdentityProvider) -> httpx.Response:
    left = await world.call("POST", f"{_SSO}/{provider.id}/authorize", headers=from_sign_in_page(), expect=303)
    back = await _through_keycloak(left.headers["location"])
    assert back.status_code == 302, back.text[:1000]
    returned = urlparse(back.headers["location"])
    assert returned.path == f"{_SSO}/{provider.id}/callback"
    params = {k: v[0] for k, v in parse_qs(returned.query).items()}
    return await world.call("GET", f"{_SSO}/{provider.id}/callback", params=params, expect=302)


class TestKeycloak:
    async def test_connection_test_reads_the_discovery_document(
        self, world: World, realm: Realm
    ) -> None:
        root = await world.user("root", admin=True)
        provider = await _provider(world, realm)

        result = (
            await world.call("POST", f"/api/identity-providers/{provider.id}/test", by=root)
        ).json()["data"]

        assert result == {"ok": True, "issuer": realm.issuer, "single_logout": True}

    async def test_sign_in_creates_the_account_then_reuses_it(
        self, world: World, realm: Realm
    ) -> None:
        provider = await _provider(world, realm)

        first = urlparse((await _sign_in(world, provider)).headers["location"])
        tokens = {k: v[0] for k, v in parse_qs(first.fragment).items()}
        assert tokens["access_token"] and not first.query

        async with world.factory() as db:
            user = (await db.execute(select(User).where(User.username == "ada"))).scalar_one()
            link = (await db.execute(select(ExternalIdentity))).scalar_one()
        assert (user.email, user.display_name) == ("ada@example.test", "Ada Lovelace")
        assert (link.user_id, link.subject, link.provider_id) == (
            user.id,
            realm.user_id,
            provider.id,
        )
        assert link.session_ref and link.id_token_hint

        second = urlparse((await _sign_in(world, provider)).headers["location"])
        assert "access_token" in second.fragment
        async with world.factory() as db:
            assert len((await db.execute(select(ExternalIdentity))).scalars().all()) == 1
            assert len((await db.execute(select(User))).scalars().all()) == 1

    async def test_a_wrong_client_secret_signs_nobody_in(
        self, world: World, realm: Realm
    ) -> None:
        provider = await _provider(world, realm)
        async with world.factory() as db:
            row = await db.get(IdentityProvider, provider.id)
            assert row is not None
            row.secret = "not-the-secret"
            await db.commit()

        response = await _sign_in(world, provider)

        assert parse_qs(urlparse(response.headers["location"]).query)["error"] == ["sso_failed"]
        async with world.factory() as db:
            assert (await db.execute(select(User))).scalars().all() == []

    async def test_a_user_disabled_in_keycloak_cannot_sign_in(
        self, world: World, realm: Realm
    ) -> None:
        provider = await _provider(world, realm)
        await _sign_in(world, provider)
        await realm.set_user(enabled=False)

        left = await world.call("POST", f"{_SSO}/{provider.id}/authorize", headers=from_sign_in_page(), expect=303)
        back = await _through_keycloak(left.headers["location"])

        # Keycloak shows its login page again instead of sending a code back.
        assert back.status_code != 302 or "code=" not in back.headers.get("location", "")


class TestKeycloakLogout:
    async def test_signing_out_here_ends_the_keycloak_session(
        self, world: World, realm: Realm
    ) -> None:
        provider = await _provider(world, realm)
        signed_in = urlparse((await _sign_in(world, provider)).headers["location"])
        access = parse_qs(signed_in.fragment)["access_token"][0]
        bearer = {"Authorization": f"Bearer {access}"}
        assert len(await realm.sessions()) == 1

        result = (await world.call("POST", f"{_SSO}/logout", headers=bearer)).json()

        assert result["logout_url"].startswith(f"{realm.issuer}/protocol/openid-connect/logout?")
        async with httpx.AsyncClient(timeout=30) as browser:
            left = await browser.get(result["logout_url"])
        # With the ID token as a hint Keycloak asks nothing and sends the
        # browser back to the sign-in page.
        assert left.status_code == 302, left.text[:500]
        assert left.headers["location"].startswith("http://localhost:3000/login")
        assert await realm.sessions() == []
        await world.call("GET", "/api/auth/me", headers=bearer, expect=401)

    async def test_keycloak_ending_the_session_ends_it_here(
        self, world: World, realm: Realm
    ) -> None:
        provider = await _provider(world, realm)
        with _Capture() as capture:
            signed_in = urlparse((await _sign_in(world, provider)).headers["location"])
            access = parse_qs(signed_in.fragment)["access_token"][0]
            bearer = {"Authorization": f"Bearer {access}"}
            await world.call("GET", "/api/auth/me", headers=bearer)

            # An administrator signs the user out of every session in Keycloak.
            ended = await realm.admin.post(
                f"/admin/realms/{realm.name}/users/{realm.user_id}/logout"
            )
            ended.raise_for_status()
            notice = await capture.wait()

        relayed = await world.client.post(
            f"{_SSO}/{provider.id}/backchannel-logout",
            content=notice,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert relayed.status_code == 200, relayed.text
        await world.call("GET", "/api/auth/me", headers=bearer, expect=401)
        (row,) = await world.events("auth.sso_logout")
        assert row.actor_kind == "system"
