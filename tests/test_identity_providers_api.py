"""Administration of identity providers: who may configure what."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from fim_one.db.models import User
from fim_one.db.models.identity import ExternalIdentity, IdentityProvider
from fim_one.db.models.organization import Organization
from tests.audit.harness import World, backends, world  # noqa: F401
from tests.identity_links import link_external
from tests.sso_fakes import FakeCAS, FakeOIDC, serving

_BASE = "/api/identity-providers"
_SECRET = "s3cret-of-the-client"


@pytest.fixture(params=backends())
def audit_backend(request: pytest.FixtureRequest) -> str:
    """These run on SQLite and, when a database is named, on PostgreSQL."""
    return str(request.param)


def _oidc(org_id: str | None, **extra: Any) -> dict[str, Any]:
    return {
        "org_id": org_id,
        "name": "Acme Keycloak",
        "provider_type": "oidc",
        "config": {"issuer": "https://idp.example.test/realms/acme", "client_id": "fim-one"},
        "secret": _SECRET,
        **extra,
    }


@dataclass
class Cast:
    root: User
    ann: User  # owner of Acme
    adam: User  # admin of Acme
    amy: User  # member of Acme
    bob: User  # owner of Globex
    acme: Organization
    globex: Organization


@pytest.fixture()
async def cast(world: World) -> Cast:
    root = await world.user("root", admin=True)
    ann, adam, amy, bob = [await world.user(n) for n in ("ann", "adam", "amy", "bob")]
    acme = await world.org("Acme", ann, admin=adam, member=amy)
    globex = await world.org("Globex", bob)
    return Cast(root, ann, adam, amy, bob, acme, globex)


async def _create(world: World, by: User, body: dict[str, Any]) -> dict[str, Any]:
    data = (await world.call("POST", _BASE, by=by, json=body)).json()["data"]
    assert isinstance(data, dict)
    return data


class TestOrganizationProviders:
    async def test_an_org_admin_creates_lists_updates_and_deletes(
        self, world: World, cast: Cast
    ) -> None:
        created = await _create(world, cast.adam, _oidc(cast.acme.id))

        assert created["org_id"] == cast.acme.id and created["provider_type"] == "oidc"
        assert created["has_secret"] is True
        assert created["callback_url"].endswith(f"/api/auth/sso/{created['id']}/callback")
        assert (created["allow_signup"], created["email_trusted"]) == (False, False)
        row = await world.one(
            "identity_provider.create",
            actor=cast.adam,
            org=cast.acme,
            target=("identity_provider", created["id"]),
        )
        world.assert_absent(row, _SECRET)

        listed = (
            await world.call("GET", f"{_BASE}?org_id={cast.acme.id}", by=cast.ann)
        ).json()["data"]
        assert [p["id"] for p in listed] == [created["id"]]

        updated = (
            await world.call(
                "PATCH",
                f"{_BASE}/{created['id']}",
                by=cast.ann,
                json={"name": "Acme SSO", "secret": "another-secret-value"},
            )
        ).json()["data"]
        assert updated["name"] == "Acme SSO"
        row = await world.one(
            "identity_provider.update",
            actor=cast.ann,
            org=cast.acme,
            target=("identity_provider", created["id"]),
        )
        assert row.changes is not None and row.changes["secret"] == {"changed": True}
        world.assert_absent(row, "another-secret-value")

        await world.call("DELETE", f"{_BASE}/{created['id']}", by=cast.adam)
        await world.one("identity_provider.delete", actor=cast.adam, org=cast.acme)
        assert await world.get(IdentityProvider, created["id"]) is None

    async def test_the_secret_is_stored_encrypted_and_never_returned(
        self, world: World, cast: Cast
    ) -> None:
        from sqlalchemy import text

        created = await _create(world, cast.adam, _oidc(cast.acme.id))

        assert _SECRET not in str(created)
        listed = await world.call("GET", f"{_BASE}?org_id={cast.acme.id}", by=cast.adam)
        assert _SECRET not in listed.text
        async with world.factory() as db:
            stored = (await db.execute(text("SELECT secret FROM identity_providers"))).scalar_one()
        assert stored and _SECRET not in stored
        provider = await world.get(IdentityProvider, created["id"])
        assert provider.secret == _SECRET

    @pytest.mark.parametrize("who", ["amy", "bob"])
    async def test_a_member_or_another_organizations_owner_cannot_touch_it(
        self, world: World, cast: Cast, who: str
    ) -> None:
        outsider: User = getattr(cast, who)
        created = await _create(world, cast.adam, _oidc(cast.acme.id))
        path = f"{_BASE}/{created['id']}"

        await world.call("GET", f"{_BASE}?org_id={cast.acme.id}", by=outsider, expect=403)
        await world.call("POST", _BASE, by=outsider, json=_oidc(cast.acme.id), expect=403)
        await world.call("PATCH", path, by=outsider, json={"name": "mine"}, expect=404)
        await world.call("POST", f"{path}/test", by=outsider, expect=404)
        await world.call("DELETE", path, by=outsider, expect=404)

        provider = await world.get(IdentityProvider, created["id"])
        assert provider is not None and provider.name == "Acme Keycloak"

    async def test_nobody_signed_in_gets_nothing(self, world: World, cast: Cast) -> None:
        created = await _create(world, cast.adam, _oidc(cast.acme.id))
        await world.call("GET", f"{_BASE}?org_id={cast.acme.id}", expect=(401, 403))
        await world.call("DELETE", f"{_BASE}/{created['id']}", expect=(401, 403))

    async def test_an_api_key_cannot_manage_providers(self, world: World, cast: Cast) -> None:
        await world.call(
            "GET",
            f"{_BASE}?org_id={cast.acme.id}",
            headers={"Authorization": "Bearer fim_not-a-session"},
            expect=(401, 403),
        )


class TestInstanceProviders:
    async def test_only_a_platform_administrator_manages_them(
        self, world: World, cast: Cast
    ) -> None:
        await world.call("POST", _BASE, by=cast.ann, json=_oidc(None), expect=403)
        await world.call("GET", _BASE, by=cast.ann, expect=403)

        created = await _create(world, cast.root, _oidc(None, allow_signup=True))
        assert created["org_id"] is None and created["allow_signup"] is True
        path = f"{_BASE}/{created['id']}"
        await world.call("PATCH", path, by=cast.ann, json={"name": "x"}, expect=404)
        await world.call("DELETE", path, by=cast.ann, expect=404)

    async def test_a_platform_administrator_sees_every_organizations_providers(
        self, world: World, cast: Cast
    ) -> None:
        mine = await _create(world, cast.adam, _oidc(cast.acme.id))
        theirs = await _create(world, cast.bob, _oidc(cast.globex.id, name="Globex SSO"))

        listed = (await world.call("GET", _BASE, by=cast.root)).json()["data"]
        assert {p["id"]: p["org_name"] for p in listed} == {
            mine["id"]: "Acme",
            theirs["id"]: "Globex",
        }

    async def test_built_in_providers_are_not_listed_or_editable(
        self, world: World, cast: Cast
    ) -> None:
        async with world.factory() as db:
            link = await link_external(
                db, user_id=cast.amy.id, provider="github", subject="gh-1", commit=True
            )
        listed = (await world.call("GET", _BASE, by=cast.root)).json()["data"]
        assert listed == []
        await world.call(
            "PATCH", f"{_BASE}/{link.provider_id}", by=cast.root, json={"name": "x"}, expect=404
        )
        await world.call("DELETE", f"{_BASE}/{link.provider_id}", by=cast.root, expect=404)


class TestTrustSwitches:
    """``allow_signup`` and ``email_trusted`` decide what a provider's word is
    worth for every account of the instance."""

    @pytest.mark.parametrize("flag", ["allow_signup", "email_trusted"])
    async def test_an_org_admin_cannot_switch_them_on(
        self, world: World, cast: Cast, flag: str
    ) -> None:
        await world.call(
            "POST", _BASE, by=cast.ann, json=_oidc(cast.acme.id, **{flag: True}), expect=403
        )
        created = await _create(world, cast.ann, _oidc(cast.acme.id))
        await world.call(
            "PATCH", f"{_BASE}/{created['id']}", by=cast.ann, json={flag: True}, expect=403
        )
        provider = await world.get(IdentityProvider, created["id"])
        assert getattr(provider, flag) is False

    async def test_repointing_by_an_org_admin_switches_them_off(
        self, world: World, cast: Cast
    ) -> None:
        created = await _create(world, cast.ann, _oidc(cast.acme.id))
        path = f"{_BASE}/{created['id']}"
        await world.call(
            "PATCH",
            path,
            by=cast.root,
            json={"allow_signup": True, "config_fingerprint": created["config_fingerprint"]},
        )

        # A change that does not move where the provider points keeps it.
        kept = (await world.call("PATCH", path, by=cast.ann, json={"name": "Renamed"})).json()
        assert kept["data"]["allow_signup"] is True

        moved = (
            await world.call(
                "PATCH",
                path,
                by=cast.ann,
                json={
                    "secret": _SECRET,
                    "config": {
                        "issuer": "https://rogue.example.test/realms/x",
                        "client_id": "fim-one",
                    }
                },
            )
        ).json()["data"]
        assert moved["allow_signup"] is False

    async def test_a_new_secret_from_an_org_admin_switches_them_off(
        self, world: World, cast: Cast
    ) -> None:
        created = await _create(world, cast.ann, _oidc(cast.acme.id))
        path = f"{_BASE}/{created['id']}"
        await world.call(
            "PATCH",
            path,
            by=cast.root,
            json={"allow_signup": True, "config_fingerprint": created["config_fingerprint"]},
        )

        moved = (await world.call("PATCH", path, by=cast.ann, json={"secret": "other"})).json()
        assert moved["data"]["allow_signup"] is False

    async def test_a_platform_administrator_repoints_and_keeps_them(
        self, world: World, cast: Cast
    ) -> None:
        created = await _create(world, cast.root, _oidc(None, email_trusted=True))
        moved = (
            await world.call(
                "PATCH",
                f"{_BASE}/{created['id']}",
                by=cast.root,
                json={
                    "secret": _SECRET,
                    "config": {
                        "issuer": "https://idp2.example.test/realms/acme",
                        "client_id": "fim-one",
                    }
                },
            )
        ).json()["data"]
        assert moved["email_trusted"] is True

    async def test_an_organizations_provider_cannot_be_trusted_for_addresses(
        self, world: World, cast: Cast
    ) -> None:
        """Not by a platform administrator either: the switch is the instance's."""
        refused = await world.call(
            "POST", _BASE, by=cast.root, json=_oidc(cast.acme.id, email_trusted=True), expect=422
        )
        assert refused.json()["error_code"] == "identity_provider_email_trust_instance_only"

        created = await _create(world, cast.root, _oidc(cast.acme.id, allow_signup=True))
        path = f"{_BASE}/{created['id']}"
        await world.call("PATCH", path, by=cast.root, json={"email_trusted": True}, expect=422)
        # Switching it "off" is not an error.
        await world.call("PATCH", path, by=cast.root, json={"email_trusted": False})

        provider = await world.get(IdentityProvider, created["id"])
        assert provider is not None
        assert (provider.allow_signup, provider.email_trusted) == (True, False)


