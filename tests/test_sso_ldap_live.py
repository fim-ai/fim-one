"""LDAP sign-in and sync against a real OpenLDAP. Skipped unless one is named.

    docker run -d --name ldap -p 127.0.0.1:55465:389 -e LDAP_ORGANISATION=Acme \\
        -e LDAP_DOMAIN=acme.test -e LDAP_ADMIN_PASSWORD=adminpw osixia/openldap:1.5.0
    FIM_TEST_LDAP_URL=ldap://127.0.0.1:55465 pytest tests/test_sso_ldap_live.py

``FIM_TEST_LDAP_BASE`` (default ``dc=acme,dc=test``), ``FIM_TEST_LDAP_BIND_DN``
(default ``cn=admin,<base>``) and ``FIM_TEST_LDAP_PASSWORD`` (default
``adminpw``) name an account that may add and delete entries under the base.
Each test works in an organizational unit of its own and removes it.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import pytest
from sqlalchemy import select

from fim_one.db.models import User
from fim_one.db.models.identity import IdentityProvider
from fim_one.web import sso_ldap
from fim_one.web.sso import SSOError
from tests.audit.harness import World, world  # noqa: F401

_URL = os.environ.get("FIM_TEST_LDAP_URL", "")
_BASE = os.environ.get("FIM_TEST_LDAP_BASE", "dc=acme,dc=test")
_BIND_DN = os.environ.get("FIM_TEST_LDAP_BIND_DN", f"cn=admin,{_BASE}")
_BIND_PASSWORD = os.environ.get("FIM_TEST_LDAP_PASSWORD", "adminpw")

pytestmark = [
    pytest.mark.skipif(not _URL, reason="FIM_TEST_LDAP_URL not set"),
    pytest.mark.timeout(120),
]


@dataclass
class Unit:
    """An organizational unit with two people in it."""

    dn: str
    config: dict[str, Any]
    connection: Any

    def remove(self, uid: str) -> None:
        self.connection.delete(f"uid={uid},{self.dn}")

    def clean_up(self) -> None:
        from ldap3.core.exceptions import LDAPNoSuchObjectResult

        for dn in (f"uid=ada,{self.dn}", f"uid=bob,{self.dn}", self.dn):
            try:
                self.connection.delete(dn)
            except LDAPNoSuchObjectResult:
                pass
        self.connection.unbind()


@pytest.fixture()
def unit(monkeypatch: pytest.MonkeyPatch) -> Iterator[Unit]:
    ldap3 = pytest.importorskip("ldap3")
    host = urlparse(_URL)
    monkeypatch.setenv("SSO_INTERNAL_HOSTS", f"{host.hostname}:{host.port or 389}")
    connection = ldap3.Connection(
        ldap3.Server(host.hostname, port=host.port or 389, get_info=ldap3.NONE),
        user=_BIND_DN,
        password=_BIND_PASSWORD,
        auto_bind=True,
        raise_exceptions=True,
    )
    dn = f"ou=people-{uuid.uuid4().hex[:8]},{_BASE}"
    connection.add(dn, ["organizationalUnit"])
    for uid, name, password in (
        ("ada", "Ada Lovelace", "ada-password"),
        ("bob", "Bob (Ops)", "bob-password"),
    ):
        connection.add(
            f"uid={uid},{dn}",
            ["inetOrgPerson"],
            {
                "cn": name,
                "sn": name.split()[-1],
                "mail": f"{uid}@example.test",
                "userPassword": password,
            },
        )
    config = {"server_url": _URL, "bind_dn": _BIND_DN, "user_base_dn": dn}
    created = Unit(dn, config, connection)
    try:
        yield created
    finally:
        created.clean_up()


class TestDirectory:
    def test_the_right_password_is_who_the_directory_says(self, unit: Unit) -> None:
        identity = sso_ldap.authenticate(unit.config, _BIND_PASSWORD, "ada", "ada-password", internal_ok=True)

        assert identity is not None
        assert (identity.subject, identity.username, identity.email, identity.display_name) == (
            "ada",
            "ada",
            "ada@example.test",
            "Ada Lovelace",
        )

    @pytest.mark.parametrize(
        ("username", "password"),
        [
            ("ada", "wrong"),
            ("nobody", "ada-password"),
            # An empty password would be an anonymous bind, which succeeds.
            ("ada", ""),
            # Filter characters in the name match nobody instead of everybody.
            ("*", "ada-password"),
            ("ada)(uid=*", "ada-password"),
            ("a*", "ada-password"),
        ],
    )
    def test_anything_else_is_nobody(self, unit: Unit, username: str, password: str) -> None:
        assert sso_ldap.authenticate(unit.config, _BIND_PASSWORD, username, password, internal_ok=True) is None

    def test_a_filter_matching_several_entries_signs_nobody_in(self, unit: Unit) -> None:
        config = {**unit.config, "user_filter": "(|(uid={username})(objectClass=inetOrgPerson))"}
        assert sso_ldap.authenticate(config, _BIND_PASSWORD, "ada", "ada-password", internal_ok=True) is None

    def test_the_active_filter_keeps_people_out(self, unit: Unit) -> None:
        config = {**unit.config, "active_filter": "(!(cn=Bob*))"}
        assert sso_ldap.authenticate(config, _BIND_PASSWORD, "bob", "bob-password", internal_ok=True) is None
        assert sso_ldap.authenticate(config, _BIND_PASSWORD, "ada", "ada-password", internal_ok=True) is not None

    def test_a_wrong_service_password_is_an_error_not_a_refusal(self, unit: Unit) -> None:
        with pytest.raises(SSOError):
            sso_ldap.authenticate(unit.config, "not-the-password", "ada", "ada-password", internal_ok=True)
        with pytest.raises(SSOError):
            sso_ldap.probe(unit.config, "not-the-password", internal_ok=True)

    @pytest.mark.parametrize("password", ["\x01", "\x00", "a\x7fb"])
    def test_a_password_the_client_will_not_send_is_a_wrong_password(
        self, unit: Unit, password: str
    ) -> None:
        """Binding fails before anything is sent. For a name that exists that
        must read exactly like a name that does not."""
        assert sso_ldap.authenticate(unit.config, _BIND_PASSWORD, "ada", password, internal_ok=True) is None
        assert sso_ldap.authenticate(unit.config, _BIND_PASSWORD, "nobody", password, internal_ok=True) is None

    def test_locate_then_verify(self, unit: Unit) -> None:
        located = sso_ldap.locate(unit.config, _BIND_PASSWORD, "ada", internal_ok=True)
        assert located is not None and located.dn == f"uid=ada,{unit.dn}"
        assert sso_ldap.verify(unit.config, located, "ada-password") is True
        assert sso_ldap.verify(unit.config, located, "nope") is False
        assert sso_ldap.verify(unit.config, located, "") is False
        assert sso_ldap.locate(unit.config, _BIND_PASSWORD, "nobody", internal_ok=True) is None

    def test_the_decoy_bind_reaches_the_directory_and_is_refused(
        self, unit: Unit, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        answers: list[Any] = []
        real = sso_ldap._connect

        def connect(server: Any, config: dict[str, Any], user: str, password: str) -> Any:
            answers.append((user, real(server, config, user, password)))
            return answers[-1][1]

        monkeypatch.setattr(sso_ldap, "_connect", connect)
        sso_ldap.decoy_bind(unit.config, "some-password", internal_ok=True)

        assert answers == [(f"{sso_ldap.DECOY_RDN},{unit.dn}", None)]

    def test_an_unreachable_directory_is_an_error(
        self, unit: Unit, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SSO_INTERNAL_HOSTS", "127.0.0.1:1")
        config = {**unit.config, "server_url": "ldap://127.0.0.1:1"}
        with pytest.raises(SSOError):
            sso_ldap.authenticate(config, _BIND_PASSWORD, "ada", "ada-password", internal_ok=True)

    def test_the_operators_list_does_not_count_for_an_organizations_provider(
        self, unit: Unit
    ) -> None:
        """The host is on the list; a call made without ``internal_ok`` is refused."""
        for attempt in (
            lambda: sso_ldap.authenticate(unit.config, _BIND_PASSWORD, "ada", "ada-password"),
            lambda: sso_ldap.probe(unit.config, _BIND_PASSWORD),
            lambda: sso_ldap.lookup_subjects(unit.config, _BIND_PASSWORD, ["ada"]),
        ):
            with pytest.raises(SSOError, match="address refused"):
                attempt()

    def test_an_internal_address_that_was_not_named_is_never_dialled(
        self, unit: Unit, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("SSO_INTERNAL_HOSTS")
        with pytest.raises(SSOError, match="address refused"):
            sso_ldap.authenticate(unit.config, _BIND_PASSWORD, "ada", "ada-password", internal_ok=True)

    def test_probe_and_lookup(self, unit: Unit) -> None:
        assert sso_ldap.probe(unit.config, _BIND_PASSWORD, internal_ok=True) == 2

        unit.remove("ada")
        found = sso_ldap.lookup_subjects(
            unit.config, _BIND_PASSWORD, ["ada", "bob", "x)(uid=*"], internal_ok=True
        )

        assert found["ada"] is None and found["x)(uid=*"] is None
        assert found["bob"] is not None and found["bob"].display_name == "Bob (Ops)"

    def test_an_empty_base_is_not_read_as_everyone_gone(self, unit: Unit) -> None:
        unit.remove("ada")
        unit.remove("bob")
        with pytest.raises(SSOError, match="no user entry"):
            sso_ldap.lookup_subjects(unit.config, _BIND_PASSWORD, ["ada"], internal_ok=True)


class TestThroughTheApi:
    async def test_sign_in_then_removed_from_the_directory_then_synced(
        self, world: World, unit: Unit
    ) -> None:
        root = await world.user("root", admin=True)
        provider = IdentityProvider(
            name="OpenLDAP",
            provider_type="ldap",
            config=unit.config,
            secret=_BIND_PASSWORD,
            allow_signup=True,
        )
        await world.add(provider)

        tested = (
            await world.call("POST", f"/api/identity-providers/{provider.id}/test", by=root)
        ).json()["data"]
        assert tested == {"ok": True, "entries": 2}

        await world.call(
            "POST",
            f"/api/auth/sso/{provider.id}/ldap",
            json={"username": "ada", "password": "nope"},
            expect=401,
        )
        # Existing or not, a password that cannot be sent is one answer.
        answers = [
            await world.call(
                "POST",
                f"/api/auth/sso/{provider.id}/ldap",
                json={"username": name, "password": "\x01"},
                expect=401,
            )
            for name in ("ada", "nobody")
        ]
        assert answers[0].text == answers[1].text
        tokens = (
            await world.call(
                "POST",
                f"/api/auth/sso/{provider.id}/ldap",
                json={"username": "ada", "password": "ada-password"},
            )
        ).json()
        bearer = {"Authorization": f"Bearer {tokens['access_token']}"}
        await world.call("GET", "/api/auth/me", headers=bearer)

        unit.remove("ada")
        result = (
            await world.call("POST", f"/api/identity-providers/{provider.id}/sync", by=root)
        ).json()["data"]

        assert result == {"checked": 1, "missing": 1, "disabled": 1}
        await world.call("GET", "/api/auth/me", headers=bearer, expect=(401, 403))
        async with world.factory() as db:
            ada = (await db.execute(select(User).where(User.username == "ada"))).scalar_one()
        assert ada.is_active is False
