"""Chat turns at their edges: several in one conversation, many at once,
a stop racing an end, a server that stops, a user or agent switched off,
a time limit, a client that reads too slowly, a write cancelled half-way.

Same application and databases as ``tests/test_chat_turns.py``; nothing
waits for a heartbeat or a threshold to pass: the heartbeat, the sweep and
the shutdown are called directly.
"""

from __future__ import annotations

import asyncio
from typing import Any, cast

import pytest
from sqlalchemy import select, update

from fim_one.core.agent.react import ReActAgent
from fim_one.core.conversation_events import TurnEventRecorder
from fim_one.db import create_session
from fim_one.db.models import Agent, AuditLog, User
from fim_one.web.api import chat
from fim_one.web.services import chat_turns

from .test_chat_turns import (  # noqa: F401
    _actor,
    _Client,
    _read_all,
    _stamp,
    alice,
    finished,
    record,
    start,
    turn_events,
    until,
    usage,
)
from .usage.harness import Usage, events
from .usage.provider import Provider, provider  # noqa: F401


async def _audits(action: str) -> list[AuditLog]:
    async with create_session() as db:
        return list(
            (await db.execute(select(AuditLog).where(AuditLog.action == action))).scalars().all()
        )


async def _ends(conversation_id: str, turn_id: str) -> list[Any]:
    return [p for kind, p in await turn_events(conversation_id, turn_id) if kind == "turn.ended"]


# ---------------------------------------------------------------------------
# Two turns tied to their clients in one conversation
# ---------------------------------------------------------------------------


class TestTwoTurnsInOneConversation:
    async def _two(self, usage: Usage, provider: Provider, alice: User) -> tuple[Any, ...]:
        conversation = await usage.conversation(alice)
        # Every call takes a while; each turn calls the model several times.
        provider.delay = 1.0
        first, body1 = await start(usage, alice, conversation.id, keep_running=False)
        second, body2 = await start(usage, alice, conversation.id, keep_running=False)
        readers = (
            asyncio.create_task(_read_all(body1)),
            asyncio.create_task(_read_all(body2)),
        )
        return conversation, first, second, readers

    async def test_active_turn_names_the_latest_and_stop_stops_both(
        self,
        usage: Usage,
        provider: Provider,
        alice: User,  # noqa: F811
    ) -> None:
        conversation, first, second, readers = await self._two(usage, provider, alice)

        active = (
            await usage.call("GET", f"/api/conversations/{conversation.id}/active-turn", by=alice)
        ).json()["data"]
        follower = asyncio.create_task(
            usage.call(
                "POST", "/api/chat/resume", by=alice, json={"conversation_id": conversation.id}
            )
        )
        await asyncio.sleep(0.2)
        stopped = (
            await usage.call(
                "POST", "/api/chat/stop", by=alice, json={"conversation_id": conversation.id}
            )
        ).json()
        followed = events((await asyncio.wait_for(follower, 30)).text)
        await asyncio.wait_for(asyncio.gather(*readers), 30)

        assert active["turn"]["turn_id"] == second
        assert followed[-1][1]["turn_id"] == second
        assert sorted(stopped["turn_ids"]) == sorted([first, second])
        assert (await record(first)).status == (await record(second)).status == "cancelled"
        cancelled = await _audits("chat.turn_cancelled")
        assert len(cancelled) == 2
        for turn_id in (first, second):
            assert await _ends(conversation.id, turn_id) == [{"reason": "cancelled"}]

    async def test_stop_with_a_turn_id_stops_that_one(
        self,
        usage: Usage,
        provider: Provider,
        alice: User,  # noqa: F811
    ) -> None:
        conversation, first, second, readers = await self._two(usage, provider, alice)

        stopped = (
            await usage.call(
                "POST",
                "/api/chat/stop",
                by=alice,
                json={"conversation_id": conversation.id, "turn_id": first},
            )
        ).json()

        assert stopped["turn_ids"] == [first]
        assert (await record(first)).status == "cancelled"
        assert (await record(second)).status == "running"
        await usage.call(
            "POST", "/api/chat/stop", by=alice, json={"conversation_id": conversation.id}
        )
        await asyncio.wait_for(asyncio.gather(*readers), 30)
        assert len(await _audits("chat.turn_cancelled")) == 2


