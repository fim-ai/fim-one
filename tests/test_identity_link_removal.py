"""What an administrator's removal of an identity link takes with it, and
whom the route refuses."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from fim_one.db.models import EmailVerification, User
from fim_one.db.models.identity import ExternalIdentity, IdentityProvider
from fim_one.db.models.organization import OrgMembership
from fim_one.web.services.identity import link_identity
from tests.audit.harness import World, backends, world  # noqa: F401
from tests.test_sso_session_bound import _ada
from tests.test_sso_sign_in import Stage, _signed_in, stage  # noqa: F401

_IDP = "/api/identity-providers"
_PASSWORD = "correct horse battery"


@pytest.fixture(params=backends())
def audit_backend(request: pytest.FixtureRequest) -> str:
    """Also on PostgreSQL when ``FIM_TEST_PG_URL`` is set."""
    return str(request.param)


async def _campus_account(stage: Stage) -> User:  # noqa: F811
    """The account a first sign-in through Acme's CAS creates."""
    _signed_in(await stage.cas_sign_in())
    async with stage.world.factory() as db:
        link = (
            await db.execute(
                select(ExternalIdentity).where(ExternalIdentity.provider_id == stage.campus.id)
            )
        ).scalar_one()
        user = await db.get(User, link.user_id)
    assert user is not None and user.password_hash is None
    return user


async def _memberships(world: World, user: User) -> list[tuple[str, str]]:  # noqa: F811
    async with world.factory() as db:
        rows = (
            await db.execute(select(OrgMembership).where(OrgMembership.user_id == user.id))
        ).scalars()
        return [(row.org_id, str(row.role)) for row in rows]


async def _join(world: World, org_id: str, user: User, role: str = "member") -> None:  # noqa: F811
    await world.add(OrgMembership(org_id=org_id, user_id=user.id, role=role))


async def _link(world: World, user: User, provider: IdentityProvider, subject: str) -> None:  # noqa: F811
    async with world.factory() as db:
        row = await db.get(IdentityProvider, provider.id)
        assert row is not None
        link_identity(db, user_id=user.id, provider=row, subject=subject, source="sso")
        await db.commit()


async def _set(world: World, user: User, **fields: object) -> None:  # noqa: F811
    async with world.factory() as db:
        row = await db.get(User, user.id)
        assert row is not None
        for key, value in fields.items():
            setattr(row, key, value)
        await db.commit()


async def _code_sign_in(world: World, email: str, expect: int = 200) -> None:  # noqa: F811
    await world.add(
        EmailVerification(
            email=email,
            code="424242",
            purpose="login",
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
        )
    )
    await world.call(
        "POST", "/api/auth/login-with-code", json={"email": email, "code": "424242"}, expect=expect
    )


class TestAnOrganizationsProvider:
    async def test_the_membership_goes_with_the_link(self, stage: Stage) -> None:  # noqa: F811
        member = await _campus_account(stage)
        assert await _memberships(stage.world, member) == [(stage.acme.id, "member")]

        await stage.world.call(
            "DELETE", f"{_IDP}/{stage.campus.id}/links/{member.id}", by=stage.root
        )

        assert await stage.links() == []
        assert await _memberships(stage.world, member) == []
        removed = await stage.world.one(
            "org.member_remove", actor=stage.root, org=stage.acme, target=("user", member.id)
        )
        assert "identity provider link removed by an administrator" in (removed.detail or "")
        unbound = await stage.world.one(
            "auth.oauth_unbind", actor=stage.root, org=stage.acme, target=("user", member.id)
        )
        assert "organization memberships removed: 1" in (unbound.detail or "")

    async def test_an_emailed_code_afterwards_finds_no_membership(self, stage: Stage) -> None:  # noqa: F811
        member = await _campus_account(stage)

        await stage.world.call(
            "DELETE", f"{_IDP}/{stage.campus.id}/links/{member.id}", by=stage.root
        )
        await _code_sign_in(stage.world, member.email)

        assert await _memberships(stage.world, member) == []

    async def test_memberships_of_other_organizations_stay(self, stage: Stage) -> None:  # noqa: F811
        member = await _campus_account(stage)
        globex = await stage.world.org("Globex", stage.root)
        await _join(stage.world, globex.id, member)

        await stage.world.call(
            "DELETE", f"{_IDP}/{stage.campus.id}/links/{member.id}", by=stage.root
        )

        assert await _memberships(stage.world, member) == [(globex.id, "member")]

    async def test_the_organizations_owner_stays_a_member(self, stage: Stage) -> None:  # noqa: F811
        owner = await stage.world.user("olive", password=_PASSWORD)
        initech = await stage.world.org("Initech", owner)
        provider = IdentityProvider(
            org_id=initech.id,
            name="Initech CAS",
            provider_type="cas",
            config={"server_url": "https://cas.initech.test/cas"},
        )
        await stage.world.add(provider)
        await _link(stage.world, owner, provider, "olive")

        await stage.world.call("DELETE", f"{_IDP}/{provider.id}/links/{owner.id}", by=stage.root)

        assert await _memberships(stage.world, owner) == [(initech.id, "owner")]
        assert await stage.world.events("org.member_remove") == []


