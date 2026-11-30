"""A session started through a configured identity provider lasts as long as
one access token, and the account such a provider holds does not detach
itself from it."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import jwt
import pyotp
import pytest
from sqlalchemy import select

from fim_one.db.models import EmailVerification, User
from fim_one.db.models.identity import ExternalIdentity
from fim_one.web.auth import (
    ACCESS_TOKEN_EXPIRE_MINUTES,
    ALGORITHM,
    SECRET_KEY,
    hash_password,
    hash_refresh_token,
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


async def _code(stage: Stage, email: str, purpose: str) -> None:  # noqa: F811
    await stage.world.add(
        EmailVerification(email=email, code="424242", purpose=purpose,
                          expires_at=datetime.now(UTC) + timedelta(minutes=5))
    )


def _legacy_refresh_token(user: User) -> str:
    """A refresh token as issued before tokens said how their session started."""
    return jwt.encode(
        {"sub": user.id, "email": user.email, "type": "refresh",
         "exp": datetime.now(UTC) + timedelta(days=7), "jti": "old"},
        SECRET_KEY, algorithm=ALGORITHM,
    )


async def _store_refresh(world: World, user: User, token: str) -> None:  # noqa: F811
    async with world.factory() as db:
        row = await db.get(User, user.id)
        assert row is not None
        row.refresh_token = hash_refresh_token(token)
        row.refresh_token_expires_at = datetime.now(UTC) + timedelta(days=7)
        await db.commit()


class TestAnAccountAProviderHolds:
    """No password, every link to a configured provider: it signs in through
    that provider only, and leaves only when whoever manages the provider
    removes the link."""

    async def _held(self, stage: Stage, *, proven: bool = False) -> tuple[User, dict[str, str]]:  # noqa: F811
        if proven:
            # Trusted for addresses: the account's address counts as proven.
            await stage.set(stage.oidc, email_trusted=True)
            stage.idp.claims.update(email_verified=True)
        tokens = _signed_in(await stage.oidc_sign_in())
        ada = await _ada(stage)
        assert ada.email_verified is proven and ada.password_hash is None
        return ada, tokens

    async def _unchanged(self, stage: Stage, ada: User) -> None:  # noqa: F811
        assert await stage.links() == [(stage.oidc.id, "kc-1001", ada.id)]
        assert (await _ada(stage)).password_hash is None

    async def test_sets_no_password(self, stage: Stage) -> None:  # noqa: F811
        ada, tokens = await self._held(stage)

        refused = await stage.world.call(
            "POST",
            "/api/auth/set-password",
            headers=_bearer(tokens),
            json={"new_password": "My-own-pass-123"},
            expect=403,
        )

        assert refused.json()["error_code"] == "account_held_by_provider"
        await self._unchanged(stage, ada)

    async def test_does_not_remove_the_providers_link(self, stage: Stage) -> None:  # noqa: F811
        ada, tokens = await self._held(stage)

        refused = await stage.world.call(
            "DELETE", f"/api/auth/oauth-bindings/{stage.oidc.id}", headers=_bearer(tokens), expect=403
        )

        assert refused.json()["error_code"] == "identity_link_managed"
        await self._unchanged(stage, ada)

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
        await self._unchanged(stage, ada)

    async def test_is_not_matched_by_address_to_a_social_sign_in(self, stage: Stage) -> None:  # noqa: F811
        from fim_one.web.api.oauth import _handle_login

        ada, _ = await self._held(stage, proven=True)
        info = OAuthUserInfo(provider="github", id="gh-ada", username="ada", email=ada.email,
                             display_name="Ada", email_verified=True)
        async with stage.world.factory() as db:
            response = await _handle_login(db, info, "github", "http://frontend")

        assert response.headers["location"].endswith("/auth/callback?error=account_held_by_provider")
        await self._unchanged(stage, ada)
        last = (await stage.world.logins())[-1]
        assert (last.user_id, last.method, last.success, last.failure_reason) == (
            ada.id, "oauth:github", False, "account_held_by_provider")

    @pytest.mark.parametrize("proven", [True, False])
    async def test_does_not_sign_in_with_an_emailed_code(self, stage: Stage, proven: bool) -> None:  # noqa: F811
        ada, _ = await self._held(stage, proven=proven)
        await _code(stage, ada.email, "login")

        refused = await stage.world.call(
            "POST", "/api/auth/login-with-code", json={"email": ada.email, "code": "424242"}, expect=403
        )

        assert refused.json()["error_code"] == "account_held_by_provider"
        await self._unchanged(stage, ada)
        assert (await _ada(stage)).email_verified is proven
        last = (await stage.world.logins())[-1]
        assert (last.method, last.success, last.failure_reason) == (
            "email_code", False, "account_held_by_provider")

    @pytest.mark.parametrize("proven", [True, False])
    async def test_gets_no_password_through_forgot_password(self, stage: Stage, proven: bool) -> None:  # noqa: F811
        ada, _ = await self._held(stage, proven=proven)
        await _code(stage, ada.email, "reset_password")

        refused = await stage.world.call(
            "POST", "/api/auth/verify-forgot-code", json={"email": ada.email, "code": "424242"}, expect=403
        )

        assert refused.json()["error_code"] == "account_held_by_provider"
        await self._unchanged(stage, ada)

    async def test_nor_with_a_reset_token_from_before(self, stage: Stage) -> None:  # noqa: F811
        ada, _ = await self._held(stage, proven=True)
        await stage.world.add(
            EmailVerification(email=ada.email, code="424242", purpose="reset_password",
                              expires_at=datetime.now(UTC) + timedelta(minutes=5),
                              verified_at=datetime.now(UTC), reset_token="0b5e6c1e-7f8e-4b62-9f0e-2f2f2f2f2f2f")
        )

        refused = await stage.world.call(
            "POST", "/api/auth/forgot-password", expect=403,
            json={"email": ada.email, "reset_token": "0b5e6c1e-7f8e-4b62-9f0e-2f2f2f2f2f2f", "new_password": "My-own-pass-123"},
        )

        assert refused.json()["error_code"] == "account_held_by_provider"
        await self._unchanged(stage, ada)

    async def test_nor_with_a_code_asked_for_while_signed_in(self, stage: Stage) -> None:  # noqa: F811
        ada, tokens = await self._held(stage, proven=True)

        asked = await stage.world.call(
            "POST", "/api/auth/send-reset-code", headers=_bearer(tokens), json={}, expect=(403, 503)
        )
        await _code(stage, ada.email, "reset_password")
        refused = await stage.world.call(
            "POST", "/api/auth/reset-password", headers=_bearer(tokens), expect=403,
            json={"code": "424242", "new_password": "My-own-pass-123"},
        )

        assert asked.status_code == 503 or asked.json()["error_code"] == "account_held_by_provider"
        assert refused.json()["error_code"] == "account_held_by_provider"
        await self._unchanged(stage, ada)

    async def test_has_no_session_renewed_whatever_the_token_says(self, stage: Stage) -> None:  # noqa: F811
        ada, _ = await self._held(stage)
        old = _legacy_refresh_token(ada)
        await _store_refresh(stage.world, ada, old)

        refused = await stage.world.call(
            "POST", "/api/auth/refresh", json={"refresh_token": old}, expect=401
        )

        assert refused.json()["error_code"] == "sso_session_ended"

    async def test_a_password_account_keeps_a_session_from_before(self, stage: Stage) -> None:  # noqa: F811
        bob = await stage.world.user("bob", password="correct horse battery")
        old = _legacy_refresh_token(bob)
        await _store_refresh(stage.world, bob, old)

        renewed = (
            await stage.world.call("POST", "/api/auth/refresh", json={"refresh_token": old})
        ).json()
        again = await stage.world.call(
            "POST", "/api/auth/refresh", json={"refresh_token": renewed["refresh_token"]}
        )

        assert again.json()["access_token"]


class TestALinkToAConfiguredProvider:
    """Removed by whoever manages the provider, never by the account, with or
    without a password, and not by the first proof of the address."""

    async def _linked_with_password(self, stage: Stage) -> tuple[User, dict[str, str]]:  # noqa: F811
        await stage.set(stage.oidc, email_trusted=True)
        local = await stage.world.user("lin", password="correct horse battery")
        stage.idp.claims.update(email=local.email, email_verified=True)
        tokens = _signed_in(await stage.oidc_sign_in())
        assert await stage.links() == [(stage.oidc.id, "kc-1001", local.id)]
        return local, tokens

    async def test_an_account_with_a_password_does_not_remove_it(self, stage: Stage) -> None:  # noqa: F811
        local, _ = await self._linked_with_password(stage)
        signed_in = (
            await stage.world.call(
                "POST", "/api/auth/login",
                json={"email": local.email, "password": "correct horse battery"},
            )
        ).json()

        refused = await stage.world.call(
            "DELETE", f"/api/auth/oauth-bindings/{stage.oidc.id}", headers=_bearer(signed_in),
            expect=403,
        )

        assert refused.json()["error_code"] == "identity_link_managed"
        assert len(await stage.links()) == 1

    async def test_a_social_link_is_removed_as_before(self, stage: Stage) -> None:  # noqa: F811
        local, _ = await self._linked_with_password(stage)
        async with stage.world.factory() as db:
            github = await ensure_builtin_provider(db, "github")
            link_identity(db, user_id=local.id, provider=github, subject="gh-lin", source="bind")
            await db.commit()

        await stage.world.call("DELETE", "/api/auth/oauth-bindings/github", by=local)

        assert await stage.links() == [(stage.oidc.id, "kc-1001", local.id)]

    async def test_the_first_proof_of_the_address_keeps_it(self, stage: Stage) -> None:  # noqa: F811
        """An organization provider's account an administrator gave a password:
        the address is unproven, the account is not held."""
        _signed_in(await stage.cas_sign_in())
        ((_, subject, created),) = await stage.links()
        async with stage.world.factory() as db:
            row = await db.get(User, created)
            assert row is not None and row.email_verified is False
            row.password_hash = hash_password("set by an administrator")
            github = await ensure_builtin_provider(db, "github")
            link_identity(db, user_id=created, provider=github, subject="gh-ada", source="bind")
            await db.commit()
            email = row.email
        await _code(stage, email, "reset_password")
        token = (
            await stage.world.call(
                "POST", "/api/auth/verify-forgot-code", json={"email": email, "code": "424242"}
            )
        ).json()["data"]["reset_token"]

        await stage.world.call(
            "POST", "/api/auth/forgot-password",
            json={"email": email, "reset_token": token, "new_password": "holders-new-password"},
        )

        # The social link went with the other earlier ways in; the provider's stayed.
        assert await stage.links() == [(stage.campus.id, subject, created)]
        assert (await stage.world.get(User, created)).email_verified is True

    async def test_a_code_sign_in_that_would_leave_only_the_link_is_refused(self, stage: Stage) -> None:  # noqa: F811
        """The first proof by a sign-in code closes the password. What would
        be left is an account the provider holds, so nothing is changed."""
        _signed_in(await stage.cas_sign_in())
        ((_, subject, created),) = await stage.links()
        async with stage.world.factory() as db:
            row = await db.get(User, created)
            assert row is not None
            row.password_hash = hash_password("set by an administrator")
            await db.commit()
            email = row.email
        await _code(stage, email, "login")

        refused = await stage.world.call(
            "POST", "/api/auth/login-with-code", json={"email": email, "code": "424242"}, expect=403
        )

        assert refused.json()["error_code"] == "account_held_by_provider"
        after = await stage.world.get(User, created)
        assert after.password_hash is not None and after.email_verified is False
        assert await stage.links() == [(stage.campus.id, subject, created)]

    async def test_an_account_with_a_social_sign_in_sets_a_password_as_before(self, stage: Stage) -> None:  # noqa: F811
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