# ---------------------------------------------------------------------------
# Admission under concurrency
# ---------------------------------------------------------------------------


class TestManyAdmissionsAtOnce:
    async def test_fifty_turns_that_keep_running_admit_exactly_the_limit(
        self, usage: Usage, alice: User
    ) -> None:
        conversations = [await usage.conversation(alice) for _ in range(50)]

        results = await asyncio.gather(
            *[
                chat_turns.open_turn(
                    conversation_id=c.id,
                    user_id=alice.id,
                    mode="react",
                    keep_running=True,
                    turn_id=f"fifty-{i:03d}",
                )
                for i, c in enumerate(conversations)
            ],
            return_exceptions=True,
        )

        admitted = [r for r in results if isinstance(r, chat_turns.TurnHandle)]
        refused = [getattr(r, "error_code", repr(r)) for r in results if r not in admitted]
        assert len(admitted) == chat_turns.MAX_KEEP_RUNNING_PER_USER == 5
        assert set(refused) == {"too_many_background_turns"}
        for handle in admitted:
            await chat_turns.close_turn(handle)

    @pytest.mark.parametrize(("first", "second"), [(True, False), (False, True), (True, True)])
    async def test_a_turn_that_keeps_running_is_never_admitted_beside_another(
        self, first: bool, second: bool, usage: Usage, alice: User
    ) -> None:
        both = 0
        for i in range(20):
            conversation = await usage.conversation(alice)
            results = await asyncio.gather(
                chat_turns.open_turn(
                    conversation_id=conversation.id,
                    user_id=alice.id,
                    mode="react",
                    keep_running=first,
                    turn_id=f"a{i}-{first}-{second}",
                ),
                chat_turns.open_turn(
                    conversation_id=conversation.id,
                    user_id=alice.id,
                    mode="react",
                    keep_running=second,
                    turn_id=f"b{i}-{first}-{second}",
                ),
                return_exceptions=True,
            )
            admitted = [r for r in results if isinstance(r, chat_turns.TurnHandle)]
            both += len(admitted) == 2
            for handle in admitted:
                await chat_turns.close_turn(handle)
        assert both == 0


# ---------------------------------------------------------------------------
# One end per turn
# ---------------------------------------------------------------------------


class TestOneEndPerTurn:
    async def test_a_sweep_that_takes_a_live_turn_for_dead_ends_it_once(
        self,
        usage: Usage,
        provider: Provider,
        alice: User,  # noqa: F811
    ) -> None:
        """Process A's loop was blocked past the threshold; B's sweep closed the turn."""
        conversation = await usage.conversation(alice)
        provider.hang_at = 3
        turn_id, body = await start(usage, alice, conversation.id)
        await body.aclose()
        await until(provider.hung.is_set, "the model call that hangs")
        handle = chat_turns._TURNS.pop(turn_id)  # as process B sees it
        await _stamp(turn_id, long_ago=True)

        swept = await chat_turns.ChatTurnSupervisor().sweep()
        chat_turns._TURNS[turn_id] = handle  # back in process A
        stopped = await chat_turns.ChatTurnSupervisor().beat()
        await finished(turn_id)

        assert swept.closed == [turn_id] and stopped == [turn_id]
        row = await record(turn_id)
        assert (row.status, row.error_code) == ("interrupted", "process_lost")
        assert await _ends(conversation.id, turn_id) == [
            {"reason": "interrupted", "closed_because": "process_lost"}
        ]

    async def test_a_stop_that_comes_after_the_answer_does_not_win(
        self, usage: Usage, alice: User
    ) -> None:
        conversation = await usage.conversation(alice)
        handle = await chat_turns.open_turn(
            conversation_id=conversation.id,
            user_id=alice.id,
            mode="react",
            keep_running=True,
            turn_id="answered",
        )
        assert handle is not None
        handle.recorder = TurnEventRecorder(conversation.id, turn_id=handle.turn_id)
        handle.recorder.hold_end()
        handle.recorder.observe_sse("done", {"answer": "pong"})
        # The stop arrives while the turn is past its answer.
        handle.request_stop(chat_turns.STATUS_CANCELLED, actor=_actor(alice))

        status = await chat_turns.close_turn(handle)

        assert status == "completed"
        assert (await record("answered")).status == "completed"
        assert await _ends(conversation.id, "answered") == [{"reason": "completed"}]
        assert await _audits("chat.turn_cancelled") == []
        await usage.call(
            "POST",
            "/api/chat/stop",
            by=alice,
            json={"conversation_id": conversation.id},
            expect=404,
        )