class TestAnInstanceWideProvider:
    async def test_with_a_verified_address_memberships_and_roles_are_left_alone(
        self, stage: Stage  # noqa: F811
    ) -> None:
        _signed_in(await stage.oidc_sign_in())
        ada = await _ada(stage)
        await _set(stage.world, ada, email_verified=True, is_admin=True)
        await _join(stage.world, stage.acme.id, ada)

        await stage.world.call("DELETE", f"{_IDP}/{stage.oidc.id}/links/{ada.id}", by=stage.root)

        assert await _memberships(stage.world, ada) == [(stage.acme.id, "member")]
        assert (await stage.world.get(User, ada.id)).is_admin is True
        assert await stage.world.events("org.member_remove") == []
        assert await stage.world.events("user.revoke_admin") == []

    async def test_the_account_goes_back_to_whoever_reads_its_mailbox(
        self, stage: Stage  # noqa: F811
    ) -> None:
        _signed_in(await stage.oidc_sign_in())
        ada = await _ada(stage)
        await _set(stage.world, ada, email_verified=True)
        # Held: a code is refused while the link stands.
        await _code_sign_in(stage.world, ada.email, expect=403)

        await stage.world.call("DELETE", f"{_IDP}/{stage.oidc.id}/links/{ada.id}", by=stage.root)

        await _code_sign_in(stage.world, ada.email)

    async def test_an_account_with_a_password_keeps_it(self, stage: Stage) -> None:  # noqa: F811
        bob = await stage.world.user("bob", password=_PASSWORD)
        await _link(stage.world, bob, stage.oidc, "kc-bob")

        await stage.world.call("DELETE", f"{_IDP}/{stage.oidc.id}/links/{bob.id}", by=stage.root)

        await stage.world.call(
            "POST", "/api/auth/login", json={"email": bob.email, "password": _PASSWORD}
        )


