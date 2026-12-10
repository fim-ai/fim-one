"""What an organization token spends is spent from its creator's quota.

Each token acts through an account of its own. The quota used to be that
account's: a member whose quota was used up created an organization, a
token, and had a fresh quota, and another one with every token.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select, update

from fim_one.db import create_session
from fim_one.db.models import User
from fim_one.db.models.org_token import OrgToken
from fim_one.db.models.usage_ledger import UsageLedger
from fim_one.web.services.user_deletion import purge_user_data

from .harness import Usage, events, usage  # noqa: F401
from .provider import UNIT, Provider, provider  # noqa: F401

CAP = 100_000


async def _spend(usage: Usage, user: User, tokens: int) -> None:  # noqa: F811
    await usage.add(
        UsageLedger(user_id=user.id, source_type="endpoint", entry="before", total_tokens=tokens)
    )


async def _shared_agent(usage: Usage, owner: User) -> tuple[str, str]:  # noqa: F811
    """An organization of *owner* and an agent shared in it: their ids."""
    org = (await usage.call("POST", "/api/orgs", by=owner, json={"name": "Mine"})).json()["data"]
    agent = (
        await usage.call("POST", "/api/agents", by=owner, json={"name": "A", "instructions": "hi"})
    ).json()["data"]
    await usage.call(
        "POST",
        f"/api/agents/{agent['id']}/publish",
        by=owner,
        json={"scope": "org", "org_id": org["id"]},
    )
    return org["id"], agent["id"]


async def _token(usage: Usage, by: User, org_id: str, agent_id: str, name: str = "t") -> dict[str, Any]:  # noqa: F811
    created = await usage.call(
        "POST",
        "/api/org-tokens",
        by=by,
        json={"org_id": org_id, "name": name, "agent_ids": [agent_id]},
    )
    data: dict[str, Any] = created.json()["data"]
    return data


async def _turn(
    usage: Usage, token: dict[str, Any], agent_id: str, expect: int | tuple[int, ...] = 200  # noqa: F811
) -> Any:  # noqa: F811
    headers = {"Authorization": f"Bearer {token['secret']}"}
    conversation = (
        await usage.call(
            "POST", "/api/conversations", headers=headers, json={"mode": "react", "agent_id": agent_id}
        )
    ).json()["data"]
    response = await usage.call(
        "POST",
        "/api/react",
        headers=headers,
        json={"q": "say pong", "agent_id": agent_id, "conversation_id": conversation["id"]},
        expect=expect,
    )
    await usage.settle()
    return response


async def _account(token: dict[str, Any]) -> str:
    async with create_session() as db:
        return str(
            (
                await db.execute(
                    select(OrgToken.service_user_id).where(OrgToken.id == token["id"])
                )
            ).scalar_one()
        )


class TestATokenSpendsItsCreatorsQuota:
    async def test_minting_tokens_mints_no_quota(self, usage: Usage, provider: Provider) -> None:  # noqa: F811
        await usage.cap(CAP)
        alice = await usage.user("alice")
        await _spend(usage, alice, CAP)
        await usage.call(
            "POST", "/api/react", json={"q": "x", "token": usage.token(alice)}, expect=429
        )
        org_id, agent_id = await _shared_agent(usage, alice)

        for i in range(3):
            token = await _token(usage, alice, org_id, agent_id, f"t{i}")
            refused = await _turn(usage, token, agent_id, expect=429)
            assert refused.json()["error_code"] == "token_quota_exceeded"
            await usage.call("DELETE", f"/api/org-tokens/{token['id']}", by=alice)

        assert provider.calls == 0

    async def test_usage_is_recorded_on_the_token_and_counted_against_the_creator(
        self, usage: Usage, provider: Provider  # noqa: F811
    ) -> None:
        await usage.cap(CAP)
        alice = await usage.user("alice")
        bob = await usage.user("bob")
        org_id, agent_id = await _shared_agent(usage, alice)
        token = await _token(usage, alice, org_id, agent_id)
        account = await _account(token)

        response = await _turn(usage, token, agent_id)

        assert "done" in [name for name, _ in events(response.text)]
        spent = provider.billed
        assert spent > 0
        # Recording is as it was: the rows are the token account's.
        assert await usage.recorded(user_id=account) == spent
        assert await usage.recorded(user_id=alice.id) == 0
        listed = (
            await usage.call("GET", f"/api/org-tokens?org_id={org_id}", by=alice)
        ).json()["data"]
        assert listed[0]["tokens_this_month"] == spent
        # Enforcement counts it against the member who created the token,
        # and their usage card shows the same figure.
        assert await usage.quota_used(alice) == spent
        assert await usage.quota_used(bob) == 0
        card = await usage.card(alice)
        assert str(spent) in str(card)

    async def test_deleting_a_token_and_creating_another_gives_nothing_back(
        self, usage: Usage, provider: Provider  # noqa: F811
    ) -> None:
        await usage.cap(3 * UNIT)
        alice = await usage.user("alice")
        org_id, agent_id = await _shared_agent(usage, alice)

        statuses = []
        for i in range(6):
            token = await _token(usage, alice, org_id, agent_id, f"t{i}")
            turn = await _turn(usage, token, agent_id, expect=(200, 429))
            statuses.append(turn.status_code)
            await usage.call("DELETE", f"/api/org-tokens/{token['id']}", by=alice)

        used = await usage.quota_used(alice)
        assert used == provider.billed
        # The first token used up the quota; the others were refused.
        assert statuses[0] == 200 and statuses[-1] == 429
        assert 3 * UNIT <= used < 3 * UNIT + 4 * UNIT
        # The organization deleted with its tokens gives nothing back either.
        token = await _token(usage, alice, org_id, agent_id, "last")
        await usage.call("DELETE", f"/api/orgs/{org_id}", by=alice)
        assert await usage.quota_used(alice) == used
        await usage.call(
            "POST", "/api/react", json={"q": "x", "token": usage.token(alice)}, expect=429
        )

    async def test_the_creators_own_turns_count_what_their_tokens_spent(
        self, usage: Usage, provider: Provider  # noqa: F811
    ) -> None:
        await usage.cap(CAP)
        alice = await usage.user("alice")
        org_id, agent_id = await _shared_agent(usage, alice)
        token = await _token(usage, alice, org_id, agent_id)
        await usage.add(
            UsageLedger(
                user_id=await _account(token),
                source_type="conversation",
                entry="chat",
                total_tokens=CAP,
            )
        )

        refused = await usage.call(
            "POST", "/api/react", json={"q": "x", "token": usage.token(alice)}, expect=429
        )

        assert refused.json()["error_code"] == "token_quota_exceeded"


class TestATokensOwnCap:
    async def test_a_cap_set_on_the_tokens_account_applies_as_well(
        self, usage: Usage, provider: Provider  # noqa: F811
    ) -> None:
        await usage.cap(CAP)
        alice = await usage.user("alice")
        org_id, agent_id = await _shared_agent(usage, alice)
        token = await _token(usage, alice, org_id, agent_id)
        other = await _token(usage, alice, org_id, agent_id, "other")
        account = await _account(token)
        async with create_session() as db:
            await db.execute(update(User).where(User.id == account).values(token_quota=5))
            await db.commit()

        first = await _turn(usage, token, agent_id)
        assert "QUOTA_EXCEEDED" in first.text
        refused = await _turn(usage, token, agent_id, expect=429)

        assert refused.json()["error_code"] == "token_quota_exceeded"
        # The creator and their other token still have room.
        await _turn(usage, other, agent_id)

    async def test_a_creator_without_a_cap_leaves_the_token_without_one(
        self, usage: Usage, provider: Provider  # noqa: F811
    ) -> None:
        await usage.cap(1)
        alice = await usage.user("alice", token_quota=0)
        org_id, agent_id = await _shared_agent(usage, alice)
        token = await _token(usage, alice, org_id, agent_id)

        await _turn(usage, token, agent_id)
        await _turn(usage, token, agent_id)


class TestATokenWhoseCreatorIsGone:
    async def test_a_switched_off_creator_stops_the_token(
        self, usage: Usage, provider: Provider  # noqa: F811
    ) -> None:
        await usage.cap(CAP)
        alice = await usage.user("alice")
        org_id, agent_id = await _shared_agent(usage, alice)
        token = await _token(usage, alice, org_id, agent_id)
        async with create_session() as db:
            await db.execute(update(User).where(User.id == alice.id).values(is_active=False))
            await db.commit()

        refused = await _turn(usage, token, agent_id, expect=403)

        body = refused.json()
        assert body["error_code"] == "org_token_creator_inactive"
        assert "create a new one" in str(body)
        assert provider.calls == 0
        # Switched on again, the token works again.
        async with create_session() as db:
            await db.execute(update(User).where(User.id == alice.id).values(is_active=True))
            await db.commit()
        await _turn(usage, token, agent_id)

    async def test_a_deleted_creator_stops_the_token(
        self, usage: Usage, provider: Provider  # noqa: F811
    ) -> None:
        await usage.cap(CAP)
        alice = await usage.user("alice")
        org_id, agent_id = await _shared_agent(usage, alice)
        token = await _token(usage, alice, org_id, agent_id)
        async with create_session() as db:
            # What deleting the creator's account leaves of the token.
            await db.execute(
                update(OrgToken).where(OrgToken.id == token["id"]).values(created_by=None)
            )
            await db.commit()

        refused = await _turn(usage, token, agent_id, expect=403)

        assert refused.json()["error_code"] == "org_token_creator_inactive"
        assert provider.calls == 0

    async def test_deleting_the_creator_keeps_the_token_and_leaves_it_without_one(
        self, usage: Usage, provider: Provider  # noqa: F811
    ) -> None:
        await usage.cap(CAP)
        admin = await usage.user("root", is_admin=True)
        alice = await usage.user("alice")
        org_id, agent_id = await _shared_agent(usage, alice)
        token = await _token(usage, admin, org_id, agent_id)
        async with create_session() as db:
            purged = await purge_user_data(db, admin.id)
            await db.commit()
        purged.remove_files()

        async with create_session() as db:
            row = await db.get(OrgToken, token["id"])
        assert row is not None and row.created_by is None
        await _turn(usage, token, agent_id, expect=403)
