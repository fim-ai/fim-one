"""LDAP sign-in and directory sync, with the directory stood in for.

What the directory itself does (bind, search, escaping on the wire) is in
``test_sso_ldap_live.py``, against a real OpenLDAP.
"""

from __future__ import annotations

import unicodedata
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import patch

import pyotp
import pytest
from sqlalchemy import select

from fim_one.db.models import User
from fim_one.db.models.identity import ExternalIdentity, IdentityProvider
from fim_one.db.models.organization import Organization
from fim_one.web import sso_ldap
from fim_one.web.sso import SSOError, SSOIdentity
from tests.audit.harness import World, world  # noqa: F401
from tests.totp import current_code

_SSO = "/api/auth/sso"
_IDP = "/api/identity-providers"
_BIND_PASSWORD = "service-account-password"
_CONFIG = {
    "server_url": "ldaps://ldap.example.test",
    "bind_dn": "cn=svc,dc=acme,dc=test",
    "user_base_dn": "ou=people,dc=acme,dc=test",
}


@dataclass
class Directory:
    """Who is in the directory, and with which password."""

    people: dict[str, tuple[str, SSOIdentity]] = field(default_factory=dict)
    down: bool = False
    # Other names an entry answers to (its address, say), by the entry's uid.
    aliases: dict[str, str] = field(default_factory=dict)
    looked_up: list[str] = field(default_factory=list)
    # Whether each call was made for a provider that may be internal.
    internal_ok: list[bool] = field(default_factory=list)
    asked: list[tuple[str, str]] = field(default_factory=list)
    # Passwords sent in a bind as the entry that does not exist.
    decoys: list[str] = field(default_factory=list)

    def add(self, username: str, password: str = "pw-of-" + "x", **fields: Any) -> None:
        self.people[username] = (
            password,
            SSOIdentity(
                subject=username,
                username=username,
                email=fields.get("email", f"{username}@example.test"),
                email_verified=True,
                display_name=fields.get("display_name", username.title()),
            ),
        )

    def locate(
        self, config: dict[str, Any], secret: str | None, username: str, *, internal_ok: bool
    ) -> sso_ldap.Located | None:
        self.looked_up.append(username)
        self.internal_ok.append(internal_ok)
        assert config["user_base_dn"] == _CONFIG["user_base_dn"] and secret == _BIND_PASSWORD
        if self.down:
            raise SSOError("sso_provider_error", "directory unreachable")
        # A directory matches names the way it prepares strings: full-width
        # letters and case are the same name.
        name = unicodedata.normalize("NFKC", username).casefold()
        name = self.aliases.get(name, name)
        entry = self.people.get(name)
        if entry is None:
            return None
        return sso_ldap.Located(dn=f"uid={name},{_CONFIG['user_base_dn']}", identity=entry[1])

    def decoy_bind(self, config: dict[str, Any], password: str, **_: Any) -> None:
        self.decoys.append(password)

    def verify(self, config: dict[str, Any], located: sso_ldap.Located, password: str) -> bool:
        self.asked.append((located.identity.subject, password))
        return self.people[located.identity.subject][0] == password

    def lookup_subjects(
        self, config: dict[str, Any], secret: str | None, subjects: list[str], *, internal_ok: bool
    ) -> dict[str, SSOIdentity | None]:
        self.internal_ok.append(internal_ok)
        if self.down:
            raise SSOError("sso_provider_error", "directory unreachable")
        if not self.people:
            raise SSOError("sso_provider_error", "the directory returned no user entry at all")
        return {s: (self.people[s][1] if s in self.people else None) for s in subjects}

    def probe(self, config: dict[str, Any], secret: str | None, *, internal_ok: bool) -> int:
        self.internal_ok.append(internal_ok)
        if self.down:
            raise SSOError("sso_provider_error", "directory unreachable")
        return len(self.people)


@pytest.fixture()
def directory() -> Iterator[Directory]:
    d = Directory()
    d.add("ada", "ada-password")
    d.add("bob", "bob-password")
    with (
        # The directory is stood in for; whether ``ldap3`` is installed here
        # does not matter to these tests.
        patch.object(sso_ldap, "available", lambda: True),
        patch.object(sso_ldap, "locate", d.locate),
        patch.object(sso_ldap, "verify", d.verify),
        patch.object(sso_ldap, "decoy_bind", d.decoy_bind),
        patch.object(sso_ldap, "lookup_subjects", d.lookup_subjects),
        patch.object(sso_ldap, "probe", d.probe),
    ):
        yield d


@dataclass
class Stage:
    world: World
    root: User
    acme: Organization
    provider: IdentityProvider
    directory: Directory

    async def sign_in(self, username: str, password: str, expect: Any = 200) -> Any:
        return await self.world.call(
            "POST",
            f"{_SSO}/{self.provider.id}/ldap",
            json={"username": username, "password": password},
            expect=expect,
        )

    async def user(self, username: str) -> User:
        async with self.world.factory() as db:
            return (await db.execute(select(User).where(User.username == username))).scalar_one()

    async def set(self, **fields: Any) -> None:
        async with self.world.factory() as db:
            row = await db.get(IdentityProvider, self.provider.id)
            assert row is not None
            for key, value in fields.items():
                setattr(row, key, value)
            await db.commit()


