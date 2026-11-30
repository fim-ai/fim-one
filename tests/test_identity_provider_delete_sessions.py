"""Deleting an identity provider ends the sessions of the accounts linked to it."""

from __future__ import annotations

import pytest

from fim_one.db.models import User
from tests.audit.harness import World, backends, world  # noqa: F401
from tests.test_sso_session_bound import _ada, _bearer, _session_of
from tests.test_sso_sign_in import Stage, _signed_in, stage  # noqa: F401


@pytest.fixture(params=backends())
def audit_backend(request: pytest.FixtureRequest) -> str:
    """Also on PostgreSQL when ``FIM_TEST_PG_URL`` is set."""
    return str(request.param)


class TestDeletingAProvider:
    async def test_ends_the_sessions_of_the_accounts_linked_to_it(self, stage: Stage) -> None:  # noqa: F811
        tokens = _signed_in(await stage.oidc_sign_in())
        ada = await _ada(stage)
        bob = await stage.world.user("bob", password="correct horse battery")
        others = await _session_of(stage.world, bob, "password")

        await stage.world.call("DELETE", f"/api/identity-providers/{stage.oidc.id}", by=stage.root)

        assert await stage.links() == []
        await stage.world.call("GET", "/api/auth/me", headers=_bearer(tokens), expect=401)
        await stage.world.call(
            "POST", "/api/auth/refresh", json={"refresh_token": tokens["refresh_token"]}, expect=401
        )
        assert (await stage.world.get(User, ada.id)).refresh_token is None
        # An account that was not linked to it is left alone.
        await stage.world.call("GET", "/api/auth/me", headers=_bearer(others))
        (event,) = await stage.world.events("identity_provider.delete")
        assert "links removed: 1; accounts signed out: 1;" in (event.detail or "")
