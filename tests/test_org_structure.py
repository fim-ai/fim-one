"""Organization structure: departments, custom roles, department scopes, model limits.

Run against the real application on SQLite, and on PostgreSQL when
``FIM_TEST_PG_URL`` is set. What is covered:

- the built-in roles keep what they could do (the permission points);
- every way of raising one's own permissions is refused;
- every endpoint refuses another organization's ids;
- a resource limited to a department is visible only inside its subtree, at
  each entry (chat entry, workflow step, API key, Market), and moving or
  emptying a department changes that at once with nothing left dangling;
- a model limited to a department is hidden and refused outside it;
- deleting the organization or the user leaves no row behind;
- scoped API keys cannot reach the new endpoints.
"""

from __future__ import annotations

import hashlib
import uuid
from typing import Any

import pytest
from sqlalchemy import func, select

from fim_one.core import org_permissions as perms
from fim_one.core.assembly.principal import (
    AuthMethod,
    Binding,
    CallContext,
    resolve_principal,
)
from fim_one.core.assembly.visibility import ResourceKind, authorize_entry, authorize_use
from fim_one.db.models import ApiKey, User
from fim_one.db.models.agent import Agent
from fim_one.db.models.connector import Connector
from fim_one.db.models.mcp_server import MCPServer
from fim_one.db.models.model_config import ModelConfig
from fim_one.db.models.organization import (
    Organization,
    OrgMembership,
    OrgRole,
    OrgUnit,
    OrgUnitGrant,
)
from fim_one.db.models.resource_subscription import ResourceSubscription
from fim_one.db.models.skill import Skill
from fim_one.db.models.workflow import Workflow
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
    world: World, org: Organization, by: User, name: str, parent: str | None = None
) -> str:
    body: dict[str, Any] = {"name": name}
    if parent:
        body["parent_id"] = parent
    resp = await world.call("POST", f"/api/orgs/{org.id}/units", by=by, json=body)
    return str(resp.json()["data"]["id"])


async def _place(world: World, org: Organization, by: User, member: User, unit: str | None) -> None:
    await world.call(
        "PUT", f"/api/orgs/{org.id}/members/{member.id}/unit", by=by, json={"unit_id": unit}
    )