@pytest.fixture()
async def stage(world: World, directory: Directory) -> AsyncIterator[Stage]:
    root = await world.user("root", admin=True)
    acme = await world.org("Acme", root)
    provider = IdentityProvider(
        org_id=None,
        name="Acme Directory",
        provider_type="ldap",
        config=dict(_CONFIG),
        secret=_BIND_PASSWORD,
        allow_signup=True,
    )
    await world.add(provider)
    yield Stage(world, root, acme, provider, directory)


def _login(row: Any) -> tuple[Any, ...]:
    return (row.user_id, row.email, row.method, row.success, row.failure_reason)


class TestSignIn:
    async def test_past_the_hourly_number_of_new_accounts_a_first_sign_in_is_refused(
        self, stage: Stage, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fim_one.web.api import sso as sso_api

        monkeypatch.setattr(sso_api, "SIGNUPS_PER_PROVIDER_HOUR", 1)
        await stage.sign_in("ada", "ada-password")

        refused = await stage.sign_in("bob", "bob-password", expect=403)

        assert refused.json()["error_code"] == "sso_signup_limited"
        await stage.sign_in("ada", "ada-password")
        (row,) = await stage.world.events("auth.sso_signup_limited")
        assert row.target_id == stage.provider.id

    async def test_an_unknown_name_still_costs_the_directory_a_bind(
        self, stage: Stage, directory: Directory
    ) -> None:
        """So that it takes as long as a known name with a wrong password."""
        await stage.sign_in("nobody", "guess-1", expect=401)
        await stage.sign_in("ada", "guess-2", expect=401)

        assert directory.decoys == ["guess-1"]
        assert directory.asked == [("ada", "guess-2")]

    async def test_an_entry_over_its_limit_costs_a_bind_too(
        self, stage: Stage, directory: Directory
    ) -> None:
        for n in range(5):
            await stage.sign_in("ada", f"wrong-{n}", expect=401)
        directory.asked.clear()
        directory.aliases["ada@example.test"] = "ada"

        # Another name of the entry: past the per-name count, stopped by the entry's.
        await stage.sign_in("ada@example.test", "ada-password", expect=401)

        assert directory.asked == []
        assert directory.decoys == ["ada-password"]

    async def test_the_right_password_creates_the_account_and_signs_in(
        self, stage: Stage
    ) -> None:
        body = (await stage.sign_in("ada", "ada-password")).json()

        assert body["access_token"] and body["refresh_token"]
        assert body["user"]["username"] == "ada"
        assert body["user"]["oauth_bindings"][0]["provider"] == stage.provider.id
        ada = await stage.user("ada")
        assert (ada.email, ada.display_name, ada.password_hash) == ("ada@example.test", "Ada", None)
        (row,) = await stage.world.logins()
        assert _login(row) == (ada.id, "ada@example.test", "sso:ldap", True, None)
        await stage.world.one("auth.sso_signup", actor=ada, target=("user", ada.id))

        again = (await stage.sign_in("ada", "ada-password")).json()
        assert again["user"]["id"] == ada.id
        async with stage.world.factory() as db:
            assert len((await db.execute(select(ExternalIdentity))).scalars().all()) == 1

    async def test_a_wrong_password_or_an_unknown_name_is_one_answer(self, stage: Stage) -> None:
        wrong = await stage.sign_in("ada", "not-it", expect=401)
        unknown = await stage.sign_in("nobody", "x", expect=401)

        assert wrong.json()["error_code"] == unknown.json()["error_code"] == "invalid_credentials"
        rows = await stage.world.logins()
        # What was typed as the username is not an address and is not kept.
        assert [_login(r)[2:] for r in rows] == [("sso:ldap", False, "wrong_password")] * 2
        assert all(r.user_id is None and "ada" not in (r.email or "") for r in rows)
        async with stage.world.factory() as db:
            assert [u.username for u in (await db.execute(select(User))).scalars()] == ["root"]

    async def test_an_empty_password_never_reaches_the_directory(self, stage: Stage) -> None:
        await stage.sign_in("ada", "", expect=422)
        assert stage.directory.asked == []

    async def test_a_username_is_locked_after_too_many_failures(
        self, stage: Stage, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AUTH_LOGIN_FAILURES_PER_ACCOUNT", "3")
        for _ in range(3):
            await stage.sign_in("ada", "guess", expect=401)

        # The fourth attempt is refused without asking the directory, even
        # with the right password, and reads like a wrong one.
        asked = len(stage.directory.asked)
        locked = await stage.sign_in("ada", "ada-password", expect=401)

        assert locked.json()["error_code"] == "invalid_credentials"
        assert len(stage.directory.asked) == asked
        assert _login((await stage.world.logins())[-1])[4] == "account_locked"
        # Another name is not affected.
        await stage.sign_in("bob", "bob-password")

    async def test_another_spelling_of_the_name_is_the_same_name(
        self, stage: Stage, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Full-width letters and capitals reach the same entry in the
        directory, so they share the entry's attempts."""
        monkeypatch.setenv("AUTH_LOGIN_FAILURES_PER_ACCOUNT", "3")
        for name in ("bob", "BOB", "\uff42\uff4f\uff42"):
            await stage.sign_in(name, "guess", expect=401)
        looked_up = len(stage.directory.looked_up)

        for name in ("\uff42\uff4f\uff42", "Bob", " bob "):
            locked = await stage.sign_in(name, "bob-password", expect=401)
            assert locked.json()["error_code"] == "invalid_credentials"

        # Refused on the name alone: the directory was not asked again.
        assert len(stage.directory.looked_up) == looked_up
        assert _login((await stage.world.logins())[-1])[4] == "account_locked"

    async def test_an_entry_is_locked_whichever_name_reached_it(
        self, stage: Stage, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A filter that matches by uid or by address gives one entry two
        names. The attempts are the entry's."""
        monkeypatch.setenv("AUTH_LOGIN_FAILURES_PER_ACCOUNT", "3")
        stage.directory.aliases["bob@example.test"] = "bob"
        await stage.sign_in("bob", "guess", expect=401)
        await stage.sign_in("bob", "guess", expect=401)
        await stage.sign_in("bob@example.test", "guess", expect=401)
        asked = len(stage.directory.asked)

        locked = await stage.sign_in("bob@example.test", "bob-password", expect=401)

        assert locked.json()["error_code"] == "invalid_credentials"
        # The entry was found, and no password was tried against it.
        assert stage.directory.looked_up[-1] == "bob@example.test"
        assert len(stage.directory.asked) == asked
        assert _login((await stage.world.logins())[-1])[4] == "account_locked"
        await stage.sign_in("ada", "ada-password")

    async def test_an_unknown_name_and_a_wrong_password_count_alike(
        self, stage: Stage, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AUTH_LOGIN_FAILURES_PER_ACCOUNT", "2")
        for name in ("ada", "nobody"):
            answers = [await stage.sign_in(name, "guess", expect=401) for _ in range(3)]
            assert {a.text for a in answers} == {answers[0].text}

        reasons = [_login(r)[4] for r in await stage.world.logins()]
        assert reasons == ["wrong_password", "wrong_password", "account_locked"] * 2

    async def test_a_right_password_does_not_use_up_the_attempts(
        self, stage: Stage, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AUTH_LOGIN_FAILURES_PER_ACCOUNT", "2")
        for _ in range(5):
            await stage.sign_in("ada", "ada-password")

    async def test_the_client_address_limit_applies(
        self, stage: Stage, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AUTH_LOGIN_FAILURES_PER_IP_HOUR", "2")
        await stage.sign_in("ada", "guess", expect=401)
        await stage.sign_in("bob", "guess", expect=401)
        refused = await stage.sign_in("ada", "ada-password", expect=429)
        assert refused.json()["error_code"] == "too_many_login_attempts"

    async def test_the_second_factor_is_still_asked_for(self, stage: Stage) -> None:
        await stage.sign_in("ada", "ada-password")
        secret = pyotp.random_base32()
        async with stage.world.factory() as db:
            ada = (await db.execute(select(User).where(User.username == "ada"))).scalar_one()
            ada.totp_enabled, ada.totp_secret = True, secret
            await db.commit()

        handed = (await stage.sign_in("ada", "ada-password")).json()

        assert handed.keys() == {"requires_2fa", "temp_token"}
        done = await stage.world.call(
            "POST",
            "/api/auth/login/verify-2fa",
            json={"temp_token": handed["temp_token"], "code": current_code(secret)},
        )
        assert done.json()["access_token"]
        assert _login((await stage.world.logins())[-1])[2:] == ("sso:ldap", True, None)

    async def test_a_disabled_account_does_not_sign_in(self, stage: Stage) -> None:
        await stage.sign_in("ada", "ada-password")
        async with stage.world.factory() as db:
            ada = (await db.execute(select(User).where(User.username == "ada"))).scalar_one()
            ada.is_active = False
            await db.commit()

        refused = await stage.sign_in("ada", "ada-password", expect=403)
        assert refused.json()["error_code"] == "account_disabled"

    async def test_without_signup_an_unknown_person_is_refused(self, stage: Stage) -> None:
        await stage.set(allow_signup=False)
        refused = await stage.sign_in("ada", "ada-password", expect=403)
        assert refused.json()["error_code"] == "sso_account_not_found"

    async def test_a_trusted_directory_matches_an_existing_account_by_address(
        self, stage: Stage
    ) -> None:
        existing = await stage.world.user("ada")
        await stage.set(email_trusted=True, allow_signup=False)

        body = (await stage.sign_in("ada", "ada-password")).json()
        assert body["user"]["id"] == existing.id

    async def test_an_untrusted_directory_does_not(self, stage: Stage) -> None:
        existing = await stage.world.user("ada")
        body = (await stage.sign_in("ada", "ada-password")).json()
        assert body["user"]["id"] != existing.id

    async def test_the_directory_being_down_is_not_a_wrong_password(self, stage: Stage) -> None:
        stage.directory.down = True
        refused = await stage.sign_in("ada", "ada-password", expect=502)
        assert refused.json()["error_code"] == "sso_provider_error"
        assert await stage.world.logins() == []

    async def test_the_directory_being_down_answers_the_same_for_every_name(
        self, stage: Stage, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AUTH_LOGIN_FAILURES_PER_ACCOUNT", "2")
        stage.directory.down = True
        answers = [
            await stage.sign_in(name, "guess", expect=502)
            for name in ("ada", "nobody", "ada", "ada", "ada")
        ]
        assert {a.text for a in answers} == {answers[0].text}

        # None of it counted against the name.
        stage.directory.down = False
        await stage.sign_in("ada", "ada-password")

    async def test_a_directory_nobody_approved_never_sees_a_password(
        self, stage: Stage, directory: Directory
    ) -> None:
        directory.add("ada")
        await stage.set(approved_source="another-address")

        refused = await stage.sign_in("ada", "pw-of-x", expect=403)

        assert refused.json()["error_code"] == "sso_provider_unapproved"
        assert (directory.looked_up, directory.asked, directory.decoys) == ([], [], [])

    async def test_only_an_active_ldap_provider_takes_a_password(self, stage: Stage) -> None:
        oidc = IdentityProvider(
            name="K", provider_type="oidc", config={"issuer": "https://i.example.test"}
        )
        await stage.world.add(oidc)
        await stage.world.call(
            "POST", f"{_SSO}/{oidc.id}/ldap", json={"username": "a", "password": "b"}, expect=404
        )
        await stage.set(is_active=False)
        await stage.sign_in("ada", "ada-password", expect=404)
        # And an LDAP provider has no redirect to follow.
        await stage.set(is_active=True)
        response = await stage.world.call(
            "POST",
            f"{_SSO}/{stage.provider.id}/authorize",
            headers={"Origin": "http://localhost:3000"},
            expect=303,
        )
        assert "error=sso_provider_unavailable" in response.headers["location"]


class TestSync:
    async def _sync(self, stage: Stage, by: User, expect: Any = 200) -> Any:
        return await stage.world.call(
            "POST", f"{_IDP}/{stage.provider.id}/sync", by=by, expect=expect
        )

    async def test_an_account_gone_from_the_directory_is_disabled_and_signed_out(
        self, stage: Stage
    ) -> None:
        ada_tokens = (await stage.sign_in("ada", "ada-password")).json()
        bob_tokens = (await stage.sign_in("bob", "bob-password")).json()
        del stage.directory.people["ada"]
        stage.directory.add("bob", "bob-password", email="robert@example.test")

        result = (await self._sync(stage, stage.root)).json()["data"]

        assert result == {"checked": 2, "missing": 1, "disabled": 1}
        ada, bob = await stage.user("ada"), await stage.user("bob")
        assert (ada.is_active, bob.is_active) == (False, True)
        await stage.world.call(
            "GET",
            "/api/auth/me",
            headers={"Authorization": f"Bearer {ada_tokens['access_token']}"},
            expect=(401, 403),
        )
        await stage.world.call(
            "GET", "/api/auth/me", headers={"Authorization": f"Bearer {bob_tokens['access_token']}"}
        )
        row = await stage.world.one("user.disable", actor=stage.root, target=("user", ada.id))
        assert "identity provider sync" in (row.detail or "")
        summary = await stage.world.one(
            "identity_provider.sync",
            actor=stage.root,
            target=("identity_provider", stage.provider.id),
        )
        assert summary.detail == "checked 2, missing 1, disabled 1"
        async with stage.world.factory() as db:
            link = (
                await db.execute(select(ExternalIdentity).where(ExternalIdentity.user_id == bob.id))
            ).scalar_one()
        # The link is refreshed; the account's own address is not touched.
        assert link.email == "robert@example.test" and link.last_synced_at is not None
        assert bob.email == "bob@example.test"
        # The password no longer works either.
        refused = await stage.sign_in("ada", "ada-password", expect=401)
        assert refused.json()["error_code"] == "invalid_credentials"

    async def test_an_account_gone_from_the_directory_has_its_api_keys_deactivated(
        self, stage: Stage
    ) -> None:
        import hashlib

        from fim_one.db.models import ApiKey

        await stage.sign_in("ada", "ada-password")
        await stage.sign_in("bob", "bob-password")
        ada, bob = await stage.user("ada"), await stage.user("bob")
        for person in (ada, bob):
            await stage.world.add(
                ApiKey(
                    name="ci",
                    user_id=person.id,
                    key_prefix=f"fim_{person.username}"[:8],
                    key_hash=hashlib.sha256(f"fim_{person.username}".encode()).hexdigest(),
                )
            )
        del stage.directory.people["ada"]

        await self._sync(stage, stage.root)

        async with stage.world.factory() as db:
            keys = {
                row.user_id: row.is_active
                for row in (await db.execute(select(ApiKey))).scalars()
            }
        assert keys == {ada.id: False, bob.id: True}
        row = await stage.world.one("user.disable", actor=stage.root, target=("user", ada.id))
        assert "API keys deactivated: 1" in (row.detail or "")
        # Enabled again by an administrator, the key stays off until someone
        # switches it on.
        async with stage.world.factory() as db:
            account = await db.get(User, ada.id)
            assert account is not None
            account.is_active = True
            await db.commit()
        await stage.world.call(
            "GET", "/api/auth/me", headers={"Authorization": "Bearer fim_ada"}, expect=401
        )
        await stage.world.call("GET", "/api/auth/me", headers={"Authorization": "Bearer fim_bob"})

    async def test_a_platform_administrator_is_never_disabled_by_a_sync(
        self, stage: Stage
    ) -> None:
        await stage.world.add(
            ExternalIdentity(user_id=stage.root.id, provider_id=stage.provider.id, subject="gone")
        )
        result = (await self._sync(stage, stage.root)).json()["data"]

        assert result == {"checked": 1, "missing": 1, "disabled": 0}
        assert (await stage.user("root")).is_active is True

    async def test_a_directory_that_cannot_be_asked_changes_nothing(self, stage: Stage) -> None:
        await stage.sign_in("ada", "ada-password")
        stage.directory.down = True
        refused = await self._sync(stage, stage.root, expect=502)
        assert refused.json()["error_code"] == "identity_provider_unreachable"

        # Nor does one that answers with no user at all (a wrong base DN).
        stage.directory.down = False
        stage.directory.people.clear()
        await self._sync(stage, stage.root, expect=502)

        assert (await stage.user("ada")).is_active is True
        assert await stage.world.events("user.disable") == []

    async def test_only_a_platform_administrator_may_sync(self, stage: Stage) -> None:
        ann = await stage.world.user("ann")
        org = await stage.world.org("Globex", ann)
        await stage.set(org_id=org.id)

        # Not even the owner of the organization the provider belongs to:
        # disabling an account reaches beyond the organization.
        await self._sync(stage, ann, expect=403)
        await stage.world.call("POST", f"{_IDP}/{stage.provider.id}/sync", expect=(401, 403))

    async def test_only_ldap_providers_sync(self, stage: Stage) -> None:
        await stage.set(provider_type="cas")
        refused = await self._sync(stage, stage.root, expect=400)
        assert refused.json()["error_code"] == "identity_provider_sync_unsupported"


class TestConfiguration:
    def _body(self, org_id: str | None, **config: str) -> dict[str, Any]:
        return {
            "org_id": org_id,
            "name": "Directory",
            "provider_type": "ldap",
            "config": {**_CONFIG, **config},
            "secret": _BIND_PASSWORD,
        }

    async def test_create_test_and_never_return_the_bind_password(self, stage: Stage) -> None:
        created = (
            await stage.world.call(
                "POST",
                _IDP,
                by=stage.root,
                json=self._body(None, user_filter="(&(objectClass=person)(uid={username}))"),
            )
        ).json()["data"]
        assert created["has_secret"] is True and _BIND_PASSWORD not in str(created)

        tested = (
            await stage.world.call("POST", f"{_IDP}/{created['id']}/test", by=stage.root)
        ).json()["data"]
        assert tested == {"ok": True, "entries": 2}

    @pytest.mark.parametrize(
        ("field_name", "value", "code"),
        [
            ("server_url", "http://ldap.example.test", "identity_provider_url_blocked"),
            ("server_url", "ldap://127.0.0.1:389", "identity_provider_url_blocked"),
            ("server_url", "ldap://10.1.2.3", "identity_provider_url_blocked"),
            ("server_url", "ldap://ldap.example.test/dc=x??sub", "identity_provider_url_blocked"),
            # Passwords would cross the network in the clear.
            ("server_url", "ldap://ldap.example.test", "identity_provider_url_blocked"),
            ("user_filter", "(uid=ada)", "identity_provider_config_invalid"),
            ("user_filter", "uid={username}", "identity_provider_config_invalid"),
            ("user_filter", "(uid={username}))(|(uid=*)", "identity_provider_config_invalid"),
            ("active_filter", "objectClass=person", "identity_provider_config_invalid"),
            ("start_tls", "yes", "identity_provider_config_invalid"),
        ],
    )
    async def test_refused_settings(
        self, stage: Stage, field_name: str, value: str, code: str
    ) -> None:
        refused = await stage.world.call(
            "POST", _IDP, by=stage.root, json=self._body(None, **{field_name: value}), expect=400
        )
        assert refused.json()["error_code"] == code
        assert refused.json()["error_args"] == {"field": field_name}

    async def test_an_unencrypted_directory_needs_starttls(self, stage: Stage) -> None:
        body = self._body(None, server_url="ldap://ldap.example.test", start_tls="false")
        refused = await stage.world.call("POST", _IDP, by=stage.root, json=body, expect=400)
        assert refused.json()["error_args"] == {"field": "server_url"}

        body["config"]["start_tls"] = "true"
        created = (await stage.world.call("POST", _IDP, by=stage.root, json=body)).json()["data"]

        # Switching StartTLS off again is the same refusal.
        await stage.world.call(
            "PATCH",
            f"{_IDP}/{created['id']}",
            by=stage.root,
            json={"config": {**body["config"], "start_tls": "false"}},
            expect=400,
        )

    async def test_the_bind_password_is_required(self, stage: Stage) -> None:
        body = self._body(None)
        body["secret"] = ""
        refused = await stage.world.call("POST", _IDP, by=stage.root, json=body, expect=400)
        assert refused.json()["error_args"] == {"field": "secret"}

    async def test_the_bind_password_cannot_be_removed(self, stage: Stage) -> None:
        refused = await stage.world.call(
            "PATCH",
            f"{_IDP}/{stage.provider.id}",
            by=stage.root,
            json={"secret": ""},
            expect=400,
        )
        assert refused.json()["error_args"] == {"field": "secret"}
        provider = await stage.world.get(IdentityProvider, stage.provider.id)
        assert provider.secret == _BIND_PASSWORD

    async def test_an_internal_directory_the_operator_named_is_accepted(
        self, stage: Stage, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SSO_INTERNAL_HOSTS", "10.1.2.3:389")
        await stage.world.call(
            "POST", _IDP, by=stage.root, json=self._body(None, server_url="ldap://10.1.2.3")
        )
        await stage.world.call(
            "POST",
            _IDP,
            by=stage.root,
            json=self._body(None, server_url="ldaps://10.1.2.3"),
            expect=400,
        )
        # The list is the instance's: an organization's directory stays public.
        await stage.world.call(
            "POST",
            _IDP,
            by=stage.root,
            json=self._body(stage.acme.id, server_url="ldap://10.1.2.3"),
            expect=400,
        )

    async def test_only_an_instance_wide_directory_is_asked_as_one_that_may_be_internal(
        self, stage: Stage
    ) -> None:
        await stage.sign_in("ada", "ada-password")
        await stage.world.call("POST", f"{_IDP}/{stage.provider.id}/test", by=stage.root)
        await stage.world.call("POST", f"{_IDP}/{stage.provider.id}/sync", by=stage.root)
        assert stage.directory.internal_ok == [True, True, True]

        stage.directory.internal_ok.clear()
        await stage.set(org_id=stage.acme.id)
        await stage.sign_in("ada", "ada-password")
        await stage.world.call("POST", f"{_IDP}/{stage.provider.id}/test", by=stage.root)
        await stage.world.call("POST", f"{_IDP}/{stage.provider.id}/sync", by=stage.root)
        assert stage.directory.internal_ok == [False, False, False]


class TestFilter:
    """The username is data in the search filter, never part of it."""

    @pytest.fixture(autouse=True)
    def _needs_ldap3(self) -> None:
        pytest.importorskip("ldap3")

    @pytest.mark.parametrize(
        ("username", "expected"),
        [
            ("ada", "(uid=ada)"),
            ("*", r"(uid=\2a)"),
            ("ada)(uid=*", r"(uid=ada\29\28uid=\2a)"),
            ("a\\b", r"(uid=a\5cb)"),
            ("a\x00b", r"(uid=a\00b)"),
        ],
    )
    def test_special_characters_are_escaped(self, username: str, expected: str) -> None:
        assert sso_ldap.user_search_filter({}, username) == expected

    def test_the_active_filter_is_anded_in(self) -> None:
        config = {
            "user_filter": "(&(objectClass=person)(sAMAccountName={username}))",
            "active_filter": "(!(userAccountControl:1.2.840.113556.1.4.803:=2))",
        }
        assert sso_ldap.user_search_filter(config, "ada") == (
            "(&(&(objectClass=person)(sAMAccountName=ada))"
            "(!(userAccountControl:1.2.840.113556.1.4.803:=2)))"
        )

    def test_a_placeholder_other_than_the_username_is_left_as_text(self) -> None:
        config = {"user_filter": "(uid={username}{0}{username.__class__})"}
        assert sso_ldap.user_search_filter(config, "a") == "(uid=a{0}{username.__class__})"

    def test_no_username_or_no_password_asks_nothing(self) -> None:
        assert sso_ldap.authenticate(_CONFIG, _BIND_PASSWORD, "ada", "") is None
        assert sso_ldap.authenticate(_CONFIG, _BIND_PASSWORD, "", "x") is None


class _Rebinding:
    """A name that resolves to a public address once, and to loopback after."""

    public = "93.184.216.34"

    def __init__(self, monkeypatch: pytest.MonkeyPatch, host: str = "rebind.example.test") -> None:
        import socket

        self.host = host
        self.lookups = 0
        real = socket.getaddrinfo

        def answer(name: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
            if name != host:
                return real(name, port, *args, **kwargs)
            self.lookups += 1
            address = self.public if self.lookups == 1 else "127.0.0.1"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port or 0))]

        monkeypatch.setattr(socket, "getaddrinfo", answer)


class TestTheAddressThatWasCheckedIsTheOneDialled:
    """The directory's name is resolved once per operation; the connection goes
    to that address, and a certificate is checked against the name."""

    def test_the_address_is_resolved_once_and_kept(self, monkeypatch: pytest.MonkeyPatch) -> None:
        dns = _Rebinding(monkeypatch)

        target = sso_ldap.directory_address(f"ldaps://{dns.host}")

        assert (target.address, target.name, target.port, target.secure) == (
            dns.public,
            dns.host,
            636,
            True,
        )
        assert dns.lookups == 1

    def test_a_name_that_resolves_inside_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        dns = _Rebinding(monkeypatch)
        dns.lookups = 1  # every answer from here on is loopback

        with pytest.raises(ValueError, match="does not resolve to a public address"):
            sso_ldap.directory_address(f"ldaps://{dns.host}")

    def test_a_host_the_operator_named_is_dialled_by_name(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SSO_INTERNAL_HOSTS", "ldap.internal:636")

        target = sso_ldap.directory_address("ldaps://ldap.internal", internal_ok=True)

        assert (target.address, target.name) == ("ldap.internal", "ldap.internal")

    def test_the_operators_list_is_for_instance_wide_providers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without ``internal_ok`` the list is not consulted at all."""
        monkeypatch.setenv("SSO_INTERNAL_HOSTS", "127.0.0.1:636,127.0.0.1:389")

        for url in ("ldaps://127.0.0.1", "ldap://127.0.0.1"):
            with pytest.raises(ValueError):
                sso_ldap.directory_address(url)
        assert sso_ldap.directory_address("ldap://127.0.0.1", internal_ok=True).address == (
            "127.0.0.1"
        )

    def test_an_unencrypted_connection_is_refused_before_the_name_is_resolved(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        dns = _Rebinding(monkeypatch)

        with pytest.raises(ValueError, match="unencrypted"):
            sso_ldap.directory_address(f"ldap://{dns.host}")
        assert dns.lookups == 0
        assert sso_ldap.directory_address(f"ldap://{dns.host}", start_tls=True).secure is False

    def test_a_stored_provider_without_encryption_is_not_dialled(
        self, dialled: list[Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A row saved before the rule, or written past the API: refused when used."""
        dns = _Rebinding(monkeypatch)
        config = {**_CONFIG, "server_url": f"ldap://{dns.host}"}

        for attempt in (
            lambda: sso_ldap.locate(config, _BIND_PASSWORD, "ada"),
            lambda: sso_ldap.probe(config, _BIND_PASSWORD),
            lambda: sso_ldap.lookup_subjects(config, _BIND_PASSWORD, ["ada"]),
        ):
            with pytest.raises(SSOError, match="unencrypted"):
                attempt()
        assert dialled == [] and dns.lookups == 0

    @pytest.fixture()
    def dialled(self, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
        """Every connection the module opens, with the server it was opened to."""
        ldap3 = pytest.importorskip("ldap3")
        opened: list[Any] = []

        class Connection:
            def __init__(self, server: Any, **kwargs: Any) -> None:
                self.server = server
                self.user = kwargs.get("user")
                self.response: list[dict[str, Any]] = []
                opened.append(self)

            def open(self) -> None: ...

            def start_tls(self) -> None: ...

            def bind(self) -> None: ...

            def unbind(self) -> None: ...

            def search(self, **kwargs: Any) -> None:
                self.response = [
                    {
                        "type": "searchResEntry",
                        "dn": "uid=ada,ou=people,dc=acme,dc=test",
                        "attributes": {"uid": ["ada"], "mail": ["ada@example.test"], "cn": ["Ada"]},
                    }
                ]

        monkeypatch.setattr(ldap3, "Connection", Connection)
        return opened

    @pytest.mark.parametrize("operation", ["sign-in", "test", "sync"])
    def test_every_connection_of_an_operation_goes_to_the_checked_address(
        self, dialled: list[Any], monkeypatch: pytest.MonkeyPatch, operation: str
    ) -> None:
        dns = _Rebinding(monkeypatch)
        config = {**_CONFIG, "server_url": f"ldaps://{dns.host}"}

        if operation == "sign-in":
            identity = sso_ldap.authenticate(config, _BIND_PASSWORD, "ada", "ada-password")
            assert identity is not None and identity.subject == "ada"
            # The service account, then the person: two connections.
            assert [c.user for c in dialled] == [
                _CONFIG["bind_dn"],
                "uid=ada,ou=people,dc=acme,dc=test",
            ]
        elif operation == "test":
            assert sso_ldap.probe(config, _BIND_PASSWORD) == 1
        else:
            assert sso_ldap.lookup_subjects(config, _BIND_PASSWORD, ["ada"])["ada"] is not None

        assert dns.lookups == 1
        assert dialled and {c.server.host for c in dialled} == {dns.public}

    @pytest.mark.parametrize(
        "extra", [{"server_url": "ldaps://rebind.example.test"}, {"start_tls": "true"}]
    )
    def test_the_certificate_is_checked_against_the_configured_name(
        self, dialled: list[Any], monkeypatch: pytest.MonkeyPatch, extra: dict[str, str]
    ) -> None:
        import ssl

        dns = _Rebinding(monkeypatch)
        config = {**_CONFIG, "server_url": f"ldap://{dns.host}", **extra}

        sso_ldap.probe(config, _BIND_PASSWORD)

        (connection,) = dialled
        tls = connection.server.tls
        assert connection.server.host == dns.public
        assert tls.validate == ssl.CERT_REQUIRED
        assert tls.valid_names == [dns.host] and tls.sni == dns.host


class TestWhatAnEntrySaysIsHeldToWhatIsStored:
    @staticmethod
    def _entry(**attributes: Any) -> dict[str, Any]:
        return {
            "dn": "uid=ada,ou=people,dc=acme,dc=test",
            "attributes": {"uid": ["ada"], "mail": ["ada@example.test"], "cn": ["Ada"], **attributes},
        }

    def test_a_subject_too_long_to_store_is_not_cut_short(self) -> None:
        with pytest.raises(SSOError, match="too long"):
            sso_ldap._identity({}, self._entry(uid=["u" * 256]))

    def test_an_attribute_that_is_not_an_address_counts_as_none(self) -> None:
        identity = sso_ldap._identity({}, self._entry(mail=["Ada Lovelace <ada>"]))

        assert identity.email is None and identity.email_verified is False

    def test_an_address_is_normalised(self) -> None:
        identity = sso_ldap._identity({}, self._entry(mail=[b"Ada@Example.Test"]))

        assert identity.email == "ada@example.test" and identity.email_verified is True

    async def test_a_directory_name_that_reads_as_the_instances_own(self, stage: Stage) -> None:
        stage.directory.add("admin", "admin-password")

        body = (await stage.sign_in("admin", "admin-password")).json()

        assert body["user"]["username"] == "ldap_user"


class TestADeploymentWithoutTheLdapClient:
    """``ldap3`` is not installed: a clear 503, not an import error."""

    @pytest.fixture(autouse=True)
    def _not_installed(self, stage: Stage, monkeypatch: pytest.MonkeyPatch) -> None:
        # After the stage: its stand-in directory says the client is there.
        monkeypatch.setattr(sso_ldap, "available", lambda: False)

    async def test_sign_in_test_and_sync_say_so(self, stage: Stage) -> None:
        answers = [
            await stage.sign_in("ada", "ada-password", expect=503),
            await stage.world.call(
                "POST", f"{_IDP}/{stage.provider.id}/test", by=stage.root, expect=503
            ),
            await stage.world.call(
                "POST", f"{_IDP}/{stage.provider.id}/sync", by=stage.root, expect=503
            ),
        ]

        assert {a.json()["error_code"] for a in answers} == {"sso_ldap_unavailable"}
        # Nor does it use up the client address's attempts.
        for _ in range(30):
            await stage.sign_in("ada", "ada-password", expect=503)
        assert stage.directory.looked_up == [] and stage.directory.internal_ok == []
        # Not a failed attempt of anyone's.
        assert await stage.world.logins() == []

    async def test_the_sign_in_page_does_not_offer_the_directory(self, stage: Stage) -> None:
        offered = (await stage.world.call("GET", f"{_SSO}/providers")).json()["providers"]
        assert offered == []

    async def test_the_provider_can_still_be_seen_and_edited(self, stage: Stage) -> None:
        listed = (await stage.world.call("GET", _IDP, by=stage.root)).json()["data"]
        assert [p["id"] for p in listed] == [stage.provider.id]
        await stage.world.call(
            "PATCH", f"{_IDP}/{stage.provider.id}", by=stage.root, json={"is_active": False}
        )


class TestWithTheLdapClient:
    async def test_the_sign_in_page_offers_the_directory(self, stage: Stage) -> None:
        offered = (await stage.world.call("GET", f"{_SSO}/providers")).json()["providers"]
        assert [p["type"] for p in offered] == ["ldap"]
