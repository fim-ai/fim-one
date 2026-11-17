"""Embed keys on both databases: their audit records, and the token they issue.

The fuller behaviour (route confinement, conversations, the chat turn) is in
``tests/test_embed.py`` on SQLite; this runs the administration and the
exchange on SQLite and, with ``FIM_TEST_PG_URL``, on PostgreSQL.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

import pytest

from fim_one.db.models import Agent, EmbedGrant, ExternalIdentity, User
from fim_one.db.models.organization import Organization
from tests.audit.harness import World, backends, world  # noqa: F401

_BASE = "/api/embed-keys"
_HOST = "https://host.example.com"


@pytest.fixture(params=backends())
def audit_backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@dataclass
class Cast:
    root: User
    ann: User  # owner of Acme
    bob: User  # owner of Globex
    acme: Organization
    agent: str


@pytest.fixture()
async def cast(world: World) -> Cast:
    root = await world.user("root", admin=True)
    ann, bob = await world.user("ann"), await world.user("bob")
    acme = await world.org("Acme", ann)
    await world.org("Globex", bob)
    agent = str(uuid.uuid4())
    await world.add(
        Agent(
            id=agent,
            user_id=ann.id,
            name="Contracts",
            visibility="org",
            org_id=acme.id,
            status="published",
            is_active=True,
        )
    )
    return Cast(root, ann, bob, acme, agent)


def _body(cast: Cast, **extra: Any) -> dict[str, Any]:
    return {
        "org_id": cast.acme.id,
        "name": "Contracts desk",
        "agent_ids": [cast.agent],
        "allowed_origins": [_HOST],
        **extra,
    }


async def test_create_update_and_delete_are_recorded_without_the_secret(
    world: World, cast: Cast
) -> None:
    created = (await world.call("POST", _BASE, by=cast.ann, json=_body(cast))).json()["data"]
    secret = created["secret"]
    row = await world.one(
        "embed_key.create", actor=cast.ann, org=cast.acme, target=("embed_key", created["id"])
    )
    world.assert_absent(row, secret)

    await world.call(
        "PATCH", f"{_BASE}/{created['id']}", by=cast.root,
        json={"allow_signup": True, "config_fingerprint": created["config_fingerprint"]},
    )
    row = await world.one(
        "embed_key.update", actor=cast.root, org=cast.acme, target=("embed_key", created["id"])
    )
    assert row.changes == {"allow_signup": {"from": False, "to": True}}

    # Another organization's owner is told nothing.
    await world.call(
        "PATCH", f"{_BASE}/{created['id']}", by=cast.bob, json={"is_active": False}, expect=404
    )

    resp = await world.call(
        "POST",
        "/api/embed/token",
        headers={"Authorization": f"Bearer {secret}"},
        json={"user_id": "host-user-1", "display_name": "Alice"},
    )
    token = resp.json()["token"]
    signup = (await world.events("auth.embed_signup"))[0]
    assert (signup.auth_method, signup.credential_ref, signup.org_id) == (
        "embed",
        created["id"],
        cast.acme.id,
    )
    session = await world.call(
        "GET", "/api/embed/session", headers={"Authorization": f"Bearer {token}"}
    )
    assert [a["id"] for a in session.json()["data"]["agents"]] == [cast.agent]

    await world.call("DELETE", f"{_BASE}/{created['id']}", by=cast.ann)
    await world.one(
        "embed_key.delete", actor=cast.ann, org=cast.acme, target=("embed_key", created["id"])
    )
    await world.call(
        "GET", "/api/embed/session", headers={"Authorization": f"Bearer {token}"}, expect=401
    )
    from sqlalchemy import func, select

    async with world.factory() as db:
        assert (await db.execute(select(func.count()).select_from(EmbedGrant))).scalar_one() == 0
        assert (
            await db.execute(select(func.count()).select_from(ExternalIdentity))
        ).scalar_one() == 0


async def test_a_stranger_is_refused_until_a_platform_admin_allows_accounts(
    world: World, cast: Cast
) -> None:
    await world.call(
        "POST", _BASE, by=cast.ann, json=_body(cast, allow_signup=True), expect=403
    )
    created = (await world.call("POST", _BASE, by=cast.ann, json=_body(cast))).json()["data"]
    headers = {"Authorization": f"Bearer {created['secret']}"}
    resp = await world.call(
        "POST", "/api/embed/token", headers=headers, json={"user_id": "x"}, expect=403
    )
    assert resp.json()["error_code"] == "embed_signup_disabled"
    await world.call(
        "PATCH", f"{_BASE}/{created['id']}", by=cast.ann, json={"allow_signup": True}, expect=403
    )


async def test_two_first_tokens_at_once_end_with_one_account(world: World, cast: Cast) -> None:
    """Concurrent first tokens for one host user end with one account."""
    import asyncio

    from sqlalchemy import select

    created = (await world.call("POST", _BASE, by=cast.ann, json=_body(cast))).json()["data"]
    await world.call(
        "PATCH", f"{_BASE}/{created['id']}", by=cast.root,
        json={"allow_signup": True, "config_fingerprint": created["config_fingerprint"]},
    )
    headers = {"Authorization": f"Bearer {created['secret']}"}

    async def one() -> int:
        resp = await world.client.post(
            "/api/embed/token", headers=headers, json={"user_id": "racer"}
        )
        return resp.status_code

    codes = await asyncio.gather(*(one() for _ in range(4)))
    assert set(codes) == {200}, codes
    async with world.factory() as db:
        links = (
            await db.execute(select(ExternalIdentity).where(ExternalIdentity.subject == "racer"))
        ).scalars().all()
        grants = (await db.execute(select(EmbedGrant.user_id))).scalars().all()
    assert len(links) == 1
    assert set(grants) == {links[0].user_id}


@pytest.mark.timeout(120)
async def test_the_hourly_cap_holds_under_concurrent_first_tokens(
    world: World, cast: Cast, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from sqlalchemy import func, select

    from fim_one.web.api import embed as embed_api

    monkeypatch.setattr(embed_api, "SIGNUPS_PER_KEY_HOUR", 3)
    created = (await world.call("POST", _BASE, by=cast.ann, json=_body(cast))).json()["data"]
    await world.call(
        "PATCH",
        f"{_BASE}/{created['id']}",
        by=cast.root,
        json={"allow_signup": True, "config_fingerprint": created["config_fingerprint"]},
    )
    headers = {"Authorization": f"Bearer {created['secret']}"}

    async def one(i: int) -> int:
        resp = await world.client.post(
            "/api/embed/token", headers=headers, json={"user_id": f"u{i}"}
        )
        return resp.status_code

    codes = await asyncio.gather(*(one(i) for i in range(20)))
    assert sorted(codes) == [200] * 3 + [429] * 17, codes
    async with world.factory() as db:
        accounts = (
            await db.execute(select(func.count()).select_from(ExternalIdentity))
        ).scalar_one()
    assert accounts == 3


@pytest.mark.timeout(180)
async def test_first_tokens_and_key_edits_at_once_do_not_deadlock(world: World, cast: Cast) -> None:
    """First tokens (new accounts) racing an org admin's edits of the key (PostgreSQL)."""
    if world.backend == "sqlite":
        pytest.skip("row locks are PostgreSQL's")
    import asyncio

    created = (await world.call("POST", _BASE, by=cast.ann, json=_body(cast))).json()["data"]
    await world.call(
        "PATCH",
        f"{_BASE}/{created['id']}",
        by=cast.root,
        json={"allow_signup": True, "config_fingerprint": created["config_fingerprint"]},
    )
    headers = {"Authorization": f"Bearer {created['secret']}"}
    statuses: list[int] = []
    for rnd in range(5):
        jobs = [
            world.client.post("/api/embed/token", headers=headers, json={"user_id": f"r{rnd}-{i}"})
            for i in range(6)
        ] + [
            world.client.patch(
                f"{_BASE}/{created['id']}", headers=world.auth(cast.ann), json={"name": f"n{rnd}{i}"}
            )
            for i in range(3)
        ]
        statuses += [r.status_code for r in await asyncio.gather(*jobs)]
    assert set(statuses) == {200}, statuses