class TestAnAccountLeftWithAnUnverifiedAddressAndNoOtherSignIn:
    """What administrators gave the person the provider vouched for is not
    handed on with the mailbox."""

    async def _unvouched(self, stage: Stage) -> User:  # noqa: F811
        _signed_in(await stage.oidc_sign_in())
        ada = await _ada(stage)
        await _set(stage.world, ada, email_verified=False, is_admin=True)
        await _join(stage.world, stage.acme.id, ada, role="admin")
        return ada

    async def test_administrator_status_and_memberships_go_at_the_unlink(
        self, stage: Stage  # noqa: F811
    ) -> None:
        ada = await self._unvouched(stage)
        owned = await stage.world.org("Adas", ada)

        await stage.world.call("DELETE", f"{_IDP}/{stage.oidc.id}/links/{ada.id}", by=stage.root)

        assert (await stage.world.get(User, ada.id)).is_admin is False
        # The organization the account owns stays its own.
        assert await _memberships(stage.world, ada) == [(owned.id, "owner")]
        revoked = await stage.world.one(
            "user.revoke_admin", actor=stage.root, target=("user", ada.id)
        )
        assert "address unverified" in (revoked.detail or "")
        removed = await stage.world.one(
            "org.member_remove", actor=stage.root, org=stage.acme, target=("user", ada.id)
        )
        assert "role=admin" in (removed.detail or "")
        unbound = await stage.world.one(
            "auth.oauth_unbind", actor=stage.root, target=("user", ada.id)
        )
        assert "administrator status removed" in (unbound.detail or "")
        assert "organization memberships removed: 1" in (unbound.detail or "")

    async def test_the_first_emailed_code_gets_an_ordinary_account(self, stage: Stage) -> None:  # noqa: F811
        ada = await self._unvouched(stage)
        await stage.world.call("DELETE", f"{_IDP}/{stage.oidc.id}/links/{ada.id}", by=stage.root)

        await _code_sign_in(stage.world, ada.email)

        claimed = await stage.world.get(User, ada.id)
        assert (claimed.email_verified, claimed.is_admin) == (True, False)
        assert await _memberships(stage.world, ada) == []

    async def test_a_password_keeps_what_the_account_has(self, stage: Stage) -> None:  # noqa: F811
        bob = await stage.world.user("bob", admin=True, password=_PASSWORD)
        await _set(stage.world, bob, email_verified=False)
        await _join(stage.world, stage.acme.id, bob)
        await _link(stage.world, bob, stage.oidc, "kc-bob")

        await stage.world.call("DELETE", f"{_IDP}/{stage.oidc.id}/links/{bob.id}", by=stage.root)

        assert (await stage.world.get(User, bob.id)).is_admin is True
        assert await _memberships(stage.world, bob) == [(stage.acme.id, "member")]

    async def test_another_link_keeps_what_the_account_has(self, stage: Stage) -> None:  # noqa: F811
        ada = await self._unvouched(stage)
        await _link(stage.world, ada, stage.campus, "ada")

        await stage.world.call("DELETE", f"{_IDP}/{stage.oidc.id}/links/{ada.id}", by=stage.root)

        assert (await stage.world.get(User, ada.id)).is_admin is True
        assert await _memberships(stage.world, ada) == [(stage.acme.id, "admin")]

    async def test_an_organizations_provider_takes_its_own_organization_only(
        self, stage: Stage  # noqa: F811
    ) -> None:
        member = await _campus_account(stage)
        await _set(stage.world, member, email_verified=False, is_admin=True)
        globex = await stage.world.org("Globex", stage.root)
        await _join(stage.world, globex.id, member)

        await stage.world.call(
            "DELETE", f"{_IDP}/{stage.campus.id}/links/{member.id}", by=stage.root
        )

        assert (await stage.world.get(User, member.id)).is_admin is False
        assert await _memberships(stage.world, member) == [(globex.id, "member")]


