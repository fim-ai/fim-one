"""A session started through a configured identity provider lasts as long as
one access token, and the account such a provider holds does not detach
itself from it."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import jwt
import pyotp
from sqlalchemy import select

from fim_one.db.models import EmailVerification, User
from fim_one.db.models.identity import ExternalIdentity
from fim_one.web.auth import (
    ACCESS_TOKEN_EXPIRE_MINUTES,
    ALGORITHM,
    SECRET_KEY,
    held_by_provider,
    start_session,
)
from fim_one.web.oauth import OAuthUserInfo
from fim_one.web.services.identity import ensure_builtin_provider, link_identity
from tests.audit.harness import World, world  # noqa: F401
from tests.test_sso_sign_in import Stage, _signed_in, stage  # noqa: F401
from tests.totp import current_code


def _bearer(tokens: dict[str, str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {tokens['access_token']}"}


async def _session_of(world: World, user: User, method: str) -> dict[str, str]:  # noqa: F811
    async with world.factory() as db:
        row = await db.get(User, user.id)
        assert row is not None
        access, refresh = start_session(row, method=method)
        await db.commit()
    return {"access_token": access, "refresh_token": refresh}


async def _ada(stage: Stage) -> User:  # noqa: F811
    return next(u for u in await stage.users() if u.username == "ada")


class TestAProviderSessionIsNotRenewed:
    def test_which_sign_ins_are_held(self) -> None:
        assert held_by_provider("sso:oidc") and held_by_provider("sso:cas")
        assert held_by_provider("sso:ldap")
        for method in ("password", "email_code", "oauth:github", "oauth:feishu", "unknown", None):
            assert not held_by_provider(method)

    async def test_oidc(self, stage: Stage) -> None:  # noqa: F811
        tokens = _signed_in(await stage.oidc_sign_in())

        refused = await stage.world.call(
            "POST", "/api/auth/refresh", json={"refresh_token": tokens["refresh_token"]}, expect=401
        )

        assert refused.json()["error_code"] == "sso_session_ended"
        ada = await _ada(stage)
        assert ada.refresh_token_expires_at is not None
        left = ada.refresh_token_expires_at.replace(tzinfo=UTC) - datetime.now(UTC)
        assert left <= timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
        claims = jwt.decode(tokens["refresh_token"], SECRET_KEY, algorithms=[ALGORITHM])
        assert claims["exp"] - datetime.now(UTC).timestamp() <= ACCESS_TOKEN_EXPIRE_MINUTES * 60
        # The access token of the sign-in works until it runs out.
        await stage.world.call("GET", "/api/auth/me", headers=_bearer(tokens))

    async def test_cas(self, stage: Stage) -> None:  # noqa: F811
        tokens = _signed_in(await stage.cas_sign_in())

        refused = await stage.world.call(
            "POST", "/api/auth/refresh", json={"refresh_token": tokens["refresh_token"]}, expect=401
        )

        assert refused.json()["error_code"] == "sso_session_ended"

    async def test_nor_after_the_second_factor(self, stage: Stage) -> None:  # noqa: F811
        _signed_in(await stage.oidc_sign_in())
        secret = pyotp.random_base32()
        async with stage.world.factory() as db:
            ada = await db.get(User, (await _ada(stage)).id)
            assert ada is not None
            ada.totp_enabled, ada.totp_secret = True, secret
            await db.commit()
        handed = _signed_in(await stage.oidc_sign_in())

        tokens = (
            await stage.world.call(
                "POST",
                "/api/auth/login/verify-2fa",
                json={"temp_token": handed["temp_token"], "code": current_code(secret)},
            )
        ).json()
        refused = await stage.world.call(
            "POST", "/api/auth/refresh", json={"refresh_token": tokens["refresh_token"]}, expect=401
        )

        assert refused.json()["error_code"] == "sso_session_ended"

    async def test_other_sessions_are_renewed_as_before(self, stage: Stage) -> None:  # noqa: F811
        bob = await stage.world.user("bob", password="correct horse battery")
        for method in ("password", "email_code", "oauth:github"):
            tokens = await _session_of(stage.world, bob, method)
            for _ in range(2):  # a renewed session is renewed again
                tokens = (
                    await stage.world.call(
                        "POST", "/api/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
                    )
                ).json()
            claims = jwt.decode(tokens["refresh_token"], SECRET_KEY, algorithms=[ALGORITHM])
            assert claims["method"] == method
            row = await stage.world.get(User, bob.id)
            left = row.refresh_token_expires_at.replace(tzinfo=UTC) - datetime.now(UTC)
            assert left > timedelta(days=6)


class TestAnAccountAProviderHolds:
    async def _held(self, stage: Stage) -> tuple[User, dict[str, str]]:  # noqa: F811
        tokens = _signed_in(await stage.oidc_sign_in())
        return await _ada(stage), tokens

    async def test_sets_no_password_without_the_emailed_code(self, stage: Stage) -> None:  # noqa: F811
        ada, tokens = await self._held(stage)

        refused = await stage.world.call(
            "POST",
            "/api/auth/set-password",
            headers=_bearer(tokens),
            json={"new_password": "My-own-pass-123"},
            expect=403,
        )

        assert refused.json()["error_code"] == "account_held_by_provider"
        assert (await _ada(stage)).password_hash is None

    async def test_does_not_remove_the_providers_link(self, stage: Stage) -> None:  # noqa: F811
        ada, tokens = await self._held(stage)

        refused = await stage.world.call(
            "DELETE", f"/api/auth/oauth-bindings/{stage.oidc.id}", headers=_bearer(tokens), expect=403
        )

        assert refused.json()["error_code"] == "account_held_by_provider"
        assert await stage.links() == [(stage.oidc.id, "kc-1001", ada.id)]

    async def test_links_no_social_sign_in(self, stage: Stage) -> None:  # noqa: F811
        from fim_one.web.api.oauth import _handle_bind

        ada, _ = await self._held(stage)
        info = OAuthUserInfo(provider="github", id="gh-ada", username="ada", email=ada.email,
                             display_name="Ada", email_verified=True)
        async with stage.world.factory() as db:
            response = await _handle_bind(
                db, {"sub": ada.id, "action": "bind"}, info, "github", "http://frontend"
            )

        assert "bind_error=held_by_provider" in response.headers["location"]
        assert await stage.links() == [(stage.oidc.id, "kc-1001", ada.id)]

    async def test_with_a_password_set_by_emailed_code_is_its_holders(self, stage: Stage) -> None:  # noqa: F811
        # Trusted for addresses: the first proof by code does not reset the account.
        await stage.set(stage.oidc, email_trusted=True)
        ada, tokens = await self._held(stage)
        await stage.world.add(
            EmailVerification(email=ada.email, code="424242", purpose="reset_password",
                              expires_at=datetime.now(UTC) + timedelta(minutes=5))
        )
        token = (
            await stage.world.call(
                "POST", "/api/auth/verify-forgot-code", json={"email": ada.email, "code": "424242"}
            )
        ).json()["data"]["reset_token"]
        await stage.world.call(
            "POST",
            "/api/auth/forgot-password",
            json={"email": ada.email, "reset_token": token, "new_password": "holders-new-password"},
        )

        signed_in = (
            await stage.world.call(
                "POST", "/api/auth/login", json={"email": ada.email, "password": "holders-new-password"}
            )
        ).json()
        await stage.world.call(
            "DELETE", f"/api/auth/oauth-bindings/{stage.oidc.id}", headers=_bearer(signed_in)
        )

        assert await stage.links() == []


class TestAnAccountThatOnlyLinkedAProvider:
    async def test_with_a_password_removes_the_link_as_before(self, stage: Stage) -> None:  # noqa: F811
        await stage.set(stage.oidc, email_trusted=True)
        local = await stage.world.user("lin", password="correct horse battery")
        stage.idp.claims.update(email=local.email, email_verified=True)

        tokens = _signed_in(await stage.oidc_sign_in())
        await stage.world.call(
            "DELETE", f"/api/auth/oauth-bindings/{stage.oidc.id}", headers=_bearer(tokens)
        )

        assert await stage.links() == []

    async def test_with_a_social_sign_in_sets_a_password_as_before(self, stage: Stage) -> None:  # noqa: F811
        await stage.set(stage.oidc, email_trusted=True)
        social = await stage.world.user("lin")
        stage.idp.claims.update(email=social.email, email_verified=True)
        async with stage.world.factory() as db:
            github = await ensure_builtin_provider(db, "github")
            link_identity(db, user_id=social.id, provider=github, subject="gh-ada", source="login")
            await db.commit()

        tokens = _signed_in(await stage.oidc_sign_in())
        await stage.world.call(
            "POST", "/api/auth/set-password", headers=_bearer(tokens),
            json={"new_password": "My-own-pass-123"},
        )

        assert (await stage.world.get(User, social.id)).password_hash is not None


class TestAnAdministratorRemovesTheLink:
    def _path(self, stage: Stage, user: User) -> str:  # noqa: F811
        return f"/api/identity-providers/{stage.oidc.id}/links/{user.id}"

    async def test_whoever_manages_the_provider(self, stage: Stage) -> None:  # noqa: F811
        tokens = _signed_in(await stage.oidc_sign_in())
        ada = await _ada(stage)

        await stage.world.call("DELETE", self._path(stage, ada), by=stage.root)

        assert await stage.links() == []
        # The session started through the provider ended with the link.
        await stage.world.call("GET", "/api/auth/me", headers=_bearer(tokens), expect=401)
        event = await stage.world.one("auth.oauth_unbind", actor=stage.root, target=("user", ada.id))
        assert "removed by an administrator" in (event.detail or "")
        await stage.world.call("DELETE", self._path(stage, ada), by=stage.root, expect=404)

    async def test_nobody_else(self, stage: Stage) -> None:  # noqa: F811
        _signed_in(await stage.oidc_sign_in())
        ada = await _ada(stage)
        outsider = await stage.world.user("mallory", password="correct horse battery")

        await stage.world.call("DELETE", self._path(stage, ada), by=outsider, expect=404)
        await stage.world.call("DELETE", self._path(stage, ada), by=ada, expect=404)

        assert len(await stage.links()) == 1

    async def test_an_organizations_provider_by_its_manager(self, stage: Stage) -> None:  # noqa: F811
        _signed_in(await stage.cas_sign_in())
        async with stage.world.factory() as db:
            link = (await db.execute(select(ExternalIdentity))).scalars().one()
        path = f"/api/identity-providers/{stage.campus.id}/links/{link.user_id}"
        outsider = await stage.world.user("mallory", password="correct horse battery")

        await stage.world.call("DELETE", path, by=outsider, expect=404)
        # root owns Acme, and is asked as its owner here too.
        await stage.world.call("DELETE", path, by=stage.root)

        assert await stage.links() == []
