"""User groups, workspaces and directory sync on the organization tree.

Run against the real application on SQLite, and on PostgreSQL when
``FIM_TEST_PG_URL`` is set. What is covered:

- a resource or a model limited to a group or a workspace reaches exactly
  the members it lists, not the department above a workspace, and nobody
  once they leave the organization;
- only a department places members; only a department holds sub-units;
- the new permission points gate each kind, and listing someone who holds
  more than the actor is refused;
- an LDAP sync brings departments and groups in, follows renames, moves and
  membership changes upstream, leaves local placements and local members
  alone, and never opens a limited resource: a node gone upstream is
  switched off, keeps its grants and reaches nobody;
- an OIDC sign-in lists the person in the groups its claim names;
- deleting the user or the organization leaves no listing behind.

The directory is stood in for here; ``test_directory_sync_live.py`` reads a
real OpenLDAP.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import func, select

from fim_one.core import org_permissions as perms
from fim_one.db.models import User
from fim_one.db.models.agent import Agent
from fim_one.db.models.identity import ExternalIdentity, IdentityProvider
from fim_one.db.models.model_config import ModelConfig
from fim_one.db.models.organization import (
    Organization,
    OrgMembership,
    OrgRole,
    OrgUnit,
    OrgUnitGrant,
    OrgUnitMember,
)
from fim_one.db.models.resource_subscription import ResourceSubscription
from fim_one.web import sso_ldap
from fim_one.web.sso import SSOError
from fim_one.web.sso_ldap import DirectoryNode, DirectorySnapshot
from tests.audit.harness import World, backends, world  # noqa: F401


@pytest.fixture(params=backends())
def audit_backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


def _id() -> str:
    return str(uuid.uuid4())


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _unit(
    world: World,
    org: Organization,
    by: User,
    name: str,
    kind: str = "department",
    parent: str | None = None,
    expect: int | tuple[int, ...] = (200, 201),
) -> str:
    body: dict[str, Any] = {"name": name, "unit_type": kind}
    if parent:
        body["parent_id"] = parent
    resp = await world.call("POST", f"/api/orgs/{org.id}/units", by=by, json=body, expect=expect)
    return str(resp.json().get("data", {}).get("id", "")) if resp.status_code == 200 else ""


async def _list(
    world: World, org: Organization, by: User, unit: str, member: User, expect: int = 200
) -> None:
    await world.call(
        "PUT", f"/api/orgs/{org.id}/units/{unit}/members/{member.id}", by=by, expect=expect
    )


async def _unlist(
    world: World, org: Organization, by: User, unit: str, member: User, expect: int = 200
) -> None:
    await world.call(
        "DELETE", f"/api/orgs/{org.id}/units/{unit}/members/{member.id}", by=by, expect=expect
    )


async def _place(world: World, org: Organization, by: User, member: User, unit: str | None) -> None:
    await world.call(
        "PUT", f"/api/orgs/{org.id}/members/{member.id}/unit", by=by, json={"unit_id": unit}
    )


async def _members(world: World, org: Organization, *users: User) -> None:
    await world.add(*(OrgMembership(org_id=org.id, user_id=u.id, role="member") for u in users))


async def _shared_agent(world: World, owner: User, org: Organization, *subscribers: User) -> Agent:
    agent = Agent(
        id=_id(),
        user_id=owner.id,
        name="Helper",
        visibility="org",
        org_id=org.id,
        status="published",
        is_active=True,
    )
    await world.add(agent)
    await world.add(
        *(
            ResourceSubscription(
                user_id=s.id, resource_type="agent", resource_id=agent.id, org_id=org.id
            )
            for s in subscribers
        )
    )
    return agent


async def _limit(world: World, org: Organization, by: User, agent: Agent, units: list[str]) -> None:
    await world.call(
        "PUT", f"/api/orgs/{org.id}/scopes/agent/{agent.id}", by=by, json={"unit_ids": units}
    )


async def _sees(world: World, user: User, agent: Agent) -> bool:
    resp = await world.call("GET", "/api/agents", by=user, params={"size": 100})
    return agent.id in {item["id"] for item in resp.json()["items"]}


async def _units(world: World, org: Organization) -> list[OrgUnit]:
    async with world.factory() as db:
        rows = await db.execute(select(OrgUnit).where(OrgUnit.org_id == org.id))
        return list(rows.scalars().all())


async def _listed(world: World, unit_id: str) -> dict[str, str]:
    async with world.factory() as db:
        rows = await db.execute(select(OrgUnitMember).where(OrgUnitMember.unit_id == unit_id))
        return {r.user_id: r.source for r in rows.scalars().all()}


# ---------------------------------------------------------------------------
# Groups
# ---------------------------------------------------------------------------


class TestGroups:
    async def test_a_group_limit_reaches_its_listed_members_only(self, world: World) -> None:
        alice, ann, bob, cat = (
            await world.user("alice"),
            await world.user("ann"),
            await world.user("bob"),
            await world.user("cat"),
        )
        acme = await world.org("Acme", alice)
        await _members(world, acme, ann, bob, cat)
        eng = await _unit(world, acme, alice, "Eng")
        await _place(world, acme, alice, cat, eng)
        reviewers = await _unit(world, acme, alice, "Reviewers", "group")
        oncall = await _unit(world, acme, alice, "On call", "group")
        created = await world.events("org.unit_create")
        assert next(r for r in created if r.target_id == reviewers).changes == {
            "type": {"from": None, "to": "group"}
        }
        # One person in two groups.
        await _list(world, acme, alice, reviewers, ann)
        await _list(world, acme, alice, oncall, ann)
        await _list(world, acme, alice, oncall, bob)
        rows = await world.events("org.unit_member_add")
        assert len(rows) == 3
        first = next(r for r in rows if r.target_id == ann.id and r.changes == {
            "group": {"from": None, "to": "Reviewers"}
        })
        assert first.actor_id == alice.id and first.org_id == acme.id
        # Listing again changes nothing and records nothing.
        await _list(world, acme, alice, reviewers, ann)
        assert len(await world.events("org.unit_member_add")) == 3

        agent = await _shared_agent(world, alice, acme, ann, bob, cat)
        await _limit(world, acme, alice, agent, [reviewers])
        assert await _sees(world, ann, agent)
        assert not await _sees(world, bob, agent)
        assert not await _sees(world, cat, agent)
        # A group and a department together: either reaches.
        await _limit(world, acme, alice, agent, [reviewers, eng])
        assert await _sees(world, cat, agent) and not await _sees(world, bob, agent)

        listing = (
            await world.call("GET", f"/api/orgs/{acme.id}/units/{oncall}/members", by=bob)
        ).json()["data"]
        assert {m["user_id"] for m in listing} == {ann.id, bob.id}
        assert {m["source"] for m in listing} == {"local"}

        await _unlist(world, acme, alice, reviewers, ann)
        await world.one(
            "org.unit_member_remove",
            actor=alice,
            org=acme,
            target=("user", ann.id),
            changes={"group": {"from": "Reviewers", "to": None}},
        )
        assert not await _sees(world, ann, agent)
        await _unlist(world, acme, alice, reviewers, ann, expect=404)

        units = (
            await world.call(
                "GET", f"/api/orgs/{acme.id}/units", by=bob, params={"unit_type": "group"}
            )
        ).json()["data"]
        assert {(u["name"], u["member_count"]) for u in units} == {("Reviewers", 0), ("On call", 2)}

    async def test_a_group_has_no_parent_and_places_nobody(self, world: World) -> None:
        alice, bob = await world.user("alice"), await world.user("bob")
        acme = await world.org("Acme", alice, member=bob)
        eng = await _unit(world, acme, alice, "Eng")
        group = await _unit(world, acme, alice, "G", "group")
        await _unit(world, acme, alice, "G2", "group", parent=eng, expect=400)
        await _unit(world, acme, alice, "Sub", parent=group, expect=400)
        await world.call(
            "POST",
            f"/api/orgs/{acme.id}/units/{eng}/move",
            by=alice,
            json={"parent_id": group},
            expect=400,
        )
        await world.call(
            "PUT",
            f"/api/orgs/{acme.id}/members/{bob.id}/unit",
            by=alice,
            json={"unit_id": group},
            expect=400,
        )
        carol = await world.user("carol")
        await world.call(
            "POST",
            f"/api/orgs/{acme.id}/members",
            by=alice,
            json={"username": "carol", "unit_id": group},
            expect=400,
        )
        # A department lists nobody: members are placed in it.
        await _list(world, acme, alice, eng, bob, expect=400)
        await world.call("GET", f"/api/orgs/{acme.id}/units/{eng}/members", by=bob, expect=400)
        assert carol.id

    async def test_deleting_a_group_that_limits_something_is_refused(self, world: World) -> None:
        alice, bob = await world.user("alice"), await world.user("bob")
        acme = await world.org("Acme", alice, member=bob)
        group = await _unit(world, acme, alice, "G", "group")
        await _list(world, acme, alice, group, bob)
        agent = await _shared_agent(world, alice, acme, bob)
        await _limit(world, acme, alice, agent, [group])
        await world.call("DELETE", f"/api/orgs/{acme.id}/units/{group}", by=alice, expect=409)
        await _limit(world, acme, alice, agent, [])
        await world.call("DELETE", f"/api/orgs/{acme.id}/units/{group}", by=alice)
        assert await _listed(world, group) == {}

    async def test_leaving_the_organization_drops_the_listings(self, world: World) -> None:
        alice, bob = await world.user("alice"), await world.user("bob")
        acme = await world.org("Acme", alice, member=bob)
        group = await _unit(world, acme, alice, "G", "group")
        await _list(world, acme, alice, group, bob)
        agent = await _shared_agent(world, alice, acme, bob)
        await _limit(world, acme, alice, agent, [group])
        await world.call("DELETE", f"/api/orgs/{acme.id}/members/{bob.id}", by=bob)
        assert await _listed(world, group) == {}
        # Back in the organization, not back in the group.
        await world.call("POST", f"/api/orgs/{acme.id}/members", by=alice, json={"username": "bob"})
        await world.add(
            ResourceSubscription(
                user_id=bob.id, resource_type="agent", resource_id=agent.id, org_id=acme.id
            )
        )
        assert not await _sees(world, bob, agent)

    async def test_a_listing_alone_does_not_reach_a_non_member(self, world: World) -> None:
        """A stray row naming someone outside the organization grants nothing."""
        alice, zed = await world.user("alice"), await world.user("zed")
        acme = await world.org("Acme", alice)
        group = await _unit(world, acme, alice, "G", "group")
        await world.add(OrgUnitMember(org_id=acme.id, unit_id=group, user_id=zed.id))
        agent = await _shared_agent(world, alice, acme, zed)
        await _limit(world, acme, alice, agent, [group])
        assert not await _sees(world, zed, agent)

    async def test_a_model_limited_to_a_group(self, world: World) -> None:
        alice, ann, bob = await world.user("alice"), await world.user("ann"), await world.user("bob")
        acme = await world.org("Acme", alice)
        await _members(world, acme, ann, bob)
        group = await _unit(world, acme, alice, "G", "group")
        await _list(world, acme, alice, group, ann)
        model = ModelConfig(id=_id(), name="Big", provider="openai", model_name="big", category="llm")
        await world.add(model)
        async with world.factory() as db:
            row = await db.get(Organization, acme.id)
            assert row is not None
            row.model_limits_enabled = True
            await db.commit()
        await world.call(
            "PUT",
            f"/api/orgs/{acme.id}/model-limits/{model.id}",
            by=alice,
            json={"unit_ids": [group]},
        )

        async def listed(user: User) -> bool:
            data = (await world.call("GET", "/api/models", by=user)).json()["data"]
            return model.id in {m["id"] for m in data}

        assert await listed(ann)
        assert not await listed(bob)


# ---------------------------------------------------------------------------
# Workspaces
# ---------------------------------------------------------------------------


class TestWorkspaces:
    async def test_a_workspace_is_not_inherited_from_its_department(self, world: World) -> None:
        alice, dan, wes = await world.user("alice"), await world.user("dan"), await world.user("wes")
        acme = await world.org("Acme", alice)
        await _members(world, acme, dan, wes)
        eng = await _unit(world, acme, alice, "Eng")
        lab = await _unit(world, acme, alice, "Lab", "workspace", parent=eng)
        await _place(world, acme, alice, dan, eng)
        await _place(world, acme, alice, wes, eng)
        await _list(world, acme, alice, lab, wes)
        agent = await _shared_agent(world, alice, acme, dan, wes)
        await _limit(world, acme, alice, agent, [lab])
        assert await _sees(world, wes, agent)
        # Dan is in the department above the workspace, not in it.
        assert not await _sees(world, dan, agent)
        # And a grant to the department does not reach the workspace's members
        # through the workspace: Wes is reached as a member of Eng.
        await _limit(world, acme, alice, agent, [eng])
        assert await _sees(world, dan, agent) and await _sees(world, wes, agent)

        spaces = (
            await world.call(
                "GET", f"/api/orgs/{acme.id}/units", by=dan, params={"unit_type": "workspace"}
            )
        ).json()["data"]
        assert [(u["name"], u["parent_id"], u["member_count"]) for u in spaces] == [
            ("Lab", eng, 1)
        ]
        departments = (
            await world.call(
                "GET", f"/api/orgs/{acme.id}/units", by=dan, params={"unit_type": "department"}
            )
        ).json()["data"]
        assert [u["name"] for u in departments] == ["Eng"]

    async def test_a_workspace_holds_nothing_and_moves_between_departments(
        self, world: World
    ) -> None:
        alice = await world.user("alice")
        acme = await world.org("Acme", alice)
        eng = await _unit(world, acme, alice, "Eng")
        ops = await _unit(world, acme, alice, "Ops")
        lab = await _unit(world, acme, alice, "Lab", "workspace", parent=eng)
        await _unit(world, acme, alice, "Inner", parent=lab, expect=400)
        await _unit(world, acme, alice, "Inner", "workspace", parent=lab, expect=400)
        await world.call(
            "POST", f"/api/orgs/{acme.id}/units/{ops}/move", by=alice, json={"parent_id": lab},
            expect=400,
        )
        await world.call(
            "POST", f"/api/orgs/{acme.id}/units/{lab}/move", by=alice, json={"parent_id": ops}
        )
        async with world.factory() as db:
            row = await db.get(OrgUnit, lab)
            assert row is not None and row.path == f"/{ops}/{lab}/" and row.depth == 2
        await world.call(
            "POST", f"/api/orgs/{acme.id}/units/{lab}/move", by=alice, json={"parent_id": None}
        )
        # Moving a department carries a workspace under it along.
        await world.call(
            "POST", f"/api/orgs/{acme.id}/units/{lab}/move", by=alice, json={"parent_id": eng}
        )
        await world.call(
            "POST", f"/api/orgs/{acme.id}/units/{eng}/move", by=alice, json={"parent_id": ops}
        )
        async with world.factory() as db:
            row = await db.get(OrgUnit, lab)
            assert row is not None and row.path == f"/{ops}/{eng}/{lab}/" and row.depth == 3
        # A department with a workspace in it is not empty.
        await world.call("DELETE", f"/api/orgs/{acme.id}/units/{eng}", by=alice, expect=409)
        await world.call("DELETE", f"/api/orgs/{acme.id}/units/{lab}", by=alice)
        await world.one("org.unit_delete", actor=alice, org=acme, target=("org_unit", lab))


# ---------------------------------------------------------------------------
# Permission points
# ---------------------------------------------------------------------------


class TestPermissions:
    def test_the_builtin_roles_hold_the_new_points_as_admins(self) -> None:
        for point in (perms.GROUPS_MANAGE, perms.WORKSPACES_MANAGE, perms.DIRECTORY_SYNC_MANAGE):
            assert point in perms.ALL_PERMISSIONS
            assert point in perms.BUILTIN_ROLES["owner"] and point in perms.BUILTIN_ROLES["admin"]
            assert point not in perms.MEMBER_BASELINE

    async def test_each_kind_needs_its_own_point(self, world: World) -> None:
        alice, gina, bob = await world.user("alice"), await world.user("gina"), await world.user("bob")
        acme = await world.org("Acme", alice, member=bob)
        role = OrgRole(id=_id(), org_id=acme.id, name="Groups", permissions=[perms.GROUPS_MANAGE])
        await world.add(role)
        await world.add(OrgMembership(org_id=acme.id, user_id=gina.id, role="member", role_id=role.id))
        eng = await _unit(world, acme, alice, "Eng")
        lab = await _unit(world, acme, alice, "Lab", "workspace")

        group = await _unit(world, acme, gina, "G", "group")
        await _unit(world, acme, gina, "D", expect=403)
        await _unit(world, acme, gina, "W", "workspace", expect=403)
        await world.call(
            "PATCH", f"/api/orgs/{acme.id}/units/{eng}", by=gina, json={"name": "x"}, expect=403
        )
        await world.call("DELETE", f"/api/orgs/{acme.id}/units/{lab}", by=gina, expect=403)
        await _list(world, acme, gina, lab, bob, expect=403)
        await _list(world, acme, gina, group, bob)
        await _list(world, acme, gina, group, gina)
        # A plain member manages nothing.
        await _unit(world, acme, bob, "G2", "group", expect=403)
        await _unlist(world, acme, bob, group, gina, expect=403)
        await world.call(
            "POST",
            f"/api/orgs/{acme.id}/directory-sync",
            by=bob,
            json={"provider_id": _id()},
            expect=(403, 404),
        )

    async def test_listing_someone_who_holds_more_is_refused(self, world: World) -> None:
        alice, gina, adam = await world.user("alice"), await world.user("gina"), await world.user("adam")
        acme = await world.org("Acme", alice, admin=adam)
        role = OrgRole(id=_id(), org_id=acme.id, name="Groups", permissions=[perms.GROUPS_MANAGE])
        await world.add(role)
        await world.add(OrgMembership(org_id=acme.id, user_id=gina.id, role="member", role_id=role.id))
        group = await _unit(world, acme, alice, "G", "group")
        await _list(world, acme, gina, group, adam, expect=403)
        await _list(world, acme, gina, group, alice, expect=403)
        await _list(world, acme, alice, group, adam)
        await _unlist(world, acme, gina, group, adam, expect=403)

    async def test_another_organizations_ids(self, world: World) -> None:
        alice, zed = await world.user("alice"), await world.user("zed")
        acme = await world.org("Acme", alice)
        evil = await world.org("Evil", zed)
        group = await _unit(world, acme, alice, "G", "group")
        await _list(world, evil, zed, group, zed, expect=404)
        await world.call("GET", f"/api/orgs/{evil.id}/units/{group}/members", by=zed, expect=404)
        # Through Acme's own paths, where Zed is no member.
        await world.call("GET", f"/api/orgs/{acme.id}/units/{group}/members", by=zed, expect=403)
        await _list(world, acme, zed, group, zed, expect=403)
        # Alice lists someone outside Acme: not a member.
        await _list(world, acme, alice, group, zed, expect=404)


# ---------------------------------------------------------------------------
# Directory sync (LDAP, the directory stood in for)
# ---------------------------------------------------------------------------


_LDAP = {
    "server_url": "ldaps://ldap.example.test",
    "bind_dn": "cn=svc,dc=acme,dc=test",
    "user_base_dn": "ou=people,dc=acme,dc=test",
    "department_base_dn": "ou=departments,dc=acme,dc=test",
    "group_base_dn": "ou=groups,dc=acme,dc=test",
}


class FakeDirectory:
    def __init__(self) -> None:
        self.snapshot = DirectorySnapshot(departments=[], groups=[])
        self.down = False
        self.calls = 0

    def fetch(
        self, config: dict[str, Any], secret: str | None, *, internal_ok: bool
    ) -> DirectorySnapshot:
        self.calls += 1
        if self.down:
            raise SSOError("sso_provider_error", "directory unreachable")
        return self.snapshot


@pytest.fixture()
def directory() -> Iterator[FakeDirectory]:
    fake = FakeDirectory()
    with (
        patch.object(sso_ldap, "fetch_directory", fake.fetch),
        patch.object(sso_ldap, "available", lambda: True),
    ):
        yield fake


async def _provider(world: World, org: Organization | None, **config: Any) -> IdentityProvider:
    provider = IdentityProvider(
        org_id=org.id if org is not None else None,
        name="Campus LDAP",
        provider_type="ldap",
        config={**_LDAP, **config},
        secret="pw",
    )
    await world.add(provider)
    return provider


async def _link(world: World, provider: IdentityProvider, user: User, subject: str) -> None:
    await world.add(
        ExternalIdentity(user_id=user.id, provider_id=provider.id, subject=subject, source="sync")
    )


async def _sync(
    world: World, org: Organization, by: User, provider: IdentityProvider, expect: int = 200
) -> dict[str, Any]:
    resp = await world.call(
        "POST",
        f"/api/orgs/{org.id}/directory-sync",
        by=by,
        json={"provider_id": provider.id},
        expect=expect,
    )
    return dict(resp.json().get("data") or {}) if expect == 200 else {}


def _by_external(units: list[OrgUnit], external_id: str) -> OrgUnit:
    return next(u for u in units if u.external_id == external_id)


class TestDirectorySync:
    async def _setup(self, world: World) -> dict[str, Any]:
        alice, ann, bob, loc = (
            await world.user("alice"),
            await world.user("ann"),
            await world.user("bob"),
            await world.user("loc"),
        )
        acme = await world.org("Acme", alice)
        await _members(world, acme, ann, bob, loc)
        provider = await _provider(world, acme)
        await _link(world, provider, ann, "ann")
        await _link(world, provider, bob, "bob")
        await _link(world, provider, loc, "loc")
        return {"alice": alice, "ann": ann, "bob": bob, "loc": loc, "acme": acme, "p": provider}

    async def test_departments_and_groups_come_in_and_follow_upstream(
        self, world: World, directory: FakeDirectory
    ) -> None:
        s = await self._setup(world)
        acme, alice, p = s["acme"], s["alice"], s["p"]
        # loc is placed in a local department first: the sync leaves them there.
        local = await _unit(world, acme, alice, "Local")
        await _place(world, acme, alice, s["loc"], local)
        directory.snapshot = DirectorySnapshot(
            departments=[
                DirectoryNode("d-hq", "HQ"),
                DirectoryNode("d-eng", "Engineering", "d-hq"),
                DirectoryNode("d-ops", "Operations", "d-hq"),
            ],
            groups=[DirectoryNode("g-rev", "Reviewers")],
            people={"ann": "d-eng", "bob": "d-ops", "loc": "d-eng", "ghost": "d-eng"},
            group_members={"g-rev": {"ann", "ghost"}},
        )
        counts = await _sync(world, acme, alice, p)
        assert counts["created"] == 4 and counts["placed"] == 2 and counts["added"] == 1
        record = await world.one(
            "org.directory_sync", actor=alice, org=acme, target=("identity_provider", p.id)
        )
        assert record.detail and record.detail.startswith("ldap: created 4")

        units = await _units(world, acme)
        hq, eng, ops = (_by_external(units, x) for x in ("d-hq", "d-eng", "d-ops"))
        rev = _by_external(units, "g-rev")
        assert eng.path == f"/{hq.id}/{eng.id}/" and eng.depth == 2 and eng.unit_type == "department"
        assert rev.unit_type == "group" and rev.path == f"/{rev.id}/"
        async with world.factory() as db:
            placed = {
                m.user_id: m.unit_id
                for m in (
                    await db.execute(select(OrgMembership).where(OrgMembership.org_id == acme.id))
                ).scalars()
            }
        assert placed[s["ann"].id] == eng.id and placed[s["bob"].id] == ops.id
        assert placed[s["loc"].id] == local
        assert await _listed(world, rev.id) == {s["ann"].id: p.id}

        # A local member of the synced group, and a resource limited to it.
        await _list(world, acme, alice, rev.id, s["loc"])
        agent = await _shared_agent(world, alice, acme, s["ann"], s["bob"], s["loc"])
        await _limit(world, acme, alice, agent, [rev.id])

        # Upstream: Engineering renamed and moved under Operations, Ann moved
        # to Operations, Bob put in Reviewers, Ann taken out of it.
        directory.snapshot = DirectorySnapshot(
            departments=[
                DirectoryNode("d-hq", "HQ"),
                DirectoryNode("d-ops", "Operations", "d-hq"),
                DirectoryNode("d-eng", "R&D", "d-ops"),
            ],
            groups=[DirectoryNode("g-rev", "Code reviewers")],
            people={"ann": "d-ops", "bob": "d-ops", "loc": "d-eng"},
            group_members={"g-rev": {"bob"}},
        )
        counts = await _sync(world, acme, alice, p)
        assert counts["renamed"] == 2 and counts["moved"] == 1 and counts["created"] == 0
        units = await _units(world, acme)
        eng2 = _by_external(units, "d-eng")
        assert eng2.id == eng.id and eng2.name == "R&D"
        assert eng2.path == f"/{hq.id}/{ops.id}/{eng.id}/" and eng2.depth == 3
        assert await _listed(world, rev.id) == {s["bob"].id: p.id, s["loc"].id: "local"}
        assert await _sees(world, s["bob"], agent) and await _sees(world, s["loc"], agent)
        assert not await _sees(world, s["ann"], agent)

        # A third sync with nothing new changes nothing.
        counts = await _sync(world, acme, alice, p)
        assert not any(counts.values())

    async def test_a_node_gone_upstream_keeps_its_limits_and_reaches_nobody(
        self, world: World, directory: FakeDirectory
    ) -> None:
        """The hard rule: no sync result makes a limited resource more visible."""
        s = await self._setup(world)
        acme, alice, p = s["acme"], s["alice"], s["p"]
        directory.snapshot = DirectorySnapshot(
            departments=[DirectoryNode("d-eng", "Eng")],
            groups=[DirectoryNode("g-rev", "Reviewers")],
            people={"ann": "d-eng", "bob": None, "loc": None},
            group_members={"g-rev": {"bob"}},
        )
        await _sync(world, acme, alice, p)
        units = await _units(world, acme)
        eng, rev = _by_external(units, "d-eng"), _by_external(units, "g-rev")
        by_dept = await _shared_agent(world, alice, acme, s["ann"], s["bob"], s["loc"])
        by_group = await _shared_agent(world, alice, acme, s["ann"], s["bob"], s["loc"])
        await _limit(world, acme, alice, by_dept, [eng.id])
        await _limit(world, acme, alice, by_group, [rev.id])
        assert await _sees(world, s["ann"], by_dept) and await _sees(world, s["bob"], by_group)

        # Both gone upstream.
        directory.snapshot = DirectorySnapshot(
            departments=[], groups=[], people={"ann": None, "bob": None, "loc": None}
        )
        counts = await _sync(world, acme, alice, p)
        assert counts["deactivated"] == 2
        async with world.factory() as db:
            assert (await db.execute(select(func.count(OrgUnitGrant.id)))).scalar_one() == 2
        units = await _units(world, acme)
        assert {u.id for u in units} >= {eng.id, rev.id}
        assert not any(u.is_active for u in units if u.id in (eng.id, rev.id))
        for who in ("ann", "bob", "loc"):
            assert not await _sees(world, s[who], by_dept)
            assert not await _sees(world, s[who], by_group)
        assert await _sees(world, alice, by_dept)  # the owner
        listing = (await world.call("GET", f"/api/orgs/{acme.id}/units", by=alice)).json()["data"]
        assert {u["id"]: u["is_active"] for u in listing}[rev.id] is False

        # Back upstream: the same nodes, switched on again.
        directory.snapshot = DirectorySnapshot(
            departments=[DirectoryNode("d-eng", "Eng")],
            groups=[DirectoryNode("g-rev", "Reviewers")],
            people={"ann": "d-eng", "bob": None, "loc": None},
            group_members={"g-rev": {"bob"}},
        )
        counts = await _sync(world, acme, alice, p)
        assert counts["reactivated"] == 2 and counts["created"] == 0
        assert await _sees(world, s["ann"], by_dept) and await _sees(world, s["bob"], by_group)

    async def test_who_may_sync_and_what_a_failed_read_changes(
        self, world: World, directory: FakeDirectory
    ) -> None:
        s = await self._setup(world)
        acme, alice, p = s["acme"], s["alice"], s["p"]
        root = await world.user("root", admin=True)
        await _sync(world, acme, s["ann"], p, expect=403)
        # An instance-wide provider: a platform administrator's only.
        shared = await _provider(world, None)
        await _sync(world, acme, alice, shared, expect=404)
        directory.snapshot = DirectorySnapshot(groups=[DirectoryNode("g", "G")], people={})
        await _sync(world, acme, root, shared)
        # Another organization's provider through this organization's path.
        evil_owner = await world.user("zed")
        evil = await world.org("Evil", evil_owner)
        theirs = await _provider(world, evil)
        await _sync(world, acme, alice, theirs, expect=404)
        # Not set up for sync.
        bare = await _provider(world, acme, department_base_dn="", group_base_dn="")
        async with world.factory() as db:
            row = await db.get(IdentityProvider, bare.id)
            assert row is not None
            row.config = {k: v for k, v in _LDAP.items() if not k.endswith("base_dn") or k == "user_base_dn"}
            await db.commit()
        await _sync(world, acme, alice, bare, expect=400)

        before = len(await _units(world, acme))
        directory.down = True
        await _sync(world, acme, alice, p, expect=502)
        assert len(await _units(world, acme)) == before
        assert len(await world.events("org.directory_sync")) == 1

    async def test_the_tree_keeps_to_the_depth_limit(
        self, world: World, directory: FakeDirectory
    ) -> None:
        s = await self._setup(world)
        chain = [DirectoryNode("d0", "L0")] + [
            DirectoryNode(f"d{i}", f"L{i}", f"d{i - 1}") for i in range(1, 9)
        ]
        directory.snapshot = DirectorySnapshot(departments=chain, people={})
        counts = await _sync(world, s["acme"], s["alice"], s["p"])
        assert counts["created"] == 6 and counts["skipped"] == 3
        assert max(u.depth for u in await _units(world, s["acme"])) == 6


class TestConcurrency:
    async def test_a_sync_and_a_local_listing_at_once(
        self, world: World, directory: FakeDirectory
    ) -> None:
        import asyncio

        alice, ann, loc = await world.user("alice"), await world.user("ann"), await world.user("loc")
        acme = await world.org("Acme", alice)
        await _members(world, acme, ann, loc)
        provider = await _provider(world, acme)
        await _link(world, provider, ann, "ann")
        directory.snapshot = DirectorySnapshot(
            groups=[DirectoryNode("g", "G")], people={"ann": None}, group_members={"g": {"ann"}}
        )
        await _sync(world, acme, alice, provider)
        group = _by_external(await _units(world, acme), "g").id
        directory.snapshot = DirectorySnapshot(
            groups=[DirectoryNode("g", "G2")], people={"ann": None}, group_members={"g": set()}
        )
        results = await asyncio.gather(
            world.call(
                "POST",
                f"/api/orgs/{acme.id}/directory-sync",
                by=alice,
                json={"provider_id": provider.id},
            ),
            world.call("PUT", f"/api/orgs/{acme.id}/units/{group}/members/{loc.id}", by=alice),
        )
        assert [r.status_code for r in results] == [200, 200]
        # Whichever ran first, the local listing stays and the synced one went.
        assert await _listed(world, group) == {loc.id: "local"}

    async def test_a_scope_and_a_group_delete_at_once(self, world: World) -> None:
        import asyncio

        alice, bea, sam = await world.user("alice"), await world.user("bea"), await world.user("sam")
        acme = await world.org("Acme", alice, member=bea)
        await _members(world, acme, sam)
        group = await _unit(world, acme, alice, "G", "group")
        agent = await _shared_agent(world, bea, acme, sam)
        results = await asyncio.gather(
            world.call(
                "PUT",
                f"/api/orgs/{acme.id}/scopes/agent/{agent.id}",
                by=bea,
                json={"unit_ids": [group]},
                expect=(200, 404),
            ),
            world.call("DELETE", f"/api/orgs/{acme.id}/units/{group}", by=alice, expect=(200, 409)),
        )
        assert tuple(r.status_code for r in results) in ((200, 409), (404, 200))
        if results[0].status_code == 200:
            assert not await _sees(world, sam, agent)


# ---------------------------------------------------------------------------
# Directory reading (the LDAP client stood in for at the connection)
# ---------------------------------------------------------------------------


class _Connection:
    def __init__(self, entries: dict[str, list[dict[str, Any]]]) -> None:
        self.entries = entries
        self.extend = self
        self.standard = self

    def paged_search(self, search_base: str, **_: Any) -> Iterator[dict[str, Any]]:
        for entry in self.entries.get(search_base, []):
            yield {"type": "searchResEntry", **entry}


class TestFetchDirectory:
    def test_units_people_and_groups_are_read_into_one_snapshot(self) -> None:
        pytest.importorskip("ldap3")
        people = "ou=People,dc=acme,dc=test"
        departments = "ou=Departments,dc=acme,dc=test"
        groups = "ou=Groups,dc=acme,dc=test"
        entries = {
            people: [
                {"dn": "uid=ann,ou=Eng,ou=Departments,dc=acme,dc=test", "attributes": {"uid": ["ann"]}},
                {"dn": "uid=bob,ou=People,dc=acme,dc=test", "attributes": {"uid": ["bob"]}},
            ],
            departments: [
                {"dn": departments, "attributes": {"entryUUID": ["root"], "ou": ["Departments"]}},
                {"dn": "ou=Eng,ou=Departments,dc=acme,dc=test", "attributes": {"entryUUID": ["u-eng"], "ou": ["Eng"]}},
                {"dn": "ou=Backend, ou=Eng,ou=Departments,dc=acme,dc=test", "attributes": {"entryUUID": [b"\x01\xff"], "ou": []}},
            ],
            groups: [
                {
                    "dn": "cn=Reviewers,ou=Groups,dc=acme,dc=test",
                    "attributes": {
                        "entryUUID": ["u-rev"],
                        "cn": ["Reviewers"],
                        "member": ["UID=ann, ou=eng,ou=departments,dc=acme,dc=test", "uid=nobody,dc=x"],
                        "uniqueMember": ["uid=bob,ou=People,dc=acme,dc=test#'1'"],
                    },
                }
            ],
        }
        config = {
            "server_url": "ldaps://ldap.example.test",
            "bind_dn": "cn=svc",
            "user_base_dn": people,
            "department_base_dn": departments,
            "group_base_dn": groups,
        }
        with (
            patch.object(sso_ldap, "_server", lambda *_: object()),
            patch.object(sso_ldap, "_service_connection", lambda *_: _Connection(entries)),
            patch.object(sso_ldap, "_close", lambda _: None),
        ):
            snapshot = sso_ldap.fetch_directory(config, "pw")
        assert snapshot.departments == [
            DirectoryNode("u-eng", "Eng", None),
            DirectoryNode("01ff", "Backend", "u-eng"),
        ]
        assert snapshot.people == {"ann": "u-eng", "bob": None}
        assert snapshot.groups == [DirectoryNode("u-rev", "Reviewers")]
        assert snapshot.group_members == {"u-rev": {"ann", "bob"}}

    def test_an_empty_directory_is_refused_not_read_as_everyone_gone(self) -> None:
        pytest.importorskip("ldap3")
        config = {"server_url": "ldaps://x", "bind_dn": "cn=svc", "user_base_dn": "ou=p"}
        with (
            patch.object(sso_ldap, "_server", lambda *_: object()),
            patch.object(sso_ldap, "_service_connection", lambda *_: _Connection({})),
            patch.object(sso_ldap, "_close", lambda _: None),
            pytest.raises(SSOError),
        ):
            sso_ldap.fetch_directory(config, "pw")


# ---------------------------------------------------------------------------
# Provider settings
# ---------------------------------------------------------------------------


class TestProviderSettings:
    async def test_sync_settings_are_accepted_and_a_bad_group_filter_is_not(
        self, world: World
    ) -> None:
        root = await world.user("root", admin=True)
        config = {
            "server_url": "ldaps://ldap.example.test",
            "bind_dn": "cn=svc,dc=acme,dc=test",
            "user_base_dn": "ou=people,dc=acme,dc=test",
            "department_base_dn": "ou=departments,dc=acme,dc=test",
            "group_base_dn": "ou=groups,dc=acme,dc=test",
            "group_filter": "(objectClass=groupOfNames)",
            "group_member_attr": "member",
            "group_name_attr": "cn",
            "external_id_attr": "entryUUID",
        }
        body: dict[str, Any] = {"name": "Dir", "provider_type": "ldap", "secret": "pw", "config": config}
        with patch("fim_one.web.api.identity_providers._check_address", return_value=None):
            created = await world.call("POST", "/api/identity-providers", by=root, json=body)
            assert created.json()["data"]["config"]["group_base_dn"] == "ou=groups,dc=acme,dc=test"
            bad = {**body, "config": {**config, "group_filter": "objectClass=x)(uid=*"}}
            await world.call("POST", "/api/identity-providers", by=root, json=bad, expect=400)


# ---------------------------------------------------------------------------
# OIDC groups claim
# ---------------------------------------------------------------------------


class TestOidcGroups:
    async def test_a_sign_in_lists_the_person_in_the_claimed_groups(self, world: World) -> None:
        from tests.sso_fakes import FakeOIDC, from_sign_in_page, serving

        owner = await world.user("owner")
        acme = await world.org("Acme", owner)
        idp = FakeOIDC()
        provider = IdentityProvider(
            org_id=acme.id,
            name="Keycloak",
            provider_type="oidc",
            config={
                "issuer": idp.issuer,
                "client_id": idp.client_id,
                "groups_claim": "groups",
                "groups_auto_create": "true",
            },
            secret=idp.client_secret,
            allow_signup=True,
        )
        await world.add(provider)

        async def sign_in() -> None:
            from urllib.parse import parse_qs, urlparse

            resp = await world.call(
                "POST",
                f"/api/auth/sso/{provider.id}/authorize",
                headers=from_sign_in_page(),
                expect=303,
            )
            location = str(resp.headers["location"])
            state = parse_qs(urlparse(location).query)["state"][0]
            done = await world.call(
                "GET",
                f"/api/auth/sso/{provider.id}/callback",
                params={"code": idp.authorize(location), "state": state},
                expect=302,
            )
            assert "error" not in str(done.headers["location"])

        with serving(idp):
            idp.claims["groups"] = ["staff", "  ", "admins", "staff", 7]
            await sign_in()
            async with world.factory() as db:
                ada = (await db.execute(select(User).where(User.username == "ada"))).scalar_one()
                ada_id = ada.id
            groups = {u.name: u for u in await _units(world, acme) if u.unit_type == "group"}
            assert set(groups) == {"staff", "admins"}
            assert all(u.external_provider_id == provider.id for u in groups.values())
            assert await _listed(world, groups["staff"].id) == {ada_id: provider.id}
            record = await world.one(
                "org.directory_sync",
                actor=None,
                org=acme,
                target=("identity_provider", provider.id),
            )
            assert record.actor_id == ada_id

            # A local listing in a claimed group stays when the claim drops it.
            await world.add(
                OrgUnitMember(org_id=acme.id, unit_id=groups["admins"].id, user_id=owner.id)
            )
            async with world.factory() as db:
                row = (
                    await db.execute(
                        select(OrgUnitMember).where(
                            OrgUnitMember.unit_id == groups["admins"].id,
                            OrgUnitMember.user_id == ada_id,
                        )
                    )
                ).scalar_one()
                row.source = "local"
                await db.commit()
            idp.claims["groups"] = ["ops"]
            await sign_in()
            groups = {u.name: u for u in await _units(world, acme) if u.unit_type == "group"}
            assert set(groups) == {"staff", "admins", "ops"}
            assert await _listed(world, groups["staff"].id) == {}
            assert await _listed(world, groups["admins"].id) == {ada_id: "local", owner.id: "local"}
            assert await _listed(world, groups["ops"].id) == {ada_id: provider.id}

            # Without the claim configured, nothing is touched.
            async with world.factory() as db:
                row_p = await db.get(IdentityProvider, provider.id)
                assert row_p is not None
                row_p.config = {"issuer": idp.issuer, "client_id": idp.client_id}
                await db.commit()
            idp.claims["groups"] = []
            await sign_in()
            assert await _listed(world, groups["ops"].id) == {ada_id: provider.id}

    def test_the_claim_is_read_as_names(self) -> None:
        from fim_one.web.services.directory_sync import MAX_CLAIMED_GROUPS, claimed_groups

        assert claimed_groups({"g": "one"}, "g") == ["one"]
        assert claimed_groups({"g": {"a": 1}}, "g") == []
        assert claimed_groups({}, "g") == []
        assert claimed_groups({"g": ["x" * 256, " a ", "a"]}, "g") == ["a"]
        assert len(claimed_groups({"g": [str(i) for i in range(500)]}, "g")) == MAX_CLAIMED_GROUPS
        # A Keycloak claim with full paths, narrowed to one branch.
        assert claimed_groups({"g": ["/fim/staff", "/other/x", "staff"]}, "g", "/fim/") == [
            "/fim/staff"
        ]


# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------


class TestCleanup:
    async def test_deleting_the_user_or_the_organization(self, world: World) -> None:
        alice, bob = await world.user("alice"), await world.user("bob")
        root = await world.user("root", admin=True)
        acme = await world.org("Acme", alice, member=bob)
        group = await _unit(world, acme, alice, "G", "group")
        space = await _unit(world, acme, alice, "S", "workspace")
        await _list(world, acme, alice, group, bob)
        await _list(world, acme, alice, space, bob)
        await _list(world, acme, alice, space, alice)
        await world.call("DELETE", f"/api/admin/users/{bob.id}", by=root)
        async with world.factory() as db:
            left = (
                await db.execute(
                    select(func.count(OrgUnitMember.id)).where(OrgUnitMember.user_id == bob.id)
                )
            ).scalar_one()
            assert left == 0
        await world.call("DELETE", f"/api/orgs/{acme.id}", by=alice)
        async with world.factory() as db:
            assert (await db.execute(select(func.count(OrgUnitMember.id)))).scalar_one() == 0
            assert (await db.execute(select(func.count(OrgUnit.id)))).scalar_one() == 0


# ---------------------------------------------------------------------------
# Review findings (adversarial probes turned into tests)
# ---------------------------------------------------------------------------


async def _oidc_provider(world: World, org: Organization, **config: str) -> IdentityProvider:
    provider = IdentityProvider(
        org_id=org.id,
        name="OIDC",
        provider_type="oidc",
        config={"issuer": "https://idp.example.test", "client_id": "c", "groups_claim": "groups", **config},
    )
    await world.add(provider)
    return provider


async def _claim(
    world: World, org: Organization, provider: IdentityProvider, user: User, names: list[str], create: bool
) -> dict[str, int]:
    from fim_one.web.services import directory_sync

    async with world.factory() as db:
        counts = await directory_sync.apply_oidc_groups(
            db, org.id, provider.id, user.id, names, create=create
        )
        await db.commit()
    return counts.as_dict()


class TestReviewFindings:
    async def test_a_claim_named_like_a_local_group_lists_nobody_there(self, world: World) -> None:
        owner, eve = await world.user("owner"), await world.user("eve")
        acme = await world.org("Acme", owner, member=eve)
        finance = await _unit(world, acme, owner, "finance", "group")
        agent = await _shared_agent(world, owner, acme, eve)
        await _limit(world, acme, owner, agent, [finance])
        provider = await _oidc_provider(world, acme)
        for create in (False, True):
            await _claim(world, acme, provider, eve, ["finance", finance], create)
            assert not await _sees(world, eve, agent)
            assert await _listed(world, finance) == {}

    async def test_without_auto_create_a_claim_makes_no_group(self, world: World) -> None:
        owner, eve = await world.user("owner"), await world.user("eve")
        acme = await world.org("Acme", owner, member=eve)
        provider = await _oidc_provider(world, acme)
        counts = await _claim(world, acme, provider, eve, ["a", "b"], False)
        assert counts["created"] == 0 and counts["added"] == 0
        assert [u for u in await _units(world, acme) if u.unit_type == "group"] == []

    async def test_groups_are_capped_and_do_not_crowd_out_the_tree(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fim_one.web.api import org_structure

        monkeypatch.setattr(org_structure, "MAX_GROUPS_PER_ORG", 150)
        owner, eve = await world.user("owner"), await world.user("eve")
        acme = await world.org("Acme", owner, member=eve)
        provider = await _oidc_provider(world, acme, groups_auto_create="true")
        await _claim(world, acme, provider, eve, [f"g{i}" for i in range(100)], True)
        counts = await _claim(world, acme, provider, eve, [f"h{i}" for i in range(100)], True)
        assert counts["created"] == 50 and counts["skipped"] == 50
        groups = [u for u in await _units(world, acme) if u.unit_type == "group"]
        assert len(groups) == 150
        # 150 groups at the top; departments and workspaces still fit there.
        await _unit(world, acme, owner, "HR")
        await _unit(world, acme, owner, "Lab", "workspace")
        await _unit(world, acme, owner, "One more", "group", expect=400)

    async def test_the_group_limit_holds_for_a_directory_sync_too(
        self, world: World, directory: FakeDirectory, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fim_one.web.api import org_structure

        monkeypatch.setattr(org_structure, "MAX_GROUPS_PER_ORG", 3)
        alice = await world.user("alice")
        acme = await world.org("Acme", alice)
        provider = await _provider(world, acme)
        directory.snapshot = DirectorySnapshot(
            groups=[DirectoryNode(f"g{i}", f"G{i}") for i in range(5)], people={}
        )
        counts = await _sync(world, acme, alice, provider)
        assert counts["created"] == 3 and counts["skipped"] == 2

    async def test_a_person_gone_from_the_directory_is_unplaced(
        self, world: World, directory: FakeDirectory
    ) -> None:
        alice, ann = await world.user("alice"), await world.user("ann")
        acme = await world.org("Acme", alice)
        await _members(world, acme, ann)
        provider = await _provider(world, acme)
        await _link(world, provider, ann, "ann")
        directory.snapshot = DirectorySnapshot(
            departments=[DirectoryNode("d-sec", "Security")],
            groups=[DirectoryNode("g-x", "X")],
            people={"ann": "d-sec", "keep": None},
            group_members={"g-x": {"ann"}},
        )
        await _sync(world, acme, alice, provider)
        sec = next(u for u in await _units(world, acme) if u.external_id == "d-sec")
        agent = await _shared_agent(world, alice, acme, ann)
        await _limit(world, acme, alice, agent, [sec.id])
        assert await _sees(world, ann, agent)
        directory.snapshot = DirectorySnapshot(
            departments=[DirectoryNode("d-sec", "Security")],
            groups=[DirectoryNode("g-x", "X")],
            people={"keep": None},
            group_members={"g-x": set()},
        )
        counts = await _sync(world, acme, alice, provider)
        assert counts["placed"] == 1 and counts["removed"] == 1
        async with world.factory() as db:
            placed = (
                await db.execute(
                    select(OrgMembership.unit_id).where(
                        OrgMembership.org_id == acme.id, OrgMembership.user_id == ann.id
                    )
                )
            ).scalar_one()
        assert placed is None
        assert not await _sees(world, ann, agent)

    async def test_someone_removed_from_the_organization_is_not_listed_again(
        self, world: World, directory: FakeDirectory
    ) -> None:
        alice, ann = await world.user("alice"), await world.user("ann")
        acme = await world.org("Acme", alice)
        await _members(world, acme, ann)
        provider = await _provider(world, acme)
        await _link(world, provider, ann, "ann")
        directory.snapshot = DirectorySnapshot(
            groups=[DirectoryNode("g-x", "X")], people={"ann": None}, group_members={"g-x": {"ann"}}
        )
        await _sync(world, acme, alice, provider)
        await world.call("DELETE", f"/api/orgs/{acme.id}/members/{ann.id}", by=alice)
        await _sync(world, acme, alice, provider)
        async with world.factory() as db:
            left = (
                await db.execute(
                    select(func.count(OrgUnitMember.id)).where(OrgUnitMember.user_id == ann.id)
                )
            ).scalar_one()
        assert left == 0

    async def test_ids_shared_by_two_entries_stop_the_sync(
        self, world: World, directory: FakeDirectory
    ) -> None:
        """A non-unique id attribute (``ou``) would merge Eng/Team and Sales/Team."""
        alice, e1, s1 = await world.user("alice"), await world.user("e1"), await world.user("s1")
        acme = await world.org("Acme", alice)
        await _members(world, acme, e1, s1)
        provider = await _provider(world, acme, external_id_attr="ou")
        await _link(world, provider, e1, "eng1")
        await _link(world, provider, s1, "sales1")
        directory.snapshot = DirectorySnapshot(
            departments=[
                DirectoryNode("Sales", "Sales"),
                DirectoryNode("Eng", "Eng"),
                DirectoryNode("Team", "Team", "Sales"),
                DirectoryNode("Team", "Team", "Eng"),
            ],
            groups=None,
            people={"sales1": "Team", "eng1": "Team"},
        )
        resp = await world.call(
            "POST",
            f"/api/orgs/{acme.id}/directory-sync",
            by=alice,
            json={"provider_id": provider.id},
            expect=502,
        )
        assert resp.json()["error_code"] == "directory_ids_not_unique"
        assert await _units(world, acme) == []
        assert await world.events("org.directory_sync") == []

    async def test_ids_taken_from_dns_are_counted(
        self, world: World, directory: FakeDirectory
    ) -> None:
        alice = await world.user("alice")
        acme = await world.org("Acme", alice)
        provider = await _provider(world, acme)
        directory.snapshot = DirectorySnapshot(
            groups=[DirectoryNode("dn:cn=a,ou=g", "A"), DirectoryNode("u-b", "B")], people={}
        )
        directory.snapshot.dn_ids = 1
        assert (await _sync(world, acme, alice, provider))["dn_ids"] == 1

    async def test_switching_the_claim_off_or_deleting_the_provider_drops_its_listings(
        self, world: World
    ) -> None:
        owner, eve = await world.user("owner"), await world.user("eve")
        acme = await world.org("Acme", owner, member=eve)
        provider = await _oidc_provider(world, acme, groups_auto_create="true")
        await _claim(world, acme, provider, eve, ["staff"], True)
        staff = next(u for u in await _units(world, acme) if u.unit_type == "group")
        await _list(world, acme, owner, staff.id, owner)
        assert await _listed(world, staff.id) == {eve.id: provider.id, owner.id: "local"}
        with patch("fim_one.web.api.identity_providers._check_address", return_value=None):
            await world.call(
                "PATCH",
                f"/api/identity-providers/{provider.id}",
                by=owner,
                json={"config": {"issuer": "https://idp.example.test", "client_id": "c"}},
            )
        assert await _listed(world, staff.id) == {owner.id: "local"}

        again = await _oidc_provider(world, acme, groups_auto_create="true")
        await _claim(world, acme, again, eve, ["ops"], True)
        ops = next(u for u in await _units(world, acme) if u.name == "ops")
        await world.call("DELETE", f"/api/identity-providers/{again.id}", by=owner)
        assert await _listed(world, ops.id) == {}
        # The groups stay, as local ones would.
        assert {u.name for u in await _units(world, acme)} >= {"staff", "ops"}

    async def test_a_move_that_would_be_too_deep_is_skipped(
        self, world: World, directory: FakeDirectory
    ) -> None:
        alice = await world.user("alice")
        acme = await world.org("Acme", alice)
        provider = await _provider(world, acme)
        chain = [DirectoryNode("d0", "L0")] + [
            DirectoryNode(f"d{i}", f"L{i}", f"d{i - 1}") for i in range(1, 4)
        ] + [DirectoryNode("x", "X")]
        directory.snapshot = DirectorySnapshot(departments=chain, people={})
        await _sync(world, acme, alice, provider)
        x = _by_external(await _units(world, acme), "x")
        # Three local levels under X: X's subtree is four deep.
        a = await _unit(world, acme, alice, "A", parent=x.id)
        b = await _unit(world, acme, alice, "B", parent=a)
        await _unit(world, acme, alice, "C", parent=b)
        # Upstream X moves under L3 (depth 4): its subtree would reach 8.
        directory.snapshot = DirectorySnapshot(
            departments=[*chain[:4], DirectoryNode("x", "X", "d3")], people={}
        )
        counts = await _sync(world, acme, alice, provider)
        assert counts["skipped"] == 1 and counts["moved"] == 0
        assert counts["unmoved"] == ["X"]
        units = await _units(world, acme)
        assert _by_external(units, "x").parent_id is None
        assert max(u.depth for u in units) <= 6

    async def test_a_groups_manager_may_list_themselves(self, world: World) -> None:
        """As with placing oneself in a department: documented, not refused."""
        alice, gina, bob = await world.user("alice"), await world.user("gina"), await world.user("bob")
        acme = await world.org("Acme", alice, member=bob)
        role = OrgRole(id=_id(), org_id=acme.id, name="G", permissions=[perms.GROUPS_MANAGE])
        await world.add(role)
        await world.add(OrgMembership(org_id=acme.id, user_id=gina.id, role="member", role_id=role.id))
        board = await _unit(world, acme, alice, "Board", "group")
        agent = await _shared_agent(world, alice, acme, gina, bob)
        await _limit(world, acme, alice, agent, [board])
        assert not await _sees(world, gina, agent)
        await _list(world, acme, gina, board, gina)
        assert await _sees(world, gina, agent)


class TestSecondReview:
    async def test_a_sync_that_would_empty_most_groups_needs_force(
        self, world: World, directory: FakeDirectory
    ) -> None:
        alice = await world.user("alice")
        acme = await world.org("Acme", alice)
        people = [await world.user(f"p{i}") for i in range(6)]
        await _members(world, acme, *people)
        provider = await _provider(world, acme)
        for person in people:
            await _link(world, provider, person, person.username or "")
        subjects = {p.username or "" for p in people}
        directory.snapshot = DirectorySnapshot(
            groups=[DirectoryNode("g", "G")],
            people=dict.fromkeys(subjects),
            group_members={"g": set(subjects)},
        )
        await _sync(world, acme, alice, provider)
        group = _by_external(await _units(world, acme), "g").id
        # The directory now answers with an empty group (an access rule, say).
        directory.snapshot = DirectorySnapshot(
            groups=[DirectoryNode("g", "G")], people=dict.fromkeys(subjects), group_members={}
        )
        resp = await world.call(
            "POST",
            f"/api/orgs/{acme.id}/directory-sync",
            by=alice,
            json={"provider_id": provider.id},
            expect=409,
        )
        body = resp.json()
        assert body["error_code"] == "directory_sync_mass_removal"
        assert body["error_args"] == {"leaving": 6, "linked": 6}
        assert len(await _listed(world, group)) == 6
        assert len(await world.events("org.directory_sync")) == 1
        # Confirmed: it goes through, and the record says it was forced.
        resp = await world.call(
            "POST",
            f"/api/orgs/{acme.id}/directory-sync",
            by=alice,
            json={"provider_id": provider.id, "force": True},
        )
        assert resp.json()["data"]["removed"] == 6
        assert await _listed(world, group) == {}
        records = await world.events("org.directory_sync")
        assert any("(forced)" in (r.detail or "") for r in records)

    async def test_deleting_the_provider_during_a_sign_in_does_not_deadlock(
        self, world: World
    ) -> None:
        """PostgreSQL: deleting the provider locks the organization and then the
        links (their cascade); a sign-in with a groups claim must take the
        organization's lock before it stamps the link, or the two wait on
        each other."""
        import asyncio

        from fim_one.web.api.org_structure import _lock_org
        from fim_one.web.api.sso import sign_in_with_identity
        from fim_one.web.services import directory_sync
        from fim_one.web.sso import SSOIdentity

        async with world.factory() as probe:
            if probe.bind.dialect.name == "sqlite":
                pytest.skip("row locks: PostgreSQL only")
        owner, eve = await world.user("owner"), await world.user("eve")
        acme = await world.org("Acme", owner, member=eve)
        provider = IdentityProvider(
            org_id=acme.id,
            name="OIDC",
            provider_type="oidc",
            config={"issuer": "https://x", "client_id": "c", "groups_claim": "groups"},
        )
        await world.add(provider)
        await world.add(
            ExternalIdentity(user_id=eve.id, provider_id=provider.id, subject="eve", source="login")
        )
        identity = SSOIdentity(subject="eve", email="eve@example.test", attributes={"groups": ["x"]})
        async with world.factory() as signing, world.factory() as deleting:
            # The delete has the organization's lock and is about to delete.
            await _lock_org(deleting, acme.id)
            await directory_sync.drop_provider_listings(deleting, provider.id)

            async def sign_in() -> str:
                try:
                    row = await signing.get(IdentityProvider, provider.id)
                    assert row is not None
                    await sign_in_with_identity(signing, row, identity)
                    return "ok"
                except Exception as exc:  # noqa: BLE001 - reported below
                    return f"{type(exc).__name__}: {exc}"

            started = asyncio.create_task(sign_in())
            await asyncio.sleep(1.5)

            async def delete() -> str:
                try:
                    row = await deleting.get(IdentityProvider, provider.id)
                    await deleting.delete(row)
                    await deleting.commit()
                    return "ok"
                except Exception as exc:  # noqa: BLE001 - reported below
                    return f"{type(exc).__name__}: {exc}"

            deleted, signed = await asyncio.wait_for(
                asyncio.gather(delete(), started), timeout=60
            )
        assert deleted == "ok", deleted
        assert "deadlock" not in signed.lower(), signed
        assert await world.get(IdentityProvider, provider.id) is None