# ---------------------------------------------------------------------------
# A server that stops
# ---------------------------------------------------------------------------


def _stubborn_run(gave_up: asyncio.Event, *, swallow: int) -> Any:
    """An agent run that takes *swallow* cancellations without stopping."""

    async def run(self: Any, *args: Any, **kwargs: Any) -> Any:
        kwargs["on_thinking_delta"]("thinking")
        taken = 0
        while True:
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                taken += 1
                if taken > swallow:
                    gave_up.set()
                    raise

    return run


class TestTheServerStops:
    async def test_a_turn_whose_cancel_is_lost_stops_at_its_next_check(
        self,
        usage: Usage,
        provider: Provider,  # noqa: F811
        alice: User,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        gave_up = asyncio.Event()
        monkeypatch.setattr(ReActAgent, "run", _stubborn_run(gave_up, swallow=0))
        conversation = await usage.conversation(alice)
        turn_id, body = await start(usage, alice, conversation.id)
        await body.aclose()
        handle = chat_turns.local_turn(turn_id)
        assert handle is not None
        await until(lambda: handle.events is not None and len(handle.events) > 1, "the turn")
        # The cancel the shutdown sends goes nowhere.
        monkeypatch.setattr(handle, "cancel_task", lambda: False)

        await chat_turns.stop_local_turns(timeout=20)

        assert handle.finished.is_set()
        row = await record(turn_id)
        assert (row.status, row.error_code) == ("interrupted", "server_stopped")
        assert await _ends(conversation.id, turn_id) == [
            {"reason": "interrupted", "closed_because": "server_stopped"}
        ]

    async def test_a_turn_that_does_not_stop_in_time_is_closed_by_the_shutdown(
        self,
        usage: Usage,
        provider: Provider,  # noqa: F811
        alice: User,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        gave_up = asyncio.Event()
        monkeypatch.setattr(ReActAgent, "run", _stubborn_run(gave_up, swallow=1))
        # The stream waits this long for the agent that ignores its cancel.
        monkeypatch.setattr(chat, "_TURN_STOP_GRACE", 30.0)
        conversation = await usage.conversation(alice)
        turn_id, body = await start(usage, alice, conversation.id)
        await body.aclose()
        handle = chat_turns.local_turn(turn_id)
        assert handle is not None
        await until(lambda: handle.events is not None and len(handle.events) > 1, "the turn")

        await chat_turns.stop_local_turns(timeout=1.0)

        row = await record(turn_id)
        assert (row.status, row.error_code) == ("interrupted", "server_stopped")
        # The turn's task, when it does finish, writes no second end.
        assert handle.task is not None
        handle.task.cancel()
        await finished(turn_id)
        assert await _ends(conversation.id, turn_id) == [
            {"reason": "interrupted", "closed_because": "server_stopped"}
        ]


# ---------------------------------------------------------------------------
# A user or agent switched off; a time limit
# ---------------------------------------------------------------------------


class TestTurnsThatMayNoLongerRun:
    async def _long_turn(
        self, usage: Usage, provider: Provider, user: User, agent: Agent | None = None
    ) -> tuple[str, str]:
        conversation = await usage.conversation(user, agent=agent)
        provider.hang_at = 3
        response = await chat.react_endpoint(
            cast(Any, _Client()),
            chat.ChatStreamRequest(
                q="go",
                conversation_id=conversation.id,
                agent_id=agent.id if agent else None,
                token=usage.token(user),
                keep_running=True,
            ),
        )
        await response.body_iterator.aclose()
        await until(provider.hung.is_set, "the model call that hangs")
        return conversation.id, response.headers["x-turn-id"]

    async def _closed_because(self, conversation_id: str, turn_id: str, reason: str) -> None:
        await finished(turn_id)
        row = await record(turn_id)
        assert (row.status, row.error_code) == ("interrupted", reason)
        assert await _ends(conversation_id, turn_id) == [
            {"reason": "interrupted", "closed_because": reason}
        ]
        closed = await _audits("chat.turn_closed")
        assert [(a.target_id, a.detail) for a in closed] == [(conversation_id, reason)]

    async def test_a_user_switched_off(
        self,
        usage: Usage,
        provider: Provider,
        alice: User,  # noqa: F811
    ) -> None:
        conversation_id, turn_id = await self._long_turn(usage, provider, alice)
        async with create_session() as db:
            await db.execute(update(User).where(User.id == alice.id).values(is_active=False))
            await db.commit()

        assert await chat_turns.ChatTurnSupervisor().beat() == [turn_id]
        await self._closed_because(conversation_id, turn_id, "user_disabled")

    async def test_an_agent_switched_off(
        self,
        usage: Usage,
        provider: Provider,
        alice: User,  # noqa: F811
    ) -> None:
        agent = await usage.agent(alice)
        conversation_id, turn_id = await self._long_turn(usage, provider, alice, agent)
        async with create_session() as db:
            await db.execute(update(Agent).where(Agent.id == agent.id).values(is_active=False))
            await db.commit()

        assert await chat_turns.ChatTurnSupervisor().beat() == [turn_id]
        await self._closed_because(conversation_id, turn_id, "agent_unavailable")

    async def test_an_agent_unpublished_from_under_a_subscriber(
        self,
        usage: Usage,
        provider: Provider,
        alice: User,  # noqa: F811
    ) -> None:
        bob = await usage.user("bob")
        org = await usage.org("acme", alice, bob)
        agent = await usage.agent(alice, org=org)
        await usage.subscribe(bob, "agent", agent)
        conversation_id, turn_id = await self._long_turn(usage, provider, bob, agent)
        # Still usable: the heartbeat leaves it alone.
        assert await chat_turns.ChatTurnSupervisor().beat() == []
        async with create_session() as db:
            # What the unpublish endpoint writes.
            await db.execute(
                update(Agent)
                .where(Agent.id == agent.id)
                .values(
                    visibility="personal",
                    org_id=None,
                    published_at=None,
                    publish_status=None,
                    status="draft",
                )
            )
            await db.commit()

        assert await chat_turns.ChatTurnSupervisor().beat() == [turn_id]
        await self._closed_because(conversation_id, turn_id, "agent_unavailable")

    async def test_a_turn_past_its_time_limit(
        self,
        usage: Usage,
        provider: Provider,
        alice: User,  # noqa: F811
    ) -> None:
        conversation_id, turn_id = await self._long_turn(usage, provider, alice)
        handle = chat_turns.local_turn(turn_id)
        assert handle is not None
        handle.created -= chat_turns.MAX_BACKGROUND_SECONDS + 1

        assert await chat_turns.ChatTurnSupervisor().beat() == [turn_id]
        await self._closed_because(conversation_id, turn_id, "time_limit")


class TestAnAdmissionWhoseCallerLeaves:
    async def test_the_record_it_inserted_is_closed(
        self, usage: Usage, alice: User, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        conversation = await usage.conversation(alice)
        locked = asyncio.Event()
        real_lock = chat_turns._lock_admission

        async def slow_lock(*args: Any) -> None:
            await real_lock(*args)
            locked.set()
            await asyncio.sleep(0.2)  # the caller is cancelled meanwhile

        monkeypatch.setattr(chat_turns, "_lock_admission", slow_lock)
        caller = asyncio.create_task(
            chat_turns.open_turn(
                conversation_id=conversation.id,
                user_id=alice.id,
                mode="react",
                keep_running=True,
                turn_id="left-behind",
            )
        )
        await asyncio.wait_for(locked.wait(), 30)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller

        async def closed() -> bool:
            try:
                return (await record("left-behind")).status == "interrupted"
            except Exception:
                return False

        await until(closed, "the abandoned record to be closed")
        assert chat_turns.local_turn("left-behind") is None
