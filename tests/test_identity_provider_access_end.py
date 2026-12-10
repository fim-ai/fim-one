"""When an identity provider no longer stands behind an account, the
account's API keys are deactivated with its sessions; a sign-out leaves them."""

from __future__ import annotations

import hashlib
import secrets
from typing import Any

import pytest
from sqlalchemy import select

from fim_one.db.models import ApiKey, User
from fim_one.web.services.identity import end_local_sessions, end_provider_access
from tests.audit.harness import World, backends, world  # noqa: F401
from tests.test_sso_session_bound import _ada, _bearer, _session_of
from tests.test_sso_sign_in import Stage, _signed_in, stage  # noqa: F401


@pytest.fixture(params=backends())
def audit_backend(request: pytest.FixtureRequest) -> str:
    """Also on PostgreSQL when ``FIM_TEST_PG_URL`` is set."""
    return str(request.param)


async def _key_made_by(world: World, tokens: dict[str, str], name: str = "ci") -> str:  # noqa: F811
    """A personal key created through the API by the session *tokens*."""
    made = await world.call(
        "POST", "/api/me/api-keys", headers=_bearer(tokens), json={"name": name}, expect=201
    )
    key = str(made.json()["key"])
    assert key.startswith("fim_")
    return key


async def _key_of(world: World, user: User, name: str = "ci") -> str:  # noqa: F811
    """A personal key of *user*, written to the table."""
    raw = "fim_" + secrets.token_urlsafe(24)
    await world.add(
        ApiKey(
            name=name,
            user_id=user.id,
            key_prefix=raw[:8],
            key_hash=hashlib.sha256(raw.encode()).hexdigest(),
        )
    )
    return raw


async def _with_key(world: World, key: str, expect: Any = 200) -> Any:  # noqa: F811
    return await world.call(
        "GET", "/api/auth/me", headers={"Authorization": f"Bearer {key}"}, expect=expect
    )


async def _keys(world: World, user: User) -> list[tuple[str, bool]]:  # noqa: F811
    async with world.factory() as db:
        rows = (
            await db.execute(select(ApiKey).where(ApiKey.user_id == user.id).order_by(ApiKey.name))
        ).scalars()
        return [(row.name, bool(row.is_active)) for row in rows]


class TestRemovingTheLink:
    async def test_deactivates_the_accounts_api_keys(self, stage: Stage) -> None:  # noqa: F811
        tokens = _signed_in(await stage.oidc_sign_in())
        ada = await _ada(stage)
        assert ada.password_hash is None
        key = await _key_made_by(stage.world, tokens)
        await _with_key(stage.world, key)

        await stage.world.call(
            "DELETE", f"/api/identity-providers/{stage.oidc.id}/links/{ada.id}", by=stage.root
        )

        await stage.world.call("GET", "/api/auth/me", headers=_bearer(tokens), expect=401)
        refused = await _with_key(stage.world, key, expect=401)
        assert refused.json()["detail"] == "API key is disabled"
        # Kept, switched off.
        assert await _keys(stage.world, ada) == [("ci", False)]
        event = await stage.world.one("auth.oauth_unbind", actor=stage.root, target=("user", ada.id))
        assert "API keys deactivated: 1" in (event.detail or "")

    async def test_an_administrator_sees_the_key_as_disabled_and_can_switch_it_on(
        self, stage: Stage  # noqa: F811
    ) -> None:
        tokens = _signed_in(await stage.oidc_sign_in())
        ada = await _ada(stage)
        key = await _key_made_by(stage.world, tokens)
        await stage.world.call(
            "DELETE", f"/api/identity-providers/{stage.oidc.id}/links/{ada.id}", by=stage.root
        )

        listed = (await stage.world.call("GET", "/api/admin/api-keys", by=stage.root)).json()
        (item,) = [k for k in listed["items"] if k["user_id"] == ada.id]
        assert item["is_active"] is False

        await stage.world.call(
            "PATCH",
            f"/api/admin/api-keys/{item['id']}/active",
            by=stage.root,
            json={"is_active": True},
        )
        await _with_key(stage.world, key)

    async def test_leaves_other_accounts_keys_alone(self, stage: Stage) -> None:  # noqa: F811
        _signed_in(await stage.oidc_sign_in())
        ada = await _ada(stage)
        bob = await stage.world.user("bob", password="correct horse battery")
        bobs = await _key_of(stage.world, bob)

        await stage.world.call(
            "DELETE", f"/api/identity-providers/{stage.oidc.id}/links/{ada.id}", by=stage.root
        )

        await _with_key(stage.world, bobs)
        assert await _keys(stage.world, bob) == [("ci", True)]