async def _shared_agent(
    world: World, owner: User, org: Organization, *subscribers: User, name: str = "Helper"
) -> Agent:
    agent = Agent(
        id=_id(),
        user_id=owner.id,
        name=name,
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


async def _limit(
    world: World, org: Organization, by: User, kind: str, rid: str, units: list[str]
) -> None:
    await world.call(
        "PUT", f"/api/orgs/{org.id}/scopes/{kind}/{rid}", by=by, json={"unit_ids": units}
    )


async def _enable_model_limits(world: World, org: Organization) -> None:
    """What a platform administrator switches on in Admin → Organizations."""
    async with world.factory() as db:
        row = await db.get(Organization, org.id)
        assert row is not None
        row.model_limits_enabled = True
        await db.commit()


async def _models(world: World, user: User) -> set[str]:
    data = (await world.call("GET", "/api/models", by=user)).json()["data"]
    return {m["id"] for m in data}


async def _visible_agent_ids(world: World, user: User) -> set[str]:
    resp = await world.call("GET", "/api/agents", by=user, params={"size": 100})
    return {item["id"] for item in resp.json()["items"]}


async def _three_level_tree(world: World, org: Organization, owner: User) -> dict[str, str]:
    """``hq`` > ``eng`` > ``backend``, and ``sales`` beside ``eng``."""
    hq = await _unit(world, org, owner, "HQ")
    eng = await _unit(world, org, owner, "Engineering", hq)
    backend = await _unit(world, org, owner, "Backend", eng)
    sales = await _unit(world, org, owner, "Sales", hq)
    return {"hq": hq, "eng": eng, "backend": backend, "sales": sales}


async def _api_key(world: World, user: User, scopes: str | None) -> dict[str, str]:
    raw = f"fim_{uuid.uuid4().hex}"
    await world.add(
        ApiKey(
            id=_id(),
            user_id=user.id,
            name="k",
            key_prefix=raw[:8],
            key_hash=hashlib.sha256(raw.encode()).hexdigest(),
            scopes=scopes,
        )
    )
    return {"Authorization": f"Bearer {raw}"}


# ---------------------------------------------------------------------------
# Built-in roles
# ---------------------------------------------------------------------------


class TestBuiltinRoles:
    def test_owner_and_admin_hold_every_point_member_publishes(self) -> None:
        assert perms.BUILTIN_ROLES["owner"] == frozenset(perms.ALL_PERMISSIONS)
        assert perms.BUILTIN_ROLES["admin"] == frozenset(perms.ALL_PERMISSIONS)
        assert perms.BUILTIN_ROLES["member"] == {perms.RESOURCES_PUBLISH}

    def test_who_may_act_on_whom(self) -> None:
        owner, admin, member = (perms.BUILTIN_ROLES[r] for r in ("owner", "admin", "member"))
        act = perms.may_act_on
        assert act(owner, actor_is_owner=True, target=admin, target_is_owner=False)
        assert act(admin, actor_is_owner=False, target=member, target_is_owner=False)
        assert not act(admin, actor_is_owner=False, target=admin, target_is_owner=False)
        assert not act(admin, actor_is_owner=False, target=owner, target_is_owner=True)
        assert not act(owner, actor_is_owner=True, target=owner, target_is_owner=True)
        # A plain member's points need not be held to act on a plain member.
        hr = {perms.MEMBERS_MANAGE, perms.DEPARTMENTS_MANAGE}
        assert act(hr, actor_is_owner=False, target=member, target_is_owner=False)
        assert not act(hr, actor_is_owner=False, target={perms.AUDIT_READ}, target_is_owner=False)
        assert perms.grantable(hr, member)
        assert not perms.grantable(hr, admin)

    async def test_the_caller_sees_their_points(self, world: World) -> None:
        alice, bob, carol = (
            await world.user("alice"),
            await world.user("bob"),
            await world.user("carol"),
        )
        acme = await world.org("Acme", alice, admin=bob, member=carol)
        for who, expected in ((alice, "owner"), (bob, "admin"), (carol, "member")):
            data = (await world.call("GET", f"/api/orgs/{acme.id}", by=who)).json()["data"]
            assert data["role"] == expected
            assert set(data["permissions"]) == perms.BUILTIN_ROLES[expected]

    async def test_a_member_cannot_do_what_an_admin_does(self, world: World) -> None:
        alice, carol = await world.user("alice"), await world.user("carol")
        acme = await world.org("Acme", alice, member=carol)
        for method, path, body in (
            ("PUT", f"/api/orgs/{acme.id}", {"name": "x"}),
            ("POST", f"/api/orgs/{acme.id}/units", {"name": "x"}),
            ("POST", f"/api/orgs/{acme.id}/roles", {"name": "x", "permissions": []}),
            ("GET", f"/api/orgs/{acme.id}/audit-log", None),
            ("GET", f"/api/orgs/{acme.id}/model-limits", None),
            ("GET", f"/api/orgs/{acme.id}/roles", None),
        ):
            await world.call(method, path, by=carol, json=body, expect=403)

    async def test_an_admin_still_cannot_change_roles_or_remove_an_admin(
        self, world: World
    ) -> None:
        alice, bob, dave = (
            await world.user("alice"),
            await world.user("bob"),
            await world.user("dave"),
        )
        acme = await world.org("Acme", alice, admin=bob)
        await world.add(OrgMembership(org_id=acme.id, user_id=dave.id, role="admin"))
        await world.call(
            "PATCH",
            f"/api/orgs/{acme.id}/members/{dave.id}",
            by=bob,
            json={"role": "member"},
            expect=403,
        )
        await world.call("DELETE", f"/api/orgs/{acme.id}/members/{dave.id}", by=bob, expect=403)
        await world.call("DELETE", f"/api/orgs/{acme.id}/members/{alice.id}", by=bob, expect=403)


# ---------------------------------------------------------------------------
# Custom roles and escalation
# ---------------------------------------------------------------------------


class TestCustomRoles:
    async def test_a_read_only_auditor_reads_the_audit_log_and_nothing_else(
        self, world: World
    ) -> None:
        alice, eve = await world.user("alice"), await world.user("eve")
        acme = await world.org("Acme", alice)
        role = (
            await world.call(
                "POST",
                f"/api/orgs/{acme.id}/roles",
                by=alice,
                json={"name": "Auditor", "permissions": [perms.AUDIT_READ]},
            )
        ).json()["data"]
        await world.one("org.role_create", actor=alice, org=acme, target=("org_role", role["id"]))
        await world.call(
            "POST",
            f"/api/orgs/{acme.id}/members",
            by=alice,
            json={"username": "eve", "role_id": role["id"]},
        )
        data = (await world.call("GET", f"/api/orgs/{acme.id}", by=eve)).json()["data"]
        assert data["role"] == "member" and data["role_name"] == "Auditor"
        assert data["permissions"] == [perms.AUDIT_READ]

        await world.call("GET", f"/api/orgs/{acme.id}/audit-log", by=eve)
        await world.call("PUT", f"/api/orgs/{acme.id}", by=eve, json={"name": "x"}, expect=403)
        await world.call(
            "POST", f"/api/orgs/{acme.id}/members", by=eve, json={"username": "alice"}, expect=403
        )
        # Not even publishing: the role replaces the built-in member's points.
        agent = Agent(id=_id(), user_id=eve.id, name="Mine")
        await world.add(agent)
        await world.call(
            "POST",
            f"/api/agents/{agent.id}/publish",
            by=eve,
            json={"scope": "org", "org_id": acme.id},
            expect=403,
        )

    async def test_editing_and_deleting_a_role(self, world: World) -> None:
        alice, eve = await world.user("alice"), await world.user("eve")
        acme = await world.org("Acme", alice)
        rid = (
            await world.call(
                "POST",
                f"/api/orgs/{acme.id}/roles",
                by=alice,
                json={"name": "Ops", "permissions": [perms.CHANNELS_MANAGE]},
            )
        ).json()["data"]["id"]
        await world.call(
            "PUT",
            f"/api/orgs/{acme.id}/roles/{rid}",
            by=alice,
            json={"name": "Ops", "permissions": [perms.CHANNELS_MANAGE, perms.AUDIT_READ]},
        )
        await world.one(
            "org.role_update",
            actor=alice,
            org=acme,
            target=("org_role", rid),
            changes={
                "permissions": {"from": "channels.manage", "to": "audit.read, channels.manage"}
            },
        )
        await world.add(OrgMembership(org_id=acme.id, user_id=eve.id, role="member", role_id=rid))
        await world.call("DELETE", f"/api/orgs/{acme.id}/roles/{rid}", by=alice, expect=409)
        await world.call(
            "PATCH", f"/api/orgs/{acme.id}/members/{eve.id}", by=alice, json={"role": "member"}
        )
        await world.call("DELETE", f"/api/orgs/{acme.id}/roles/{rid}", by=alice)
        await world.one("org.role_delete", actor=alice, org=acme, target=("org_role", rid))
        assert await world.get(OrgRole, rid) is None

    async def test_unknown_points_and_builtin_names_are_refused(self, world: World) -> None:
        alice = await world.user("alice")
        acme = await world.org("Acme", alice)
        await world.call(
            "POST",
            f"/api/orgs/{acme.id}/roles",
            by=alice,
            json={"name": "x", "permissions": ["platform.stdio_mcp"]},
            expect=400,
        )
        await world.call(
            "POST",
            f"/api/orgs/{acme.id}/roles",
            by=alice,
            json={"name": "Admin", "permissions": []},
            expect=409,
        )


class TestNoEscalation:
    async def _manager(self, world: World) -> tuple[User, User, Organization, str]:
        """Alice owns Acme; Mallory holds a role that manages roles and members, nothing more."""
        alice, mallory = await world.user("alice"), await world.user("mallory")
        acme = await world.org("Acme", alice)
        rid = (
            await world.call(
                "POST",
                f"/api/orgs/{acme.id}/roles",
                by=alice,
                json={"name": "HR", "permissions": [perms.ROLES_MANAGE, perms.MEMBERS_MANAGE]},
            )
        ).json()["data"]["id"]
        await world.add(
            OrgMembership(org_id=acme.id, user_id=mallory.id, role="member", role_id=rid)
        )
        return alice, mallory, acme, rid

    async def test_adding_a_point_to_ones_own_role(self, world: World) -> None:
        _, mallory, acme, rid = await self._manager(world)
        await world.call(
            "PUT",
            f"/api/orgs/{acme.id}/roles/{rid}",
            by=mallory,
            json={
                "name": "HR",
                "permissions": [perms.ROLES_MANAGE, perms.MEMBERS_MANAGE, perms.AUDIT_READ],
            },
            expect=403,
        )

    async def test_a_role_cannot_gain_even_a_plain_members_point(self, world: World) -> None:
        """Roles are compared strictly (second review): HR holds no
        ``resources.publish`` and cannot put it in any role, its own included."""
        _, mallory, acme, rid = await self._manager(world)
        await world.call(
            "PUT",
            f"/api/orgs/{acme.id}/roles/{rid}",
            by=mallory,
            json={
                "name": "HR",
                "permissions": [perms.ROLES_MANAGE, perms.MEMBERS_MANAGE, perms.RESOURCES_PUBLISH],
            },
            expect=403,
        )
        await world.call(
            "POST",
            f"/api/orgs/{acme.id}/roles",
            by=mallory,
            json={"name": "Pub", "permissions": [perms.RESOURCES_PUBLISH]},
            expect=403,
        )

    async def test_creating_a_bigger_role_for_an_accomplice(self, world: World) -> None:
        _, mallory, acme, _ = await self._manager(world)
        await world.user("trent")
        await world.call(
            "POST",
            f"/api/orgs/{acme.id}/roles",
            by=mallory,
            json={"name": "Boss", "permissions": list(perms.ALL_PERMISSIONS)},
            expect=403,
        )
        # Nor the built-in admin, which holds more than Mallory.
        await world.call(
            "POST",
            f"/api/orgs/{acme.id}/members",
            by=mallory,
            json={"username": "trent", "role": "admin"},
            expect=403,
        )
        assert await world.events("org.member_add") == []

    async def test_editing_a_bigger_role_or_assigning_it(self, world: World) -> None:
        alice, mallory, acme, _ = await self._manager(world)
        await world.user("trent")
        big = (
            await world.call(
                "POST",
                f"/api/orgs/{acme.id}/roles",
                by=alice,
                json={"name": "Big", "permissions": list(perms.ALL_PERMISSIONS)},
            )
        ).json()["data"]["id"]
        await world.call(
            "PUT",
            f"/api/orgs/{acme.id}/roles/{big}",
            by=mallory,
            json={"name": "Big", "permissions": [perms.ROLES_MANAGE]},
            expect=403,
        )
        await world.call("DELETE", f"/api/orgs/{acme.id}/roles/{big}", by=mallory, expect=403)
        await world.call(
            "POST",
            f"/api/orgs/{acme.id}/members",
            by=mallory,
            json={"username": "trent", "role_id": big},
            expect=403,
        )

    async def test_the_last_owner_cannot_be_demoted_or_removed(self, world: World) -> None:
        alice, bob = await world.user("alice"), await world.user("bob")
        acme = await world.org("Acme", alice, admin=bob)
        await world.call(
            "PATCH",
            f"/api/orgs/{acme.id}/members/{alice.id}",
            by=alice,
            json={"role": "member"},
            expect=400,
        )
        await world.call("DELETE", f"/api/orgs/{acme.id}/members/{alice.id}", by=alice, expect=400)
        await world.call("DELETE", f"/api/orgs/{acme.id}/members/{alice.id}", by=bob, expect=403)
        await world.call(
            "PUT",
            f"/api/orgs/{acme.id}/members/{alice.id}/unit",
            by=bob,
            json={"unit_id": None},
            expect=403,
        )

    async def test_a_role_id_of_another_organization(self, world: World) -> None:
        alice, zed = await world.user("alice"), await world.user("zed")
        await world.user("trent")
        acme = await world.org("Acme", alice)
        evil = await world.org("Evil", zed)
        foreign = (
            await world.call(
                "POST",
                f"/api/orgs/{evil.id}/roles",
                by=zed,
                json={"name": "All", "permissions": list(perms.ALL_PERMISSIONS)},
            )
        ).json()["data"]["id"]
        # Zed is not in Acme; Alice is tricked into using the id: both refused.
        await world.call(
            "POST",
            f"/api/orgs/{acme.id}/members",
            by=alice,
            json={"username": "trent", "role_id": foreign},
            expect=404,
        )
        await world.call("POST", f"/api/orgs/{evil.id}/members", by=zed, json={"username": "trent"})
        trent = (await world.call("GET", f"/api/orgs/{evil.id}/members", by=zed)).json()["data"]
        trent_id = next(m["user_id"] for m in trent if m["username"] == "trent")
        await world.add(OrgMembership(org_id=acme.id, user_id=trent_id, role="member"))
        await world.call(
            "PATCH",
            f"/api/orgs/{acme.id}/members/{trent_id}",
            by=alice,
            json={"role_id": foreign},
            expect=404,
        )
        # A row pointing across organizations (written past the API) grants nothing.
        async with world.factory() as db:
            row = (
                await db.execute(
                    select(OrgMembership).where(
                        OrgMembership.org_id == acme.id, OrgMembership.user_id == trent_id
                    )
                )
            ).scalar_one()
            row.role_id = foreign
            await db.commit()
        data = (
            await world.call("GET", f"/api/orgs/{acme.id}", by=await world.get(User, trent_id))
        ).json()["data"]
        assert data["permissions"] == []


# ---------------------------------------------------------------------------
# Cross-organization ids
# ---------------------------------------------------------------------------


class TestCrossOrganization:
    async def test_every_endpoint_refuses_the_other_organizations_ids(self, world: World) -> None:
        alice, zed = await world.user("alice"), await world.user("zed")
        acme = await world.org("Acme", alice)
        evil = await world.org("Evil", zed)
        a_unit = await _unit(world, acme, alice, "A")
        z_unit = await _unit(world, evil, zed, "Z")
        a_role = (
            await world.call(
                "POST",
                f"/api/orgs/{acme.id}/roles",
                by=alice,
                json={"name": "R", "permissions": []},
            )
        ).json()["data"]["id"]
        agent = await _shared_agent(world, alice, acme)
        model = ModelConfig(
            id=_id(), name="GPT", provider="openai", model_name="gpt", category="llm"
        )
        await world.add(model)
        await _enable_model_limits(world, acme)
        await _enable_model_limits(world, evil)

        # Zed, admin of Evil, aims at Acme's ids through Evil's paths.
        for method, path, body, code in (
            ("PATCH", f"/api/orgs/{evil.id}/units/{a_unit}", {"name": "x"}, 404),
            ("POST", f"/api/orgs/{evil.id}/units/{a_unit}/move", {"parent_id": None}, 404),
            ("POST", f"/api/orgs/{evil.id}/units/{z_unit}/move", {"parent_id": a_unit}, 404),
            ("DELETE", f"/api/orgs/{evil.id}/units/{a_unit}", None, 404),
            ("POST", f"/api/orgs/{evil.id}/units", {"name": "x", "parent_id": a_unit}, 404),
            ("PUT", f"/api/orgs/{evil.id}/members/{alice.id}/unit", {"unit_id": z_unit}, 404),
            ("PUT", f"/api/orgs/{evil.id}/members/{zed.id}/unit", {"unit_id": a_unit}, 404),
            ("PUT", f"/api/orgs/{evil.id}/roles/{a_role}", {"name": "x", "permissions": []}, 404),
            ("DELETE", f"/api/orgs/{evil.id}/roles/{a_role}", None, 404),
            ("PUT", f"/api/orgs/{evil.id}/scopes/agent/{agent.id}", {"unit_ids": []}, 404),
            ("PUT", f"/api/orgs/{evil.id}/model-limits/{model.id}", {"unit_ids": [a_unit]}, 404),
        ):
            await world.call(method, path, by=zed, json=body, expect=code)
        # And through Acme's own paths, where Zed is no member.
        for method, path, body in (
            ("GET", f"/api/orgs/{acme.id}/units", None),
            ("POST", f"/api/orgs/{acme.id}/units", {"name": "x"}),
            ("PATCH", f"/api/orgs/{acme.id}/units/{a_unit}", {"name": "x"}),
            ("DELETE", f"/api/orgs/{acme.id}/units/{a_unit}", None),
            ("GET", f"/api/orgs/{acme.id}/roles", None),
            ("PUT", f"/api/orgs/{acme.id}/roles/{a_role}", {"name": "x", "permissions": []}),
            ("PUT", f"/api/orgs/{acme.id}/scopes/agent/{agent.id}", {"unit_ids": [a_unit]}),
            ("PUT", f"/api/orgs/{acme.id}/model-limits/{model.id}", {"unit_ids": [a_unit]}),
            ("PUT", f"/api/orgs/{acme.id}/members/{alice.id}/unit", {"unit_id": None}),
        ):
            await world.call(method, path, by=zed, json=body, expect=403)
        # Alice's own resource limited to Evil's department: not found.
        await world.call(
            "PUT",
            f"/api/orgs/{acme.id}/scopes/agent/{agent.id}",
            by=alice,
            json={"unit_ids": [z_unit]},
            expect=404,
        )
        await world.call(
            "PUT",
            f"/api/orgs/{acme.id}/model-limits/{model.id}",
            by=alice,
            json={"unit_ids": [z_unit]},
            expect=404,
        )
        await world.call(
            "POST",
            f"/api/orgs/{acme.id}/members",
            by=alice,
            json={"username": "zed", "unit_id": z_unit},
            expect=404,
        )
        async with world.factory() as db:
            assert (await db.execute(select(func.count(OrgUnitGrant.id)))).scalar_one() == 0
            unit = await db.get(OrgUnit, a_unit)
            assert unit is not None and unit.name == "A" and unit.parent_id is None

    async def test_the_market_has_no_structure(self, world: World) -> None:
        from fim_one.web.platform import MARKET_ORG_ID

        root = await world.user("root", admin=True)
        await world.add(
            Organization(id=MARKET_ORG_ID, name="Market", slug="market", owner_id=root.id)
        )
        await world.add(OrgMembership(org_id=MARKET_ORG_ID, user_id=root.id, role="owner"))
        await world.call(
            "POST", f"/api/orgs/{MARKET_ORG_ID}/units", by=root, json={"name": "x"}, expect=400
        )
        await world.call(
            "POST",
            f"/api/orgs/{MARKET_ORG_ID}/roles",
            by=root,
            json={"name": "x", "permissions": []},
            expect=400,
        )


# ---------------------------------------------------------------------------
# The tree
# ---------------------------------------------------------------------------


class TestTree:
    async def test_create_rename_move_delete_are_recorded(self, world: World) -> None:
        alice = await world.user("alice")
        acme = await world.org("Acme", alice)
        t = await _three_level_tree(world, acme, alice)
        created = await world.events("org.unit_create")
        assert {r.target_id for r in created} == set(t.values())
        backend_row = next(r for r in created if r.target_id == t["backend"])
        assert backend_row.changes == {"parent": {"from": None, "to": "Engineering"}}

        await world.call(
            "PATCH", f"/api/orgs/{acme.id}/units/{t['sales']}", by=alice, json={"name": "Sales EU"}
        )
        await world.one(
            "org.unit_update",
            actor=alice,
            org=acme,
            target=("org_unit", t["sales"]),
            changes={"name": {"from": "Sales", "to": "Sales EU"}},
        )
        # Engineering (with Backend under it) goes under Sales.
        await world.call(
            "POST",
            f"/api/orgs/{acme.id}/units/{t['eng']}/move",
            by=alice,
            json={"parent_id": t["sales"]},
        )
        await world.one(
            "org.unit_move",
            actor=alice,
            org=acme,
            target=("org_unit", t["eng"]),
            changes={"parent": {"from": "HQ", "to": "Sales EU"}},
        )
        async with world.factory() as db:
            backend = await db.get(OrgUnit, t["backend"])
            assert backend is not None
            assert backend.path == f"/{t['hq']}/{t['sales']}/{t['eng']}/{t['backend']}/"
            assert backend.depth == 4

        await world.call(
            "POST",
            f"/api/orgs/{acme.id}/units/{t['eng']}/move",
            by=alice,
            json={"parent_id": t["backend"]},
            expect=400,
        )
        await world.call("DELETE", f"/api/orgs/{acme.id}/units/{t['eng']}", by=alice, expect=409)
        await world.call("DELETE", f"/api/orgs/{acme.id}/units/{t['backend']}", by=alice)
        await world.one("org.unit_delete", actor=alice, org=acme, target=("org_unit", t["backend"]))

        units = (await world.call("GET", f"/api/orgs/{acme.id}/units", by=alice)).json()["data"]
        assert [u["name"] for u in units] == ["HQ", "Sales EU", "Engineering"]

    async def test_depth_is_capped(self, world: World) -> None:
        from fim_one.web.api.org_structure import MAX_UNIT_DEPTH

        alice = await world.user("alice")
        acme = await world.org("Acme", alice)
        parent = None
        for i in range(MAX_UNIT_DEPTH):
            parent = await _unit(world, acme, alice, f"L{i}", parent)
        await world.call(
            "POST",
            f"/api/orgs/{acme.id}/units",
            by=alice,
            json={"name": "too deep", "parent_id": parent},
            expect=400,
        )

    async def test_a_department_with_members_or_limits_is_not_deleted(self, world: World) -> None:
        alice, carol = await world.user("alice"), await world.user("carol")
        acme = await world.org("Acme", alice, member=carol)
        unit = await _unit(world, acme, alice, "Ops")
        await _place(world, acme, alice, carol, unit)
        await world.one(
            "org.member_unit_change",
            actor=alice,
            org=acme,
            target=("user", carol.id),
            changes={"department": {"from": None, "to": "Ops"}},
        )
        await world.call("DELETE", f"/api/orgs/{acme.id}/units/{unit}", by=alice, expect=409)
        await _place(world, acme, alice, carol, None)
        agent = await _shared_agent(world, alice, acme)
        await _limit(world, acme, alice, "agent", agent.id, [unit])
        # Deleting the last department an agent is limited to would open it.
        await world.call("DELETE", f"/api/orgs/{acme.id}/units/{unit}", by=alice, expect=409)
        await _limit(world, acme, alice, "agent", agent.id, [])
        await world.call("DELETE", f"/api/orgs/{acme.id}/units/{unit}", by=alice)


# ---------------------------------------------------------------------------
# Department scopes at every entry
# ---------------------------------------------------------------------------


class TestDepartmentScope:
    async def _setup(self, world: World) -> dict[str, Any]:
        alice = await world.user("alice")
        bea = await world.user("bea")  # Backend
        sam = await world.user("sam")  # Sales
        nob = await world.user("nob")  # no department
        acme = await world.org("Acme", alice)
        await world.add(
            *(OrgMembership(org_id=acme.id, user_id=u.id, role="member") for u in (bea, sam, nob))
        )
        t = await _three_level_tree(world, acme, alice)
        await _place(world, acme, alice, bea, t["backend"])
        await _place(world, acme, alice, sam, t["sales"])
        agent = await _shared_agent(world, alice, acme, bea, sam, nob)
        return {
            "alice": alice,
            "bea": bea,
            "sam": sam,
            "nob": nob,
            "acme": acme,
            "t": t,
            "agent": agent,
        }

    async def test_a_grant_to_a_parent_reaches_its_subtree_and_not_its_siblings(
        self, world: World
    ) -> None:
        s = await self._setup(world)
        # Unlimited: everyone who subscribed sees it, as before departments.
        for u in ("bea", "sam", "nob"):
            assert s["agent"].id in await _visible_agent_ids(world, s[u])
        await _limit(world, s["acme"], s["alice"], "agent", s["agent"].id, [s["t"]["eng"]])
        await world.one(
            "org.resource_scope_change",
            actor=s["alice"],
            org=s["acme"],
            target=("agent", s["agent"].id),
            changes={"departments": {"from": None, "to": "Engineering"}},
        )
        assert s["agent"].id in await _visible_agent_ids(world, s["bea"])
        assert s["agent"].id not in await _visible_agent_ids(world, s["sam"])
        assert s["agent"].id not in await _visible_agent_ids(world, s["nob"])
        assert s["agent"].id in await _visible_agent_ids(world, s["alice"])  # the owner
        await world.call("GET", f"/api/agents/{s['agent'].id}", by=s["sam"], expect=404)

    async def test_chat_entry(self, world: World) -> None:
        from fim_one.core.assembly.errors import AssemblyRefusal

        s = await self._setup(world)
        await _limit(world, s["acme"], s["alice"], "agent", s["agent"].id, [s["t"]["eng"]])
        async with world.factory() as db:
            for name, allowed in (("bea", True), ("sam", False)):
                principal = await resolve_principal(db, user_id=s[name].id, auth=AuthMethod.SESSION)
                if allowed:
                    await authorize_entry(db, principal, ResourceKind.AGENT, s["agent"].id)
                else:
                    with pytest.raises(AssemblyRefusal) as refused:
                        await authorize_entry(db, principal, ResourceKind.AGENT, s["agent"].id)
                    assert refused.value.error_code == "resource_not_found"

    async def test_moving_a_member_or_a_department_takes_effect_at_once(self, world: World) -> None:
        s = await self._setup(world)
        await _limit(world, s["acme"], s["alice"], "agent", s["agent"].id, [s["t"]["eng"]])
        await _place(world, s["acme"], s["alice"], s["sam"], s["t"]["backend"])
        assert s["agent"].id in await _visible_agent_ids(world, s["sam"])
        # Backend leaves Engineering: its members lose the agent.
        await world.call(
            "POST",
            f"/api/orgs/{s['acme'].id}/units/{s['t']['backend']}/move",
            by=s["alice"],
            json={"parent_id": s["t"]["hq"]},
        )
        assert s["agent"].id not in await _visible_agent_ids(world, s["bea"])
        assert s["agent"].id not in await _visible_agent_ids(world, s["sam"])

    async def test_workflow_step_uses_the_authors_department(self, world: World) -> None:
        s = await self._setup(world)
        connector = Connector(
            id=_id(), user_id=s["alice"].id, name="CRM", visibility="org", org_id=s["acme"].id
        )
        await world.add(connector)
        await world.add(
            ResourceSubscription(
                user_id=s["sam"].id,
                resource_type="connector",
                resource_id=connector.id,
                org_id=s["acme"].id,
            )
        )
        await _limit(world, s["acme"], s["alice"], "connector", connector.id, [s["t"]["eng"]])
        workflow_id = _id()

        async def usable() -> bool:
            async with world.factory() as db:
                principal = await resolve_principal(
                    db, user_id=s["sam"].id, auth=AuthMethod.SESSION
                )
                ctx = CallContext(
                    principal=principal,
                    binding=Binding(kind="workflow", id=workflow_id, owner_id=s["sam"].id),
                    entry="workflow_node",
                )
                decision = await authorize_use(db, ctx, ResourceKind.CONNECTOR, [connector.id])
                return bool(decision.usable)

        assert not await usable()
        await _place(world, s["acme"], s["alice"], s["sam"], s["t"]["eng"])
        assert await usable()

    async def test_api_key(self, world: World) -> None:
        s = await self._setup(world)
        await _limit(world, s["acme"], s["alice"], "agent", s["agent"].id, [s["t"]["eng"]])
        for name, expected in (("bea", True), ("sam", False)):
            headers = await _api_key(world, s[name], "agents")
            resp = await world.client.get("/api/agents", headers=headers, params={"size": 100})
            assert resp.status_code == 200
            ids = {i["id"] for i in resp.json()["items"]}
            assert (s["agent"].id in ids) is expected

    async def test_market_browse_subscribe_and_dependencies(self, world: World) -> None:
        s = await self._setup(world)
        other = await _shared_agent(world, s["alice"], s["acme"], name="Other")
        await _limit(world, s["acme"], s["alice"], "agent", other.id, [s["t"]["eng"]])

        async def listed(user: User) -> set[str]:
            resp = await world.call(
                "GET",
                "/api/market",
                by=user,
                params={"scope": f"org:{s['acme'].id}", "resource_type": "agent"},
            )
            data = resp.json()["data"]
            items = data["items"] if isinstance(data, dict) else data
            return {i["id"] for i in items}

        assert other.id in await listed(s["bea"])
        assert other.id not in await listed(s["sam"])
        body = {"resource_type": "agent", "resource_id": other.id, "org_id": s["acme"].id}
        await world.call("POST", "/api/market/subscribe", by=s["sam"], json=body, expect=404)
        await world.call(
            "GET",
            "/api/market/dependencies",
            by=s["sam"],
            params={"resource_type": "agent", "resource_id": other.id},
            expect=404,
        )
        await world.call(
            "GET",
            "/api/market/dependencies",
            by=s["bea"],
            params={"resource_type": "agent", "resource_id": other.id},
        )

    async def test_publishing_with_a_scope_and_unpublishing_clears_it(self, world: World) -> None:
        alice = await world.user("alice")
        acme = await world.org("Acme", alice)
        await world.enable_module("skills")
        await world.enable_module("workflows")
        unit = await _unit(world, acme, alice, "Eng")
        rows: dict[str, tuple[Any, str]] = {
            "agent": (Agent(id=_id(), user_id=alice.id, name="A"), "agents"),
            "connector": (Connector(id=_id(), user_id=alice.id, name="C"), "connectors"),
            "mcp_server": (
                MCPServer(
                    id=_id(),
                    user_id=alice.id,
                    name="M",
                    transport="sse",
                    url="https://mcp.example.test/sse",
                ),
                "mcp-servers",
            ),
            "skill": (Skill(id=_id(), user_id=alice.id, name="S", content="x"), "skills"),
            "workflow": (Workflow(id=_id(), user_id=alice.id, name="W", blueprint={}), "workflows"),
        }
        for kind, (row, prefix) in rows.items():
            await world.add(row)
            await world.call(
                "POST",
                f"/api/{prefix}/{row.id}/publish",
                by=alice,
                json={"scope": "org", "org_id": acme.id, "unit_ids": [unit]},
            )
            written = [
                r for r in await world.events("org.resource_scope_change") if r.target_id == row.id
            ]
            assert len(written) == 1 and written[0].target_type == kind
            assert written[0].changes == {"departments": {"from": None, "to": "Eng"}}
            got = await world.call("GET", f"/api/orgs/{acme.id}/scopes/{kind}/{row.id}", by=alice)
            assert got.json()["data"]["unit_ids"] == [unit]
            await world.call("POST", f"/api/{prefix}/{row.id}/unpublish", by=alice)
        async with world.factory() as db:
            assert (await db.execute(select(func.count(OrgUnitGrant.id)))).scalar_one() == 0

    async def test_republishing_without_departments_keeps_them(self, world: World) -> None:
        alice = await world.user("alice")
        acme = await world.org("Acme", alice)
        unit = await _unit(world, acme, alice, "Eng")
        agent = Agent(id=_id(), user_id=alice.id, name="A")
        await world.add(agent)
        publish = f"/api/agents/{agent.id}/publish"
        scope = f"/api/orgs/{acme.id}/scopes/agent/{agent.id}"
        await world.call(
            "POST", publish, by=alice, json={"scope": "org", "org_id": acme.id, "unit_ids": [unit]}
        )
        await world.call("POST", publish, by=alice, json={"scope": "org", "org_id": acme.id})
        assert (await world.call("GET", scope, by=alice)).json()["data"]["unit_ids"] == [unit]
        await world.call(
            "POST", publish, by=alice, json={"scope": "org", "org_id": acme.id, "unit_ids": []}
        )
        assert (await world.call("GET", scope, by=alice)).json()["data"]["unit_ids"] == []

    async def test_an_agent_limited_to_departments_is_not_bound_to_an_embed_key(
        self, world: World
    ) -> None:
        from fim_one.web.api.embed_keys import _bindable_clause

        s = await self._setup(world)
        open_agent = await _shared_agent(world, s["alice"], s["acme"], name="Open")
        await _limit(world, s["acme"], s["alice"], "agent", s["agent"].id, [s["t"]["eng"]])
        async with world.factory() as db:
            ids = set(
                (await db.execute(select(Agent.id).where(_bindable_clause(s["acme"].id))))
                .scalars()
                .all()
            )
        assert open_agent.id in ids and s["agent"].id not in ids


# ---------------------------------------------------------------------------
# Model limits
# ---------------------------------------------------------------------------


class TestModelLimits:
    async def test_a_limit_says_nothing_about_other_models(self, world: World) -> None:
        alice, bea, sam = (
            await world.user("alice"),
            await world.user("bea"),
            await world.user("sam"),
        )
        acme = await world.org("Acme", alice, member=bea)
        await world.add(OrgMembership(org_id=acme.id, user_id=sam.id, role="member"))
        eng = await _unit(world, acme, alice, "Eng")
        sales = await _unit(world, acme, alice, "Sales")
        await _place(world, acme, alice, bea, eng)
        await _place(world, acme, alice, sam, sales)
        for_eng, for_sales, free = (
            ModelConfig(id=_id(), name=n, provider="openai", model_name=n, category="llm")
            for n in ("eng", "sales", "free")
        )
        await world.add(for_eng, for_sales, free)
        await _enable_model_limits(world, acme)

        async def limit(model: ModelConfig, unit: str) -> None:
            await world.call(
                "PUT",
                f"/api/orgs/{acme.id}/model-limits/{model.id}",
                by=alice,
                json={"unit_ids": [unit]},
            )

        # One limited: the others stay with everybody.
        await limit(for_eng, eng)
        assert await _models(world, bea) == {for_eng.id, for_sales.id, free.id}
        assert await _models(world, sam) == {for_sales.id, free.id}
        # Two limited apart: neither department sees the other's.
        await limit(for_sales, sales)
        assert await _models(world, bea) == {for_eng.id, free.id}
        assert await _models(world, sam) == {for_sales.id, free.id}

    async def test_a_limited_model_is_hidden_and_refused_outside_its_departments(
        self, world: World
    ) -> None:
        from fim_one.web.deps import ModelNotAvailableError, refuse_limited_models

        alice, bea, sam, outsider = (
            await world.user("alice"),
            await world.user("bea"),
            await world.user("sam"),
            await world.user("outsider"),
        )
        acme = await world.org("Acme", alice, member=bea)
        await world.add(OrgMembership(org_id=acme.id, user_id=sam.id, role="member"))
        eng = await _unit(world, acme, alice, "Eng")
        await _place(world, acme, alice, bea, eng)
        model = ModelConfig(
            id=_id(), name="Big", provider="openai", model_name="big", category="llm"
        )
        await world.add(model)
        await _enable_model_limits(world, acme)

        async def listed(user: User) -> bool:
            data = (await world.call("GET", "/api/models", by=user)).json()["data"]
            return model.id in {m["id"] for m in data}

        assert await listed(sam)
        await world.call(
            "PUT",
            f"/api/orgs/{acme.id}/model-limits/{model.id}",
            by=alice,
            json={"unit_ids": [eng]},
        )
        await world.one(
            "org.model_limit_change",
            actor=alice,
            org=acme,
            target=("model_config", model.id),
            changes={"departments": {"from": None, "to": "Eng"}},
        )
        assert await listed(bea)
        assert not await listed(sam)
        assert await listed(outsider)  # another organization's rule does not reach them
        await world.call("GET", f"/api/models/{model.id}", by=sam, expect=404)

        # Choosing it for an agent, and running an agent that chose it.
        await world.call(
            "POST",
            "/api/agents",
            by=sam,
            json={"name": "x", "model_config_json": {"model_config_id": model.id}},
            expect=403,
        )
        async with world.factory() as db:

            def agent(owner: User) -> dict[str, Any]:
                return {
                    "owner_user_id": owner.id,
                    "model_config_json": {"model_config_id": model.id},
                }

            await refuse_limited_models(db, agent(bea), bea.id)
            # The one running the agent decides, whoever owns it.
            with pytest.raises(ModelNotAvailableError):
                await refuse_limited_models(db, agent(bea), sam.id)
            await refuse_limited_models(db, agent(sam), bea.id)
            await refuse_limited_models(db, agent(sam), outsider.id)
            # And through the runtime every chat turn and workflow agent step uses.
            from fim_one.web.services.agent_runtime import resolve_models

            with pytest.raises(ModelNotAvailableError):
                await resolve_models(agent(bea), db, acting_user_id=sam.id)

        listing = (await world.call("GET", f"/api/orgs/{acme.id}/model-limits", by=alice)).json()
        assert next(m for m in listing["data"] if m["model_config_id"] == model.id)["unit_ids"] == [
            eng
        ]
        await world.call(
            "PUT", f"/api/orgs/{acme.id}/model-limits/{model.id}", by=alice, json={"unit_ids": []}
        )
        assert await listed(sam)

    async def test_a_users_own_model_cannot_be_limited(self, world: World) -> None:
        alice = await world.user("alice")
        acme = await world.org("Acme", alice)
        unit = await _unit(world, acme, alice, "Eng")
        own = ModelConfig(
            id=_id(),
            user_id=alice.id,
            name="Mine",
            provider="openai",
            model_name="m",
            category="llm",
        )
        await world.add(own)
        await _enable_model_limits(world, acme)
        await world.call(
            "PUT",
            f"/api/orgs/{acme.id}/model-limits/{own.id}",
            by=alice,
            json={"unit_ids": [unit]},
            expect=404,
        )

    async def test_limits_need_a_platform_administrators_switch(self, world: World) -> None:
        """Anyone can create an organization and add anyone to it: on its own
        that takes no model away from anybody (review finding P1)."""
        from fim_one.web.deps import refuse_limited_models

        root = await world.user("root", admin=True)
        alice, victim, bob, mallory = (
            await world.user("alice"),
            await world.user("victim"),
            await world.user("bob"),
            await world.user("mallory"),
        )
        acme = await world.org("Acme", alice, member=victim)
        await world.add(OrgMembership(org_id=acme.id, user_id=bob.id, role="member"))
        model = ModelConfig(
            id=_id(), name="Big", provider="openai", model_name="big", category="llm"
        )
        await world.add(model)

        evil = (await world.call("POST", "/api/orgs", by=mallory, json={"name": "Evil"})).json()[
            "data"
        ]
        await world.call(
            "POST", f"/api/orgs/{evil['id']}/members", by=mallory, json={"username": "victim"}
        )
        unit = (
            await world.call(
                "POST", f"/api/orgs/{evil['id']}/units", by=mallory, json={"name": "X"}
            )
        ).json()["data"]["id"]
        # Off: the owner can neither switch it on nor set a limit.
        await world.call(
            "PUT",
            f"/api/orgs/{evil['id']}",
            by=mallory,
            json={"model_limits_enabled": True},
            expect=403,
        )
        await world.call(
            "PUT",
            f"/api/orgs/{evil['id']}/model-limits/{model.id}",
            by=mallory,
            json={"unit_ids": [unit]},
            expect=403,
        )
        assert model.id in await _models(world, victim)

        # Switched on by a platform administrator (audited), the limit applies
        # to Evil's members only, and to the person running an agent only.
        await world.call(
            "PUT",
            f"/api/admin/organizations/{evil['id']}",
            by=root,
            json={"model_limits_enabled": True},
        )
        switched = await world.events("org.admin_update")
        assert switched[-1].changes == {"model_limits_enabled": {"from": False, "to": True}}
        await world.call(
            "PUT",
            f"/api/orgs/{evil['id']}/model-limits/{model.id}",
            by=mallory,
            json={"unit_ids": [unit]},
        )
        assert model.id not in await _models(world, victim)
        assert model.id in await _models(world, bob)
        cfg = {"owner_user_id": victim.id, "model_config_json": {"model_config_id": model.id}}
        async with world.factory() as db:
            await refuse_limited_models(db, cfg, bob.id)
        # Switched off again, the stored limit no longer applies.
        await world.call(
            "PUT",
            f"/api/admin/organizations/{evil['id']}",
            by=root,
            json={"model_limits_enabled": False},
        )
        assert model.id in await _models(world, victim)

    async def test_naming_a_limited_model_inline_is_refused_too(self, world: World) -> None:
        """Review finding P2: an inline ``model_name`` goes to the platform's endpoint."""
        from fim_one.web.deps import ModelNotAvailableError, refuse_limited_models

        alice, sam = await world.user("alice"), await world.user("sam")
        acme = await world.org("Acme", alice, member=sam)
        model = ModelConfig(
            id=_id(), name="Big", provider="openai", model_name="big", category="llm"
        )
        # An administrator's configuration with no provider of its own.
        bare = ModelConfig(id=_id(), name="NoProv", provider="", model_name="np", category="llm")
        await world.add(model, bare)
        await _enable_model_limits(world, acme)
        eng = await _unit(world, acme, alice, "Eng")
        for limited in (model, bare):
            await world.call(
                "PUT",
                f"/api/orgs/{acme.id}/model-limits/{limited.id}",
                by=alice,
                json={"unit_ids": [eng]},
            )
        # Every spelling the platform's endpoint would answer with that model,
        # whatever provider the inline settings name (second review, H2).
        for inline in (
            {"model_name": "big"},
            {"model": "big"},
            {"model_name": " big "},
            {"model_name": "BIG"},
            {"model_name": "openai/big"},
            {"model_name": "big", "provider": "openai"},
            {"model_name": "big", "provider": "deepseek"},
            {"model_name": "big", "provider": "anthropic"},
            {"model_name": "np", "provider": "openai"},
        ):
            await world.call(
                "POST",
                "/api/agents",
                by=sam,
                json={"name": "y", "model_config_json": inline},
                expect=403,
            )
            async with world.factory() as db:
                with pytest.raises(ModelNotAvailableError):
                    await refuse_limited_models(
                        db, {"owner_user_id": alice.id, "model_config_json": inline}, sam.id
                    )
        # A user's own endpoint with its own key is not the platform's model.
        async with world.factory() as db:
            await refuse_limited_models(
                db,
                {
                    "model_config_json": {
                        "model_name": "big",
                        "base_url": "https://llm.example.test/v1",
                        "api_key": "k",
                    }
                },
                sam.id,
            )
        # Changing an existing agent to the inline name is refused as well.
        agent = (await world.call("POST", "/api/agents", by=sam, json={"name": "z"})).json()["data"]
        await world.call(
            "PUT",
            f"/api/agents/{agent['id']}",
            by=sam,
            json={"model_config_json": {"model_name": "big"}},
            expect=403,
        )

    async def test_the_switch_takes_true_or_false_and_the_listing_says_it(
        self, world: World
    ) -> None:
        root, alice = await world.user("root", admin=True), await world.user("alice")
        acme = await world.org("Acme", alice)
        model = ModelConfig(id=_id(), name="Big", provider="openai", model_name="b", category="llm")
        await world.add(model)
        await world.call(
            "PUT",
            f"/api/admin/organizations/{acme.id}",
            by=root,
            json={"model_limits_enabled": None},
            expect=422,
        )
        listing = (await world.call("GET", f"/api/orgs/{acme.id}/model-limits", by=alice)).json()
        assert {m["enabled"] for m in listing["data"]} == {False}
        await _enable_model_limits(world, acme)
        listing = (await world.call("GET", f"/api/orgs/{acme.id}/model-limits", by=alice)).json()
        assert {m["enabled"] for m in listing["data"]} == {True}

    async def test_an_organization_with_limits_allows_only_configured_models_inline(
        self, world: World
    ) -> None:
        """Third review: a name list cannot know a gateway's aliases, so in an
        organization with model limits an inline name that goes to the
        platform's endpoint must be one the platform configured."""
        from fim_one.core.assembly.org_units import UNKNOWN_MODEL, model_choice_refused
        from fim_one.web.deps import ModelNotAvailableError, refuse_limited_models

        alice, sam, eva, out = (
            await world.user("alice"),
            await world.user("sam"),
            await world.user("eva"),
            await world.user("out"),
        )
        acme = await world.org("Acme", alice, member=sam)
        await world.add(OrgMembership(org_id=acme.id, user_id=eva.id, role="member"))
        await _enable_model_limits(world, acme)
        models = [
            ModelConfig(id=_id(), name="Big", provider="openai", model_name="big", category="llm"),
            ModelConfig(id=_id(), name="NoProv", provider="", model_name="np", category="llm"),
            ModelConfig(
                id=_id(), name="Pref", provider="openai", model_name="openai/Pref-M", category="llm"
            ),
            ModelConfig(
                id=_id(), name="Upper", provider="openai", model_name="UPPER", category="llm"
            ),
            ModelConfig(
                id=_id(), name="Tag", provider="openai", model_name="llama3:latest", category="llm"
            ),
        ]
        await world.add(*models)
        eng = await _unit(world, acme, alice, "Eng")
        await _place(world, acme, alice, eva, eng)
        for m in models:
            await world.call(
                "PUT",
                f"/api/orgs/{acme.id}/model-limits/{m.id}",
                by=alice,
                json={"unit_ids": [eng]},
            )
        matching = [
            {"model_name": "big"},
            {"model": "big"},
            {"model_name": " big "},
            {"model_name": "BIG"},
            {"model_name": "\tbig\n"},
            {"model_name": "ＢＩＧ"},
            {"model_name": "openai/big"},
            {"model_name": "OPENAI/BIG"},
            {"model_name": "openai/openai/big"},
            {"model_name": "azure/big"},
            {"model_name": "bedrock/big"},
            {"model_name": "vertex_ai/big"},
            {"model_name": "openrouter/openai/big"},
            {"model_name": "big:latest"},
            {"model_name": "big", "provider": "deepseek"},
            {"model_name": "big", "provider": "anthropic"},
            {"model_name": "np", "provider": "openai"},
            {"model_name": "pref-m"},
            {"model_name": "openai/pref-m"},
            {"model_name": "upper"},
            {"model_name": "llama3"},
            {"model_name": "LLAMA3:LATEST"},
        ]
        unknown = [
            {"model_name": "BİG"},
            {"model_name": "b\u200big"},
            {"model_name": "small"},
            {"model_name": "small", "model": "big"},
            {"model_name": "ollama/llama3.1"},
        ]
        for inline in matching + unknown:
            # Sam is outside Eng: every spelling is refused, by its limit or as unknown.
            await world.call(
                "POST",
                "/api/agents",
                by=sam,
                json={"name": "x", "model_config_json": inline},
                expect=403,
            )
            async with world.factory() as db:
                with pytest.raises(ModelNotAvailableError):
                    await refuse_limited_models(db, {"model_config_json": inline}, sam.id)
                # Eva is in Eng: the configured spellings pass, unknown names do not.
                expected = UNKNOWN_MODEL if inline in unknown else None
                assert await model_choice_refused(db, inline, eva.id) == expected, inline
                # Out is in no organization with limits: nothing changes for them.
                assert await model_choice_refused(db, inline, out.id) is None, inline
        # Eva's own endpoint and key are her business.
        async with world.factory() as db:
            own = {
                "model_name": "anything",
                "base_url": "https://llm.example.test/v1",
                "api_key": "k",
            }
            assert await model_choice_refused(db, own, sam.id) is None
        refused = await world.call(
            "POST",
            "/api/agents",
            by=eva,
            json={"name": "u", "model_config_json": {"model_name": "small"}},
            expect=403,
        )
        assert "choose a model from the model list" in refused.json()["detail"]
        await world.call(
            "POST",
            "/api/agents",
            by=eva,
            json={"name": "k", "model_config_json": {"model_name": "azure/big"}},
        )

    async def test_a_matched_inline_name_is_sent_as_the_configuration_names_it(
        self, world: World
    ) -> None:
        """Fourth review: what is checked is what is sent. In an organization
        with model limits an inline name must match one configuration, and
        the request, and the stored agent, carry that configuration's name."""
        from fim_one.web.api.chat import _resolve_llm
        from fim_one.web.deps import ModelNotAvailableError, refuse_limited_models

        alice, sam, free = (
            await world.user("alice"),
            await world.user("sam"),
            await world.user("free"),
        )
        acme = await world.org("Acme", alice, member=sam)
        await _enable_model_limits(world, acme)
        small = ModelConfig(
            id=_id(), name="L3", provider="openai", model_name="llama3", category="llm"
        )
        big = ModelConfig(
            id=_id(), name="L3-70", provider="openai", model_name="llama3:70b", category="llm"
        )
        gpt = ModelConfig(
            id=_id(), name="G", provider="openai", model_name="gpt-4o", category="llm"
        )
        await world.add(small, big, gpt)
        eng = await _unit(world, acme, alice, "Eng")
        await world.call(
            "PUT",
            f"/api/orgs/{acme.id}/model-limits/{big.id}",
            by=alice,
            json={"unit_ids": [eng]},
        )
        sent_as = {
            "llama3": "llama3",
            "llama3:latest": "llama3",
            "vendora/llama3": "llama3",
            "llama3:70b/llama3": "llama3",
            "azure/gpt-4o": "gpt-4o",
            "GPT-4O": "gpt-4o",
            "ｇｐｔ－４ｏ": "gpt-4o",
        }
        refused = [
            "llama3:70b",
            "llama3:70b:latest",
            "LLAMA3:70B",
            "gpt-4o/../llama3:70b",
            "llama3:70b-instruct",
            "llama3-70b",
            "mystery",
        ]
        for written, canonical in sent_as.items():
            created = await world.call(
                "POST",
                "/api/agents",
                by=sam,
                json={"name": "x", "model_config_json": {"model_name": written}},
            )
            stored = created.json()["data"]["model_config_json"]
            assert stored["model_name"] == canonical, written
            assert stored["provider"] == "openai", written
            cfg = {"owner_user_id": sam.id, "model_config_json": {"model_name": written}}
            async with world.factory() as db:
                await refuse_limited_models(db, cfg, sam.id)
                llm = await _resolve_llm(cfg, db)
            assert getattr(llm, "model_id", None) == canonical, written
        for written in refused:
            await world.call(
                "POST",
                "/api/agents",
                by=sam,
                json={"name": "x", "model_config_json": {"model_name": written}},
                expect=403,
            )
            async with world.factory() as db:
                with pytest.raises(ModelNotAvailableError):
                    await refuse_limited_models(
                        db, {"model_config_json": {"model_name": written}}, sam.id
                    )
        # Two configurations of one name: ambiguous, so refused.
        await world.add(
            ModelConfig(id=_id(), name="G2", provider="openai", model_name="GPT-4o", category="llm")
        )
        await world.call(
            "POST",
            "/api/agents",
            by=sam,
            json={"name": "x", "model_config_json": {"model_name": "gpt-4o"}},
            expect=403,
        )
        # Outside organizations with limits, the settings are left as written.
        created = await world.call(
            "POST",
            "/api/agents",
            by=free,
            json={"name": "x", "model_config_json": {"model_name": "vendora/llama3"}},
        )
        assert created.json()["data"]["model_config_json"]["model_name"] == "vendora/llama3"
        cfg = {"owner_user_id": free.id, "model_config_json": {"model_name": "mystery"}}
        async with world.factory() as db:
            await refuse_limited_models(db, cfg, free.id)
            llm = await _resolve_llm(cfg, db)
        assert getattr(llm, "model_id", None) == "mystery"

    async def test_an_organization_with_the_switch_on_but_no_limit_changes_nothing(
        self, world: World
    ) -> None:
        from fim_one.core.assembly.org_units import model_choice_refused

        alice, sam = await world.user("alice"), await world.user("sam")
        acme = await world.org("Acme", alice, member=sam)
        await _enable_model_limits(world, acme)
        async with world.factory() as db:
            assert await model_choice_refused(db, {"model_name": "small"}, sam.id) is None
        await world.call(
            "POST",
            "/api/agents",
            by=sam,
            json={"name": "x", "model_config_json": {"model_name": "small"}},
        )


# ---------------------------------------------------------------------------
# Narrow manager roles (review finding P3)
# ---------------------------------------------------------------------------


class TestNarrowManagers:
    async def test_a_members_and_departments_manager_handles_plain_members(
        self, world: World
    ) -> None:
        alice, hr, bea = await world.user("alice"), await world.user("hr"), await world.user("bea")
        await world.user("newbie")
        acme = await world.org("Acme", alice, member=bea)
        role = OrgRole(
            id=_id(),
            org_id=acme.id,
            name="HR",
            permissions=[perms.MEMBERS_MANAGE, perms.DEPARTMENTS_MANAGE],
        )
        await world.add(role)
        await world.add(
            OrgMembership(org_id=acme.id, user_id=hr.id, role="member", role_id=role.id)
        )
        eng = await _unit(world, acme, hr, "Eng")
        await _place(world, acme, hr, bea, eng)
        await world.call("POST", f"/api/orgs/{acme.id}/members", by=hr, json={"username": "newbie"})
        await _place(world, acme, hr, hr, eng)
        await world.call("DELETE", f"/api/orgs/{acme.id}/members/{bea.id}", by=hr)
        # Still no admin, nor anyone holding a point HR lacks.
        await world.call(
            "POST",
            f"/api/orgs/{acme.id}/members",
            by=hr,
            json={"username": "bea", "role": "admin"},
            expect=403,
        )


# ---------------------------------------------------------------------------
# Concurrency (review findings P4, P5, P5b)
# ---------------------------------------------------------------------------


class TestConcurrency:
    async def test_two_crossing_moves_do_not_make_a_cycle(self, world: World) -> None:
        import asyncio

        alice = await world.user("alice")
        acme = await world.org("Acme", alice)
        a = await _unit(world, acme, alice, "A")
        b = await _unit(world, acme, alice, "B")
        results = await asyncio.gather(
            world.call(
                "POST",
                f"/api/orgs/{acme.id}/units/{a}/move",
                by=alice,
                json={"parent_id": b},
                expect=(200, 400),
            ),
            world.call(
                "POST",
                f"/api/orgs/{acme.id}/units/{b}/move",
                by=alice,
                json={"parent_id": a},
                expect=(200, 400),
            ),
        )
        assert sorted(r.status_code for r in results) == [200, 400]
        listed = (await world.call("GET", f"/api/orgs/{acme.id}/units", by=alice)).json()["data"]
        assert len(listed) == 2
        async with world.factory() as db:
            rows = (
                (await db.execute(select(OrgUnit).where(OrgUnit.org_id == acme.id))).scalars().all()
            )
        top = [u for u in rows if u.parent_id is None]
        assert len(top) == 1
        child = next(u for u in rows if u.parent_id is not None)
        assert child.path == f"{top[0].path}{child.id}/" and child.depth == 2

    async def test_a_scope_and_a_department_delete_at_once(self, world: World) -> None:
        import asyncio

        alice, bea, sam = (
            await world.user("alice"),
            await world.user("bea"),
            await world.user("sam"),
        )
        acme = await world.org("Acme", alice, member=bea)
        await world.add(OrgMembership(org_id=acme.id, user_id=sam.id, role="member"))
        eng = await _unit(world, acme, alice, "Eng")
        agent = await _shared_agent(world, bea, acme, sam, name="Secret")
        results = await asyncio.gather(
            world.call(
                "PUT",
                f"/api/orgs/{acme.id}/scopes/agent/{agent.id}",
                by=bea,
                json={"unit_ids": [eng]},
                expect=(200, 404),
            ),
            world.call("DELETE", f"/api/orgs/{acme.id}/units/{eng}", by=alice, expect=(200, 409)),
        )
        scope, deleted = (r.status_code for r in results)
        async with world.factory() as db:
            grants = (
                (await db.execute(select(OrgUnitGrant).where(OrgUnitGrant.subject_id == agent.id)))
                .scalars()
                .all()
            )
            unit = await db.get(OrgUnit, eng)
        # Either the scope was written and the department stayed, or the
        # department went first and the scope was refused: never the agent
        # open to everyone with its department gone.
        assert (scope, deleted) in ((200, 409), (404, 200))
        if scope == 200:
            assert unit is not None and len(grants) == 1
            assert agent.id not in await _visible_agent_ids(world, sam)
        else:
            assert unit is None and grants == []

    async def test_two_publishes_into_one_organization_at_once(self, world: World) -> None:
        """Publishing with departments locks the organization's row while its
        grants reference that row (KEY SHARE): the lock must not conflict
        with that, or two publishes deadlock on PostgreSQL (second review)."""
        import asyncio

        alice, bea = await world.user("alice"), await world.user("bea")
        acme = await world.org("Acme", alice, member=bea)
        eng = await _unit(world, acme, alice, "Eng")
        a1 = Agent(id=_id(), user_id=alice.id, name="a1")
        a2 = Agent(id=_id(), user_id=bea.id, name="a2")
        await world.add(a1, a2)
        body = {"scope": "org", "org_id": acme.id, "unit_ids": [eng]}
        for _ in range(5):
            results = await asyncio.gather(
                world.call("POST", f"/api/agents/{a1.id}/publish", by=alice, json=body),
                world.call("POST", f"/api/agents/{a2.id}/publish", by=bea, json=body),
            )
            assert [r.status_code for r in results] == [200, 200]
            await world.call("POST", f"/api/agents/{a1.id}/unpublish", by=alice)
            await world.call("POST", f"/api/agents/{a2.id}/unpublish", by=bea)

    async def test_a_provider_change_and_a_sign_in_that_links_do_not_deadlock(
        self, world: World
    ) -> None:
        """Third review: changing a provider locks its row and then the
        organization; a sign-in with a groups claim locks the organization
        and then links the account, whose foreign key takes KEY SHARE on
        the provider's row. The provider's lock must not conflict with
        that (FOR NO KEY UPDATE), or PostgreSQL detects a deadlock."""
        import asyncio

        if world.backend == "sqlite":
            pytest.skip("row locks are PostgreSQL only")
        from fim_one.db.models.identity import ExternalIdentity, IdentityProvider
        from fim_one.web.api.identity_providers import _load, _lock_provider_org
        from fim_one.web.api.org_structure import _lock_org

        root = await world.user("root", admin=True)
        alice, carl = await world.user("alice"), await world.user("carl")
        acme = await world.org("Acme", alice)
        provider = IdentityProvider(
            id=_id(),
            org_id=acme.id,
            provider_type="oidc",
            name="idp",
            config={"groups_claim": "groups"},
        )
        await world.add(provider)
        async with world.factory() as change, world.factory() as sign_in:
            # The change (update_identity_provider): the provider's row first ...
            locked = await _load(provider.id, root, change, for_update=True)
            # ... while a sign-in already holds the organization's lock.
            await _lock_org(sign_in, acme.id)

            async def link() -> None:
                sign_in.add(
                    ExternalIdentity(user_id=carl.id, provider_id=provider.id, subject="s1")
                )
                await sign_in.flush()
                await sign_in.commit()

            async def then_the_org() -> None:
                await asyncio.sleep(0.3)
                await _lock_provider_org(change, locked)
                await change.commit()

            await asyncio.wait_for(asyncio.gather(link(), then_the_org()), 30)
        async with world.factory() as db:
            linked = (
                await db.execute(
                    select(func.count(ExternalIdentity.id)).where(
                        ExternalIdentity.provider_id == provider.id
                    )
                )
            ).scalar_one()
        assert linked == 1

    async def test_a_delete_that_passed_its_check_does_not_drop_a_new_scope(
        self, world: World
    ) -> None:
        """The emptiness check and the delete are two statements; the foreign
        key refuses the delete rather than cascade to a grant written between."""
        import asyncio

        from sqlalchemy import delete as sa_delete
        from sqlalchemy.exc import DBAPIError

        alice = await world.user("alice")
        acme = await world.org("Acme", alice)
        eng = await _unit(world, acme, alice, "Eng")
        agent_id = _id()
        async with world.factory() as writer, world.factory() as deleter:
            writer.add(
                OrgUnitGrant(org_id=acme.id, subject_type="agent", subject_id=agent_id, unit_id=eng)
            )
            await writer.flush()
            seen = (
                await deleter.execute(
                    select(func.count(OrgUnitGrant.id)).where(OrgUnitGrant.unit_id == eng)
                )
            ).scalar_one()
            assert seen == 0

            async def do_delete() -> None:
                await deleter.execute(sa_delete(OrgUnit).where(OrgUnit.id == eng))
                await deleter.commit()

            task = asyncio.create_task(do_delete())
            await asyncio.sleep(0.3)
            await writer.commit()
            with pytest.raises(DBAPIError):
                await asyncio.wait_for(task, 30)
        async with world.factory() as db:
            left = (
                await db.execute(
                    select(func.count(OrgUnitGrant.id)).where(OrgUnitGrant.subject_id == agent_id)
                )
            ).scalar_one()
            assert left == 1 and await db.get(OrgUnit, eng) is not None


# ---------------------------------------------------------------------------
# Nothing left behind
# ---------------------------------------------------------------------------


class TestCleanup:
    async def test_deleting_the_organization(self, world: World) -> None:
        alice, bea = await world.user("alice"), await world.user("bea")
        acme = await world.org("Acme", alice, member=bea)
        unit = await _unit(world, acme, alice, "Eng")
        await _place(world, acme, alice, bea, unit)
        await world.call(
            "POST", f"/api/orgs/{acme.id}/roles", by=alice, json={"name": "R", "permissions": []}
        )
        agent = await _shared_agent(world, alice, acme, bea)
        await _limit(world, acme, alice, "agent", agent.id, [unit])
        model = ModelConfig(id=_id(), name="Big", provider="openai", model_name="b", category="llm")
        await world.add(model)
        await _enable_model_limits(world, acme)
        await world.call(
            "PUT",
            f"/api/orgs/{acme.id}/model-limits/{model.id}",
            by=alice,
            json={"unit_ids": [unit]},
        )
        await world.call("DELETE", f"/api/orgs/{acme.id}", by=alice)
        async with world.factory() as db:
            for table in (OrgUnit.id, OrgRole.id, OrgUnitGrant.id, OrgMembership.id):
                assert (await db.execute(select(func.count(table)))).scalar_one() == 0, table

    async def test_deleting_the_user(self, world: World) -> None:
        from fim_one.web.services.user_deletion import purge_user_data

        alice, bea = await world.user("alice"), await world.user("bea")
        acme = await world.org("Acme", alice, member=bea)
        unit = await _unit(world, acme, alice, "Eng")
        await _place(world, acme, alice, bea, unit)
        agent = await _shared_agent(world, bea, acme, alice)
        await _limit(world, acme, bea, "agent", agent.id, [unit])
        async with world.factory() as db:
            await purge_user_data(db, bea.id)
            await db.commit()
        async with world.factory() as db:
            assert (await db.execute(select(func.count(OrgUnitGrant.id)))).scalar_one() == 0
            members = (
                (await db.execute(select(OrgMembership).where(OrgMembership.org_id == acme.id)))
                .scalars()
                .all()
            )
            assert [m.user_id for m in members] == [alice.id]
            assert await db.get(OrgUnit, unit) is not None

    async def test_removing_a_member_drops_their_placement(self, world: World) -> None:
        alice, bea = await world.user("alice"), await world.user("bea")
        acme = await world.org("Acme", alice, member=bea)
        unit = await _unit(world, acme, alice, "Eng")
        await _place(world, acme, alice, bea, unit)
        await world.call("DELETE", f"/api/orgs/{acme.id}/members/{bea.id}", by=alice)
        # The department is empty again and can go.
        await world.call("DELETE", f"/api/orgs/{acme.id}/units/{unit}", by=alice)


# ---------------------------------------------------------------------------
# API keys
# ---------------------------------------------------------------------------


class TestApiKeys:
    async def test_scoped_keys_cannot_reach_the_new_endpoints(self, world: World) -> None:
        alice = await world.user("alice")
        acme = await world.org("Acme", alice)
        unit = await _unit(world, acme, alice, "Eng")
        for scopes in ("chat", "agents", "kb", "connectors", "admin", "chat,agents,kb,connectors"):
            headers = await _api_key(world, alice, scopes)
            for method, path, body in (
                ("GET", f"/api/orgs/{acme.id}/units", None),
                ("POST", f"/api/orgs/{acme.id}/units", {"name": "x"}),
                ("POST", f"/api/orgs/{acme.id}/roles", {"name": "x", "permissions": []}),
                ("PUT", f"/api/orgs/{acme.id}/members/{alice.id}/unit", {"unit_id": unit}),
                ("GET", f"/api/orgs/{acme.id}/model-limits", None),
            ):
                resp = await world.client.request(method, path, headers=headers, json=body)
                assert resp.status_code == 403, (scopes, method, path, resp.text)

    async def test_an_unrestricted_key_acts_as_its_owner(self, world: World) -> None:
        alice, carol = await world.user("alice"), await world.user("carol")
        acme = await world.org("Acme", alice, member=carol)
        owner_key = await _api_key(world, alice, None)
        member_key = await _api_key(world, carol, None)
        resp = await world.client.post(
            f"/api/orgs/{acme.id}/units", headers=owner_key, json={"name": "Eng"}
        )
        assert resp.status_code == 200
        resp = await world.client.post(
            f"/api/orgs/{acme.id}/units", headers=member_key, json={"name": "Ops"}
        )
        assert resp.status_code == 403
