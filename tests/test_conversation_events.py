"""The conversation event log.

What is checked here:

- sequence numbers under concurrent writers (SQLite file as the application
  opens it; PostgreSQL as well when ``FIM_TEST_PG_URL`` is set);
- the size limit of a payload;
- which stream events of a turn become log events;
- real turns through ``/api/react`` and ``/api/dag`` with a scripted model:
  the messages rebuilt from the log equal the rows of ``messages``;
- the read endpoint and who may call it;
- that the log goes with its conversation.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

import fim_one.db.models  # noqa: F401
from fim_one.core import conversation_events as ce
from fim_one.core.agent import ReActAgent
from fim_one.core.conversation_events import (
    MAX_FIELD_CHARS,
    MAX_PAYLOAD_BYTES,
    MESSAGE_METADATA_OMITTED,
    EventDraft,
    TurnEventRecorder,
    append_events,
    clamp_payload,
    event_from_sse,
    load_events,
    project_history,
)
from fim_one.core.planner.checkpoint import DAGCheckpoint
from fim_one.db import create_session, init_db, shutdown_db
from fim_one.db.base import Base
from fim_one.db.models import Conversation, ConversationEvent, Message, User
from fim_one.db.models.channel import ConfirmationRequest
from fim_one.db.models.organization import Organization, OrgMembership
from fim_one.web import create_app
from fim_one.web.auth import create_access_token

from .fake_llm import NO_NATIVE_TOOLS, FakeLLM, FakeResponse, json_answer
from .migration_db import own_pg_database

pytestmark = pytest.mark.timeout(120)

_PG = os.environ.get("FIM_TEST_PG_URL")
_BACKENDS = [
    pytest.param("sqlite", id="sqlite"),
    pytest.param(
        "postgresql",
        id="postgresql",
        marks=pytest.mark.skipif(not _PG, reason="FIM_TEST_PG_URL not set"),
    ),
]

_EVERY_ANSWER: dict[str, Any] = {
    "steps": [{"id": "step_1", "task": "say pong", "dependencies": []}],
    "type": "final_answer",
    "reasoning": "finished",
    "answer": "pong",
    "achieved": True,
    "confidence": 1.0,
}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(params=_BACKENDS)
async def db_env(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> AsyncIterator[str]:
    """The application's own engine on an empty database (on PostgreSQL, one of its own)."""
    with contextlib.ExitStack() as stack:
        if request.param == "sqlite":
            url = f"sqlite+aiosqlite:///{tmp_path / 'app.db'}"
        else:
            url = (
                stack.enter_context(own_pg_database("cev"))
                .set(drivername="postgresql+asyncpg")
                .render_as_string(hide_password=False)
            )
        monkeypatch.setenv("DATABASE_URL", url)
        monkeypatch.setenv("JWT_SECRET_KEY", "test-jwt-secret-conversation-events-long-enough")
        monkeypatch.setenv("UPLOADS_DIR", str(tmp_path / "uploads"))
        await init_db()
        try:
            from fim_one.db import engine as engine_mod

            assert engine_mod._engine is not None
            async with engine_mod._engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            yield str(request.param)
        finally:
            await shutdown_db()


class World:
    """An owner with a conversation, a stranger, and a user of another organization."""

    def __init__(self) -> None:
        self.owner = str(uuid.uuid4())
        self.stranger = str(uuid.uuid4())
        self.outsider = str(uuid.uuid4())
        self.conversation = str(uuid.uuid4())
        self.tokens: dict[str, str] = {}

    def headers(self, user_id: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.tokens[user_id]}"}


@pytest.fixture()
async def world(db_env: str) -> World:
    w = World()
    org_a, org_b = str(uuid.uuid4()), str(uuid.uuid4())
    async with create_session() as db:
        for user_id, name in ((w.owner, "owner"), (w.stranger, "stranger"), (w.outsider, "out")):
            db.add(User(id=user_id, email=f"{name}@x.io", username=name, password_hash="x"))
            w.tokens[user_id] = create_access_token(user_id, f"{name}@x.io")
        db.add(Organization(id=org_a, name="A", slug=f"a-{org_a[:6]}", owner_id=w.owner))
        db.add(Organization(id=org_b, name="B", slug=f"b-{org_b[:6]}", owner_id=w.outsider))
        await db.flush()
        for org, user_id in ((org_a, w.owner), (org_a, w.stranger), (org_b, w.outsider)):
            db.add(OrgMembership(id=str(uuid.uuid4()), org_id=org, user_id=user_id, role="member"))
        db.add(Conversation(id=w.conversation, user_id=w.owner, title="t", mode="react"))
        await db.commit()
    return w


@pytest.fixture()
def app(db_env: str) -> FastAPI:
    return create_app()


