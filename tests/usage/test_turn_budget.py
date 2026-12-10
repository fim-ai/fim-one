"""A turn consumes at most what was left of its payer's quota when it was
admitted, plus the model call under way when that ran out.

The answer stream had the only check; the tool loop and a plan's steps had
none, so a turn admitted with one token left went on calling the model.
"""

from __future__ import annotations

from typing import Any

import pytest

from fim_one.core.assembly.quota import QuotaStatus
from fim_one.core.model.usage import UsageMeter, current_meter, scope_budget_spent
from fim_one.core.usage.meter import OpenMeter
from fim_one.db.models import User
from fim_one.db.models.usage_ledger import UsageLedger

from .harness import Usage, usage  # noqa: F401
from .provider import UNIT, Provider, provider  # noqa: F401

CAP = 100_000


async def _leave(usage: Usage, user: User, left: int) -> None:  # noqa: F811
    await usage.add(
        UsageLedger(
            user_id=user.id, source_type="endpoint", entry="before", total_tokens=CAP - left
        )
    )


def _errors(sent: list[tuple[str, Any]]) -> list[dict[str, Any]]:
    return [data["data"] for name, data in sent if name == "error"]


class TestTheBudget:
    def test_no_budget_is_never_spent(self) -> None:
        meter = UsageMeter()
        meter.add("m", {"total_tokens": 10**9})
        assert meter.over_budget() is False

    def test_spent_once_reported_and_in_flight_reach_it(self) -> None:
        meter = UsageMeter()
        meter.set_budget(100)
        meter.add("m", {"total_tokens": 60})
        assert meter.over_budget() is False
        meter.stream_progress(40)
        assert meter.over_budget() is True

    def test_the_scope_being_served_is_the_one_asked(self) -> None:
        assert scope_budget_spent() is False
        opened = OpenMeter().enter()
        try:
            opened.limit(QuotaStatus(used=90, cap=100).remaining)
            assert scope_budget_spent() is False
            opened.meter.add("m", {"total_tokens": 10})
            assert scope_budget_spent() is True and opened.budget_spent() is True
        finally:
            opened.leave()
        assert current_meter.get() is None

    def test_what_is_left_of_a_quota(self) -> None:
        assert QuotaStatus(used=90, cap=100).remaining == 10
        assert QuotaStatus(used=120, cap=100).remaining == 0
        assert QuotaStatus(used=5, cap=0).remaining is None


class TestAReactTurn:
    @pytest.mark.parametrize("left", [1, 2 * UNIT + 5, 5 * UNIT])
    async def test_the_tool_loop_stops_when_the_quota_is_used_up(
        self, left: int, usage: Usage, provider: Provider  # noqa: F811
    ) -> None:
        await usage.cap(CAP)
        alice = await usage.user("alice")
        agent = await usage.agent(alice)
        await _leave(usage, alice, left)
        for i in range(15):
            provider.use_tool("calculator", {"expression": f"{i}+1"})

        sent = await usage.turn("/api/react", alice, agent=agent)

        consumed = await usage.quota_used(alice) - (CAP - left)
        # What was left, and the one call that crossed it.
        assert consumed == provider.billed
        assert left <= consumed < left + UNIT
        # The model was still asking for tools when the turn was stopped.
        assert provider.tool_calls
        # It ends as a quota stop in the answer stream ends: the structured
        # error, then ``done``, once each.
        names = [name for name, _ in sent]
        (stopped,) = _errors(sent)
        assert stopped["code"] == "QUOTA_EXCEEDED"
        assert stopped["quota"] == CAP and stopped["tokens_used"] >= CAP
        assert names.count("done") == 1 and names.index("error") < names.index("done")
        await usage.call(
            "POST", "/api/react", json={"q": "again", "token": usage.token(alice)}, expect=429
        )

    @pytest.mark.parametrize("left", [1, UNIT + 5])
    async def test_a_turn_without_an_agent_chooses_no_tools_once_it_is_used_up(
        self, left: int, usage: Usage, provider: Provider  # noqa: F811
    ) -> None:
        """With every tool on offer the loop first asks a model which to use."""
        await usage.cap(CAP)
        alice = await usage.user("alice")
        await _leave(usage, alice, left)

        sent = await usage.turn("/api/react", alice)

        consumed = await usage.quota_used(alice) - (CAP - left)
        assert consumed == provider.billed
        assert left <= consumed < left + UNIT
        assert _errors(sent)[0]["code"] == "QUOTA_EXCEEDED"

    async def test_a_turn_within_its_quota_is_not_stopped(
        self, usage: Usage, provider: Provider  # noqa: F811
    ) -> None:
        await usage.cap(CAP)
        alice = await usage.user("alice")
        agent = await usage.agent(alice)
        for i in range(3):
            provider.use_tool("calculator", {"expression": f"{i}+1"})

        sent = await usage.turn("/api/react", alice, agent=agent)

        assert _errors(sent) == []
        assert provider.tool_calls == []

    async def test_a_delegated_agent_shares_the_turns_budget(
        self, usage: Usage, provider: Provider  # noqa: F811
    ) -> None:
        await usage.cap(CAP)
        alice = await usage.user("alice")
        specialist = await usage.agent(alice, name="Specialist")
        lead = await usage.agent(alice, name="Lead", tool_categories=["computation", "agent"])
        await _leave(usage, alice, 2 * UNIT + 5)
        provider.use_tool("call_agent", {"agent_id": specialist.id, "task": "add things up"})
        for i in range(15):
            provider.use_tool("calculator", {"expression": f"{i}+1"})

        sent = await usage.turn("/api/react", alice, agent=lead)

        consumed = await usage.quota_used(alice) - (CAP - 2 * UNIT - 5)
        assert consumed == provider.billed
        assert consumed < 2 * UNIT + 5 + UNIT
        assert _errors(sent)[0]["code"] == "QUOTA_EXCEEDED"


class TestAPlanTurn:
    @pytest.mark.parametrize("left", [1, UNIT + 5, 2 * UNIT + 5, 3 * UNIT + 5, 4 * UNIT + 5])
    async def test_no_part_of_the_plan_starts_once_the_quota_is_used_up(
        self, left: int, usage: Usage, provider: Provider  # noqa: F811
    ) -> None:
        await usage.cap(CAP)
        alice = await usage.user("alice")
        await _leave(usage, alice, left)

        sent = await usage.turn("/api/dag", alice)

        consumed = await usage.quota_used(alice) - (CAP - left)
        assert consumed == provider.billed
        assert left <= consumed < left + UNIT
        names = [name for name, _ in sent]
        (stopped,) = _errors(sent)
        assert stopped["code"] == "QUOTA_EXCEEDED"
        assert names.count("done") == 1 and names.index("error") < names.index("done")


class TestAnAutoTurn:
    async def test_the_routed_turn_keeps_the_budget_it_was_admitted_on(
        self, usage: Usage, provider: Provider  # noqa: F811
    ) -> None:
        await usage.cap(CAP)
        alice = await usage.user("alice")
        agent = await usage.agent(alice)
        left = UNIT + 5
        await _leave(usage, alice, left)
        for i in range(15):
            provider.use_tool("calculator", {"expression": f"{i}+1"})

        sent = await usage.turn("/api/auto", alice, agent=agent)

        consumed = await usage.quota_used(alice) - (CAP - left)
        assert consumed == provider.billed
        assert left <= consumed < left + UNIT
        assert _errors(sent)[0]["code"] == "QUOTA_EXCEEDED"
