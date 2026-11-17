"""Directory sync against a real OpenLDAP. Skipped unless one is named.

    docker run -d --name ldap -p 127.0.0.1:55465:389 -e LDAP_ORGANISATION=Acme \\
        -e LDAP_DOMAIN=acme.test -e LDAP_ADMIN_PASSWORD=adminpw osixia/openldap:1.5.0
    FIM_TEST_LDAP_URL=ldap://127.0.0.1:55465 pytest tests/test_directory_sync_live.py

The same variables as ``test_sso_ldap_live.py`` name the base and an
account that may add and delete entries. Each test builds its own subtree
(people in departments, two groups), syncs it into an organization through
the API, changes it upstream and syncs again, and removes the subtree.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import patch
from urllib.parse import urlparse

import pytest
from sqlalchemy import select

from fim_one.db.models.identity import ExternalIdentity, IdentityProvider
from fim_one.db.models.organization import OrgMembership, OrgUnit, OrgUnitMember
from fim_one.web import sso_ldap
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
class Tree:
    root: str
    config: dict[str, Any]
    connection: Any
    made: list[str] = field(default_factory=list)

    def add(self, dn: str, classes: list[str], attributes: dict[str, Any] | None = None) -> None:
        self.connection.add(dn, classes, attributes or {})
        self.made.append(dn)

    def clean_up(self) -> None:
        import ldap3

        # Deepest first, whatever was renamed or moved meanwhile.
        self.connection.search(self.root, "(objectClass=*)", ldap3.SUBTREE, attributes=[])
        dns = [e["dn"] for e in self.connection.response if e.get("type") == "searchResEntry"]
        for dn in sorted(dns, key=lambda d: d.count(","), reverse=True):
            self.connection.delete(dn)
        self.connection.unbind()


@pytest.fixture()
def tree(monkeypatch: pytest.MonkeyPatch) -> Iterator[Tree]:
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
    root = f"ou=t-{uuid.uuid4().hex[:8]},{_BASE}"
    made = Tree(
        root,
        {
            "server_url": _URL,
            "bind_dn": _BIND_DN,
            "user_base_dn": root,
            "department_base_dn": f"ou=departments,{root}",
            "group_base_dn": f"ou=groups,{root}",
        },
        connection,
    )
    made.add(root, ["organizationalUnit"])
    deps = f"ou=departments,{root}"
    made.add(deps, ["organizationalUnit"])
    made.add(f"ou=Engineering,{deps}", ["organizationalUnit"])
    made.add(f"ou=Backend,ou=Engineering,{deps}", ["organizationalUnit"])
    made.add(f"ou=Sales,{deps}", ["organizationalUnit"])
    for uid, where in (
        ("ada", f"ou=Backend,ou=Engineering,{deps}"),
        ("bob", f"ou=Sales,{deps}"),
    ):
        made.add(
            f"uid={uid},{where}",
            ["inetOrgPerson"],
            {"cn": uid.title(), "sn": uid, "mail": f"{uid}@example.test", "userPassword": "x"},
        )
    groups = f"ou=groups,{root}"
    made.add(groups, ["organizationalUnit"])
    made.add(
        f"cn=Reviewers,{groups}",
        ["groupOfNames"],
        {"member": [f"uid=ada,ou=Backend,ou=Engineering,{deps}"]},
    )
    made.add(
        f"cn=Oncall,{groups}",
        ["groupOfUniqueNames"],
        {"uniqueMember": [f"uid=bob,ou=Sales,{deps}"]},
    )
    try:
        yield made
    finally:
        made.clean_up()


class TestReading:
    def test_the_tree_people_and_groups(self, tree: Tree) -> None:
        snapshot = sso_ldap.fetch_directory(tree.config, _BIND_PASSWORD, internal_ok=True)
        assert snapshot.departments is not None and snapshot.groups is not None
        names = {n.external_id: n for n in snapshot.departments}
        by_name = {n.name: n for n in snapshot.departments}
        assert set(by_name) == {"Engineering", "Backend", "Sales"}
        # entryUUID, and each unit under the one above it.
        assert all(len(i) == 36 for i in names)
        assert by_name["Backend"].parent_external_id == by_name["Engineering"].external_id
        assert by_name["Engineering"].parent_external_id is None
        assert snapshot.people == {
            "ada": by_name["Backend"].external_id,
            "bob": by_name["Sales"].external_id,
        }
        groups = {g.name: g.external_id for g in snapshot.groups}
        assert snapshot.group_members == {groups["Reviewers"]: {"ada"}, groups["Oncall"]: {"bob"}}


class TestSyncThroughTheApi:
    async def test_sync_follows_a_rename_a_move_and_a_removal(
        self, world: World, tree: Tree
    ) -> None:
        owner = await world.user("owner")
        ada, bob = await world.user("ada"), await world.user("bob")
        acme = await world.org("Acme", owner)
        await world.add(
            *(OrgMembership(org_id=acme.id, user_id=u.id, role="member") for u in (ada, bob))
        )
        provider = IdentityProvider(
            org_id=None, name="Live LDAP", provider_type="ldap", config=tree.config,
            secret=_BIND_PASSWORD,
        )
        await world.add(provider)
        await world.add(
            ExternalIdentity(user_id=ada.id, provider_id=provider.id, subject="ada", source="sync"),
            ExternalIdentity(user_id=bob.id, provider_id=provider.id, subject="bob", source="sync"),
        )
        root = await world.user("root", admin=True)

        async def sync() -> dict[str, int]:
            resp = await world.call(
                "POST",
                f"/api/orgs/{acme.id}/directory-sync",
                by=root,
                json={"provider_id": provider.id},
            )
            return dict(resp.json()["data"])

        async def state() -> tuple[dict[str, OrgUnit], dict[str, str | None], dict[str, set[str]]]:
            async with world.factory() as db:
                units = {
                    u.name: u
                    for u in (
                        await db.execute(select(OrgUnit).where(OrgUnit.org_id == acme.id))
                    ).scalars()
                }
                placed = {
                    m.user_id: m.unit_id
                    for m in (
                        await db.execute(
                            select(OrgMembership).where(OrgMembership.org_id == acme.id)
                        )
                    ).scalars()
                }
                listed: dict[str, set[str]] = {}
                for row in (await db.execute(select(OrgUnitMember))).scalars():
                    listed.setdefault(row.unit_id, set()).add(row.user_id)
            return units, placed, listed

        with patch.object(sso_ldap, "available", lambda: True):
            first = await sync()
            assert first["created"] == 5 and first["placed"] == 2 and first["added"] == 2
            units, placed, listed = await state()
            assert units["Backend"].path == f"/{units['Engineering'].id}/{units['Backend'].id}/"
            assert placed[ada.id] == units["Backend"].id and placed[bob.id] == units["Sales"].id
            assert listed[units["Reviewers"].id] == {ada.id}
            backend_id = units["Backend"].id

            # Upstream: Backend renamed to Platform and moved under Sales; Bob
            # joins Reviewers; Oncall is deleted.
            deps = f"ou=departments,{tree.root}"
            conn = tree.connection
            conn.modify_dn(f"ou=Backend,ou=Engineering,{deps}", "ou=Platform", new_superior=f"ou=Sales,{deps}")
            import ldap3

            conn.modify(
                f"cn=Reviewers,ou=groups,{tree.root}",
                {"member": [(ldap3.MODIFY_ADD, [f"uid=bob,ou=Sales,{deps}"])]},
            )
            conn.delete(f"cn=Oncall,ou=groups,{tree.root}")

            second = await sync()
            assert second["renamed"] == 1 and second["moved"] == 1 and second["deactivated"] == 1
            units, placed, listed = await state()
            platform = units["Platform"]
            assert platform.id == backend_id
            assert platform.path == f"/{units['Sales'].id}/{platform.id}/"
            assert placed[ada.id] == platform.id
            assert listed[units["Reviewers"].id] == {ada.id, bob.id}
            assert units["Oncall"].is_active is False


class TestIdsThatAreNotUnique:
    def test_an_attribute_two_units_share_stops_the_read(self, tree: Tree) -> None:
        from fim_one.web.sso import SSOError

        deps = f"ou=departments,{tree.root}"
        # A second unit named like one elsewhere: Team under Engineering and under Sales.
        tree.add(f"ou=Team,ou=Engineering,{deps}", ["organizationalUnit"])
        tree.add(f"ou=Team,ou=Sales,{deps}", ["organizationalUnit"])
        with pytest.raises(SSOError) as refused:
            sso_ldap.fetch_directory(
                {**tree.config, "external_id_attr": "ou"}, _BIND_PASSWORD, internal_ok=True
            )
        assert "'ou'" in refused.value.detail and _BIND_PASSWORD not in refused.value.detail
        # With entryUUID they are two units; an attribute no entry has falls
        # back to DNs, which are unique, and says how many.
        assert sso_ldap.fetch_directory(tree.config, _BIND_PASSWORD, internal_ok=True).dn_ids == 0
        by_dn = sso_ldap.fetch_directory(
            {**tree.config, "external_id_attr": "noSuchAttr"}, _BIND_PASSWORD, internal_ok=True
        )
        assert by_dn.dn_ids == len(by_dn.departments or []) + len(by_dn.groups or [])


class TestSubjectsThatAreNotUnique:
    def test_two_people_with_one_subject_stop_the_read(self, tree: Tree) -> None:
        from fim_one.web.sso import SSOError

        deps = f"ou=departments,{tree.root}"
        # A second "ada", in Sales: she would get the first one's groups.
        tree.add(
            f"uid=ada,ou=Sales,{deps}",
            ["inetOrgPerson"],
            {"cn": "Other Ada", "sn": "ada", "userPassword": "x"},
        )
        with pytest.raises(SSOError) as refused:
            sso_ldap.fetch_directory(tree.config, _BIND_PASSWORD, internal_ok=True)
        assert isinstance(refused.value, sso_ldap.DirectoryNotUnique)
        assert "'uid'" in refused.value.detail and _BIND_PASSWORD not in refused.value.detail

    async def test_the_sync_answers_502_and_changes_nothing(
        self, world: World, tree: Tree
    ) -> None:
        deps = f"ou=departments,{tree.root}"
        tree.add(f"uid=ada,ou=Sales,{deps}", ["inetOrgPerson"], {"cn": "A2", "sn": "a"})
        owner = await world.user("owner")
        acme = await world.org("Acme", owner)
        provider = IdentityProvider(
            org_id=None, name="Live LDAP", provider_type="ldap", config=tree.config,
            secret=_BIND_PASSWORD,
        )
        await world.add(provider)
        root = await world.user("root", admin=True)
        with patch.object(sso_ldap, "available", lambda: True):
            resp = await world.call(
                "POST",
                f"/api/orgs/{acme.id}/directory-sync",
                by=root,
                json={"provider_id": provider.id},
                expect=502,
            )
        assert resp.json()["error_code"] == "directory_ids_not_unique"
        async with world.factory() as db:
            assert (await db.execute(select(OrgUnit).where(OrgUnit.org_id == acme.id))).first() is None
