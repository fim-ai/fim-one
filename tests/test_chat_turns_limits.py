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


# ---------------------------------------------------------------------------
# Recheck: admissions and heartbeats, outside closes, failing checks
# ---------------------------------------------------------------------------


class TestAHeartbeatDuringAnAdmission:
    async def test_a_turn_whose_record_is_not_committed_yet_is_left_alone(
        self,
        usage: Usage,
        provider: Provider,  # noqa: F811
        alice: User,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The heartbeat runs while the admission commits (another task, same process)."""
        from sqlalchemy.ext.asyncio import AsyncSession

        conversation = await usage.conversation(alice)
        real_commit = AsyncSession.commit
        beats: list[list[str]] = []

        async def commit(self: AsyncSession) -> None:
            if not beats:
                beats.append(await chat_turns.ChatTurnSupervisor().beat())
            await real_commit(self)

        monkeypatch.setattr(AsyncSession, "commit", commit)
        handle = await chat_turns.open_turn(
            conversation_id=conversation.id,
            user_id=alice.id,
            mode="react",
            keep_running=True,
            turn_id="mid-admission",
        )
        monkeypatch.setattr(AsyncSession, "commit", real_commit)

        assert handle is not None and beats == [[]]
        assert not handle.stop_requested and not handle.closed_elsewhere
        assert await chat_turns.ChatTurnSupervisor().beat() == []
        assert (await record("mid-admission")).status == "running"
        await chat_turns.close_turn(handle)


class TestAFailingCheck:
    async def test_the_heartbeat_still_stamps_and_checks_the_other_turns(
        self,
        usage: Usage,
        provider: Provider,  # noqa: F811
        alice: User,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from fim_one.core.assembly import visibility

        broken = await usage.agent(alice, name="Broken")
        gone = await usage.agent(alice, name="Gone")
        handles = []
        for i, agent in enumerate((broken, gone)):
            conversation = await usage.conversation(alice, agent=agent)
            handle = await chat_turns.open_turn(
                conversation_id=conversation.id,
                user_id=alice.id,
                mode="react",
                keep_running=True,
                turn_id=f"checked-{i}",
                agent_id=agent.id,
            )
            assert handle is not None
            handles.append(handle)
            await _stamp(handle.turn_id, long_ago=True)
        async with create_session() as db:
            await db.execute(update(Agent).where(Agent.id == gone.id).values(is_active=False))
            await db.commit()
        real = visibility.authorize_use

        async def authorize_use(db: Any, ctx: Any, kind: Any, ids: list[str]) -> Any:
            if ids == [broken.id]:
                raise RuntimeError("the check fell over")
            return await real(db, ctx, kind, ids)

        monkeypatch.setattr(visibility, "authorize_use", authorize_use)

        stopped = await chat_turns.ChatTurnSupervisor().beat()

        assert stopped == ["checked-1"]
        assert not handles[0].stop_requested
        # Stamped before the checks: neither looks dead to another process.
        assert (await chat_turns.ChatTurnSupervisor().sweep()).closed == []
        for handle in handles:
            await chat_turns.close_turn(handle)


class TestAnOutsideClose:
    async def test_this_processs_events_are_written_before_the_end(
        self,
        usage: Usage,
        provider: Provider,  # noqa: F811
        alice: User,
    ) -> None:
        conversation = await usage.conversation(alice)
        provider.hang_at = 3
        turn_id, body = await start(usage, alice, conversation.id)
        await body.aclose()
        await until(provider.hung.is_set, "the model call that hangs")
        handle = chat_turns.local_turn(turn_id)
        assert handle is not None and handle.recorder is not None
        # Something the turn records just before it is closed from outside.
        handle.recorder.record("other", {"note": "late"})

        assert await chat_turns._close_from_outside(
            turn_id, conversation.id, chat_turns.STATUS_INTERRUPTED, chat_turns.SERVER_STOPPED
        )
        handle.request_stop(closed_elsewhere=True)
        await finished(turn_id)

        kinds = [kind for kind, _ in await turn_events(conversation.id, turn_id)]
        assert kinds[-1] == "turn.ended" and kinds.count("turn.ended") == 1
        assert "other" in kinds

    async def test_events_written_after_the_end_are_not_read(
        self, usage: Usage, alice: User
    ) -> None:
        from fim_one.core import conversation_events as log

        conversation = await usage.conversation(alice)
        # Another process closed the turn and wrote its end; this one
        # logged a last event before it learned of it.
        await log.append_events(
            conversation.id,
            [
                log.EventDraft(log.TURN_STARTED, {"mode": "react"}),
                log.EventDraft(
                    log.MESSAGE_USER,
                    log.message_payload(message_id="m1", content="hi", message_type="text"),
                ),
                log.EventDraft(log.TURN_ENDED, {"reason": "cancelled"}),
                log.EventDraft(
                    log.MESSAGE_ASSISTANT,
                    log.message_payload(message_id="m2", content="late", message_type="done"),
                ),
            ],
            turn_id="closed-elsewhere",
        )

        page = (
            await usage.call("GET", f"/api/conversations/{conversation.id}/events", by=alice)
        ).json()["data"]
        async with create_session() as db:
            rows = await log.load_events(db, conversation.id)

        assert [e["type"] for e in page["events"]] == [
            "turn.started",
            "message.user",
            "turn.ended",
        ]
        assert page["next_after_seq"] == 4
        assert [m.content for m in log.project_history(rows)] == ["hi"]


class TestStoppingATurnThatNeverStarted:
    async def test_it_ends_at_once_and_keeps_only_the_message(
        self,
        usage: Usage,
        provider: Provider,  # noqa: F811
        alice: User,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import time

        monkeypatch.setattr(chat_turns, "STOP_WAIT_SECONDS", 30.0)
        conversation = await usage.conversation(alice)
        turn_id, body = await start(usage, alice, conversation.id, keep_running=False)
        handle = chat_turns.local_turn(turn_id)
        assert handle is not None and handle.task is None

        began = time.monotonic()
        stopped = await chat_turns.stop_turn(conversation.id, alice.id, _actor(alice))
        took = time.monotonic() - began

        assert stopped == [turn_id] and took < 10
        assert chat_turns.local_turn(turn_id) is None
        assert (await record(turn_id)).status == "cancelled"
        kinds = [kind for kind, _ in await turn_events(conversation.id, turn_id)]
        assert "message.user" in kinds and kinds[-1] == "turn.ended"
        # Its response, read now, has nothing to show and starts nothing.
        calls = provider.calls
        assert await asyncio.wait_for(_read_all(body), 10) == []
        assert provider.calls == calls


class TestATurnTiedToItsClient:
    async def test_one_its_client_keeps_reading_has_no_time_limit(
        self,
        usage: Usage,
        provider: Provider,  # noqa: F811
        alice: User,
    ) -> None:
        conversation = await usage.conversation(alice)
        provider.hang_at = 3
        turn_id, body = await start(usage, alice, conversation.id, keep_running=False)
        reader = asyncio.create_task(_read_all(body))
        await until(provider.hung.is_set, "the model call that hangs")
        handle = chat_turns.local_turn(turn_id)
        assert handle is not None
        # Admitted long ago, and read all along (nothing waits to be read).
        handle.created -= chat_turns.MAX_BACKGROUND_SECONDS + 1

        assert await chat_turns.ChatTurnSupervisor().beat() == []
        assert (await record(turn_id)).status == "running"
        await usage.call(
            "POST", "/api/chat/stop", by=alice, json={"conversation_id": conversation.id}
        )
        await asyncio.wait_for(reader, 30)

    async def test_one_whose_client_stopped_reading_is_stopped(
        self,
        usage: Usage,
        provider: Provider,  # noqa: F811
        alice: User,
    ) -> None:
        conversation = await usage.conversation(alice)
        turn_id, body = await start(usage, alice, conversation.id, keep_running=False)
        # The client reads one frame and then stays connected without reading.
        first = await body.__anext__()
        assert first
        handle = chat_turns.local_turn(turn_id)
        assert handle is not None
        await until(lambda: handle.waiting_since is not None, "a frame to wait for its read")
        handle.waiting_since -= chat_turns.MAX_UNREAD_SECONDS + 1

        assert await chat_turns.ChatTurnSupervisor().beat() == [turn_id]
        await finished(turn_id)
        row = await record(turn_id)
        assert (row.status, row.error_code) == ("interrupted", "time_limit")
        await body.aclose()


class TestTheModelLookupsOfATurn:
    @pytest.mark.parametrize("endpoint", ["/api/react", "/api/dag"])
    async def test_do_not_share_a_session_at_the_same_time(
        self,
        endpoint: str,
        usage: Usage,
        provider: Provider,  # noqa: F811
        alice: User,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """One AsyncSession runs one statement at a time; the lookups wait for each other."""
        from fim_one.web import deps

        active: dict[int, int] = {}
        overlapped: list[str] = []

        def watched(name: str, real: Any) -> Any:
            async def call(*args: Any, **kwargs: Any) -> Any:
                db = next((a for a in args if hasattr(a, "execute")), None)
                key = id(db)
                active[key] = active.get(key, 0) + 1
                if active[key] > 1:
                    overlapped.append(name)
                try:
                    await asyncio.sleep(0.01)  # yield, as a query does
                    return await real(*args, **kwargs)
                finally:
                    active[key] -= 1

            return call

        for name in ("get_effective_context_budget", "get_effective_fast_context_budget"):
            monkeypatch.setattr(chat, name, watched(name, getattr(deps, name)))
        monkeypatch.setattr(
            chat,
            "_resolve_model_supports_vision",
            watched("vision", chat._resolve_model_supports_vision),
        )
        # What resolve_models does on the session: the main and the fast model.
        for name in ("_resolve_llm", "_resolve_fast_llm"):
            monkeypatch.setattr(chat, name, watched(name, getattr(chat, name)))
        conversation = await usage.conversation(alice)

        sent = await usage.turn(endpoint, alice, conversation=conversation)

        assert "done" in [name for name, _ in sent]
        assert overlapped == []


# ---------------------------------------------------------------------------
# Turns of one user at once, of every kind
# ---------------------------------------------------------------------------


class TestTurnsOfOneUserAtOnce:
    """Each running turn may consume what was left of the quota when it was
    admitted; the number of them a user runs at once is what bounds the sum."""

    async def test_fifty_turns_tied_to_their_clients_admit_exactly_the_limit(
        self, usage: Usage, alice: User
    ) -> None:
        conversations = [await usage.conversation(alice) for _ in range(50)]

        results = await asyncio.gather(
            *[
                chat_turns.open_turn(
                    conversation_id=c.id,
                    user_id=alice.id,
                    mode="react",
                    keep_running=False,
                    turn_id=f"tied-{i:03d}",
                )
                for i, c in enumerate(conversations)
            ],
            return_exceptions=True,
        )

        admitted = [r for r in results if isinstance(r, chat_turns.TurnHandle)]
        refused = [getattr(r, "error_code", repr(r)) for r in results if r not in admitted]
        assert len(admitted) == chat_turns.MAX_TURNS_PER_USER == 12
        assert set(refused) == {"too_many_concurrent_turns"}
        # One ends, one more is admitted.
        await chat_turns.close_turn(admitted.pop())
        extra = await usage.conversation(alice)
        again = await chat_turns.open_turn(
            conversation_id=extra.id,
            user_id=alice.id,
            mode="react",
            keep_running=False,
            turn_id="tied-again",
        )
        assert isinstance(again, chat_turns.TurnHandle)
        for handle in [*admitted, again]:
            await chat_turns.close_turn(handle)

    async def test_every_kind_of_turn_counts_and_another_user_is_not_affected(
        self, usage: Usage, alice: User, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(chat_turns, "MAX_TURNS_PER_USER", 3)
        bob = await usage.user("bob")
        kinds: list[dict[str, Any]] = [
            {"keep_running": True},
            {"keep_running": False, "entry": "api"},
            {"keep_running": False},
        ]
        handles = []
        for i, kind in enumerate(kinds):
            conversation = await usage.conversation(alice)
            handles.append(
                await chat_turns.open_turn(
                    conversation_id=conversation.id,
                    user_id=alice.id,
                    mode="react",
                    turn_id=f"kind-{i}",
                    **kind,
                )
            )
        assert all(isinstance(h, chat_turns.TurnHandle) for h in handles)

        for i, kind in enumerate(kinds):
            conversation = await usage.conversation(alice)
            with pytest.raises(chat_turns.AppError) as refused:
                await chat_turns.open_turn(
                    conversation_id=conversation.id,
                    user_id=alice.id,
                    mode="react",
                    turn_id=f"over-{i}",
                    **kind,
                )
            assert refused.value.error_code == "too_many_concurrent_turns"
            assert refused.value.status_code == 429

        theirs = await chat_turns.open_turn(
            conversation_id=(await usage.conversation(bob)).id,
            user_id=bob.id,
            mode="react",
            keep_running=False,
            turn_id="bob-0",
        )
        assert isinstance(theirs, chat_turns.TurnHandle)
        for handle in [*handles, theirs]:
            assert handle is not None
            await chat_turns.close_turn(handle)

    async def test_a_record_of_a_dead_process_does_not_count(
        self, usage: Usage, alice: User, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(chat_turns, "MAX_TURNS_PER_USER", 1)
        first = await chat_turns.open_turn(
            conversation_id=(await usage.conversation(alice)).id,
            user_id=alice.id,
            mode="react",
            keep_running=False,
            turn_id="dead",
        )
        assert first is not None
        await _stamp("dead", long_ago=True)

        second = await chat_turns.open_turn(
            conversation_id=(await usage.conversation(alice)).id,
            user_id=alice.id,
            mode="react",
            keep_running=False,
            turn_id="alive",
        )

        assert isinstance(second, chat_turns.TurnHandle)
        await chat_turns.close_turn(second)
        await chat_turns.close_turn(first)

    async def test_turns_without_a_conversation_count_too(
        self, usage: Usage, provider: Provider, alice: User, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(chat_turns, "MAX_TURNS_PER_USER", 2)

        async def ask() -> Any:
            return await chat.react_endpoint(
                _Client(), chat.ChatStreamRequest(q="say pong", token=usage.token(alice))
            )

        first, second = await ask(), await ask()
        assert chat_turns.unrecorded_turns(alice.id) == 2
        with pytest.raises(chat_turns.AppError) as refused:
            await ask()
        assert refused.value.error_code == "too_many_concurrent_turns"
        # A recorded turn is refused on the same count.
        with pytest.raises(chat_turns.AppError):
            await chat_turns.open_turn(
                conversation_id=(await usage.conversation(alice)).id,
                user_id=alice.id,
                mode="react",
                keep_running=False,
                turn_id="recorded",
            )

        # Read to the end, the first gives its place back.
        sent = [item async for chunk in first.body_iterator for item in events(str(chunk))]
        assert "done" in [name for name, _ in sent]
        assert chat_turns.unrecorded_turns(alice.id) == 1
        third = await ask()
        # Never read: the place goes back with the response.
        await second.body_iterator.aclose()
        del second
        async for _ in third.body_iterator:
            pass
        del third
        import gc

        gc.collect()
        assert chat_turns.unrecorded_turns(alice.id) == 0

    async def test_the_parallel_probe_is_bounded(
        self, usage: Usage, provider: Provider
    ) -> None:
        """Twenty turns sent at once by a user one token short of the cap:
        at most the limit run, and each consumes what was left plus one call."""
        from fim_one.db.models.usage_ledger import UsageLedger

        from .usage.provider import UNIT

        cap = 100_000
        await usage.cap(cap)
        carol = await usage.user("carol")
        await usage.add(
            UsageLedger(user_id=carol.id, source_type="endpoint", entry="before", total_tokens=cap - 1)
        )
        provider.delay = 0.2

        results = await asyncio.gather(
            *[
                usage.call(
                    "POST",
                    "/api/react",
                    json={"q": "say pong", "token": usage.token(carol)},
                    expect=(200, 429),
                )
                for _ in range(20)
            ]
        )

        codes = [r.status_code for r in results]
        assert codes.count(200) == chat_turns.MAX_TURNS_PER_USER
        refused = {r.json()["error_code"] for r in results if r.status_code == 429}
        assert refused == {"too_many_concurrent_turns"}
        over = await usage.quota_used(carol) - cap
        assert over < chat_turns.MAX_TURNS_PER_USER * (1 + UNIT)

    async def test_a_turn_refused_or_failed_before_it_streams_holds_no_place(
        self, usage: Usage, provider: Provider, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fim_one.db.models.usage_ledger import UsageLedger

        monkeypatch.setattr(chat_turns, "MAX_TURNS_PER_USER", 2)
        await usage.cap(100)
        dave = await usage.user("dave")
        erin = await usage.user("erin")
        await usage.add(
            UsageLedger(user_id=dave.id, source_type="endpoint", entry="before", total_tokens=100)
        )
        for _ in range(5):
            refused = await usage.call(
                "POST", "/api/react", json={"q": "x", "token": usage.token(dave)}, expect=429
            )
            assert refused.json()["error_code"] == "token_quota_exceeded"
        # Failing after admission, before the response: the provider is down
        # for the call that classifies the question.
        monkeypatch.setattr(
            chat.agent_runtime,
            "resolve_toolset",
            lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("no tools today")),
        )
        for _ in range(5):
            with pytest.raises(RuntimeError):
                await chat.react_endpoint(
                    _Client(), chat.ChatStreamRequest(q="say pong", token=usage.token(erin))
                )
        assert chat_turns._RESERVED == {}

    async def test_a_place_nobody_took_is_forgotten(
        self, usage: Usage, alice: User, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(chat_turns, "MAX_TURNS_PER_USER", 1)
        await chat_turns.reserve_turn(alice.id)
        with pytest.raises(chat_turns.AppError):
            await chat_turns.reserve_turn(alice.id)
        monkeypatch.setattr(chat_turns, "RESERVED_SECONDS", 0.0)
        place = await chat_turns.reserve_turn(alice.id)
        chat_turns.release_reserved_turn(place)
        assert chat_turns._RESERVED == {}

    async def test_a_late_release_gives_up_its_own_place_and_no_other(
        self, usage: Usage, alice: User, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(chat_turns, "MAX_TURNS_PER_USER", 1)
        slow = await chat_turns.reserve_turn(alice.id)
        assert slow is not None
        # Its preparation took longer than a place is kept: forgotten.
        slow.at -= chat_turns.RESERVED_SECONDS + 1
        other = await chat_turns.reserve_turn(alice.id)
        assert other is not None
        # The slow request ends at last and gives back what it held.
        chat_turns.release_reserved_turn(slow)
        # The other request's place is still held: no third turn gets in.
        assert chat_turns._RESERVED[other.key] == [other]
        with pytest.raises(chat_turns.AppError):
            await chat_turns.reserve_turn(alice.id)
        chat_turns.release_reserved_turn(other)
        chat_turns.release_reserved_turn(other)
        assert chat_turns._RESERVED == {}


class TestTurnsOfOneMembersTokens:
    """Organization tokens spend their creator's quota: the tokens one
    member created are counted together, whatever organization they are in."""

    async def _token_account(self, usage: Usage, creator: User, org_id: str, name: str) -> User:
        from fim_one.db.models.org_token import OrgToken

        account = await usage.user(name)
        await usage.add(
            OrgToken(
                org_id=org_id,
                name=name,
                key_prefix=name[:8],
                key_hash=name * 4,
                service_user_id=account.id,
                agent_ids=[],
                created_by=creator.id,
            )
        )
        return account

    async def test_tokens_in_two_organizations_share_one_limit(
        self, usage: Usage, alice: User, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ORG_TOKEN_ORG_CONCURRENCY", "3")
        bob = await usage.user("bob")
        first_org = await usage.org("first", alice)
        second_org = await usage.org("second", alice)
        accounts = [
            await self._token_account(usage, alice, first_org.id, "tok-a"),
            await self._token_account(usage, alice, second_org.id, "tok-b"),
        ]
        theirs = await self._token_account(usage, bob, second_org.id, "tok-c")

        async def open_for(account: User, turn_id: str) -> Any:
            return await chat_turns.open_turn(
                conversation_id=(await usage.conversation(account)).id,
                user_id=account.id,
                mode="react",
                keep_running=False,
                turn_id=turn_id,
            )

        handles = [await open_for(accounts[i % 2], f"pool-{i}") for i in range(3)]
        assert all(isinstance(h, chat_turns.TurnHandle) for h in handles)
        for account in accounts:
            with pytest.raises(chat_turns.AppError) as refused:
                await open_for(account, f"over-{account.username}")
            assert refused.value.error_code == "too_many_concurrent_turns"
            with pytest.raises(chat_turns.AppError):
                await chat_turns.reserve_turn(account.id)
        # The creator's own turns, and another member's tokens, are counted apart.
        others = [await open_for(alice, "own"), await open_for(theirs, "theirs")]
        assert all(isinstance(h, chat_turns.TurnHandle) for h in others)
        for handle in [*handles, *others]:
            await chat_turns.close_turn(handle)