@pytest.fixture()
def script(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[FakeResponse]:
    """The scripted model behind every chat turn; a test may replace its replies."""
    from fim_one.web.api import chat as chat_mod

    replies: list[FakeResponse] = [json_answer(_EVERY_ANSWER)]

    def _fake() -> FakeLLM:
        return FakeLLM(list(replies), abilities=NO_NATIVE_TOOLS)

    async def _llm(_cfg: Any, _db: Any) -> FakeLLM:
        return _fake()

    class _Registry:
        def get_default(self) -> FakeLLM:
            return _fake()

        def get_by_role(self, _role: str) -> FakeLLM:
            return _fake()

    async def _registry(_db: Any) -> _Registry:
        return _Registry()

    async def _no_network(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a chat turn under test reached for a real model")

    monkeypatch.setattr(
        chat_mod,
        "_conversation_sandbox_root",
        lambda conversation_id: tmp_path / "sandbox" / conversation_id if conversation_id else None,
    )
    monkeypatch.setattr(
        chat_mod, "DAGCheckpoint", lambda: DAGCheckpoint(str(tmp_path / "dag_checkpoints"))
    )
    monkeypatch.setattr(chat_mod, "ReActAgent", ReActAgent)
    monkeypatch.setattr(chat_mod, "_resolve_llm", _llm)
    monkeypatch.setattr(chat_mod, "_resolve_fast_llm", _llm)
    monkeypatch.setattr(chat_mod, "get_model_registry_with_group", _registry)
    monkeypatch.setattr("fim_one.web.deps.get_model_registry_with_group", _registry)
    monkeypatch.setattr("litellm.acompletion", _no_network)
    monkeypatch.setattr("litellm.aresponses", _no_network)
    return replies


async def _turn(app: FastAPI, endpoint: str, world: World, q: str = "say pong") -> str:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        resp = await client.post(
            endpoint,
            json={
                "q": q,
                "conversation_id": world.conversation,
                "token": world.tokens[world.owner],
            },
        )
    assert resp.status_code == 200, resp.text
    return resp.text


async def _log(conversation_id: str) -> list[ConversationEvent]:
    async with create_session() as db:
        rows: list[ConversationEvent] = await load_events(db, conversation_id)
        return rows


async def _settled_log(conversation_id: str) -> list[ConversationEvent]:
    """The log once the turns' background writes have landed."""
    rows: list[ConversationEvent] = []
    for _ in range(100):
        rows = await _log(conversation_id)
        started = sum(1 for r in rows if r.type == ce.TURN_STARTED)
        ended = sum(1 for r in rows if r.type == ce.TURN_ENDED)
        if started and started == ended:
            return rows
        await asyncio.sleep(0.05)
    return rows


async def _messages(conversation_id: str) -> list[Message]:
    async with create_session() as db:
        return list(
            (
                await db.execute(select(Message).where(Message.conversation_id == conversation_id))
            )
            .scalars()
            .all()
        )


def _stored(message: Message) -> tuple[str, str, str | None, str, dict[str, Any] | None]:
    metadata = message.metadata_ if isinstance(message.metadata_, dict) else None
    kept = (
        {k: v for k, v in metadata.items() if k not in MESSAGE_METADATA_OMITTED}
        if metadata
        else None
    )
    return (message.id, message.role, message.content, message.message_type, kept or None)


def _projected(message: ce.ProjectedMessage) -> tuple[Any, ...]:
    return (message.id, message.role, message.content, message.message_type, message.metadata)


async def _assert_log_rebuilds_messages(conversation_id: str) -> list[ConversationEvent]:
    events = await _settled_log(conversation_id)
    history = project_history(events)
    stored = await _messages(conversation_id)
    assert stored, "the turn stored no message"
    assert not any(m.truncated for m in history)
    # ``messages.created_at`` has one-second resolution, so the table has no
    # reliable order of its own; the log's order is checked on its own terms.
    assert sorted(map(_projected, history)) == sorted(map(_stored, stored))
    assert [e.seq for e in events] == list(range(1, len(events) + 1))
    return events


# ---------------------------------------------------------------------------
# Payload size
# ---------------------------------------------------------------------------


class TestPayloadLimit:
    def test_a_small_payload_is_stored_as_it_is(self) -> None:
        assert clamp_payload(ce.TOOL_STARTED, {"tool_name": "x", "tool_args": {"a": 1}}) == (
            {"tool_name": "x", "tool_args": {"a": 1}},
            False,
        )

    def test_none_stays_none(self) -> None:
        assert clamp_payload(ce.TURN_STARTED, None) == (None, False)

    def test_a_long_string_outside_a_message_is_cut_and_marked(self) -> None:
        payload, truncated = clamp_payload(
            ce.TOOL_FINISHED, {"observation": "x" * (MAX_FIELD_CHARS * 3), "nested": [{"a": "ok"}]}
        )
        assert truncated and payload is not None
        assert len(payload["observation"]) < MAX_FIELD_CHARS + 50
        assert payload["nested"] == [{"a": "ok"}]

    def test_file_sized_tool_output_does_not_reach_the_log(self) -> None:
        payload, truncated = clamp_payload(
            ce.TOOL_FINISHED, {"observation": "A" * 5_000_000, "tool_args": {"data": "B" * 900_000}}
        )
        assert truncated
        assert len(json.dumps(payload).encode()) < 3 * MAX_FIELD_CHARS

    def test_many_fields_over_the_cap_leave_only_their_names(self) -> None:
        payload, truncated = clamp_payload(
            ce.TOOL_FINISHED, {f"k{i}": "y" * MAX_FIELD_CHARS for i in range(60)}
        )
        assert truncated and payload is not None and payload["dropped"] is True
        assert len(json.dumps(payload).encode()) <= MAX_PAYLOAD_BYTES

    def test_a_message_keeps_long_text_whole_under_the_cap(self) -> None:
        text = "字" * 50_000
        payload, truncated = clamp_payload(
            ce.MESSAGE_ASSISTANT,
            {"message_id": "m", "content": text, "message_type": "done", "metadata": None},
        )
        assert not truncated and payload is not None and payload["content"] == text

    def test_a_message_over_the_cap_loses_metadata_then_the_end_of_its_text(self) -> None:
        payload, truncated = clamp_payload(
            ce.MESSAGE_USER,
            {
                "message_id": "m",
                "content": "字\n" * 300_000,
                "message_type": "text",
                "metadata": {"images": ["i"]},
            },
        )
        assert truncated and payload is not None
        assert payload["message_id"] == "m" and payload["metadata"] is None
        assert payload["content"].startswith("字\n字\n")
        assert len(json.dumps(payload, ensure_ascii=False).encode()) <= MAX_PAYLOAD_BYTES

    def test_values_that_are_not_json_are_stored_as_text(self) -> None:
        payload, _ = clamp_payload(ce.TOOL_STARTED, {"tool_args": {"path": Path("/tmp/x")}})
        assert payload == {"tool_args": {"path": "/tmp/x"}}

    def test_the_stored_payload_is_a_copy(self) -> None:
        args = {"a": [1]}
        payload, _ = clamp_payload(ce.TOOL_STARTED, {"tool_args": args})
        args["a"].append(2)
        assert payload == {"tool_args": {"a": [1]}}


# ---------------------------------------------------------------------------
# Stream events -> log events
# ---------------------------------------------------------------------------


class TestEventFromSse:
    @pytest.mark.parametrize(
        ("event", "data"),
        [
            ("step", {"type": "thinking", "status": "delta", "content": "to"}),
            ("step", {"type": "answer", "status": "start"}),
            ("answer", {"status": "delta", "content": "to"}),
            ("answer", {"status": "done"}),
            ("done", {"answer": "x"}),
            ("step_title", {"iteration": 1, "title": "t"}),
            ("post_processing", {}),
            ("step_progress", {"step_id": "s", "event": "thinking_delta", "content": "t"}),
            ("step_progress", {"step_id": "s", "event": "iteration", "type": "thinking"}),
        ],
    )
    def test_tokens_and_decoration_are_not_logged(self, event: str, data: Any) -> None:
        assert event_from_sse(event, data) is None

    def test_a_react_tool_call(self) -> None:
        start = event_from_sse(
            "step",
            {
                "type": "iteration",
                "status": "start",
                "iteration": 2,
                "tool_name": "t",
                "tool_args": {"a": 1},
                "reasoning": "r",
            },
        )
        assert start == EventDraft(
            ce.TOOL_STARTED, {"iteration": 2, "tool_name": "t", "tool_args": {"a": 1}}
        )
        done = event_from_sse(
            "step",
            {
                "type": "iteration",
                "status": "done",
                "iteration": 2,
                "tool_name": "t",
                "tool_args": {"a": 1},
                "reasoning": "r",
                "observation": "o",
                "error": None,
                "iter_elapsed": 0.1,
            },
        )
        assert done is not None and done.type == ce.TOOL_FINISHED
        assert done.payload is not None and done.payload["observation"] == "o"
        assert "reasoning" not in done.payload

    def test_model_output_is_logged_once_per_iteration(self) -> None:
        assert event_from_sse("step", {"type": "thinking", "status": "start", "iteration": 1}) == (
            EventDraft(ce.MODEL_STARTED, {"iteration": 1})
        )
        assert event_from_sse(
            "step", {"type": "thinking", "status": "done", "iteration": 1, "reasoning": "r"}
        ) == EventDraft(ce.MODEL_FINISHED, {"iteration": 1, "reasoning": "r"})

    def test_a_plan_step_and_its_tool_call(self) -> None:
        assert event_from_sse("step_progress", {"step_id": "s1", "event": "started"}) == (
            EventDraft(ce.STEP_STARTED, {"step_id": "s1"})
        )
        tool = event_from_sse(
            "step_progress",
            {
                "step_id": "s1",
                "event": "iteration",
                "type": "tool_call",
                "status": "start",
                "iteration": 1,
                "tool_name": "t",
                "tool_args": {},
                "reasoning": "r",
                "observation": None,
                "error": None,
            },
        )
        assert tool == EventDraft(
            ce.TOOL_STARTED, {"step_id": "s1", "iteration": 1, "tool_name": "t", "tool_args": {}}
        )
        finished = event_from_sse(
            "step_progress", {"step_id": "s1", "event": "completed", "result": "ok"}
        )
        assert finished == EventDraft(ce.STEP_FINISHED, {"step_id": "s1", "result": "ok"})
        check = event_from_sse("step_progress", {"step_id": "s1", "event": "verification"})
        assert check is not None and check.type == ce.STEP_VERIFICATION

    @pytest.mark.parametrize(
        ("event", "data", "expected"),
        [
            ("compact", {"original_messages": 9, "kept_messages": 3},
             EventDraft(ce.CONTEXT_COMPACTED, {"original_messages": 9, "kept_messages": 3})),
            ("inject", {"type": "inject", "content": "more", "id": "i1"},
             EventDraft(ce.INJECT_ABSORBED, {"content": "more", "id": "i1"})),
            ("error", {"code": "run_failed"}, EventDraft(ce.TURN_ERROR, {"code": "run_failed"})),
            ("guardrail_tripwired", {"reason": "no"}, EventDraft(ce.TURN_BLOCKED, {"reason": "no"})),
            ("phase", {"name": "planning", "status": "start"},
             EventDraft(ce.PHASE_CHANGED, {"name": "planning", "status": "start"})),
            ("suggestions", {"items": ["a"]}, EventDraft(ce.SUGGESTIONS_GENERATED, {"items": ["a"]})),
        ],
    )
    def test_the_rest_of_the_vocabulary(self, event: str, data: Any, expected: EventDraft) -> None:
        assert event_from_sse(event, data) == expected

    def test_an_unknown_stream_event_is_kept(self) -> None:
        assert event_from_sse("brand_new", {"a": 1}) == EventDraft(
            ce.OTHER, {"event": "brand_new", "data": {"a": 1}}
        )


# ---------------------------------------------------------------------------
# Sequence numbers
# ---------------------------------------------------------------------------


class TestSequence:
    async def test_numbers_start_at_one_and_follow_the_order_given(self, world: World) -> None:
        first = await append_events(world.conversation, [EventDraft("a"), EventDraft("b")])
        second = await append_events(world.conversation, [EventDraft("c")], turn_id="t1")
        assert (first, second) == ([1, 2], [3])
        rows = await _log(world.conversation)
        assert [(r.seq, r.type, r.turn_id) for r in rows] == [
            (1, "a", None),
            (2, "b", None),
            (3, "c", "t1"),
        ]
        assert all(r.created_at is not None for r in rows)

    async def test_each_conversation_counts_on_its_own(self, world: World) -> None:
        other = str(uuid.uuid4())
        async with create_session() as db:
            db.add(Conversation(id=other, user_id=world.owner, title="o", mode="react"))
            await db.commit()
        await append_events(world.conversation, [EventDraft("a"), EventDraft("b")])
        assert await append_events(other, [EventDraft("a")]) == [1]

    async def test_concurrent_writers_never_share_or_skip_a_number(self, world: World) -> None:
        writers, per_batch = 24, 3
        start = asyncio.Event()

        async def _one(n: int) -> list[int]:
            await start.wait()
            return await append_events(
                world.conversation,
                [EventDraft("w", {"writer": n, "i": i}) for i in range(per_batch)],
                turn_id=f"w{n}",
            )

        tasks = [asyncio.create_task(_one(n)) for n in range(writers)]
        await asyncio.sleep(0)
        start.set()
        batches = await asyncio.gather(*tasks)

        numbers = sorted(n for batch in batches for n in batch)
        assert numbers == list(range(1, writers * per_batch + 1))
        # A batch is written whole: its numbers are consecutive, in order.
        for batch in batches:
            assert batch == list(range(batch[0], batch[0] + per_batch))
        rows = await _log(world.conversation)
        assert [r.seq for r in rows] == numbers
        for row in rows:
            assert row.turn_id == f"w{row.payload['writer']}"

    async def test_a_reader_never_sees_a_number_below_one_it_has_read(self, world: World) -> None:
        """Numbers appear in commit order: polling by ``after_seq`` misses nothing."""
        stop = asyncio.Event()
        seen: list[int] = []

        async def _reader() -> None:
            last = 0
            while not stop.is_set():
                async with create_session() as db:
                    rows = await load_events(db, world.conversation, after_seq=last)
                seen.extend(r.seq for r in rows)
                if rows:
                    last = rows[-1].seq
                await asyncio.sleep(0)
            async with create_session() as db:
                seen.extend(
                    r.seq for r in await load_events(db, world.conversation, after_seq=last)
                )

        reader = asyncio.create_task(_reader())
        await asyncio.gather(
            *(append_events(world.conversation, [EventDraft("w")]) for _ in range(40))
        )
        stop.set()
        await reader
        assert seen == list(range(1, 41))

    async def test_a_conversation_that_does_not_exist_is_refused(self, db_env: str) -> None:
        with pytest.raises(LookupError):
            await append_events(str(uuid.uuid4()), [EventDraft("a")])

    async def test_the_unique_constraint_is_on_the_table(self, db_env: str) -> None:
        from sqlalchemy.exc import IntegrityError

        conv = str(uuid.uuid4())
        async with create_session() as db:
            db.add(User(id="u", email="u@x.io", username="u", password_hash="x"))
            db.add(Conversation(id=conv, user_id="u", title="t", mode="react"))
            await db.flush()
            db.add(ConversationEvent(conversation_id=conv, seq=1, type="a"))
            db.add(ConversationEvent(conversation_id=conv, seq=1, type="b"))
            with pytest.raises(IntegrityError):
                await db.commit()


# ---------------------------------------------------------------------------
# The recorder
# ---------------------------------------------------------------------------


class TestRecorder:
    async def test_events_are_written_in_the_order_recorded(self, world: World) -> None:
        recorder = TurnEventRecorder(world.conversation)
        for i in range(30):
            recorder.record("n", {"i": i})
            if i % 7 == 0:
                await asyncio.sleep(0)
        await recorder.flush()
        rows = await _log(world.conversation)
        assert [r.payload["i"] for r in rows] == list(range(30))
        assert {r.turn_id for r in rows} == {recorder.turn_id}

    async def test_a_turn_nobody_finished_ends_as_interrupted(self, world: World) -> None:
        recorder = TurnEventRecorder(world.conversation)
        recorder.observe_sse("step", {"type": "thinking", "status": "start", "iteration": 1})
        recorder.end()
        recorder.end()
        # A task that is slow to stop reports after the end: not taken.
        recorder.observe_sse("step", {"type": "thinking", "status": "start", "iteration": 2})
        await recorder.flush()
        rows = await _log(world.conversation)
        assert [(r.type, r.payload) for r in rows] == [
            (ce.MODEL_STARTED, {"iteration": 1}),
            (ce.TURN_ENDED, {"reason": "interrupted"}),
        ]

    async def test_an_event_is_timed_when_it_is_recorded(self, world: World) -> None:
        recorder = TurnEventRecorder(world.conversation)
        recorder.record("first")
        await asyncio.sleep(0.05)
        recorder.record("second")
        await recorder.flush()
        first, second = await _log(world.conversation)
        assert 0.04 <= (second.created_at - first.created_at).total_seconds() < 1

    @pytest.mark.parametrize(
        ("stream", "reason"),
        [
            ([("done", {})], "completed"),
            ([("error", {"code": "x"})], "failed"),
            ([("error", {"code": "quota"}), ("done", {})], "completed"),
            ([("guardrail_tripwired", {"reason": "r"})], "blocked"),
        ],
    )
    async def test_the_end_says_how_the_turn_went(
        self, world: World, stream: list[tuple[str, Any]], reason: str
    ) -> None:
        recorder = TurnEventRecorder(world.conversation)
        for event, data in stream:
            recorder.observe_sse(event, data)
        recorder.end()
        await recorder.flush()
        assert (await _log(world.conversation))[-1].payload == {"reason": reason}

    async def test_an_error_outside_the_stream_fails_the_turn(self, world: World) -> None:
        recorder = TurnEventRecorder(world.conversation)
        recorder.error({"code": "structured_output_failed"})
        recorder.end()
        await recorder.flush()
        assert [r.type for r in await _log(world.conversation)] == [ce.TURN_ERROR, ce.TURN_ENDED]
        assert (await _log(world.conversation))[-1].payload == {"reason": "failed"}

    async def test_a_cut_payload_is_marked_on_the_row(self, world: World) -> None:
        recorder = TurnEventRecorder(world.conversation)
        recorder.record(ce.TOOL_FINISHED, {"observation": "x" * (MAX_FIELD_CHARS + 1)})
        recorder.message("user", message_id="m", content="字" * 200_000, message_type="text")
        recorder.record(ce.TOOL_STARTED, {"tool_name": "t"})
        await recorder.flush()
        rows = await _log(world.conversation)
        assert [r.truncated for r in rows] == [True, True, False]
        (message,) = project_history(rows)
        assert message.truncated and message.id == "m"

    async def test_a_failed_write_does_not_reach_the_caller(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _broken(*_args: Any, **_kwargs: Any) -> list[int]:
            raise RuntimeError("database is down")

        monkeypatch.setattr(ce, "append_events", _broken)
        recorder = TurnEventRecorder(world.conversation)
        recorder.record("a")
        recorder.end()
        await recorder.flush()
        await ce.record_event(world.conversation, "b")
        assert await _log(world.conversation) == []

    async def test_a_conversation_deleted_mid_turn_does_not_reach_the_caller(
        self, db_env: str
    ) -> None:
        recorder = TurnEventRecorder(str(uuid.uuid4()))
        recorder.record("a")
        await recorder.flush()


# ---------------------------------------------------------------------------
# Whole turns: the log rebuilds the messages
# ---------------------------------------------------------------------------


class TestTurnsAreLogged:
    async def test_a_react_turn(self, app: FastAPI, world: World, script: list[Any]) -> None:
        body = await _turn(app, "/api/react", world)
        assert "event: done" in body, body[-2000:]

        events = await _assert_log_rebuilds_messages(world.conversation)
        types = [e.type for e in events]
        assert types[0] == ce.TURN_STARTED and types[-1] == ce.TURN_ENDED
        assert events[0].payload == {"mode": "react", "agent_id": None, "org_id": None}
        assert events[-1].payload == {"reason": "completed"}
        assert types.index(ce.MESSAGE_USER) < types.index(ce.MESSAGE_ASSISTANT)
        assert len({e.turn_id for e in events}) == 1 and events[0].turn_id
        # Tokens are not logged: the answer is there once, in the message.
        assert ce.OTHER not in types
        assistant = next(e for e in events if e.type == ce.MESSAGE_ASSISTANT)
        assert assistant.payload["content"] == "pong"
        assert "sse_events" not in (assistant.payload["metadata"] or {})

    async def test_a_react_turn_with_a_tool_call(
        self, app: FastAPI, world: World, script: list[Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from types import SimpleNamespace

        real_run = ReActAgent.run

        async def _run_with_a_call(self: Any, query: str, **kwargs: Any) -> Any:
            # What the loop reports for one tool call, then the real loop.
            report = kwargs["on_iteration"]
            action = SimpleNamespace(
                type="tool_call", tool_name="lookup", tool_args={"text": "hello"}, reasoning="r"
            )
            report(1, action, None, None)
            report(1, action, "found: " + "x" * (MAX_FIELD_CHARS * 2), None, None)
            return await real_run(self, query, **kwargs)

        monkeypatch.setattr(ReActAgent, "run", _run_with_a_call)
        body = await _turn(app, "/api/react", world)
        assert "event: done" in body, body[-2000:]

        events = await _assert_log_rebuilds_messages(world.conversation)
        (started,) = [e for e in events if e.type == ce.TOOL_STARTED]
        (finished,) = [e for e in events if e.type == ce.TOOL_FINISHED]
        assert started.payload == {
            "iteration": 1,
            "tool_name": "lookup",
            "tool_args": {"text": "hello"},
            # Not one of the turn's tools: the model named it.
            "tool_source": "unregistered",
        }
        assert started.seq < finished.seq and not started.truncated
        # A long tool result is in the log as a preview, marked as cut.
        assert finished.truncated
        assert finished.payload["observation"].startswith("found: xxx")
        assert len(finished.payload["observation"]) < MAX_FIELD_CHARS + 50
        assert finished.payload["error"] is None

    async def test_a_plan_turn(self, app: FastAPI, world: World, script: list[Any]) -> None:
        body = await _turn(app, "/api/dag", world)
        assert "event: done" in body and "event: error" not in body, body[-2000:]

        events = await _assert_log_rebuilds_messages(world.conversation)
        types = [e.type for e in events]
        assert events[0].payload == {"mode": "dag", "agent_id": None, "org_id": None}
        assert ce.PHASE_CHANGED in types and ce.STEP_STARTED in types and ce.STEP_FINISHED in types
        assert events[-1].type == ce.TURN_ENDED and events[-1].payload == {"reason": "completed"}

    async def test_several_turns_in_one_conversation(
        self, app: FastAPI, world: World, script: list[Any]
    ) -> None:
        await _turn(app, "/api/react", world, "first")
        await _turn(app, "/api/dag", world, "second")
        await _turn(app, "/api/auto", world, "third")

        events = await _assert_log_rebuilds_messages(world.conversation)
        history = project_history(events)
        assert [m.role for m in history] == ["user", "assistant"] * 3
        assert [m.content for m in history if m.role == "user"] == ["first", "second", "third"]
        assert len({e.turn_id for e in events}) == 3

    async def test_two_requests_on_one_conversation_at_once(
        self, app: FastAPI, world: World, script: list[Any]
    ) -> None:
        await asyncio.gather(
            _turn(app, "/api/react", world, "left"),
            _turn(app, "/api/react", world, "right"),
        )

        events = await _assert_log_rebuilds_messages(world.conversation)
        turns = {e.turn_id for e in events}
        assert len(turns) == 2
        for turn in turns:
            own = [e for e in events if e.turn_id == turn]
            assert own[0].type == ce.TURN_STARTED and own[-1].type == ce.TURN_ENDED
            assert [e.seq for e in own] == sorted(e.seq for e in own)

    async def test_a_turn_that_fails_is_logged_as_failed(
        self, app: FastAPI, world: World, script: list[Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _boom(self: Any, *_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("the model fell over")

        monkeypatch.setattr(ReActAgent, "run", _boom)
        body = await _turn(app, "/api/react", world)
        assert "event: error" in body

        events = await _assert_log_rebuilds_messages(world.conversation)
        types = [e.type for e in events]
        assert ce.TURN_ERROR in types and ce.MESSAGE_ASSISTANT not in types
        assert events[-1].payload == {"reason": "failed"}
        assert [m.role for m in project_history(events)] == ["user"]

    async def test_a_turn_without_a_conversation_logs_nothing(
        self, app: FastAPI, world: World, script: list[Any]
    ) -> None:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            resp = await client.post(
                "/api/react", json={"q": "say pong", "token": world.tokens[world.owner]}
            )
        assert resp.status_code == 200 and "event: done" in resp.text
        async with create_session() as db:
            count = (await db.execute(select(func.count()).select_from(ConversationEvent))).scalar()
        assert count == 0

    async def test_the_stream_of_a_turn_is_what_it_was(
        self, app: FastAPI, world: World, script: list[Any]
    ) -> None:
        """The log is beside the stream: the stored stream events are untouched."""
        body = await _turn(app, "/api/react", world)
        names = [
            line[6:].strip() for line in body.splitlines() if line.startswith("event:")
        ]
        assert names[0] == "step" and names[-1] == "end" and "done" in names
        (assistant,) = [m for m in await _messages(world.conversation) if m.role == "assistant"]
        stored = assistant.metadata_["sse_events"]
        assert [e["cursor"] for e in stored] == list(range(len(stored)))


class TestOtherWriters:
    async def test_an_injected_message_is_logged(
        self, app: FastAPI, world: World
    ) -> None:
        from fim_one.web.interrupt import get_broker

        await get_broker().register(world.conversation)
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://t"
            ) as client:
                resp = await client.post(
                    "/api/chat/inject",
                    json={"conversation_id": world.conversation, "content": "one more thing"},
                    headers=world.headers(world.owner),
                )
        finally:
            await get_broker().unregister(world.conversation)
        assert resp.status_code == 200, resp.text

        events = await _log(world.conversation)
        assert [e.type for e in events] == [ce.MESSAGE_USER]
        assert events[0].turn_id is None
        # The id the broker knows the message by is beside the message, not
        # in its metadata: the row of ``messages`` has none.
        assert events[0].payload["inject_id"] == resp.json()["id"]
        assert events[0].payload["metadata"] is None
        history = project_history(events)
        assert list(map(_projected, history)) == list(
            map(_stored, await _messages(world.conversation))
        )
        assert history[0].message_type == "inject"

    async def test_a_synthetic_tool_result_is_logged(self, world: World) -> None:
        from fim_one.core.memory.db import _persist_synthetic_tool_results
        from fim_one.core.model.types import ChatMessage

        inserted = await _persist_synthetic_tool_results(
            world.conversation,
            [ChatMessage(role="tool", content="x", tool_call_id="call_1")],
        )
        assert inserted == 1
        events = await _log(world.conversation)
        assert [e.type for e in events] == [ce.MESSAGE_TOOL]
        (message,) = project_history(events)
        (row,) = await _messages(world.conversation)
        assert _projected(message) == _stored(row)
        assert message.role == "tool" and message.metadata == row.metadata_

    async def test_a_decided_confirmation_is_logged(self, world: World) -> None:
        from fim_one.core.assembly.confirmation import record_decision

        confirmation = str(uuid.uuid4())
        async with create_session() as db:
            db.add(
                ConfirmationRequest(
                    id=confirmation,
                    user_id=world.owner,
                    mode="inline",
                    kind="confirmation",
                    status="pending",
                    conversation_id=world.conversation,
                    payload={"tool_name": "t", "conversation_id": world.conversation},
                )
            )
            await db.commit()
        async with create_session() as db:
            status, applied, _ = await record_decision(
                db, confirmation_id=confirmation, decision="approve", decided_by=world.owner
            )
            again = await record_decision(
                db, confirmation_id=confirmation, decision="reject", decided_by=world.owner
            )
        assert (status, applied) == ("approved", True) and again[1] is False

        assert await ce.drain(world.conversation, timeout=10)
        events = await _log(world.conversation)
        assert [(e.type, e.payload) for e in events] == [
            (
                ce.CONFIRMATION_RESOLVED,
                {
                    "confirmation_id": confirmation,
                    "status": "approved",
                    "decided_by": world.owner,
                    "kind": "confirmation",
                },
            )
        ]

    async def test_an_answered_question_is_logged(self, app: FastAPI, world: World) -> None:
        question = str(uuid.uuid4())
        async with create_session() as db:
            db.add(
                ConfirmationRequest(
                    id=question,
                    user_id=world.owner,
                    mode="inline",
                    kind="user_question",
                    status="pending",
                    payload={
                        "conversation_id": world.conversation,
                        "questions": [{"question": "Which?", "options": ["a", "b"]}],
                    },
                )
            )
            await db.commit()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            resp = await client.post(
                f"/api/confirmations/{question}/answer",
                json={"answers": {"Which?": "a"}},
                headers=world.headers(world.owner),
            )
        assert resp.status_code == 200, resp.text
        events = await _log(world.conversation)
        assert [(e.type, e.payload) for e in events] == [
            (
                ce.QUESTION_ANSWERED,
                {
                    "question_id": question,
                    "status": "answered",
                    "answers": {"Which?": "a"},
                    "notes": {},
                },
            )
        ]


# ---------------------------------------------------------------------------
# One order for every writer of this process
# ---------------------------------------------------------------------------


async def _messages_in_table_order(conversation_id: str) -> list[Message]:
    """The rows of ``messages`` as the application reads them back."""
    async with create_session() as db:
        return list(
            (
                await db.execute(
                    select(Message)
                    .where(Message.conversation_id == conversation_id)
                    .order_by(Message.created_at)
                )
            )
            .scalars()
            .all()
        )


class TestOrderAcrossWriters:
    async def test_a_direct_write_goes_behind_what_a_recorder_recorded(
        self, world: World
    ) -> None:
        for i in range(20):
            recorder = TurnEventRecorder(world.conversation)
            recorder.record("other", {"who": "recorder", "i": i})
            await ce.record_event(world.conversation, "other", {"who": "direct", "i": i})
            await recorder.flush()
        rows = await _log(world.conversation)
        assert [(r.payload["i"], r.payload["who"]) for r in rows] == [
            (i, who) for i in range(20) for who in ("recorder", "direct")
        ]
        assert [r.seq for r in rows] == list(range(1, 41))
        # Time runs with the numbers.
        assert [r.created_at for r in rows] == sorted(r.created_at for r in rows)

    async def test_every_way_of_recording_shares_the_order(self, world: World) -> None:
        recorder = TurnEventRecorder(world.conversation)
        recorder.record("a")
        ce.record_event_soon(world.conversation, "b")
        async with create_session() as db:
            ce.record_after_commit(db, world.conversation, "c")
            recorder.record("d")
            await db.commit()
        recorder.record("e")
        await ce.record_event(world.conversation, "f")
        rows = await _log(world.conversation)
        # "c" takes its place when its transaction commits, not before.
        assert [r.type for r in rows] == ["a", "b", "d", "c", "e", "f"]
        assert [r.turn_id for r in rows] == [
            recorder.turn_id, None, recorder.turn_id, None, recorder.turn_id, None
        ]

    async def test_nothing_is_logged_for_a_transaction_rolled_back(self, world: World) -> None:
        async with create_session() as db:
            await db.execute(select(func.count()).select_from(Message))
            ce.record_after_commit(db, world.conversation, "never")
            await db.rollback()
            await db.commit()
        assert await ce.drain(world.conversation, timeout=10)
        assert await _log(world.conversation) == []

    async def test_an_event_recorded_inside_a_turn_names_the_turn(self, world: World) -> None:
        async def _inside() -> None:
            ce.enter_turn("turn-7")
            # A task the turn starts inherits it.
            await asyncio.create_task(ce.record_event(world.conversation, "inside"))

        await asyncio.create_task(_inside())
        await ce.record_event(world.conversation, "outside")
        rows = await _log(world.conversation)
        assert [(r.type, r.turn_id) for r in rows] == [("inside", "turn-7"), ("outside", None)]

    async def test_the_queue_of_a_conversation_is_gone_once_written(self, world: World) -> None:
        await ce.record_event(world.conversation, "a")
        assert world.conversation not in ce._QUEUES

    async def test_the_messages_of_turns_with_an_inject_are_in_table_order(
        self, app: FastAPI, world: World, script: list[Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Projected from the log, the messages come in the order the table gives them.

        ``messages.created_at`` has whole seconds, so the turns and the
        inject are a second apart: the table's order is then defined.
        """
        gate = asyncio.Event()
        entered = asyncio.Event()
        real_run = ReActAgent.run

        async def _run(self: Any, query: str, **kwargs: Any) -> Any:
            if query.startswith("long job"):
                entered.set()
                await gate.wait()
            return await real_run(self, query, **kwargs)

        monkeypatch.setattr(ReActAgent, "run", _run)
        await _turn(app, "/api/react", world, "first")
        await asyncio.sleep(1.1)
        turn = asyncio.create_task(_turn(app, "/api/react", world, "long job"))
        await asyncio.wait_for(entered.wait(), 20)
        await asyncio.sleep(1.1)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            resp = await client.post(
                "/api/chat/inject",
                json={"conversation_id": world.conversation, "content": "one more thing"},
                headers=world.headers(world.owner),
            )
        assert resp.status_code == 200, resp.text
        await asyncio.sleep(1.1)
        gate.set()
        await turn

        events = await _settled_log(world.conversation)
        history = project_history(events)
        stored = await _messages_in_table_order(world.conversation)
        assert [m.message_type for m in stored] == ["text", "done", "text", "inject", "done"]
        assert list(map(_projected, history)) == list(map(_stored, stored))
        assert [e.created_at for e in events] == sorted(e.created_at for e in events)


# ---------------------------------------------------------------------------
# Secrets stay out of the log
# ---------------------------------------------------------------------------

_SECRET_ARGS: dict[str, Any] = {
    "url": "https://admin:Pa55w0rd@db.example.com/x?access_token=tok_LIVE_123",
    "headers": {"Authorization": "Bearer sk-live-AAAA", "X-Api-Key": "key-BBBB"},
    "api_key": "sk-CCCC",
    "password": "hunter2",
}
_SECRET_RESULT = '{"set-cookie": "session=COOKIE_DDDD", "token": "resp_EEEE", "rows": 3}'
_NEEDLES = (
    "Pa55w0rd",
    "tok_LIVE_123",
    "sk-live-AAAA",
    "key-BBBB",
    "sk-CCCC",
    "hunter2",
    "COOKIE_DDDD",
    "resp_EEEE",
)


class TestSecrets:
    def test_a_tool_call_is_stored_without_what_authenticated_it(self) -> None:
        payload, cut = clamp_payload(
            ce.TOOL_FINISHED,
            {"tool_name": "http_request", "tool_args": _SECRET_ARGS, "observation": _SECRET_RESULT},
        )
        assert payload is not None and not cut
        text = json.dumps(payload)
        assert not [needle for needle in _NEEDLES if needle in text]
        # Where the call went and what came back is still there.
        assert payload["tool_args"]["url"] == "https://db.example.com/x?access_token=****"
        assert payload["tool_args"]["headers"] == {"Authorization": "****", "X-Api-Key": "****"}
        assert json.loads(payload["observation"]) == {
            "set-cookie": "****",
            "token": "****",
            "rows": 3,
        }

    @pytest.mark.parametrize(
        ("event_type", "field"),
        [
            (ce.TOOL_STARTED, "tool_args"),
            (ce.TOOL_FINISHED, "error"),
            (ce.CONFIRMATION_REQUESTED, "arguments"),
            (ce.TURN_ERROR, "error"),
            (ce.OTHER, "data"),
        ],
    )
    def test_every_event_that_is_not_a_message_is_redacted(
        self, event_type: str, field: str
    ) -> None:
        payload, _ = clamp_payload(event_type, {field: _SECRET_ARGS})
        text = json.dumps(payload)
        assert not [needle for needle in _NEEDLES if needle in text]

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            (
                "GET /x failed\nAuthorization: Bearer sk-live-AAAA\nAccept: */*",
                "GET /x failed\nAuthorization: ****\nAccept: */*",
            ),
            ("Set-Cookie: session=COOKIE_DDDD; Path=/", "Set-Cookie: ****"),
            ("retry with password=hunter2&page=2 later", "retry with password=****&page=2 later"),
            ("{'api_key': 'sk-CCCC', 'rows': 3}", "{'api_key': '****', 'rows': 3}"),
            ('{"token": "resp_EEEE", "rows": [1, 2', '{"token": "****", "rows": [1, 2'),
            ("token: Bearer resp_EEEE.", "token: ****"),
            ("curl -H 'X-Api-Key: key-BBBB' https://h/x", "curl -H 'X-Api-Key: ****' https://h/x"),
            ("mysql --password=hunter2 -u root", "mysql --password=**** -u root"),
            ("login(user=root, password=hunter2)", "login(user=root, password=****)"),
            ("url=https://h/x?password=hunter2 done", "url=https://h/x?password=**** done"),
        ],
    )
    def test_named_values_in_running_text_lose_the_value(self, text: str, expected: str) -> None:
        payload, _ = clamp_payload(ce.TOOL_FINISHED, {"observation": text})
        assert payload == {"observation": expected}

    @pytest.mark.parametrize(
        "text",
        [
            "found 3 rows in 0.2s; max_tokens: 4096, keyboard: us",
            '{"rows": [{"id": 1, "name": "a"}], "total_tokens": 12}',
            '{\n  "pretty": true,\n  "rows": 3\n}',
            "see https://example.com/docs/page for the rest",
        ],
    )
    def test_text_without_a_secret_is_stored_as_it_was(self, text: str) -> None:
        payload, cut = clamp_payload(ce.TOOL_FINISHED, {"observation": text})
        assert payload == {"observation": text} and not cut

    def test_json_inside_json_is_opened(self) -> None:
        inner = json.dumps({"password": "hunter2", "note": "kept"})
        payload, _ = clamp_payload(ce.TOOL_FINISHED, {"observation": json.dumps({"body": inner})})
        assert payload is not None and "hunter2" not in json.dumps(payload)
        assert json.loads(json.loads(payload["observation"])["body"]) == {
            "password": "****",
            "note": "kept",
        }

    def test_a_secret_past_the_cut_is_redacted_before_the_cut(self) -> None:
        # The document is valid only whole: cut first, the field name that
        # says "secret" could be on one side and its value on the other.
        document = json.dumps({"api_key": "sk-CCCC " + "k" * 100, "rows": "x" * MAX_FIELD_CHARS})
        payload, cut = clamp_payload(ce.TOOL_FINISHED, {"observation": document})
        assert payload is not None and cut
        assert "sk-CCCC" not in payload["observation"]
        assert payload["observation"].startswith('{"api_key": "****"')

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            # A URL keeps its query; only the values named like a secret go.
            (
                "GET https://api.x.com/v2/search?q=hello+world&access_token=tok_1&page=2 ok",
                "GET https://api.x.com/v2/search?q=hello+world&access_token=****&page=2 ok",
            ),
            ("https://u:pw@h.io/a#access_token=abc&state=1", "https://h.io/a#access_token=****&state=1"),
            ("https://u:p/ss@h.io/a", "https://h.io/a"),
            ("https://medium.com/@someone/post", "https://medium.com/@someone/post"),
            # A UUID in the path is the resource, not a secret.
            (
                "https://api.x.com/v1/orders/3fa85f64-5717-4562-b3fc-2c963f66afa6?page=2",
                "https://api.x.com/v1/orders/3fa85f64-5717-4562-b3fc-2c963f66afa6?page=2",
            ),
            # An opaque path segment or a known token prefix is.
            (
                "https://hooks.x.com/s/aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1dE3/run",
                "https://hooks.x.com/s/****/run",
            ),
            ("https://api.x.com/bot/sk-live-ABCDEFGH12/send", "https://api.x.com/bot/****/send"),
            # Tokens loose in a sentence.
            ("the key sk-ant-api03-ABCDEFGHIJKLMNOPQRSTUVWX leaked", "the key **** leaked"),
            (
                "sent Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl to it",
                "sent Bearer **** to it",
            ),
            ("got ghp_ABCDEFGH12345678 from env", "got **** from env"),
            ("try Bearer abcdefghijklmnop1234 now", "try Bearer **** now"),
            ("next_page_token: abc123, token_count=5", "next_page_token: abc123, token_count=5"),
        ],
    )
    def test_urls_and_loose_tokens(self, text: str, expected: str) -> None:
        payload, _ = clamp_payload(ce.TOOL_FINISHED, {"observation": text})
        assert payload == {"observation": expected}

    @pytest.mark.parametrize(
        ("field", "masked"),
        [
            ("api_key", True),
            ("secret_key", True),
            ("access_key", True),
            ("X-Api-Key", True),
            ("password", True),
            ("refresh_token", True),
            ("Authorization", True),
            ("key", False),
            ("authorization_url", False),
            ("token_url", False),
            ("token_count", False),
            ("api_key_id", False),
            ("token_type", False),
            ("key_name", False),
            ("next_page_token", False),
            ("continuation_token", False),
            ("max_tokens", False),
        ],
    )
    def test_which_field_names_are_secrets(self, field: str, masked: bool) -> None:
        payload, _ = clamp_payload(ce.TOOL_STARTED, {"tool_args": {field: "v-123"}})
        assert payload == {"tool_args": {field: "****" if masked else "v-123"}}

    def test_messages_keep_tokens_as_written(self) -> None:
        text = "my key is sk-live-ABCDEFGH12 at https://u:p@h.io/x?token=t"
        payload, _ = clamp_payload(
            ce.MESSAGE_USER, {"message_id": "m", "content": text, "message_type": "text"}
        )
        assert payload is not None and payload["content"] == text

    def test_a_megabyte_without_white_space_is_not_searched_whole(self) -> None:
        import time

        blob = "https://h/" + "ab12" * 500_000 + "?password=hunter2"
        started = time.monotonic()
        payload, cut = clamp_payload(ce.TOOL_FINISHED, {"observation": blob})
        assert time.monotonic() - started < 2
        assert payload is not None and cut and "hunter2" not in payload["observation"]
        assert payload["observation"].endswith("[truncated]")

    @pytest.mark.parametrize(
        "document",
        [
            json.dumps({"rows": ["x" * 1000] * 3000}),
            json.dumps({"rows": ["k=" + "y" * 998] * 3000}),
            "name=value " * 300_000,
        ],
        ids=["long words", "long values", "many pairs"],
    )
    def test_megabytes_of_tool_output_are_redacted_quickly(self, document: str) -> None:
        import time

        started = time.monotonic()
        payload, cut = clamp_payload(ce.TOOL_FINISHED, {"observation": document})
        assert time.monotonic() - started < 2
        assert payload is not None and cut

    def test_a_message_is_stored_as_it_was_written(self) -> None:
        content = "connect to https://admin:Pa55w0rd@db.example.com/x?a=1 with password=hunter2"
        metadata = {"token": "resp_EEEE", "images": [{"file_id": "f"}]}
        payload, cut = clamp_payload(
            ce.MESSAGE_USER,
            ce.message_payload(
                message_id="m", content=content, message_type="text", metadata=metadata
            ),
        )
        assert payload is not None and not cut
        assert payload["content"] == content and payload["metadata"] == metadata

    def test_suggestions_are_stored_as_they_were_written(self) -> None:
        # They become part of a message when the log is projected.
        items = ["What does https://h/x?page=2 return?", "Is token: abc a placeholder?"]
        payload, _ = clamp_payload(ce.SUGGESTIONS_GENERATED, {"items": items})
        assert payload == {"items": items}

    async def test_a_large_payload_is_redacted_off_the_event_loop(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        offloaded: list[str] = []
        real = asyncio.to_thread

        async def _to_thread(func: Any, *args: Any, **kwargs: Any) -> Any:
            offloaded.append(func.__name__)
            return await real(func, *args, **kwargs)

        monkeypatch.setattr(asyncio, "to_thread", _to_thread)
        recorder = TurnEventRecorder(world.conversation)
        recorder.record(ce.TOOL_FINISHED, {"observation": "password=hunter2"})
        await recorder.flush()
        assert offloaded == []
        recorder.record(
            ce.TOOL_FINISHED,
            {"observation": "password=hunter2 " + "x " * ce._PREPARE_INLINE_CHARS},
        )
        await recorder.flush()
        assert offloaded == ["_finish_payload"]
        rows = await _log(world.conversation)
        assert [r.payload["observation"][:13] for r in rows] == ["password=****"] * 2
        assert [r.truncated for r in rows] == [False, True]

    async def test_recording_does_not_redact(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The cost is on the side of the background write, not of the caller."""
        gate = asyncio.Event()
        real_append = ce.append_events
        calls: list[str] = []

        async def _held(*args: Any, **kwargs: Any) -> Any:
            await gate.wait()
            return await real_append(*args, **kwargs)

        def _spy(payload: dict[str, Any]) -> tuple[dict[str, Any], bool]:
            calls.append("redact")
            return real_redact(payload)

        real_redact = ce._redact
        monkeypatch.setattr(ce, "append_events", _held)
        monkeypatch.setattr(ce, "_redact", _spy)
        recorder = TurnEventRecorder(world.conversation)
        recorder.record(ce.TOOL_STARTED, {"tool_args": _SECRET_ARGS})
        await asyncio.sleep(0.05)
        assert calls == []
        gate.set()
        await recorder.flush()
        assert calls == ["redact"]

    async def test_a_turn_with_a_tool_call_leaves_no_secret_in_the_log(
        self, app: FastAPI, world: World, script: list[Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from types import SimpleNamespace

        real_run = ReActAgent.run

        async def _run(self: Any, query: str, **kwargs: Any) -> Any:
            report = kwargs["on_iteration"]
            action = SimpleNamespace(
                type="tool_call", tool_name="http_request", tool_args=_SECRET_ARGS, reasoning="r"
            )
            report(1, action, None, None)
            report(1, action, _SECRET_RESULT, None, None)
            return await real_run(self, query, **kwargs)

        monkeypatch.setattr(ReActAgent, "run", _run)
        await _turn(app, "/api/react", world)

        events = await _assert_log_rebuilds_messages(world.conversation)
        logged = json.dumps(
            [e.payload for e in events if not e.type.startswith("message.")]
        )
        assert not [needle for needle in _NEEDLES if needle in logged]
        (started,) = [e for e in events if e.type == ce.TOOL_STARTED]
        assert started.payload["tool_name"] == "http_request"
        assert started.payload["tool_args"]["url"] == "https://db.example.com/x?access_token=****"
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            resp = await client.get(
                f"/api/conversations/{world.conversation}/events",
                headers=world.headers(world.owner),
            )
        served = json.dumps(
            [e["payload"] for e in resp.json()["data"]["events"] if e["type"].startswith("tool.")]
        )
        assert not [needle for needle in _NEEDLES if needle in served]


# ---------------------------------------------------------------------------
# One event that cannot be stored does not take its batch with it
# ---------------------------------------------------------------------------

_DEEP = "[" * 500 + "]" * 500


class TestABadEventAlone:
    def test_json_nested_too_deep_is_kept_as_text(self) -> None:
        payload, _cut = clamp_payload(
            ce.TOOL_FINISHED, {"observation": '[{"password": "hunter2"}, ' + _DEEP + "]"}
        )
        assert payload is not None and payload["observation"].endswith("]]")
        assert "hunter2" not in json.dumps(payload)
        payload, _cut = clamp_payload(ce.TOOL_FINISHED, {"observation": _DEEP})
        assert payload is not None and payload["observation"] == _DEEP
        # Shallow JSON is still opened.
        nested = json.dumps({"a": [{"b": {"token": "tok_1"}}]})
        payload, _cut = clamp_payload(ce.TOOL_FINISHED, {"observation": nested})
        assert payload is not None and "tok_1" not in payload["observation"]

    async def test_a_deep_tool_output_leaves_the_rest_of_the_turn(self, world: World) -> None:
        recorder = TurnEventRecorder(world.conversation)
        recorder.record(ce.TURN_STARTED, {})
        recorder.message("user", message_id="u", content="fetch it", message_type="text")
        recorder.record(ce.TOOL_FINISHED, {"tool_name": "web_fetch", "observation": _DEEP})
        recorder.message("assistant", message_id="a", content="done", message_type="text")
        recorder.end()
        assert await recorder.flush(timeout=30)
        rows = await _log(world.conversation)
        assert [r.type for r in rows] == [
            ce.TURN_STARTED,
            ce.MESSAGE_USER,
            ce.TOOL_FINISHED,
            ce.MESSAGE_ASSISTANT,
            ce.TURN_ENDED,
        ]
        assert rows[2].payload["observation"] == _DEEP

    async def test_a_payload_nested_too_deep_is_stored_without_it(self, world: World) -> None:
        deep: Any = "x"
        for _ in range(40):
            deep = [deep]
        await append_events(world.conversation, [EventDraft(ce.TOOL_FINISHED, {"rows": deep})])
        (row,) = await _log(world.conversation)
        assert row.truncated and row.payload == {"dropped": True, "keys": ["rows"]}

    async def test_a_batch_that_fails_is_written_one_event_at_a_time(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_append = ce.append_events

        async def _refuses_bad(conversation_id: str, drafts: Any, **kwargs: Any) -> Any:
            if any((d.payload or {}).get("bad") for d in drafts):
                raise RuntimeError("cannot store this one")
            return await real_append(conversation_id, drafts, **kwargs)

        monkeypatch.setattr(ce, "append_events", _refuses_bad)
        recorder = TurnEventRecorder(world.conversation)
        recorder.record("a")
        recorder.record("b", {"bad": True})
        recorder.record("c")
        assert await recorder.flush(timeout=30)
        assert [r.type for r in await _log(world.conversation)] == ["a", "c"]


# ---------------------------------------------------------------------------
# A slow log does not hold up a turn, nor the shutdown
# ---------------------------------------------------------------------------


class TestSlowLog:
    @staticmethod
    def _held_log(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
        """Writes to the log wait until the returned gate is opened."""
        gate = asyncio.Event()
        real_append = ce.append_events

        async def _held(*args: Any, **kwargs: Any) -> Any:
            await gate.wait()
            return await real_append(*args, **kwargs)

        monkeypatch.setattr(ce, "append_events", _held)
        return gate

    async def test_a_flush_gives_up_after_its_time_and_the_write_goes_on(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gate = self._held_log(monkeypatch)
        recorder = TurnEventRecorder(world.conversation)
        recorder.record("a")
        recorder.end()
        assert await asyncio.wait_for(recorder.flush(timeout=0.1), 10) is False
        assert await _log(world.conversation) == []
        # Not cancelled: it lands by itself once the database answers.
        gate.set()
        assert await recorder.flush(timeout=30) is True
        assert [r.type for r in await _log(world.conversation)] == ["a", ce.TURN_ENDED]

    async def test_a_turn_closes_without_waiting_for_a_slow_log(
        self, app: FastAPI, world: World, script: list[Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fim_one.web.api import chat as chat_mod

        gate = self._held_log(monkeypatch)
        monkeypatch.setattr(chat_mod, "_TURN_STOP_GRACE", 0.2)
        # The response closes while not one event has been written.
        body = await asyncio.wait_for(_turn(app, "/api/react", world), 60)
        assert "event: done" in body
        assert await _log(world.conversation) == []
        # The log is whole once the write has caught up.
        gate.set()
        assert await ce.drain(world.conversation, timeout=30)
        events = await _assert_log_rebuilds_messages(world.conversation)
        assert events[-1].payload == {"reason": "completed"}

    async def test_a_direct_writer_does_not_wait_for_a_slow_log_for_ever(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gate = self._held_log(monkeypatch)
        monkeypatch.setattr(ce, "DIRECT_WRITE_WAIT_SECONDS", 0.1)
        await asyncio.wait_for(ce.record_event(world.conversation, "a"), 10)
        assert await _log(world.conversation) == []
        gate.set()
        assert await ce.drain(world.conversation, timeout=30)
        assert [r.type for r in await _log(world.conversation)] == ["a"]

    async def test_the_writer_stops_when_cancelled_mid_write(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A cancellation that the database driver turns into an ordinary error still stops it.

        The shutdown cancels what is still running and waits for it; a
        writer that logged the error and went on to the next batch would
        keep it waiting (``tests/test_background_loops_stop.py``).
        """
        entered = asyncio.Event()
        batches: list[int] = []

        async def _losing_the_cancellation(_conversation: str, batch: Any, **_kwargs: Any) -> Any:
            batches.append(len(batch))
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                raise ValueError("no active connection") from None

        monkeypatch.setattr(ce, "append_events", _losing_the_cancellation)
        recorder = TurnEventRecorder(world.conversation)
        recorder.record("a")
        await asyncio.wait_for(entered.wait(), 5)
        recorder.record("b")
        task = ce._QUEUES[world.conversation].task
        assert task is not None
        task.cancel()
        await asyncio.wait({task}, timeout=5)
        assert task.done()
        # The second batch was not started, and nothing is left behind.
        assert batches == [1]
        assert world.conversation not in ce._QUEUES


# ---------------------------------------------------------------------------
# Requests that expire, injects that are recalled, turns that never start
# ---------------------------------------------------------------------------


async def _pending_request(
    world: World,
    *,
    kind: str = "confirmation",
    expires_in: float = -1.0,
    workflow_run_id: str | None = None,
) -> str:
    """A pending request of the conversation, past its deadline by default."""
    from datetime import UTC, datetime, timedelta

    request_id = str(uuid.uuid4())
    async with create_session() as db:
        db.add(
            ConfirmationRequest(
                id=request_id,
                user_id=world.owner,
                mode="inline",
                kind=kind,
                status="pending",
                conversation_id=world.conversation,
                workflow_run_id=workflow_run_id,
                expires_at=datetime.now(UTC) + timedelta(seconds=expires_in),
                payload={"tool_name": "t", "questions": [{"question": "Which?"}]},
            )
        )
        await db.commit()
    return request_id


def _expired(request_id: str, kind: str = "confirmation") -> tuple[str, dict[str, Any]]:
    if kind == "user_question":
        return (
            ce.QUESTION_ANSWERED,
            {"question_id": request_id, "status": "expired", "answers": {}, "notes": {}},
        )
    return (
        ce.CONFIRMATION_RESOLVED,
        {"confirmation_id": request_id, "status": "expired", "decided_by": None, "kind": kind},
    )


async def _logged(conversation_id: str) -> list[tuple[str, Any]]:
    assert await ce.drain(conversation_id, timeout=10)
    return [(e.type, e.payload) for e in await _log(conversation_id)]


class TestExpiredRequestsAreLogged:
    """Every place that closes a request nobody decided reports it to the log."""

    async def test_the_wait_of_the_request(self, world: World) -> None:
        from fim_one.core.assembly.confirmation import ConfirmationService

        request_id = await _pending_request(world)
        outcome = await ConfirmationService(create_session).wait(request_id, poll_seconds=0.01)
        assert outcome == "expired"
        assert await _logged(world.conversation) == [_expired(request_id)]
        # Closed once, logged once.
        await ConfirmationService(create_session)._mark_expired(request_id)
        assert await _logged(world.conversation) == [_expired(request_id)]

    async def test_a_failure_to_log_does_not_stop_the_status_being_set(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fim_one.core.assembly import confirmation as confirmation_mod

        def _broken(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("the log is broken")

        monkeypatch.setattr(confirmation_mod, "record_after_commit", _broken)
        request_id = await _pending_request(world)
        async with create_session() as db:
            row = await db.get(ConfirmationRequest, request_id)
            assert row is not None
            row.status = "expired"
            await db.commit()
        async with create_session() as db:
            row = await db.get(ConfirmationRequest, request_id)
            assert row is not None and row.status == "expired"
        assert await _logged(world.conversation) == []

    async def test_a_decision_that_comes_too_late(self, world: World) -> None:
        from fim_one.core.assembly.confirmation import record_decision

        request_id = await _pending_request(world)
        async with create_session() as db:
            status, applied, _ = await record_decision(
                db, confirmation_id=request_id, decision="approve", decided_by=world.owner
            )
        assert (status, applied) == ("expired", False)
        assert await _logged(world.conversation) == [_expired(request_id)]

    async def test_the_sweep(self, world: World) -> None:
        from fim_one.core.channels.expiry import ConfirmationRequestExpirer

        late = await _pending_request(world)
        question = await _pending_request(world, kind="user_question")
        open_still = await _pending_request(world, expires_in=600)
        async with create_session() as db:
            assert await ConfirmationRequestExpirer().sweep(db) == 2
        logged = await _logged(world.conversation)
        assert sorted(logged, key=repr) == sorted(
            [_expired(late), _expired(question, "user_question")], key=repr
        )
        assert open_still not in json.dumps(logged)

    async def test_the_requests_of_a_deleted_workflow_run(self, world: World) -> None:
        from fim_one.core.assembly.confirmation import close_requests_of_runs

        run = str(uuid.uuid4())
        request_id = await _pending_request(
            world, kind="workflow_approval", expires_in=600, workflow_run_id=run
        )
        async with create_session() as db:
            assert await close_requests_of_runs(db, [run]) == 1
            # Not before the caller commits.
            assert await _logged(world.conversation) == []
            await db.commit()
        assert await _logged(world.conversation) == [_expired(request_id, "workflow_approval")]

    async def test_the_question_tool_giving_up(self, world: World) -> None:
        from fim_one.core.tool.builtin.ask_user_question import AskUserQuestionTool

        question = await _pending_request(world, kind="user_question", expires_in=600)
        tool = AskUserQuestionTool(
            session_factory=create_session,
            user_id=world.owner,
            conversation_id=world.conversation,
        )
        await tool._mark_expired(question)
        await tool._mark_expired(question)
        assert await _logged(world.conversation) == [_expired(question, "user_question")]

    async def test_the_approval_playground_giving_up(self, world: World) -> None:
        from fim_one.web.api.channels import _expire_now

        request_id = await _pending_request(world, expires_in=600)
        async with create_session() as db:
            await _expire_now(db, request_id)
        assert await _logged(world.conversation) == [_expired(request_id)]

    async def test_a_status_set_and_rolled_back_is_not_logged(self, world: World) -> None:
        request_id = await _pending_request(world, expires_in=600)
        async with create_session() as db:
            row = await db.get(ConfirmationRequest, request_id)
            assert row is not None
            row.status = "expired"
            await db.rollback()
        assert await _logged(world.conversation) == []

    async def test_a_request_outside_a_conversation_logs_nothing(self, world: World) -> None:
        from fim_one.core.assembly.confirmation import ConfirmationService

        request_id = str(uuid.uuid4())
        async with create_session() as db:
            db.add(
                ConfirmationRequest(
                    id=request_id,
                    user_id=world.owner,
                    mode="inline",
                    kind="confirmation",
                    status="pending",
                    payload={"tool_name": "t"},
                )
            )
            await db.commit()
        await ConfirmationService(create_session)._mark_expired(request_id)
        async with create_session() as db:
            count = (await db.execute(select(func.count()).select_from(ConversationEvent))).scalar()
        assert count == 0


class TestRecalledInject:
    async def test_a_recalled_inject_is_logged_and_its_message_stays(
        self, app: FastAPI, world: World
    ) -> None:
        from fim_one.web.interrupt import get_broker

        await get_broker().register(world.conversation)
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://t"
            ) as client:
                injected = await client.post(
                    "/api/chat/inject",
                    json={"conversation_id": world.conversation, "content": "one more thing"},
                    headers=world.headers(world.owner),
                )
                inject_id = injected.json()["id"]
                recall = {"conversation_id": world.conversation, "inject_id": inject_id}
                first = await client.post(
                    "/api/chat/inject/recall", json=recall, headers=world.headers(world.owner)
                )
                second = await client.post(
                    "/api/chat/inject/recall", json=recall, headers=world.headers(world.owner)
                )
                stranger = await client.post(
                    "/api/chat/inject/recall", json=recall, headers=world.headers(world.stranger)
                )
        finally:
            await get_broker().unregister(world.conversation)
        assert first.json() == {"success": True} and second.json() == {"success": False}
        assert stranger.status_code == 403

        events = await _log(world.conversation)
        assert [(e.type, e.turn_id) for e in events] == [
            (ce.MESSAGE_USER, None),
            (ce.INJECT_RECALLED, None),
        ]
        assert events[0].payload["inject_id"] == inject_id
        assert events[1].payload == {"inject_id": inject_id}
        # The row of ``messages`` is kept, and so is the projected message.
        assert list(map(_projected, project_history(events))) == list(
            map(_stored, await _messages(world.conversation))
        )

    async def test_an_id_not_waiting_is_not_recalled(self, app: FastAPI, world: World) -> None:
        from fim_one.web.interrupt import get_broker

        queue = await get_broker().register(world.conversation)
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://t"
            ) as client:

                async def _recall(inject_id: str) -> Any:
                    resp = await client.post(
                        "/api/chat/inject/recall",
                        json={"conversation_id": world.conversation, "inject_id": inject_id},
                        headers=world.headers(world.owner),
                    )
                    assert resp.status_code == 200, resp.text
                    return resp.json()

                unknown = await _recall("does-not-exist")
                injected = await client.post(
                    "/api/chat/inject",
                    json={"conversation_id": world.conversation, "content": "one more thing"},
                    headers=world.headers(world.owner),
                )
                inject_id = injected.json()["id"]
                assert [m.id for m in await queue.drain()] == [inject_id]
                absorbed = await _recall(inject_id)
        finally:
            await get_broker().unregister(world.conversation)
        assert unknown == {"success": False} and absorbed == {"success": False}
        assert [e.type for e in await _log(world.conversation)] == [ce.MESSAGE_USER]

    async def test_a_recall_another_process_took_is_logged_only_if_still_waiting(
        self, app: FastAPI, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A broker that hands the recall on says yes; the log decides."""
        from fim_one.web.interrupt import get_broker

        async def _reached(*_args: Any) -> bool:
            return True

        monkeypatch.setattr(get_broker(), "recall", _reached)
        for message_id, inject_id in (("m1", "i1"), ("m2", "i2")):
            await ce.record_event(
                world.conversation,
                ce.MESSAGE_USER,
                {
                    "message_id": message_id,
                    "content": "a",
                    "message_type": "inject",
                    "inject_id": inject_id,
                },
            )
        await ce.record_event(world.conversation, ce.INJECT_ABSORBED, {"id": "i2", "content": "a"})
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            for inject_id in ("i1", "i1", "i2", "nope"):
                resp = await client.post(
                    "/api/chat/inject/recall",
                    json={"conversation_id": world.conversation, "inject_id": inject_id},
                    headers=world.headers(world.owner),
                )
                assert resp.status_code == 200, resp.text
        logged = await _log(world.conversation)
        assert [e.payload for e in logged if e.type == ce.INJECT_RECALLED] == [{"inject_id": "i1"}]


class TestEveryTurnEnds:
    @pytest.mark.parametrize("endpoint", ["/api/react", "/api/dag"])
    async def test_a_turn_that_fails_before_its_first_step_is_ended_as_failed(
        self,
        app: FastAPI,
        world: World,
        script: list[Any],
        monkeypatch: pytest.MonkeyPatch,
        endpoint: str,
    ) -> None:
        from fim_one.web.services import agent_runtime

        async def _unreachable(*_args: Any, **_kwargs: Any) -> Any:
            raise ConnectionError(
                "cannot reach https://user:Pa55w0rd@mcp.example.com/sse?token=tok_LIVE_123"
            )

        monkeypatch.setattr(agent_runtime, "connect_mcp", _unreachable)
        with pytest.raises(ConnectionError):
            await _turn(app, endpoint, world)

        events = await _settled_log(world.conversation)
        assert [e.type for e in events][0] == ce.TURN_STARTED
        assert [e.type for e in events][-2:] == [ce.TURN_ERROR, ce.TURN_ENDED]
        assert events[-1].payload == {"reason": "failed"}
        assert len({e.turn_id for e in events}) == 1
        error = events[-2].payload
        assert error["code"] == "turn_failed" and error["error"].startswith("ConnectionError")
        assert "Pa55w0rd" not in error["error"] and "tok_LIVE_123" not in error["error"]
        # Nothing of the turn is left open in this process.
        assert world.conversation not in ce._QUEUES

    async def test_a_turn_closed_before_its_first_step_is_ended_as_interrupted(
        self, world: World
    ) -> None:
        from fim_one.web.api import chat as chat_mod

        async def _body(sse_events: list[dict[str, Any]]) -> AsyncGenerator[str, None]:
            yield chat_mod._emit(sse_events, "step", {"type": "thinking", "status": "start"})
            raise AssertionError("not reached")

        stream = chat_mod._logged_turn(_body, world.conversation, "react", None)
        assert (await anext(stream)).startswith("event: step")
        await stream.aclose()
        events = await _settled_log(world.conversation)
        assert [e.type for e in events] == [ce.TURN_STARTED, ce.MODEL_STARTED, ce.TURN_ENDED]
        assert events[-1].payload == {"reason": "interrupted"}

    async def test_a_turn_that_ended_itself_is_ended_once(self, world: World) -> None:
        from fim_one.web.api import chat as chat_mod

        async def _body(sse_events: list[dict[str, Any]]) -> AsyncGenerator[str, None]:
            try:
                yield chat_mod._emit(sse_events, "done", {"answer": "x"})
            finally:
                chat_mod._end_turn_events(sse_events)
            raise RuntimeError("the clean-up failed after the turn was over")

        stream = chat_mod._logged_turn(_body, world.conversation, "react", None)
        with pytest.raises(RuntimeError):
            async for _frame in stream:
                pass
        events = await _settled_log(world.conversation)
        assert [e.type for e in events] == [ce.TURN_STARTED, ce.TURN_ENDED]
        assert events[-1].payload == {"reason": "completed"}


# ---------------------------------------------------------------------------
# A request is logged in the conversation it was raised in
# ---------------------------------------------------------------------------


class TestRequestsAreLoggedWhereTheyWereRaised:
    @staticmethod
    def _spec(world: World, agent: str, **changes: Any) -> Any:
        from fim_one.core.assembly.confirmation import ConfirmationSpec
        from fim_one.core.assembly.principal import provisional_principal

        fields: dict[str, Any] = {
            "kind": "confirmation",
            "initiator": provisional_principal(world.owner),
            "binding": None,
            "org_id": None,
            "title": "Run rm",
            "description": None,
            "payload": {"tool_name": "rm", "tool_args": {"path": "/tmp/x", "api_key": "sk-CCCC"}},
            "eligible_scope": "initiator",
            "eligible_user_id": world.owner,
            "delivery": "inline_only",
            "channel_id": None,
            "timeout_seconds": 60,
            "conversation_id": world.conversation,
            "agent_id": agent,
        }
        fields.update(changes)
        return ConfirmationSpec(**fields)

    async def test_two_conversations_of_one_user_with_one_agent(self, world: World) -> None:
        """The stream a card is shown on is found by agent and user.

        With two conversations open, the first stream opened takes the
        card whichever conversation raised the request; the log must not
        follow it.
        """
        from fim_one.core.assembly.confirmation import ConfirmationService
        from fim_one.web.api import chat as chat_mod
        from fim_one.web.confirmation_sse import (
            clear_all_queues,
            register_confirmation_bridge,
            scope_for,
            unregister_confirmation_bridge,
        )

        other, agent = str(uuid.uuid4()), str(uuid.uuid4())
        async with create_session() as db:
            db.add(Conversation(id=other, user_id=world.owner, title="b", mode="react"))
            await db.commit()
        await clear_all_queues()
        register_confirmation_bridge()
        streams: dict[str, list[dict[str, Any]]] = {}
        pumps: list[asyncio.Task[None]] = []
        try:
            # The other conversation's stream is opened first.
            for conversation in (other, world.conversation):
                streams[conversation] = chat_mod._open_turn_events(
                    conversation, "react", {"agent_id": agent}
                )
                pumps.append(
                    asyncio.create_task(
                        chat_mod._pump_inline_confirmations(
                            scope_for(agent, ""),
                            world.owner,
                            asyncio.Queue(),
                            streams[conversation],
                        )
                    )
                )
            await asyncio.sleep(0.05)
            row = await ConfirmationService(create_session).request(self._spec(world, agent))
            await asyncio.sleep(0.2)
        finally:
            for pump in pumps:
                pump.cancel()
            unregister_confirmation_bridge()
            await clear_all_queues()
            ce.enter_turn(None)
        # The card went to the stream opened first: the other conversation's.
        assert [e["event"] for e in streams[other]] == ["awaiting_confirmation"]
        assert streams[world.conversation] == []

        assert [t for t, _ in await _logged(other)] == [ce.TURN_STARTED]
        mine = await _log(world.conversation)
        assert [e.type for e in mine] == [ce.TURN_STARTED, ce.CONFIRMATION_REQUESTED]
        # Raised from inside this conversation's turn: it names the turn.
        assert mine[1].turn_id == mine[0].turn_id
        assert mine[1].payload == {
            "confirmation_id": row.id,
            "kind": "confirmation",
            "tool_name": "rm",
            "arguments": {"path": "/tmp/x", "api_key": "****"},
            "title": "Run rm",
            "mode": "inline",
            "channel_label": None,
            "approver_scope": "initiator",
            "timeout_at": mine[1].payload["timeout_at"],
            "agent_id": agent,
        }
        assert mine[1].payload["timeout_at"]

    async def test_a_question_is_logged_when_it_is_asked(self, world: World) -> None:
        from fim_one.core.assembly.confirmation import ConfirmationService

        questions = [{"question": "Which?", "options": ["a", "b"]}]
        row = await ConfirmationService(create_session).request(
            self._spec(
                world,
                str(uuid.uuid4()),
                kind="user_question",
                payload={"kind": "user_question", "questions": questions},
            )
        )
        ((event_type, payload),) = await _logged(world.conversation)
        assert event_type == ce.QUESTION_ASKED
        assert payload["question_id"] == row.id and payload["questions"] == questions

    async def test_a_request_asked_and_expired_is_a_pair(self, world: World) -> None:
        from fim_one.core.assembly.confirmation import ConfirmationService

        service = ConfirmationService(create_session)
        row = await service.request(self._spec(world, str(uuid.uuid4()), timeout_seconds=0))
        assert await service.wait(row.id, poll_seconds=0.01) == "expired"
        logged = await _logged(world.conversation)
        assert [t for t, _ in logged] == [ce.CONFIRMATION_REQUESTED, ce.CONFIRMATION_RESOLVED]
        assert logged[1] == _expired(row.id)

    async def test_the_stream_event_of_a_card_is_not_logged_again(self) -> None:
        for name in ("awaiting_confirmation", "awaiting_user_question"):
            assert event_from_sse(name, {"type": name, "confirmation_id": "c"}) is None


class TestDecisionDoesNotWaitForTheLog:
    async def test_the_decision_returns_while_the_log_is_still_being_written(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The caller's session holds a connection: it must not wait there for a second one."""
        from fim_one.core.assembly.confirmation import record_decision

        request_id = await _pending_request(world, expires_in=600)
        gate = asyncio.Event()
        real_append = ce.append_events

        async def _held(*args: Any, **kwargs: Any) -> Any:
            await gate.wait()
            return await real_append(*args, **kwargs)

        monkeypatch.setattr(ce, "append_events", _held)
        async with create_session() as db:
            status, applied, _ = await asyncio.wait_for(
                record_decision(
                    db, confirmation_id=request_id, decision="reject", decided_by=world.owner
                ),
                5,
            )
            assert (status, applied) == ("rejected", True)
            assert await _log(world.conversation) == []
        gate.set()
        assert await _logged(world.conversation) == [
            (
                ce.CONFIRMATION_RESOLVED,
                {
                    "confirmation_id": request_id,
                    "status": "rejected",
                    "decided_by": world.owner,
                    "kind": "confirmation",
                },
            )
        ]


# ---------------------------------------------------------------------------
# Projection on its own
# ---------------------------------------------------------------------------


class TestProjection:
    @staticmethod
    def _event(seq: int, event_type: str, payload: dict[str, Any] | None) -> ConversationEvent:
        return ConversationEvent(
            conversation_id="c", seq=seq, type=event_type, payload=payload, truncated=False
        )

    def test_only_messages_become_history_in_seq_order(self) -> None:
        events = [
            self._event(4, ce.MESSAGE_ASSISTANT, {"message_id": "b", "content": "hi",
                                                  "message_type": "done", "metadata": {"mode": "react"}}),
            self._event(1, ce.TURN_STARTED, {"mode": "react"}),
            self._event(2, ce.MESSAGE_USER, {"message_id": "a", "content": "hello",
                                             "message_type": "text", "metadata": None}),
            self._event(3, ce.TOOL_STARTED, {"tool_name": "t"}),
        ]
        assert project_history(events) == [
            ce.ProjectedMessage("a", "user", "hello", "text", None, seq=2),
            ce.ProjectedMessage("b", "assistant", "hi", "done", {"mode": "react"}, seq=4),
        ]

    def test_suggestions_land_on_the_assistant_message_before_them(self) -> None:
        events = [
            self._event(1, ce.MESSAGE_ASSISTANT, {"message_id": "a", "content": "one",
                                                  "message_type": "done", "metadata": {"mode": "react"}}),
            self._event(2, ce.SUGGESTIONS_GENERATED, {"items": []}),
            self._event(3, ce.MESSAGE_ASSISTANT, {"message_id": "b", "content": "two",
                                                  "message_type": "done", "metadata": None}),
            self._event(4, ce.SUGGESTIONS_GENERATED, {"items": ["next?"]}),
        ]
        first, second = project_history(events)
        assert first.metadata == {"mode": "react"}
        assert second.metadata == {"suggestions": ["next?"]}

    def test_an_empty_log_is_an_empty_history(self) -> None:
        assert project_history([]) == []


# ---------------------------------------------------------------------------
# The read endpoint
# ---------------------------------------------------------------------------


class TestReadEndpoint:
    async def _get(
        self, app: FastAPI, world: World, user_id: str, conversation_id: str, **params: Any
    ) -> Any:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            return await client.get(
                f"/api/conversations/{conversation_id}/events",
                params=params,
                headers=world.headers(user_id),
            )

    async def test_the_owner_reads_the_log_in_pages(self, app: FastAPI, world: World) -> None:
        await append_events(
            world.conversation,
            [EventDraft("n", {"i": i}) for i in range(5)],
            turn_id="turn-1",
        )
        resp = await self._get(app, world, world.owner, world.conversation, limit=2)
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert [e["seq"] for e in data["events"]] == [1, 2]
        assert data["has_more"] is True and data["next_after_seq"] == 2
        first = data["events"][0]
        assert first["type"] == "n" and first["payload"] == {"i": 0}
        assert first["turn_id"] == "turn-1" and first["truncated"] is False
        assert first["created_at"]

        resp = await self._get(app, world, world.owner, world.conversation, after_seq=2)
        data = resp.json()["data"]
        assert [e["seq"] for e in data["events"]] == [3, 4, 5]
        assert data["has_more"] is False and data["next_after_seq"] == 5

        resp = await self._get(app, world, world.owner, world.conversation, after_seq=5)
        assert resp.json()["data"] == {"events": [], "next_after_seq": 5, "has_more": False}

    async def test_reading_writes_nothing(self, app: FastAPI, world: World) -> None:
        await append_events(world.conversation, [EventDraft("n")])
        for _ in range(3):
            await self._get(app, world, world.owner, world.conversation)
        assert len(await _log(world.conversation)) == 1

    async def test_another_user_of_the_same_organization_cannot_read_it(
        self, app: FastAPI, world: World
    ) -> None:
        await append_events(world.conversation, [EventDraft("n")])
        resp = await self._get(app, world, world.stranger, world.conversation)
        assert resp.status_code == 404 and "events" not in resp.text

    async def test_a_user_of_another_organization_cannot_read_it(
        self, app: FastAPI, world: World
    ) -> None:
        await append_events(world.conversation, [EventDraft("n")])
        resp = await self._get(app, world, world.outsider, world.conversation)
        assert resp.status_code == 404 and "events" not in resp.text

    async def test_without_a_session_it_is_refused(self, app: FastAPI, world: World) -> None:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            resp = await client.get(f"/api/conversations/{world.conversation}/events")
        assert resp.status_code == 401

    async def test_a_conversation_that_does_not_exist_is_not_found(
        self, app: FastAPI, world: World
    ) -> None:
        resp = await self._get(app, world, world.owner, str(uuid.uuid4()))
        assert resp.status_code == 404

    @pytest.mark.parametrize(
        "params",
        [
            {"after_seq": -1},
            {"limit": 0},
            {"limit": 501},
            # Past what the column holds: refused, not handed to the database.
            {"after_seq": 2**31},
            {"after_seq": 2**63},
            {"after_seq": 10**20},
        ],
    )
    async def test_bad_paging_is_refused(
        self, app: FastAPI, world: World, params: dict[str, int]
    ) -> None:
        resp = await self._get(app, world, world.owner, world.conversation, **params)
        assert resp.status_code == 422

    async def test_the_largest_sequence_number_is_a_valid_place_to_read_from(
        self, app: FastAPI, world: World
    ) -> None:
        await append_events(world.conversation, [EventDraft("n")])
        resp = await self._get(app, world, world.owner, world.conversation, after_seq=2**31 - 1)
        assert resp.status_code == 200
        assert resp.json()["data"] == {
            "events": [],
            "next_after_seq": 2**31 - 1,
            "has_more": False,
        }


# ---------------------------------------------------------------------------
# The log goes with its conversation
# ---------------------------------------------------------------------------


class TestDeletion:
    async def _count(self) -> int:
        async with create_session() as db:
            return int(
                (await db.execute(select(func.count()).select_from(ConversationEvent))).scalar()
                or 0
            )

    async def test_deleting_the_conversation_deletes_its_log(
        self, app: FastAPI, world: World
    ) -> None:
        await append_events(world.conversation, [EventDraft("a"), EventDraft("b")])
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            resp = await client.delete(
                f"/api/conversations/{world.conversation}", headers=world.headers(world.owner)
            )
        assert resp.status_code == 200, resp.text
        assert await self._count() == 0

    async def test_a_batch_delete_deletes_the_logs_of_what_it_deleted(
        self, app: FastAPI, world: World
    ) -> None:
        kept = str(uuid.uuid4())
        async with create_session() as db:
            db.add(Conversation(id=kept, user_id=world.owner, title="k", mode="react"))
            await db.commit()
        await append_events(world.conversation, [EventDraft("a")])
        await append_events(kept, [EventDraft("b")])
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            resp = await client.request(
                "DELETE",
                "/api/conversations/batch",
                json={"ids": [world.conversation]},
                headers=world.headers(world.owner),
            )
        assert resp.status_code == 200, resp.text
        assert [e.type for e in await _log(kept)] == ["b"]
        assert await self._count() == 1

    async def test_the_foreign_key_cascades_on_its_own(self, world: World) -> None:
        """A conversation removed by plain SQL takes its log with it."""
        from sqlalchemy import delete

        await append_events(world.conversation, [EventDraft("a")])
        async with create_session() as db:
            await db.execute(delete(Conversation).where(Conversation.id == world.conversation))
            await db.commit()
        assert await self._count() == 0


def test_the_model_and_the_migration_agree() -> None:
    import importlib

    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = importlib.import_module(
        "fim_one.migrations.versions.d3r0e1v2n3t4_conversation_events"
    )
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE conversations (id VARCHAR(36) PRIMARY KEY)"))
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
            migration.upgrade()  # safe to run again
        built = {c["name"]: c for c in sa.inspect(conn).get_columns("conversation_events")}
        uniques = sa.inspect(conn).get_unique_constraints("conversation_events")
        fks = sa.inspect(conn).get_foreign_keys("conversation_events")
        with Operations.context(MigrationContext.configure(conn)):
            migration.downgrade()
            migration.downgrade()
        assert "conversation_events" not in sa.inspect(conn).get_table_names()

    model = Base.metadata.tables["conversation_events"]
    assert set(built) == {c.name for c in model.columns}
    for column in model.columns:
        assert built[column.name]["nullable"] == column.nullable, column.name
    assert [u["column_names"] for u in uniques] == [["conversation_id", "seq"]]
    assert fks[0]["referred_table"] == "conversations"
    assert fks[0]["options"].get("ondelete") == "CASCADE"
    (model_fk,) = model.c.conversation_id.foreign_keys
    assert model_fk.ondelete == "CASCADE"
    assert migration.down_revision == "t04m2e1b2c3d"


@pytest.mark.parametrize(
    ("question", "masked"),
    [
        ("What is the password?", True),
        ("password?", True),
        ("What is the API token?", True),
        ("Which API key (production)?", True),
        ("请输入数据库密码：", True),
        ("What is your favourite colour?", False),
        ("Which token type?", False),
        ("请选择颜色", False),
    ],
)
def test_an_answer_is_masked_when_its_question_names_a_secret(question: str, masked: bool) -> None:
    from fim_one.core.conversation_events import _mask_named_fields

    assert _mask_named_fields({question: ["Blue"]}) == {question: "****" if masked else ["Blue"]}


class TestAnswersInAToolResult:
    def test_only_answers_to_questions_about_a_secret_are_masked(self) -> None:
        from fim_one.core.tool.builtin.ask_user_question import format_answers

        names = ["What is the password?", "Which colour?", "您的密码是什么？"]
        observation = format_answers(
            [{"question": name} for name in names],
            {names[0]: 'Bl"ue; x', names[1]: "Red", names[2]: ["hush"]},
            {names[0]: "the old one is Green", names[1]: "dark"},
        )
        payload, _ = clamp_payload(
            "tool.finished", {"tool_name": "ask_user_question", "observation": observation}
        )
        text = payload["observation"]
        assert not any(secret in text for secret in ("Bl", "ue; x", "Green", "hush"))
        assert '"Which colour?" = "Red" (user note: dark)' in text
        assert text.count('= "****"') == 2
        assert text.endswith("answers in mind.")