class TestTrustIsForTheProviderThatWasRead:
    """Switching trust on names the configuration it is given to."""

    _ROGUE = {"issuer": "https://rogue.example.test/realms/x", "client_id": "fim-one"}

    async def test_a_provider_repointed_since_it_was_read_is_not_trusted(
        self, world: World, cast: Cast
    ) -> None:
        """The organization's administrator swaps the issuer while the switches
        are off; the platform administrator then approves what they read."""
        created = await _create(world, cast.ann, _oidc(cast.acme.id))
        path = f"{_BASE}/{created['id']}"
        await world.call("PATCH", path, by=cast.ann, json={"config": self._ROGUE, "secret": _SECRET})

        refused = await world.call(
            "PATCH",
            path,
            by=cast.root,
            json={"allow_signup": True, "config_fingerprint": created["config_fingerprint"]},
            expect=409,
        )

        assert refused.json()["error_code"] == "identity_provider_config_changed"
        provider = await world.get(IdentityProvider, created["id"])
        assert provider is not None and provider.allow_signup is False

    async def _race(
        self,
        world: World,
        cast: Cast,
        monkeypatch: pytest.MonkeyPatch,
        *,
        held: User,
    ) -> tuple[int, int, IdentityProvider]:
        """The organization's administrator repoints the provider while the
        platform administrator approves it, with *held*'s request paused just
        after it read the row. Returns both statuses and the row after."""
        import asyncio

        from fim_one.web.api import identity_providers

        created = await _create(world, cast.ann, _oidc(cast.acme.id))
        path = f"{_BASE}/{created['id']}"
        paused, release = asyncio.Event(), asyncio.Event()
        original = identity_providers._load

        async def load(provider_id: str, user: Any, db: Any, **kwargs: Any) -> Any:
            row = await original(provider_id, user, db, **kwargs)
            if user.id == held.id and not paused.is_set():
                paused.set()
                await release.wait()
            return row

        monkeypatch.setattr(identity_providers, "_load", load)
        approve = {"allow_signup": True, "config_fingerprint": created["config_fingerprint"]}
        first, second = (
            (cast.ann, {"config": self._ROGUE, "secret": _SECRET}) if held is cast.ann else (cast.root, approve)
        )
        other = (cast.root, approve) if held is cast.ann else (cast.ann, {"config": self._ROGUE, "secret": _SECRET})
        waiting = asyncio.create_task(
            world.client.patch(path, json=second, headers=world.auth(first))
        )
        await paused.wait()
        running = asyncio.create_task(
            world.client.patch(path, json=other[1], headers=world.auth(other[0]))
        )
        # On PostgreSQL the second request waits for the row lock; give it a
        # moment either way, then let the paused one finish.
        await asyncio.wait({running}, timeout=0.5)
        release.set()
        held_response, other_response = await waiting, await running
        provider = await world.get(IdentityProvider, created["id"])
        assert provider is not None
        statuses = (held_response.status_code, other_response.status_code)
        root_status = statuses[0] if held is cast.root else statuses[1]
        ann_status = statuses[1] if held is cast.root else statuses[0]
        return root_status, ann_status, provider

    async def test_an_approval_committed_after_the_repoint_was_read_does_not_stay(
        self, world: World, cast: Cast, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The repoint reads the row, the approval is committed, then the
        repoint is written: the switch goes off with it."""
        root_status, ann_status, provider = await self._race(
            world, cast, monkeypatch, held=cast.ann
        )

        assert ann_status == 200
        assert provider.config["issuer"] == self._ROGUE["issuer"]
        assert provider.allow_signup is False
        if world.backend == "sqlite":
            # The approval went through; the repoint written after it reset it.
            assert root_status == 200
        else:
            # The approval waited for the repoint's row lock and saw it.
            assert root_status == 409

    async def test_a_repoint_committed_after_the_approval_was_read_is_not_approved(
        self, world: World, cast: Cast, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The approval reads the row, the repoint comes in, then the
        approval is written. Whichever way the database orders them, the
        repointed provider is not left trusted."""
        root_status, ann_status, provider = await self._race(
            world, cast, monkeypatch, held=cast.root
        )

        assert ann_status == 200
        assert provider.config["issuer"] == self._ROGUE["issuer"]
        assert provider.allow_signup is False
        if world.backend == "sqlite":
            # No row lock: the approval sees the repoint when it reads again.
            assert root_status == 409
        else:
            # The repoint waited for the approval's row lock, then reset it.
            assert root_status == 200

    async def test_a_new_secret_alone_changes_the_fingerprint(
        self, world: World, cast: Cast
    ) -> None:
        created = await _create(world, cast.ann, _oidc(cast.acme.id))
        path = f"{_BASE}/{created['id']}"
        swapped = (
            await world.call("PATCH", path, by=cast.ann, json={"secret": "another-secret"})
        ).json()["data"]

        assert swapped["config_fingerprint"] != created["config_fingerprint"]
        assert "another-secret" not in swapped["config_fingerprint"]
        await world.call(
            "PATCH",
            path,
            by=cast.root,
            json={"allow_signup": True, "config_fingerprint": created["config_fingerprint"]},
            expect=409,
        )

    async def test_no_fingerprint_no_trust(self, world: World, cast: Cast) -> None:
        created = await _create(world, cast.root, _oidc(None))
        path = f"{_BASE}/{created['id']}"

        for flag in ("allow_signup", "email_trusted"):
            await world.call("PATCH", path, by=cast.root, json={flag: True}, expect=409)
        provider = await world.get(IdentityProvider, created["id"])
        assert provider is not None
        assert (provider.allow_signup, provider.email_trusted) == (False, False)

    async def test_the_fingerprint_that_was_read_switches_it_on(
        self, world: World, cast: Cast
    ) -> None:
        created = await _create(world, cast.ann, _oidc(cast.acme.id))
        path = f"{_BASE}/{created['id']}"
        listed = (
            await world.call("GET", f"{_BASE}?org_id={cast.acme.id}", by=cast.root)
        ).json()["data"]
        assert listed[0]["config_fingerprint"] == created["config_fingerprint"]

        on = (
            await world.call(
                "PATCH",
                path,
                by=cast.root,
                json={"allow_signup": True, "config_fingerprint": listed[0]["config_fingerprint"]},
            )
        ).json()["data"]
        assert on["allow_signup"] is True

        # Already on: saving it again, or switching it off, needs none.
        await world.call("PATCH", path, by=cast.root, json={"allow_signup": True})
        await world.call("PATCH", path, by=cast.root, json={"allow_signup": False})

    async def test_an_administrator_who_sets_the_configuration_in_the_same_request(
        self, world: World, cast: Cast
    ) -> None:
        """The fingerprint is of the provider as it was read; what the request
        itself writes over it is the administrator's own."""
        created = await _create(world, cast.root, _oidc(None))
        path = f"{_BASE}/{created['id']}"
        saved = (
            await world.call(
                "PATCH",
                path,
                by=cast.root,
                json={
                    "secret": _SECRET,
                    "config": {
                        "issuer": "https://idp2.example.test/realms/acme",
                        "client_id": "fim-one",
                    },
                    "email_trusted": True,
                    "config_fingerprint": created["config_fingerprint"],
                },
            )
        ).json()["data"]

        assert saved["email_trusted"] is True
        assert saved["config_fingerprint"] != created["config_fingerprint"]


class TestConfig:
    @pytest.mark.parametrize(
        "issuer",
        [
            "http://127.0.0.1:8080/realms/x",
            "http://169.254.169.254/latest",
            "http://10.0.0.5/realms/x",
            "file:///etc/passwd",
            "https://user:pw@idp.example.test/realms/x",
        ],
    )
    async def test_an_internal_or_odd_address_is_refused(
        self, world: World, cast: Cast, issuer: str
    ) -> None:
        body = _oidc(cast.acme.id, config={"issuer": issuer, "client_id": "fim-one"})
        response = await world.call("POST", _BASE, by=cast.ann, json=body, expect=400)
        assert response.json()["error_code"] == "identity_provider_url_blocked"

    async def test_a_slow_host_name_holds_up_only_its_own_request(
        self, world: World, cast: Cast, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Saving resolves the address in a worker thread, under a deadline:
        a request made meanwhile is answered at once."""
        import asyncio
        import socket
        import threading
        import time

        from fim_one.web.api import identity_providers

        real = socket.getaddrinfo
        entered = threading.Event()
        release = threading.Event()

        def getaddrinfo(name: Any, *args: Any, **kwargs: Any) -> Any:
            if name == "slow.example.test":
                entered.set()
                # Held until the test releases it: neither request may wait
                # for the lookup to finish.
                release.wait(timeout=20)
            return real(name, *args, **kwargs)

        monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
        # Longer than a noisy concurrent GET, short enough that a serialized
        # request would still be waiting when that GET is measured.
        monkeypatch.setattr(identity_providers, "_ADDRESS_CHECK_SECONDS", 5.0)
        body = _oidc(
            cast.acme.id, config={"issuer": "https://slow.example.test/x", "client_id": "fim-one"}
        )

        saving = asyncio.create_task(
            world.client.post(_BASE, json=body, headers=world.auth(cast.ann))
        )
        try:
            wait_until = time.monotonic() + 10
            while not entered.is_set():
                if time.monotonic() > wait_until:
                    raise AssertionError("the save never started resolving the host name")
                await asyncio.sleep(0.01)
            meanwhile = time.perf_counter()
            other = await world.client.get("/api/auth/sso/providers")
            answered_in = time.perf_counter() - meanwhile
            # Still in flight: the other request did not queue behind the save.
            assert not saving.done()
            saved = await asyncio.wait_for(saving, 12.0)

            assert other.status_code == 200 and answered_in < 2.0
            assert saved.status_code == 400
            assert saved.json()["error_code"] == "identity_provider_url_blocked"
            # Still blocked: the save returned on its deadline, not on DNS.
            assert not release.is_set()
        finally:
            release.set()
            if not saving.done():
                await asyncio.wait_for(saving, 12.0)

    async def test_an_internal_host_the_operator_named_is_accepted_for_the_instance(
        self, world: World, cast: Cast, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SSO_INTERNAL_HOSTS", "keycloak.internal, 127.0.0.1:8080")
        for issuer in ("http://127.0.0.1:8080/realms/x", "https://keycloak.internal/realms/x"):
            body = _oidc(None, config={"issuer": issuer, "client_id": "fim-one"})
            await world.call("POST", _BASE, by=cast.root, json=body)
        # Another port of the same address was not named.
        body = _oidc(None, config={"issuer": "http://127.0.0.1:9090/x", "client_id": "fim-one"})
        await world.call("POST", _BASE, by=cast.root, json=body, expect=400)

    async def test_the_operators_list_does_not_count_for_an_organizations_provider(
        self, world: World, cast: Cast, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Not for its administrator and not for a platform administrator:
        an organization's provider stays on public addresses."""
        monkeypatch.setenv("SSO_INTERNAL_HOSTS", "keycloak.internal, 127.0.0.1:8080")
        inside = {"issuer": "http://127.0.0.1:8080/realms/x", "client_id": "fim-one"}
        for by in (cast.ann, cast.root):
            refused = await world.call(
                "POST", _BASE, by=by, json=_oidc(cast.acme.id, config=inside), expect=400
            )
            assert refused.json()["error_code"] == "identity_provider_url_blocked"

        created = await _create(world, cast.ann, _oidc(cast.acme.id))
        for by in (cast.ann, cast.root):
            await world.call(
                "PATCH", f"{_BASE}/{created['id']}", by=by, json={"config": inside}, expect=400
            )
        cas = {
            "org_id": cast.acme.id,
            "name": "Campus",
            "provider_type": "cas",
            "config": {"server_url": "https://keycloak.internal/cas"},
        }
        await world.call("POST", _BASE, by=cast.root, json=cas, expect=400)
        await world.call("POST", _BASE, by=cast.root, json={**cas, "org_id": None})

    @pytest.mark.parametrize(
        "config",
        [
            {"client_id": "fim-one"},
            {"issuer": "https://idp.example.test/realms/acme"},
            {"issuer": "https://idp.example.test/x", "client_id": "a", "token_url": "http://x"},
            {"issuer": "https://idp.example.test/x", "client_id": "a", "scopes": "profile email"},
            {"issuer": "https://idp.example.test/x", "client_id": 7},
        ],
    )
    async def test_missing_unknown_or_malformed_settings_are_refused(
        self, world: World, cast: Cast, config: dict[str, Any]
    ) -> None:
        body = _oidc(cast.acme.id, config=config)
        response = await world.call("POST", _BASE, by=cast.ann, json=body, expect=400)
        assert response.json()["error_code"] == "identity_provider_config_invalid"

    async def test_a_type_that_is_not_configurable_is_refused(
        self, world: World, cast: Cast
    ) -> None:
        body = _oidc(cast.acme.id, provider_type="github")
        await world.call("POST", _BASE, by=cast.root, json=body, expect=422)


class TestConnectionTest:
    async def test_oidc_discovery(self, world: World, cast: Cast) -> None:
        idp = FakeOIDC()
        created = await _create(world, cast.ann, _oidc(cast.acme.id))
        with serving(idp):
            ok = (
                await world.call("POST", f"{_BASE}/{created['id']}/test", by=cast.ann)
            ).json()["data"]
            idp.metadata_overrides["issuer"] = "https://someone-else.example.test"
            bad = (
                await world.call("POST", f"{_BASE}/{created['id']}/test", by=cast.ann)
            ).json()["data"]

        assert ok == {"ok": True, "issuer": idp.issuer, "single_logout": True}
        assert bad["ok"] is False and bad["error"] == "sso_provider_error"

    async def test_cas(self, world: World, cast: Cast) -> None:
        cas = FakeCAS()
        body = {
            "org_id": cast.acme.id,
            "name": "Campus CAS",
            "provider_type": "cas",
            "config": {"server_url": cas.server_url},
        }
        created = await _create(world, cast.ann, body)
        assert created["has_secret"] is False
        with serving(cas):
            ok = (
                await world.call("POST", f"{_BASE}/{created['id']}/test", by=cast.ann)
            ).json()["data"]
        assert ok == {"ok": True}


class TestDeleting:
    async def test_links_go_with_the_provider_and_accounts_stay(
        self, world: World, cast: Cast
    ) -> None:
        from sqlalchemy import select

        created = await _create(world, cast.ann, _oidc(cast.acme.id))
        await world.add(
            ExternalIdentity(user_id=cast.amy.id, provider_id=created["id"], subject="kc-1")
        )
        listed = (
            await world.call("GET", f"{_BASE}?org_id={cast.acme.id}", by=cast.ann)
        ).json()["data"]
        assert listed[0]["linked_users"] == 1

        await world.call("DELETE", f"{_BASE}/{created['id']}", by=cast.ann)

        async with world.factory() as db:
            assert (await db.execute(select(ExternalIdentity))).scalars().all() == []
        assert await world.get(User, cast.amy.id) is not None