@pytest.mark.timeout(120)
async def test_the_row_lock_alone_holds_the_cap(
    world: World, cast: Cast, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Across workers only the organization's row lock serializes (PostgreSQL)."""
    if world.backend == "sqlite":
        pytest.skip("row locks are PostgreSQL's")
    import asyncio

    from sqlalchemy import func, select

    from fim_one.web.api import embed as embed_api

    # A fresh lock per request: as if each came to another worker.
    monkeypatch.setattr(embed_api, "_org_lock", lambda org_id: asyncio.Lock())
    monkeypatch.setattr(embed_api, "SIGNUPS_PER_KEY_HOUR", 3)
    created = (await world.call("POST", _BASE, by=cast.ann, json=_body(cast))).json()["data"]
    await world.call(
        "PATCH",
        f"{_BASE}/{created['id']}",
        by=cast.root,
        json={"allow_signup": True, "config_fingerprint": created["config_fingerprint"]},
    )
    headers = {"Authorization": f"Bearer {created['secret']}"}
    codes = await asyncio.gather(
        *(
            world.client.post("/api/embed/token", headers=headers, json={"user_id": f"w{i}"})
            for i in range(16)
        )
    )
    assert sorted(r.status_code for r in codes) == [200] * 3 + [429] * 13
    async with world.factory() as db:
        assert (
            await db.execute(select(func.count()).select_from(ExternalIdentity))
        ).scalar_one() == 3


@pytest.mark.timeout(120)
async def test_an_approval_never_lands_on_a_configuration_it_did_not_read(
    world: World, cast: Cast, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The administrator's approval has read the key; the org admin's change of
    the agents runs before the approval is committed."""
    import asyncio

    from sqlalchemy import select

    from fim_one.db.models import EmbedKey, IdentityProvider
    from fim_one.web.api import embed_keys as ek

    other = str(uuid.uuid4())
    await world.add(
        Agent(
            id=other, user_id=cast.ann.id, name="Other", visibility="org",
            org_id=cast.acme.id, status="published", is_active=True,
        )
    )
    created = (await world.call("POST", _BASE, by=cast.ann, json=_body(cast))).json()["data"]
    gate, admin_read = asyncio.Event(), asyncio.Event()
    real_record = ek._record

    async def record(db: Any, actor: Any, *args: Any, **kwargs: Any) -> None:
        if actor.id == cast.root.id:
            admin_read.set()
            try:
                await asyncio.wait_for(gate.wait(), 3)
            except TimeoutError:
                pass  # the org admin waits on the administrator's lock
        await real_record(db, actor, *args, **kwargs)

    monkeypatch.setattr(ek, "_record", record)

    async def approve() -> int:
        resp = await world.client.patch(
            f"{_BASE}/{created['id']}",
            headers=world.auth(cast.root),
            json={"allow_signup": True, "config_fingerprint": created["config_fingerprint"]},
        )
        return resp.status_code

    async def reconfigure() -> int:
        await admin_read.wait()
        resp = await world.client.patch(
            f"{_BASE}/{created['id']}",
            headers=world.auth(cast.ann),
            json={"agent_ids": [cast.agent, other]},
        )
        gate.set()
        return resp.status_code

    codes = await asyncio.gather(approve(), reconfigure())
    async with world.factory() as db:
        allowed, agents = (
            await db.execute(
                select(IdentityProvider.allow_signup, EmbedKey.agent_ids)
                .join(EmbedKey, EmbedKey.provider_id == IdentityProvider.id)
                .where(EmbedKey.id == created["id"])
            )
        ).one()
    assert codes[1] == 200, codes
    assert len(agents) == 2
    # Account creation is not allowed for agents the administrator never saw.
    assert allowed is False, codes


@pytest.mark.timeout(120)
async def test_first_and_known_tokens_at_once_all_succeed(world: World, cast: Cast) -> None:
    """New accounts being created while known users renew (SQLite: one writer)."""
    import asyncio

    created = (await world.call("POST", _BASE, by=cast.ann, json=_body(cast))).json()["data"]
    await world.call(
        "PATCH",
        f"{_BASE}/{created['id']}",
        by=cast.root,
        json={"allow_signup": True, "config_fingerprint": created["config_fingerprint"]},
    )
    headers = {"Authorization": f"Bearer {created['secret']}"}
    for i in range(3):
        await world.client.post("/api/embed/token", headers=headers, json={"user_id": f"known{i}"})
    jobs = [
        world.client.post("/api/embed/token", headers=headers, json={"user_id": f"new{i}"})
        for i in range(8)
    ] + [
        world.client.post("/api/embed/token", headers=headers, json={"user_id": f"known{i % 3}"})
        for i in range(8)
    ]
    codes = [r.status_code for r in await asyncio.gather(*jobs)]
    assert set(codes) == {200}, codes
