"""Setting or changing a password, and an administrator switching an account
off, end the account's sessions; the caller who changed the password stays
signed in, and API keys are not touched."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
import pytest

from fim_one.db.models import ApiKey, EmailVerification, User
from fim_one.web.auth import ALGORITHM, SECRET_KEY
from tests.audit.harness import World, backends, world  # noqa: F401
from tests.test_sso_session_bound import _bearer, _session_of

_OLD = "correct horse battery"
_NEW = "My-own-pass-123"


@pytest.fixture(params=backends())
def audit_backend(request: pytest.FixtureRequest) -> str:
    """Also on PostgreSQL when ``FIM_TEST_PG_URL`` is set."""
    return str(request.param)


def _earlier_access(user: User) -> dict[str, str]:
    """An access token of *user* issued a minute ago, as another device holds."""
    issued = datetime.now(UTC) - timedelta(minutes=1)
    token = jwt.encode(
        {"sub": user.id, "type": "access", "iat": issued, "exp": issued + timedelta(hours=1)},
        SECRET_KEY,
        algorithm=ALGORITHM,
    )
    return {"Authorization": f"Bearer {token}"}


async def _me(world: World, headers: dict[str, str], expect: Any = 200) -> Any:  # noqa: F811
    return await world.call("GET", "/api/auth/me", headers=headers, expect=expect)


async def _refresh(world: World, refresh_token: str, expect: Any = 200) -> Any:  # noqa: F811
    return await world.call(
        "POST", "/api/auth/refresh", json={"refresh_token": refresh_token}, expect=expect
    )


async def _key_of(world: World, user: User) -> dict[str, str]:  # noqa: F811
    raw = f"fim_{user.username}_key"
    await world.add(
        ApiKey(
            name="ci",
            user_id=user.id,
            key_prefix=raw[:8],
            key_hash=hashlib.sha256(raw.encode()).hexdigest(),
        )
    )
    return {"Authorization": f"Bearer {raw}"}


async def _code(world: World, email: str, **fields: Any) -> None:  # noqa: F811
    await world.add(
        EmailVerification(
            email=email,
            code="424242",
            purpose="reset_password",
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
            **fields,
        )
    )


async def _assert_others_out_and_caller_in(
    world: World,  # noqa: F811
    answer: Any,
    earlier: dict[str, str],
    before: dict[str, str],
) -> None:
    data = answer.json()["data"]
    assert data["token_type"] == "bearer" and data["expires_in"] > 0
    # Another device's access token and the refresh token from before.
    await _me(world, earlier, expect=401)
    await _refresh(world, before["refresh_token"], expect=401)
    # The caller goes on with the session the answer carries.
    await _me(world, {"Authorization": f"Bearer {data['access_token']}"})
    renewed = (await _refresh(world, data["refresh_token"])).json()
    await _me(world, {"Authorization": f"Bearer {renewed['access_token']}"})


class TestChangingThePassword:
    async def test_ends_other_sessions_and_keeps_the_caller_signed_in(
        self, world: World  # noqa: F811
    ) -> None:
        bob = await world.user("bob", password=_OLD)
        earlier = _earlier_access(bob)
        before = await _session_of(world, bob, "password")
        await _me(world, earlier)

        answer = await world.call(
            "POST",
            "/api/auth/change-password",
            headers=_bearer(before),
            json={"current_password": _OLD, "new_password": _NEW},
        )

        await _assert_others_out_and_caller_in(world, answer, earlier, before)
        await world.call("POST", "/api/auth/login", json={"email": bob.email, "password": _NEW})

    async def test_a_wrong_current_password_ends_nothing(self, world: World) -> None:  # noqa: F811
        bob = await world.user("bob", password=_OLD)
        earlier = _earlier_access(bob)
        before = await _session_of(world, bob, "password")

        await world.call(
            "POST",
            "/api/auth/change-password",
            headers=_bearer(before),
            json={"current_password": "not the password", "new_password": _NEW},
            expect=400,
        )

        await _me(world, earlier)
        await _refresh(world, before["refresh_token"])

    async def test_leaves_api_keys_working(self, world: World) -> None:  # noqa: F811
        bob = await world.user("bob", password=_OLD)
        key = await _key_of(world, bob)
        before = await _session_of(world, bob, "password")

        await world.call(
            "POST",
            "/api/auth/change-password",
            headers=_bearer(before),
            json={"current_password": _OLD, "new_password": _NEW},
        )

        await _me(world, key)

    async def test_by_api_key_ends_the_sessions_and_issues_none(self, world: World) -> None:  # noqa: F811
        bob = await world.user("bob", password=_OLD)
        key = await _key_of(world, bob)
        earlier = _earlier_access(bob)
        before = await _session_of(world, bob, "password")

        answer = await world.call(
            "POST",
            "/api/auth/change-password",
            headers=key,
            json={"current_password": _OLD, "new_password": _NEW},
        )

        assert answer.json()["data"] == {"message": "Password changed successfully"}
        await _me(world, earlier, expect=401)
        await _refresh(world, before["refresh_token"], expect=401)
        assert (await world.get(User, bob.id)).refresh_token is None
        await _me(world, key)


class TestSettingAPassword:
    async def test_ends_other_sessions_and_keeps_the_caller_signed_in(
        self, world: World  # noqa: F811
    ) -> None:
        bob = await world.user("bob")
        earlier = _earlier_access(bob)
        before = await _session_of(world, bob, "email_code")

        answer = await world.call(
            "POST", "/api/auth/set-password", headers=_bearer(before), json={"new_password": _NEW}
        )

        assert answer.json()["data"]["has_password"] is True
        await _assert_others_out_and_caller_in(world, answer, earlier, before)


class TestResettingThePasswordByEmailedCode:
    async def test_signed_in_ends_other_sessions_and_keeps_the_caller(
        self, world: World  # noqa: F811
    ) -> None:
        bob = await world.user("bob", password=_OLD)
        earlier = _earlier_access(bob)
        before = await _session_of(world, bob, "password")
        await _code(world, bob.email)

        answer = await world.call(
            "POST",
            "/api/auth/reset-password",
            headers=_bearer(before),
            json={"code": "424242", "new_password": _NEW},
        )

        await _assert_others_out_and_caller_in(world, answer, earlier, before)

    async def test_from_the_sign_in_page_ends_every_session(self, world: World) -> None:  # noqa: F811
        bob = await world.user("bob", password=_OLD)
        earlier = _earlier_access(bob)
        before = await _session_of(world, bob, "password")
        key = await _key_of(world, bob)
        token = "0b5e6c1e-7f8e-4b62-9f0e-2f2f2f2f2f2f"
        await _code(world, bob.email, verified_at=datetime.now(UTC), reset_token=token)

        answer = await world.call(
            "POST",
            "/api/auth/forgot-password",
            json={"email": bob.email, "reset_token": token, "new_password": _NEW},
        )

        assert "access_token" not in answer.json()["data"]
        await _me(world, earlier, expect=401)
        await _me(world, _bearer(before), expect=401)
        await _refresh(world, before["refresh_token"], expect=401)
        await _me(world, key)
        await world.call("POST", "/api/auth/login", json={"email": bob.email, "password": _NEW})


class TestAnAdministratorSwitchesTheAccountOff:
    async def test_on_again_the_tokens_from_before_stay_refused(self, world: World) -> None:  # noqa: F811
        root = await world.user("root", admin=True)
        bob = await world.user("bob", password=_OLD)
        earlier = _earlier_access(bob)
        before = await _session_of(world, bob, "password")
        key = await _key_of(world, bob)
        path = f"/api/admin/users/{bob.id}/active"

        await world.call("PATCH", path, by=root, json={"is_active": False})
        await _me(world, earlier, expect=403)
        await world.call("PATCH", path, by=root, json={"is_active": True})

        await _me(world, earlier, expect=401)
        await _me(world, _bearer(before), expect=401)
        await _refresh(world, before["refresh_token"], expect=401)
        # A new sign-in works, and so does the account's API key.
        await world.call("POST", "/api/auth/login", json={"email": bob.email, "password": _OLD})
        await _me(world, key)

    async def test_switching_on_an_account_that_is_on_ends_nothing(self, world: World) -> None:  # noqa: F811
        root = await world.user("root", admin=True)
        bob = await world.user("bob", password=_OLD)
        before = await _session_of(world, bob, "password")

        await world.call(
            "PATCH", f"/api/admin/users/{bob.id}/active", by=root, json={"is_active": True}
        )

        await _me(world, _bearer(before))