class TestDeletingTheProvider:
    async def test_deactivates_the_keys_of_the_accounts_linked_to_it(
        self, stage: Stage  # noqa: F811
    ) -> None:
        tokens = _signed_in(await stage.oidc_sign_in())
        ada = await _ada(stage)
        key = await _key_made_by(stage.world, tokens)
        second = await _key_of(stage.world, ada, name="second")
        bob = await stage.world.user("bob", password="correct horse battery")
        bobs = await _key_of(stage.world, bob)
        bobs_session = await _session_of(stage.world, bob, "password")

        await stage.world.call("DELETE", f"/api/identity-providers/{stage.oidc.id}", by=stage.root)

        await _with_key(stage.world, key, expect=401)
        await _with_key(stage.world, second, expect=401)
        assert await _keys(stage.world, ada) == [("ci", False), ("second", False)]
        # An account with a password that was never linked to it: nothing changes.
        await _with_key(stage.world, bobs)
        await stage.world.call("GET", "/api/auth/me", headers=_bearer(bobs_session))
        (event,) = await stage.world.events("identity_provider.delete")
        assert "API keys deactivated: 2;" in (event.detail or "")

    async def test_another_providers_accounts_keep_their_keys(self, stage: Stage) -> None:  # noqa: F811
        _signed_in(await stage.cas_sign_in())
        ((_, _, campus_user_id),) = await stage.links()
        campus_user = await stage.world.get(User, campus_user_id)
        key = await _key_of(stage.world, campus_user)

        await stage.world.call("DELETE", f"/api/identity-providers/{stage.oidc.id}", by=stage.root)

        await _with_key(stage.world, key)


class TestASignOutLeavesTheKeys:
    async def test_signing_out_here(self, stage: Stage) -> None:  # noqa: F811
        tokens = _signed_in(await stage.oidc_sign_in())
        key = await _key_made_by(stage.world, tokens)

        await stage.world.call("POST", "/api/auth/sso/logout", headers=_bearer(tokens))

        await stage.world.call("GET", "/api/auth/me", headers=_bearer(tokens), expect=401)
        await _with_key(stage.world, key)

    async def test_the_provider_saying_the_session_ended(self, stage: Stage) -> None:  # noqa: F811
        tokens = _signed_in(await stage.oidc_sign_in())
        key = await _key_made_by(stage.world, tokens)

        await stage.world.call(
            "POST",
            f"/api/auth/sso/{stage.oidc.id}/backchannel-logout",
            data={"logout_token": stage.idp.logout_token(sub="kc-1001")},
        )

        await stage.world.call("GET", "/api/auth/me", headers=_bearer(tokens), expect=401)
        await _with_key(stage.world, key)

    async def test_revoking_all_sessions_of_a_password_account(self, stage: Stage) -> None:  # noqa: F811
        bob = await stage.world.user("bob", password="correct horse battery")
        tokens = await _session_of(stage.world, bob, "password")
        key = await _key_of(stage.world, bob)

        await stage.world.call("POST", "/api/me/sessions/revoke-all", headers=_bearer(tokens))

        await _with_key(stage.world, key)

    async def test_a_held_account_still_creates_keys(self, stage: Stage) -> None:  # noqa: F811
        tokens = _signed_in(await stage.oidc_sign_in())

        key = await _key_made_by(stage.world, tokens)

        await _with_key(stage.world, key)


class TestTheHelpers:
    async def test_end_provider_access_takes_ids_or_a_select(self, world: World) -> None:  # noqa: F811
        ada = await world.user("ada")
        bob = await world.user("bob")
        carol = await world.user("carol")
        for person in (ada, bob, carol):
            await _session_of(world, person, "oidc")
            await _key_of(world, person)
        await _key_of(world, ada, name="second")

        async with world.factory() as db:
            by_ids = await end_provider_access(db, [ada.id])
            by_select = await end_provider_access(
                db, select(User.id).where(User.username == "bob")
            )
            again = await end_provider_access(db, [ada.id])
            await db.commit()

        assert (by_ids, by_select, again) == (2, 1, 0)
        assert await _keys(world, ada) == [("ci", False), ("second", False)]
        assert await _keys(world, carol) == [("ci", True)]
        rows = {name: await world.get(User, person.id) for name, person in
                (("ada", ada), ("bob", bob), ("carol", carol))}
        assert rows["ada"].refresh_token is None and rows["ada"].tokens_invalidated_at is not None
        assert rows["bob"].refresh_token is None and rows["bob"].tokens_invalidated_at is not None
        assert rows["carol"].refresh_token is not None and rows["carol"].tokens_invalidated_at is None

    async def test_end_local_sessions_does_not_touch_keys(self, world: World) -> None:  # noqa: F811
        ada = await world.user("ada")
        await _session_of(world, ada, "password")
        await _key_of(world, ada)

        async with world.factory() as db:
            row = await db.get(User, ada.id)
            assert row is not None
            end_local_sessions(row)
            await db.commit()

        assert (await world.get(User, ada.id)).refresh_token is None
        assert await _keys(world, ada) == [("ci", True)]