class TestWhoIsRefused:
    async def test_a_held_manager_does_not_unlink_themself(self, stage: Stage) -> None:  # noqa: F811
        manager = await _campus_account(stage)
        async with stage.world.factory() as db:
            membership = (
                await db.execute(select(OrgMembership).where(OrgMembership.user_id == manager.id))
            ).scalar_one()
            membership.role = "admin"
            await db.commit()
        path = f"{_IDP}/{stage.campus.id}/links/{manager.id}"

        refused = await stage.world.call("DELETE", path, by=manager, expect=403)

        assert refused.json()["error_code"] == "account_held_by_provider"
        assert len(await stage.links()) == 1
        assert await _memberships(stage.world, manager) == [(stage.acme.id, "admin")]
        assert await stage.world.events("auth.oauth_unbind") == []

    async def test_a_manager_with_a_password_unlinks_themself(self, stage: Stage) -> None:  # noqa: F811
        manager = await stage.world.user("morgan", admin=True, password=_PASSWORD)
        await _link(stage.world, manager, stage.oidc, "kc-morgan")

        await stage.world.call("DELETE", f"{_IDP}/{stage.oidc.id}/links/{manager.id}", by=manager)

        assert await stage.links() == []

    async def test_a_held_manager_unlinks_someone_else(self, stage: Stage) -> None:  # noqa: F811
        member = await _campus_account(stage)
        manager = await stage.world.user("morgan")
        await _join(stage.world, stage.acme.id, manager, role="admin")
        await _link(stage.world, manager, stage.campus, "morgan")

        await stage.world.call("DELETE", f"{_IDP}/{stage.campus.id}/links/{member.id}", by=manager)

        assert [user_id for _, _, user_id in await stage.links()] == [manager.id]

    async def test_another_organizations_manager(self, stage: Stage) -> None:  # noqa: F811
        member = await _campus_account(stage)
        outsider = await stage.world.user("gus", password=_PASSWORD)
        globex = await stage.world.org("Globex", outsider)
        theirs = IdentityProvider(
            org_id=globex.id,
            name="Globex CAS",
            provider_type="cas",
            config={"server_url": "https://cas.globex.test/cas"},
        )
        await stage.world.add(theirs)

        # Acme's provider is not theirs to manage, and says nothing of itself.
        await stage.world.call(
            "DELETE", f"{_IDP}/{stage.campus.id}/links/{member.id}", by=outsider, expect=404
        )
        # Through their own provider, an account linked elsewhere is not found.
        not_linked = await stage.world.call(
            "DELETE", f"{_IDP}/{theirs.id}/links/{member.id}", by=outsider, expect=404
        )

        assert not_linked.json()["error_code"] == "identity_link_not_found"
        assert len(await stage.links()) == 1
        assert await _memberships(stage.world, member) == [(stage.acme.id, "member")]

    async def test_the_only_administrators_only_sign_in_is_not_removed(
        self, stage: Stage  # noqa: F811
    ) -> None:
        # root has no password; Acme's provider becomes its one way in.
        await _link(stage.world, stage.root, stage.campus, "root")
        manager = await stage.world.user("morgan", password=_PASSWORD)
        await _join(stage.world, stage.acme.id, manager, role="admin")
        path = f"{_IDP}/{stage.campus.id}/links/{stage.root.id}"

        refused = await stage.world.call("DELETE", path, by=manager, expect=409)

        assert refused.json()["error_code"] == "cannot_unlink_last_admin"
        assert len(await stage.links()) == 1

        # With a second administrator the link can go.
        await stage.world.user("second", admin=True, password=_PASSWORD)
        await stage.world.call("DELETE", path, by=manager)
        assert await stage.links() == []

    async def test_the_only_administrator_with_a_password_can_be_unlinked(
        self, stage: Stage  # noqa: F811
    ) -> None:
        async with stage.world.factory() as db:
            from fim_one.web.auth import hash_password

            root = await db.get(User, stage.root.id)
            assert root is not None
            root.password_hash = hash_password(_PASSWORD)
            await db.commit()
        await _link(stage.world, stage.root, stage.campus, "root")
        manager = await stage.world.user("morgan", password=_PASSWORD)
        await _join(stage.world, stage.acme.id, manager, role="admin")

        await stage.world.call(
            "DELETE", f"{_IDP}/{stage.campus.id}/links/{stage.root.id}", by=manager
        )

        assert await stage.links() == []



class TestTwoRemovalsAtOnce:
    async def test_two_administrators_unlinking_each_other_leave_one(
        self, stage: Stage  # noqa: F811
    ) -> None:
        """Each would otherwise count the other as the administrator that stays."""
        import asyncio

        await _set(stage.world, stage.root, is_admin=False)
        pair = []
        for name in ("xena", "yuri"):
            account = await stage.world.user(name, admin=True)
            await _set(stage.world, account, email_verified=False)
            await _link(stage.world, account, stage.oidc, f"kc-{name}")
            pair.append(account)
        xena, yuri = pair
        start = asyncio.Event()

        async def unlink(by: User, target: User) -> int:
            await start.wait()
            response = await stage.world.call(
                "DELETE",
                f"{_IDP}/{stage.oidc.id}/links/{target.id}",
                by=by,
                expect=(200, 404, 409),
            )
            return int(response.status_code)

        tasks = [
            asyncio.create_task(unlink(xena, yuri)),
            asyncio.create_task(unlink(yuri, xena)),
        ]
        await asyncio.sleep(0)
        start.set()
        outcomes = sorted(await asyncio.gather(*tasks))

        admins = [u.username for u in await stage.users() if u.is_admin and u.is_active]
        assert len(admins) == 1, (outcomes, admins)
        # One removal went through; the other found the last administrator
        # (or, where requests run one after the other, a caller who no
        # longer manages the provider).
        assert outcomes[0] == 200 and outcomes[1] in (404, 409)
        assert len(await stage.links()) == 1
