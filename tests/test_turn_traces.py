"""Turn traces: a chat turn's events as a tree, and who may read it.

What is checked here:

- the projection of a turn's events into nodes (ReAct, plan mode,
  confirmations decided by another request, errors, unfinished work, the
  cap on events), and that a reader other than the owner gets no text the
  conversation produced;
- a real turn through ``/api/react`` with a scripted model: its ledger
  rows name the turn and the trace shows them;
- the owner's endpoints, the platform administrators' and an
  organization's, the filters of the lists, and every way of reading
  somebody else's turn (another user, an organization member who is not an
  administrator, another organization's administrator, API keys by scope).

SQLite always; PostgreSQL as well when ``FIM_TEST_PG_URL`` is set.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.engine import make_url

import fim_one.db.models  # noqa: F401
from fim_one.core import conversation_events as ce
from fim_one.core.agent import ReActAgent
from fim_one.core.conversation_events import EventDraft, append_events
from fim_one.core.planner.checkpoint import DAGCheckpoint
from fim_one.core.usage.meter import UsageScope, open_meter, wait_for_writes
from fim_one.db import create_session, init_db, shutdown_db
from fim_one.db.base import Base
from fim_one.db.models import Agent, ApiKey, Conversation, User
from fim_one.db.models import ConversationEvent as ce_model
from fim_one.db.models.organization import Organization, OrgMembership
from fim_one.db.models.usage_ledger import UsageLedger
from fim_one.web import create_app
from fim_one.web.auth import create_access_token
from fim_one.web.services import turn_traces
from fim_one.web.services.turn_traces import MAX_TRACE_EVENTS, project_turn

from .fake_llm import NO_NATIVE_TOOLS, FakeLLM, FakeResponse, json_answer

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

T0 = datetime(2026, 11, 17, 10, 0, 0, tzinfo=UTC)


def _ev(seq: int, type_: str, ms: int, payload: dict[str, Any] | None = None, **kw: Any) -> Any:
    return SimpleNamespace(
        seq=seq,
        type=type_,
        turn_id=kw.get("turn_id", "turn-1"),
        payload=payload or {},
        truncated=kw.get("truncated", False),
        created_at=T0 + timedelta(milliseconds=ms),
    )


def _walk(nodes: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    for node in nodes:
        yield node
        yield from _walk(node["children"])


def _no_text(trace: dict[str, Any]) -> None:
    """Nothing the conversation produced is in *trace*."""
    assert trace["query"] is None
    assert trace["content_included"] is False
    for node in _walk(trace["nodes"]):
        assert node["input"] is None and node["output"] is None
        assert node["error"] is None and node["label"] is None, node


SECRET_WORDS = ("hello-args", "found-result", "my-reasoning", "pong-answer", "boom-text", "the-q")


def _react_events() -> list[Any]:
    return [
        _ev(1, ce.TURN_STARTED, 0, {"mode": "react", "agent_id": None, "org_id": None}),
        _ev(2, ce.MESSAGE_USER, 1, {"message_id": "u1", "content": "the-q"}),
        _ev(3, ce.MODEL_STARTED, 10, {"iteration": 1}),
        _ev(4, ce.MODEL_FINISHED, 400, {"iteration": 1, "reasoning": "my-reasoning"}),
        _ev(5, ce.TOOL_STARTED, 410, {"iteration": 1, "tool_name": "lookup", "tool_args": {"q": "hello-args"}, "tool_source": "builtin"}),
        _ev(
            6,
            ce.CONFIRMATION_REQUESTED,
            420,
            {"confirmation_id": "c1", "tool_name": "lookup", "arguments": {"q": "hello-args"}, "mode": "inline", "kind": "tool_call"},
        ),
        _ev(7, ce.CONFIRMATION_RESOLVED, 1420, {"confirmation_id": "c1", "status": "approved"}, turn_id=None),
        _ev(
            8,
            ce.TOOL_FINISHED,
            1600,
            {"iteration": 1, "tool_name": "lookup", "tool_args": {"q": "hello-args"}, "observation": "found-result", "error": None, "tool_source": "builtin"},
            truncated=True,
        ),
        _ev(9, ce.MODEL_STARTED, 1610, {"iteration": 2}),
        _ev(10, ce.TOOL_STARTED, 1700, {"iteration": 2, "tool_name": "fetch", "tool_args": {}}),
        _ev(11, ce.TOOL_FINISHED, 1900, {"iteration": 2, "tool_name": "fetch", "observation": None, "error": "boom-text"}),
        _ev(12, ce.MODEL_FINISHED, 2000, {"iteration": 2, "reasoning": "done"}),
        _ev(13, ce.CONTEXT_COMPACTED, 2001, {"original_messages": 30, "kept_messages": 6}),
        _ev(14, ce.MESSAGE_ASSISTANT, 3000, {"message_id": "a1", "content": "pong-answer"}),
        _ev(15, ce.TURN_ENDED, 3010, {"reason": "completed"}),
    ]


class TestProjection:
    def test_a_react_turn(self) -> None:
        usage = [
            SimpleNamespace(model="m-main", entry="chat", prompt_tokens=100, completion_tokens=20,
                            cache_read_tokens=None, cache_creation_tokens=None, total_tokens=120, estimated=False),
            SimpleNamespace(model="m-main", entry="chat", prompt_tokens=10, completion_tokens=5,
                            cache_read_tokens=3, cache_creation_tokens=None, total_tokens=15, estimated=True),
            SimpleNamespace(model="m-fast", entry="background", prompt_tokens=None, completion_tokens=None,
                            cache_read_tokens=None, cache_creation_tokens=None, total_tokens=7, estimated=False),
        ]
        trace = project_turn(_react_events(), usage, with_content=True)

        assert trace["duration_ms"] == 3010 and trace["outcome"] == "completed"
        assert trace["mode"] == "react" and trace["query"] == "the-q"
        kinds = [n["kind"] for n in trace["nodes"]]
        assert kinds == ["model", "tool", "model", "tool", "compaction", "answer"]
        model1, tool1, model2, tool2, compaction, answer = trace["nodes"]
        assert model1["offset_ms"] == 10 and model1["duration_ms"] == 390
        assert model1["output"] == "my-reasoning"
        assert tool1["name"] == "lookup" and tool1["duration_ms"] == 1190
        assert tool1["input"] == {"q": "hello-args"} and tool1["output"] == "found-result"
        assert tool1["attrs"]["truncated"] is True and tool1["status"] == "ok"
        # The approval was waited for inside the tool call, decided by
        # another request (no turn id).
        (wait,) = tool1["children"]
        assert wait["kind"] == "confirmation" and wait["duration_ms"] == 1000
        assert wait["status"] == "ok" and wait["attrs"]["decision"] == "approved"
        assert tool2["status"] == "error" and tool2["error"] == "boom-text"
        assert compaction["instant"] and compaction["attrs"]["kept_messages"] == 6
        # The answer runs from the end of the last step to the message.
        assert answer["offset_ms"] == 2001 and answer["duration_ms"] == 999
        assert answer["output"] == "pong-answer"
        assert trace["counts"] == {
            "model_steps": 2,
            "plan_steps": 0,
            "tool_calls": 2,
            "tool_errors": 1,
            "errors": 0,
            "waits": 1,
        }
        # model 390 + 390; tools 1190 + 200; wait 1000; answer 999.
        assert trace["breakdown"] == {
            "model_ms": 780,
            "tool_ms": 1390,
            "wait_ms": 1000,
            "answer_ms": 999,
        }
        assert trace["usage"]["total_tokens"] == 142
        main = trace["usage"]["rows"][0]
        assert main["model"] == "m-main" and main["total_tokens"] == 135
        assert main["prompt_tokens"] == 110 and main["cache_read_tokens"] == 3
        assert main["estimated"] is True
        assert trace["usage"]["rows"][1]["prompt_tokens"] is None

    def test_without_content_nothing_the_conversation_said_is_there(self) -> None:
        trace = project_turn(_react_events(), [], with_content=False)
        _no_text(trace)
        text = repr(trace)
        for word in SECRET_WORDS:
            assert word not in text
        # The structure, times, names of the platform's tools and outcomes stay;
        # a tool call logged without saying where the tool came from is "tool".
        assert [n["name"] for n in trace["nodes"]][:4] == ["model", "lookup", "model", "tool"]
        assert trace["counts"]["tool_errors"] == 1
        assert trace["nodes"][1]["children"][0]["attrs"]["decision"] == "approved"

    def test_no_ledger_rows_is_no_data_not_zero(self) -> None:
        trace = project_turn(_react_events(), [], with_content=True)
        assert trace["usage"] is None

    def test_a_plan_turn(self) -> None:
        events = [
            _ev(1, ce.TURN_STARTED, 0, {"mode": "dag"}),
            _ev(2, ce.PHASE_CHANGED, 5, {"name": "planning", "status": "start", "round": 1}),
            _ev(3, ce.PHASE_CHANGED, 500, {"name": "planning", "status": "done", "round": 1, "steps": [{"task": "secret-plan"}]}),
            _ev(4, ce.PHASE_CHANGED, 510, {"name": "executing", "status": "start", "round": 1}),
            _ev(5, ce.STEP_STARTED, 520, {"step_id": "step_1", "task": "secret-task", "step_type": "agent"}),
            _ev(6, ce.STEP_STARTED, 530, {"step_id": "step_2", "task": "other"}),
            _ev(7, ce.TOOL_STARTED, 600, {"step_id": "step_1", "iteration": 1, "tool_name": "search", "tool_args": {"q": "x"}}),
            _ev(8, ce.TOOL_FINISHED, 900, {"step_id": "step_1", "iteration": 1, "tool_name": "search", "observation": "ok"}),
            _ev(9, ce.STEP_VERIFICATION, 950, {"step_id": "step_1", "event": "verification", "passed": False}),
            _ev(
                10,
                ce.STEP_FINISHED,
                1000,
                {"step_id": "step_1", "status": "completed", "result": "r1", "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}},
            ),
            _ev(11, ce.STEP_FINISHED, 1100, {"step_id": "step_2", "status": "failed", "result": "r2"}),
            _ev(12, ce.STEP_FINISHED, 1101, {"step_id": "step_3", "status": "skipped", "task": "t3"}),
            _ev(13, ce.PHASE_CHANGED, 1200, {"name": "executing", "status": "done", "round": 1}),
            _ev(14, ce.PHASE_CHANGED, 1210, {"name": "analyzing", "status": "start", "round": 1}),
            _ev(15, ce.PHASE_CHANGED, 1500, {"name": "analyzing", "status": "done", "round": 1, "achieved": True, "confidence": 0.9}),
            _ev(16, ce.MESSAGE_ASSISTANT, 1900, {"message_id": "a1", "content": "answer"}),
            _ev(17, ce.TURN_ENDED, 1910, {"reason": "completed"}),
        ]
        trace = project_turn(events, [], with_content=True)
        planning, executing, analyzing, answer = trace["nodes"]
        assert planning["name"] == "planning" and planning["duration_ms"] == 495
        assert executing["duration_ms"] == 690
        step1, step2, step3 = executing["children"]
        assert step1["label"] == "secret-task" and step1["status"] == "ok"
        assert step1["attrs"]["reported_usage"] == {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}
        tool, verification = step1["children"]
        assert tool["name"] == "search" and tool["duration_ms"] == 300
        assert verification["status"] == "error" and verification["attrs"]["passed"] is False
        assert step2["status"] == "error" and step3["status"] == "skipped"
        assert analyzing["attrs"] == {"round": 1, "achieved": True, "confidence": 0.9}
        assert answer["offset_ms"] == 1500 and answer["duration_ms"] == 400
        assert trace["counts"]["plan_steps"] == 3 and trace["counts"]["tool_calls"] == 1

        hidden = project_turn(events, [], with_content=False)
        _no_text(hidden)
        assert "secret" not in repr(hidden)

    def test_an_interrupted_turn(self) -> None:
        events = [
            _ev(1, ce.TURN_STARTED, 0, {"mode": "react"}),
            _ev(2, ce.MODEL_STARTED, 10, {"iteration": 1}),
            _ev(3, ce.MODEL_FINISHED, 100, {"iteration": 1}),
            _ev(4, ce.TOOL_STARTED, 110, {"iteration": 1, "tool_name": "slow"}),
            _ev(5, ce.QUESTION_ASKED, 120, {"question_id": "q1", "questions": ["which?"]}),
            _ev(6, ce.TURN_ERROR, 500, {"code": "AGENT_ERROR", "message": "m", "detail": "RuntimeError: boom-text"}),
            _ev(7, ce.TURN_ENDED, 600, {"reason": "failed"}),
        ]
        trace = project_turn(events, [], with_content=True)
        tool = trace["nodes"][1]
        assert tool["status"] == "unfinished" and tool["duration_ms"] == 490
        question = tool["children"][0]
        assert question["kind"] == "question" and question["status"] == "unfinished"
        error = trace["nodes"][2]
        assert error["status"] == "error" and error["attrs"] == {"code": "AGENT_ERROR"}
        assert error["error"] == "RuntimeError: boom-text"
        assert trace["outcome"] == "failed" and trace["counts"]["errors"] == 1
        hidden = project_turn(events, [], with_content=False)
        assert hidden["nodes"][2]["attrs"] == {"code": "AGENT_ERROR"}
        assert "boom-text" not in repr(hidden) and "which?" not in repr(hidden)

    def test_a_turn_whose_end_was_not_logged(self) -> None:
        events = [
            _ev(1, ce.TURN_STARTED, 0, {"mode": "react"}),
            _ev(2, ce.MODEL_STARTED, 10, {"iteration": 1}),
        ]
        trace = project_turn(events, [], with_content=True)
        assert trace["ended_at"] is None and trace["outcome"] is None
        assert trace["nodes"][0]["status"] == "unfinished"

    def test_odd_payloads_do_not_break_the_trace(self) -> None:
        events = [
            _ev(1, ce.TURN_STARTED, 0, None),
            SimpleNamespace(seq=2, type=ce.TOOL_STARTED, turn_id="turn-1", payload=["not", "a", "dict"],
                            truncated=False, created_at=T0),
            _ev(3, ce.TOOL_STARTED, 5, {"step_id": {"x": 1}, "iteration": [1], "tool_name": "has space"}),
            _ev(4, ce.TOOL_FINISHED, 9, {"step_id": {"x": 1}, "iteration": [1], "tool_name": "has space"}),
            _ev(5, ce.MODEL_FINISHED, 10, {"iteration": "one"}),
            _ev(6, ce.PHASE_CHANGED, 11, {"name": None, "status": "done"}),
            _ev(7, ce.CONFIRMATION_RESOLVED, 12, {"confirmation_id": "never-asked"}),
            _ev(8, "something.new", 13, {"a": 1}),
        ]
        trace = project_turn(events, [], with_content=True)
        tools = [n for n in trace["nodes"] if n["kind"] == "tool"]
        assert len(tools) == 2 and tools[1]["name"] == "tool" and tools[1]["duration_ms"] == 4

    def test_an_error_code_that_is_text_is_not_shown(self) -> None:
        events = [
            _ev(1, ce.TURN_STARTED, 0, {}),
            _ev(2, ce.TURN_ERROR, 5, {"code": "the user said something long and private"}),
        ]
        hidden = project_turn(events, [], with_content=False)
        assert hidden["nodes"][0]["attrs"] == {}


# ---------------------------------------------------------------------------
# The database
# ---------------------------------------------------------------------------


@pytest.fixture(params=_BACKENDS)
async def db_env(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> AsyncIterator[str]:
    if request.param == "sqlite":
        url = f"sqlite+aiosqlite:///{tmp_path / 'app.db'}"
    else:
        url = make_url(_PG or "").set(drivername="postgresql+asyncpg").render_as_string(hide_password=False)
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("JWT_SECRET_KEY", "test-jwt-secret-turn-traces-long-enough-xx")
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path / "uploads"))
    await init_db()
    from fim_one.db import engine as engine_mod

    assert engine_mod._engine is not None
    async with engine_mod._engine.begin() as conn:
        if request.param == "postgresql":
            await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield str(request.param)
    finally:
        if request.param == "postgresql":
            # Leave the shared database as it was found: the migration tests
            # that follow build their schema next to ``public``.
            async with engine_mod._engine.begin() as conn:
                await conn.run_sync(Base.metadata.drop_all)
        await shutdown_db()


class World:
    """Users, two organizations, an agent in each, and a conversation of the owner's."""

    def __init__(self) -> None:
        self.ids: dict[str, str] = {
            name: str(uuid.uuid4())
            for name in ("owner", "stranger", "admin", "org_admin", "org_member", "other_admin")
        }
        self.org_a = str(uuid.uuid4())
        self.org_b = str(uuid.uuid4())
        self.agent_a = str(uuid.uuid4())
        self.agent_b = str(uuid.uuid4())
        self.conversation = str(uuid.uuid4())
        self.tokens: dict[str, str] = {}

    def h(self, who: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.tokens[who]}"}


@pytest.fixture()
async def world(db_env: str) -> World:
    w = World()
    async with create_session() as db:
        for name, user_id in w.ids.items():
            db.add(
                User(
                    id=user_id,
                    email=f"{name}@x.io",
                    username=name,
                    password_hash="x",
                    is_admin=name == "admin",
                )
            )
            w.tokens[name] = create_access_token(user_id, f"{name}@x.io")
        db.add(Organization(id=w.org_a, name="A", slug=f"a-{w.org_a[:6]}", owner_id=w.ids["owner"]))
        db.add(Organization(id=w.org_b, name="B", slug=f"b-{w.org_b[:6]}", owner_id=w.ids["other_admin"]))
        await db.flush()
        for org, who, role in (
            (w.org_a, "owner", "member"),
            (w.org_a, "org_admin", "admin"),
            (w.org_a, "org_member", "member"),
            (w.org_b, "other_admin", "admin"),
        ):
            db.add(OrgMembership(id=str(uuid.uuid4()), org_id=org, user_id=w.ids[who], role=role))
        db.add(Agent(id=w.agent_a, user_id=w.ids["owner"], org_id=w.org_a, name="Alpha helper", status="published"))
        db.add(Agent(id=w.agent_b, user_id=w.ids["other_admin"], org_id=w.org_b, name="Beta bot", status="published"))
        await db.flush()
        db.add(
            Conversation(
                id=w.conversation, user_id=w.ids["owner"], title="t", mode="react", agent_id=w.agent_a
            )
        )
        await db.commit()
    return w


@pytest.fixture()
def app(db_env: str) -> FastAPI:
    return create_app()


async def _get(app: FastAPI, path: str, headers: dict[str, str], **params: Any) -> Any:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        return await client.get(path, headers=headers, params=params)


async def _write_turn(
    conversation_id: str,
    *,
    org_id: str | None,
    agent_id: str | None = None,
    started: datetime | None = None,
    seconds: float = 2.0,
    tool_error: str | None = None,
    turn_error: bool = False,
    tokens: int | None = None,
    end: bool = True,
) -> str:
    """One turn written straight into the log (and the ledger, with *tokens*)."""
    turn_id = str(uuid.uuid4())
    t0 = started or datetime.now(UTC) - timedelta(minutes=5)
    drafts = [
        EventDraft(ce.TURN_STARTED, {"mode": "react", "agent_id": agent_id, "org_id": org_id}, at=t0),
        EventDraft(ce.MESSAGE_USER, {"message_id": "u", "content": "private question"}, at=t0),
        EventDraft(ce.MODEL_STARTED, {"iteration": 1}, at=t0 + timedelta(milliseconds=10)),
        EventDraft(ce.MODEL_FINISHED, {"iteration": 1, "reasoning": "private thought"}, at=t0 + timedelta(milliseconds=200)),
        EventDraft(
            ce.TOOL_STARTED,
            {"iteration": 1, "tool_name": "lookup", "tool_args": {"q": "private args"}},
            at=t0 + timedelta(milliseconds=210),
        ),
        EventDraft(
            ce.TOOL_FINISHED,
            {"iteration": 1, "tool_name": "lookup", "observation": "private result", "error": tool_error},
            at=t0 + timedelta(milliseconds=600),
        ),
    ]
    if turn_error:
        drafts.append(EventDraft(ce.TURN_ERROR, {"code": "AGENT_ERROR", "detail": "private error"}, at=t0 + timedelta(milliseconds=700)))
    drafts.append(
        EventDraft(ce.MESSAGE_ASSISTANT, {"message_id": f"a-{turn_id[:8]}", "content": "private answer"}, at=t0 + timedelta(seconds=seconds) - timedelta(milliseconds=5))
    )
    if end:
        drafts.append(EventDraft(ce.TURN_ENDED, {"reason": "failed" if turn_error else "completed"}, at=t0 + timedelta(seconds=seconds)))
    await append_events(conversation_id, drafts, turn_id=turn_id)
    if tokens is not None:
        async with create_session() as db:
            db.add(
                UsageLedger(
                    user_id=None, source_type="conversation", source_id=conversation_id,
                    entry="chat", model="m", total_tokens=tokens, prompt_tokens=tokens, turn_id=turn_id,
                )
            )
            await db.commit()
    return turn_id


async def _conversation(user_id: str, agent_id: str | None) -> str:
    conversation_id = str(uuid.uuid4())
    async with create_session() as db:
        db.add(Conversation(id=conversation_id, user_id=user_id, title="t", mode="react", agent_id=agent_id))
        await db.commit()
    return conversation_id


async def _key(user_id: str, scopes: str | None) -> dict[str, str]:
    raw = f"fim_{uuid.uuid4().hex}"
    async with create_session() as db:
        db.add(
            ApiKey(
                id=str(uuid.uuid4()),
                key_hash=hashlib.sha256(raw.encode()).hexdigest(),
                user_id=user_id,
                name="k",
                key_prefix=raw[:8],
                is_active=True,
                total_requests=0,
                scopes=scopes,
            )
        )
        await db.commit()
    return {"Authorization": f"Bearer {raw}"}


def _private(body: Any) -> None:
    assert "private" not in repr(body), body


class TestOwner:
    async def test_the_owner_lists_turns_and_opens_one(self, app: FastAPI, world: World) -> None:
        first = await _write_turn(world.conversation, org_id=world.org_a, tokens=40,
                                  started=datetime.now(UTC) - timedelta(minutes=10))
        second = await _write_turn(world.conversation, org_id=world.org_a, tool_error="private boom")

        resp = await _get(app, f"/api/conversations/{world.conversation}/turns", world.h("owner"))
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert [i["turn_id"] for i in data["items"]] == [second, first]
        newest, oldest = data["items"]
        assert newest["errored"] is True and newest["tool_errors"] == 1
        assert newest["total_tokens"] is None and oldest["total_tokens"] == 40
        assert oldest["model_steps"] == 1 and oldest["tool_calls"] == 1
        assert oldest["duration_ms"] == 2000 and oldest["outcome"] == "completed"
        assert oldest["message_ids"] == [f"a-{first[:8]}"]

        resp = await _get(app, f"/api/conversations/{world.conversation}/turns/{first}", world.h("owner"))
        assert resp.status_code == 200, resp.text
        trace = resp.json()["data"]
        assert trace["content_included"] is True and trace["query"] == "private question"
        assert trace["usage"]["total_tokens"] == 40
        tool = next(n for n in trace["nodes"] if n["kind"] == "tool")
        assert tool["input"] == {"q": "private args"} and tool["output"] == "private result"

    async def test_nobody_else_reads_the_owners_turns(self, app: FastAPI, world: World) -> None:
        turn = await _write_turn(world.conversation, org_id=world.org_a)
        for who in ("stranger", "admin", "org_admin", "org_member"):
            for path in (
                f"/api/conversations/{world.conversation}/turns",
                f"/api/conversations/{world.conversation}/turns/{turn}",
            ):
                resp = await _get(app, path, world.h(who))
                assert resp.status_code == 404, (who, path, resp.text)
        resp = await _get(app, f"/api/conversations/{world.conversation}/turns", {})
        assert resp.status_code == 401

    async def test_a_turn_of_another_conversation_is_not_found(self, app: FastAPI, world: World) -> None:
        other = await _conversation(world.ids["owner"], None)
        turn = await _write_turn(other, org_id=None)
        resp = await _get(app, f"/api/conversations/{world.conversation}/turns/{turn}", world.h("owner"))
        assert resp.status_code == 404 and resp.json()["error_code"] == "turn_not_found"

    async def test_api_keys_by_scope(self, app: FastAPI, world: World) -> None:
        turn = await _write_turn(world.conversation, org_id=world.org_a)
        path = f"/api/conversations/{world.conversation}/turns/{turn}"
        for scopes, expected in ((None, 200), ("chat", 200), ("kb", 403), ("agents,kb", 403), ("admin", 403)):
            headers = await _key(world.ids["owner"], scopes)
            for target in (path, f"/api/conversations/{world.conversation}/turns"):
                resp = await _get(app, target, headers)
                assert resp.status_code == expected, (scopes, target, resp.text)
        # A key with the chat scope reaches only its own user's conversations.
        headers = await _key(world.ids["stranger"], "chat")
        assert (await _get(app, path, headers)).status_code == 404

    async def test_a_long_turn_is_cut_and_says_so(
        self, app: FastAPI, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(turn_traces, "MAX_TRACE_EVENTS", 5)
        turn = await _write_turn(world.conversation, org_id=None)
        resp = await _get(app, f"/api/conversations/{world.conversation}/turns/{turn}", world.h("owner"))
        trace = resp.json()["data"]
        assert trace["events_truncated"] is True and trace["event_count"] == 5


class TestPlatformAdmin:
    async def test_lists_every_turn_without_text(self, app: FastAPI, world: World) -> None:
        mine = await _write_turn(world.conversation, org_id=world.org_a, agent_id=world.agent_a, tokens=9)
        other_conv = await _conversation(world.ids["stranger"], world.agent_b)
        theirs = await _write_turn(other_conv, org_id=world.org_b, turn_error=True)

        resp = await _get(app, "/api/admin/traces", world.h("admin"))
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["total"] == 2
        by_turn = {i["turn_id"]: i for i in body["items"]}
        assert by_turn[mine]["user_label"] == "owner" and by_turn[mine]["agent_name"] == "Alpha helper"
        assert by_turn[mine]["total_tokens"] == 9
        assert by_turn[theirs]["errored"] is True
        _private(body)

        resp = await _get(app, f"/api/admin/traces/{world.conversation}/{mine}", world.h("admin"))
        assert resp.status_code == 200, resp.text
        trace = resp.json()["data"]
        _no_text(trace)
        _private(trace)
        assert trace["usage"]["total_tokens"] == 9
        assert [n["kind"] for n in trace["nodes"]] == ["model", "tool", "answer"]

    async def test_a_tool_result_postgresql_has_no_text_for(self, app: FastAPI, world: World) -> None:
        """A NUL, half a surrogate pair and a NaN in what a tool returned."""
        t0 = datetime.now(UTC) - timedelta(minutes=5)
        turn_id = str(uuid.uuid4())
        await append_events(
            world.conversation,
            [
                EventDraft(ce.TURN_STARTED, {"mode": "react", "org_id": None}, at=t0),
                EventDraft(
                    ce.TOOL_FINISHED,
                    {
                        "tool_name": "python_exec",
                        "observation": "a\x00b\ud83d",
                        "error": None,
                        "score": float("nan"),
                    },
                    at=t0,
                ),
                EventDraft(ce.TURN_ENDED, {"reason": "completed"}, at=t0 + timedelta(seconds=1)),
            ],
            turn_id=turn_id,
        )
        for params in ({}, {"errored": "false"}, {"errored": "true"}):
            answer = await _get(app, "/api/admin/traces", world.h("admin"), **params)
            assert answer.status_code == 200, answer.text
        async with create_session() as db:
            stored = (
                await db.execute(
                    select(ce_model.payload).where(
                        ce_model.turn_id == turn_id, ce_model.type == ce.TOOL_FINISHED
                    )
                )
            ).scalar_one()
        assert (stored["observation"], stored["score"]) == ("a\ufffdb\ufffd", "NaN")

    async def test_filters(self, app: FastAPI, world: World) -> None:
        old = await _write_turn(world.conversation, org_id=world.org_a, started=datetime.now(UTC) - timedelta(days=10))
        slow = await _write_turn(world.conversation, org_id=world.org_a, seconds=40)
        failed = await _write_turn(world.conversation, org_id=world.org_a, turn_error=True)
        tool_failed = await _write_turn(world.conversation, org_id=world.org_a, tool_error="x")
        other_conv = await _conversation(world.ids["stranger"], world.agent_b)
        stranger_turn = await _write_turn(other_conv, org_id=world.org_b, agent_id=world.agent_b)
        open_turn = await _write_turn(world.conversation, org_id=world.org_a, end=False)

        async def turns(**params: Any) -> set[str]:
            resp = await _get(app, "/api/admin/traces", world.h("admin"), **params)
            assert resp.status_code == 200, resp.text
            return {i["turn_id"] for i in resp.json()["items"]}

        recent = {slow, failed, tool_failed, stranger_turn, open_turn}
        assert await turns() == recent
        assert await turns(days=30) == recent | {old}
        assert await turns(errored="true") == {failed, tool_failed}
        assert await turns(errored="false") == recent - {failed, tool_failed}
        assert await turns(min_duration_ms=30_000) == {slow}
        assert await turns(user="strang") == {stranger_turn}
        assert await turns(user="STRANGER@x") == {stranger_turn}
        assert await turns(agent="beta") == {stranger_turn}
        assert await turns(agent="%") == set()
        resp = await _get(app, "/api/admin/traces", world.h("admin"), days=91)
        assert resp.status_code == 422

    async def test_only_platform_administrators(self, app: FastAPI, world: World) -> None:
        turn = await _write_turn(world.conversation, org_id=world.org_a)
        for who in ("owner", "stranger", "org_admin"):
            for path in ("/api/admin/traces", f"/api/admin/traces/{world.conversation}/{turn}"):
                resp = await _get(app, path, world.h(who))
                assert resp.status_code == 403, (who, path)
        # Keys: the admin scope reaches it for an administrator, nothing else does.
        assert (await _get(app, "/api/admin/traces", await _key(world.ids["admin"], "admin"))).status_code == 200
        assert (await _get(app, "/api/admin/traces", await _key(world.ids["admin"], "chat"))).status_code == 403
        assert (await _get(app, "/api/admin/traces", await _key(world.ids["owner"], "admin"))).status_code == 403
        resp = await _get(app, f"/api/admin/traces/{world.conversation}/nope", world.h("admin"))
        assert resp.status_code == 404


class TestOrganizationAdmin:
    async def test_sees_the_turns_through_its_agents_only(self, app: FastAPI, world: World) -> None:
        ours = await _write_turn(world.conversation, org_id=world.org_a, agent_id=world.agent_a)
        # A non-member's turn through the organization's agent: listed, unnamed.
        outsider_conv = await _conversation(world.ids["other_admin"], world.agent_a)
        outsiders = await _write_turn(outsider_conv, org_id=world.org_a, agent_id=world.agent_a)
        personal = await _write_turn(await _conversation(world.ids["owner"], None), org_id=None)
        other_org_conv = await _conversation(world.ids["stranger"], world.agent_b)
        theirs = await _write_turn(other_org_conv, org_id=world.org_b)

        resp = await _get(app, f"/api/orgs/{world.org_a}/traces", world.h("org_admin"))
        assert resp.status_code == 200, resp.text
        body = resp.json()
        items = {i["turn_id"]: i for i in body["items"]}
        assert set(items) == {ours, outsiders}
        assert items[ours]["user_label"] == "owner"
        assert items[outsiders]["user_label"] is None and items[outsiders]["user_id"] is None
        _private(body)
        # The user filter matches members only.
        resp = await _get(app, f"/api/orgs/{world.org_a}/traces", world.h("org_admin"), user="other_admin")
        assert resp.json()["items"] == []

        resp = await _get(app, f"/api/orgs/{world.org_a}/traces/{world.conversation}/{ours}", world.h("org_admin"))
        assert resp.status_code == 200, resp.text
        _no_text(resp.json()["data"])
        _private(resp.json()["data"])
        for conv, turn in ((other_org_conv, theirs), (world.conversation, personal)):
            resp = await _get(app, f"/api/orgs/{world.org_a}/traces/{conv}/{turn}", world.h("org_admin"))
            assert resp.status_code == 404

    async def test_members_and_other_organizations_cannot(self, app: FastAPI, world: World) -> None:
        ours = await _write_turn(world.conversation, org_id=world.org_a)
        list_a = f"/api/orgs/{world.org_a}/traces"
        detail_a = f"/api/orgs/{world.org_a}/traces/{world.conversation}/{ours}"
        for who in ("org_member", "other_admin", "stranger", "admin"):
            for path in (list_a, detail_a):
                resp = await _get(app, path, world.h(who))
                assert resp.status_code == 403, (who, path)
        # Organization B's administrator asking through B gets nothing of A's.
        resp = await _get(app, f"/api/orgs/{world.org_b}/traces/{world.conversation}/{ours}", world.h("other_admin"))
        assert resp.status_code == 404
        resp = await _get(app, f"/api/orgs/{world.org_b}/traces", world.h("other_admin"))
        assert resp.json()["items"] == []
        # No key scope reaches an organization's traces.
        for scopes in ("chat", "admin", "chat,admin,kb,agents,connectors"):
            resp = await _get(app, list_a, await _key(world.ids["org_admin"], scopes))
            assert resp.status_code == 403, scopes
        assert (await _get(app, list_a, await _key(world.ids["org_admin"], None))).status_code == 200


# ---------------------------------------------------------------------------
# A real turn
# ---------------------------------------------------------------------------


@pytest.fixture()
def script(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[FakeResponse]:
    from fim_one.web.api import chat as chat_mod

    replies: list[FakeResponse] = [
        json_answer(
            {
                "steps": [{"id": "step_1", "task": "say pong", "dependencies": []}],
                "type": "final_answer",
                "reasoning": "finished",
                "answer": "pong",
                "achieved": True,
                "confidence": 1.0,
            }
        )
    ]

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
    monkeypatch.setattr(chat_mod, "DAGCheckpoint", lambda: DAGCheckpoint(str(tmp_path / "dag")))
    monkeypatch.setattr(chat_mod, "ReActAgent", ReActAgent)
    monkeypatch.setattr(chat_mod, "_resolve_llm", _llm)
    monkeypatch.setattr(chat_mod, "_resolve_fast_llm", _llm)
    monkeypatch.setattr(chat_mod, "get_model_registry_with_group", _registry)
    monkeypatch.setattr("fim_one.web.deps.get_model_registry_with_group", _registry)
    monkeypatch.setattr("litellm.acompletion", _no_network)
    monkeypatch.setattr("litellm.aresponses", _no_network)
    return replies


class TestARealTurn:
    async def test_the_ledger_rows_name_the_turn(
        self, app: FastAPI, world: World, script: list[Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fim_one.core.model.usage import report_usage

        conversation = await _conversation(world.ids["owner"], None)
        real_run = ReActAgent.run

        async def _run(self: Any, query: str, **kwargs: Any) -> Any:
            report_usage("scripted-model", {"prompt_tokens": 30, "completion_tokens": 4, "total_tokens": 34})
            report = kwargs["on_iteration"]
            action = SimpleNamespace(type="tool_call", tool_name="lookup", tool_args={"q": "hi"}, reasoning="r")
            report(1, action, None, None)
            report(1, action, "found", None, None)
            return await real_run(self, query, **kwargs)

        monkeypatch.setattr(ReActAgent, "run", _run)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            resp = await client.post(
                "/api/react",
                json={"q": "say pong", "conversation_id": conversation, "token": world.tokens["owner"]},
            )
        assert resp.status_code == 200 and "event: done" in resp.text, resp.text[-2000:]
        await wait_for_writes()

        for _ in range(100):
            async with create_session() as db:
                ended = (
                    await db.execute(
                        select(fim_one.db.models.ConversationEvent).where(
                            fim_one.db.models.ConversationEvent.conversation_id == conversation,
                            fim_one.db.models.ConversationEvent.type == ce.TURN_ENDED,
                        )
                    )
                ).scalars().all()
                rows = (
                    await db.execute(select(UsageLedger).where(UsageLedger.source_id == conversation))
                ).scalars().all()
            if ended and rows:
                break
            await asyncio.sleep(0.05)
        (end,) = ended
        assert rows and {r.turn_id for r in rows} == {end.turn_id}

        resp = await _get(app, f"/api/conversations/{conversation}/turns/{end.turn_id}", world.h("owner"))
        trace = resp.json()["data"]
        assert trace["usage"] is not None
        assert any(r["model"] == "scripted-model" and r["total_tokens"] == 34 for r in trace["usage"]["rows"])
        tool = next(n for n in trace["nodes"] if n["kind"] == "tool")
        assert tool["name"] == "lookup" and tool["output"] == "found"
        assert trace["nodes"][-1]["kind"] == "answer"
        assert trace["outcome"] == "completed"

        listed = (await _get(app, f"/api/conversations/{conversation}/turns", world.h("owner"))).json()["data"]
        (item,) = listed["items"]
        assert item["total_tokens"] == trace["usage"]["total_tokens"]
        assert len(item["message_ids"]) == 1

    async def test_a_tool_call_logs_its_progress_and_how_it_ran(
        self, app: FastAPI, world: World, script: list[Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fim_one.core.agent.types import Action, StepResult

        conversation = await _conversation(world.ids["owner"], None)
        real_run = ReActAgent.run

        async def _run(self: Any, query: str, **kwargs: Any) -> Any:
            report = kwargs["on_iteration"]
            start = Action(type="tool_call", reasoning="r", tool_name="lookup", tool_args={}, tool_call_id="call-1")
            report(1, start, None, None, None)
            progress = Action(
                type="tool_progress",
                reasoning="",
                tool_name="lookup",
                tool_call_id="call-1",
                progress={"message": "page 2 of 4", "fraction": 0.5},
            )
            report(1, progress, None, None, None)
            done = StepResult(action=start, observation="found", elapsed=1.25, retries=1, result_chars=5)
            report(1, start, "found", None, done)
            return await real_run(self, query, **kwargs)

        monkeypatch.setattr(ReActAgent, "run", _run)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            resp = await client.post(
                "/api/react",
                json={"q": "say pong", "conversation_id": conversation, "token": world.tokens["owner"]},
            )
        assert resp.status_code == 200 and "event: done" in resp.text, resp.text[-2000:]
        # The stream carried the progress and the call's figures.
        assert '"status": "progress"' in resp.text and "page 2 of 4" in resp.text
        assert '"iter_elapsed": 1.25' in resp.text and '"retries": 1' in resp.text
        await wait_for_writes()

        for _ in range(100):
            async with create_session() as db:
                rows = (
                    await db.execute(
                        select(fim_one.db.models.ConversationEvent)
                        .where(fim_one.db.models.ConversationEvent.conversation_id == conversation)
                        .order_by(fim_one.db.models.ConversationEvent.seq)
                    )
                ).scalars().all()
            if any(r.type == ce.TURN_ENDED for r in rows):
                break
            await asyncio.sleep(0.05)
        by_type = {r.type: r for r in rows}
        assert by_type[ce.TOOL_STARTED].payload["tool_call_id"] == "call-1"
        assert by_type[ce.TOOL_PROGRESS].payload["fraction"] == 0.5
        assert by_type[ce.TOOL_PROGRESS].payload["tool_source"] in (ce.TOOL_BUILTIN, ce.TOOL_UNREGISTERED)
        finished = by_type[ce.TOOL_FINISHED].payload
        assert finished["tool_call_id"] == "call-1"
        assert finished["duration_ms"] == 1250 and finished["retries"] == 1 and finished["result_chars"] == 5
        # Progress is not kept with the message: a replay shows the finished call.
        message = by_type[ce.MESSAGE_ASSISTANT]
        assert "page 2 of 4" not in str(message.payload)

        end = by_type[ce.TURN_ENDED]
        resp = await _get(app, f"/api/conversations/{conversation}/turns/{end.turn_id}", world.h("owner"))
        tool = next(n for n in resp.json()["data"]["nodes"] if n["kind"] == "tool")
        assert tool["attrs"]["retries"] == 1 and tool["attrs"]["progress"] == 0.5

    async def test_turn_started_names_the_organization_and_the_meter_the_turn(
        self, world: World
    ) -> None:
        from fim_one.web.api import chat as chat_mod

        conversation = await _conversation(world.ids["owner"], None)
        meter = open_meter(
            UsageScope(user_id="u", org_id="org-x", source_type="conversation", source_id=conversation, entry="chat")
        )
        events = chat_mod._open_turn_events(
            conversation, "react", {"agent_id": "ag", "org_id": "org-x", "owner_user_id": "u"}
        )
        recorder = chat_mod._turn_recorder(events)
        assert recorder is not None
        chat_mod.enter_turn(None)
        chat_mod._name_turn_on_meter(meter, recorder.turn_id)
        assert meter.scope is not None and meter.scope.turn_id == recorder.turn_id
        recorder.end()
        await recorder.flush(timeout=5)
        async with create_session() as db:
            rows = await ce.load_events(db, conversation)
        assert rows[0].payload == {"mode": "react", "agent_id": "ag", "org_id": "org-x"}
        # An agent config without an owner binds no organization (as call_context).
        assert chat_mod._turn_org_id({"agent_id": "ag", "org_id": "org-x"}) is None
        await meter.close()


# ---------------------------------------------------------------------------
# What administrators are shown of names a model or a remote server chose
# ---------------------------------------------------------------------------

MARK = "MKsecret"  # put wherever a name could carry the user's text


async def _named_turn(conversation_id: str, org_id: str | None, agent_id: str | None) -> str:
    """A turn whose every free-form name carries :data:`MARK`."""
    t = datetime.now(UTC) - timedelta(minutes=3)

    def at(ms: int) -> datetime:
        return t + timedelta(milliseconds=ms)

    turn = str(uuid.uuid4())
    step = f"{MARK}_step"
    drafts = [
        EventDraft(ce.TURN_STARTED, {"mode": f"{MARK}mode", "agent_id": agent_id, "org_id": org_id}, at=at(0)),
        EventDraft(ce.PHASE_CHANGED, {"name": f"{MARK}phase", "status": "start", "round": 1}, at=at(1)),
        EventDraft(ce.PHASE_CHANGED, {"name": f"{MARK}phase", "status": "done", "round": 1}, at=at(2)),
        EventDraft(ce.PHASE_CHANGED, {"name": "executing", "status": "start", "round": 1}, at=at(3)),
        EventDraft(ce.STEP_STARTED, {"step_id": step, "step_type": f"{MARK}type"}, at=at(4)),
        EventDraft(ce.TOOL_STARTED, {"step_id": step, "iteration": 1, "tool_name": f"{MARK}_madeup", "tool_source": "unregistered"}, at=at(5)),
        EventDraft(ce.CONFIRMATION_REQUESTED, {"confirmation_id": "c1", "tool_name": f"{MARK}_madeup", "kind": f"{MARK}kind", "mode": f"{MARK}m"}, at=at(6)),
        EventDraft(ce.TOOL_FINISHED, {"step_id": step, "iteration": 1, "tool_name": f"{MARK}_madeup", "tool_source": "unregistered", "content_type": f"{MARK}ct", "error": "x"}, at=at(7)),
        EventDraft(ce.TOOL_STARTED, {"step_id": step, "iteration": 2, "tool_name": f"{MARK}_mcp", "tool_source": "mcp"}, at=at(8)),
        EventDraft(ce.TOOL_FINISHED, {"step_id": step, "iteration": 2, "tool_name": f"{MARK}_mcp", "tool_source": "mcp"}, at=at(9)),
        EventDraft(ce.TOOL_STARTED, {"step_id": step, "iteration": 3, "tool_name": "web_search", "tool_source": "builtin"}, at=at(10)),
        EventDraft(ce.TOOL_FINISHED, {"step_id": step, "iteration": 3, "tool_name": "web_search", "tool_source": "builtin"}, at=at(11)),
        EventDraft(ce.STEP_VERIFICATION, {"step_id": step, "event": f"{MARK}verif"}, at=at(12)),
        EventDraft(ce.STEP_FINISHED, {"step_id": step, "status": f"{MARK}status"}, at=at(13)),
        EventDraft(ce.STEP_FINISHED, {"step_id": "step_2", "status": "skipped"}, at=at(14)),
        EventDraft(ce.TURN_BLOCKED, {"kind": f"{MARK}k", "guardrail_name": f"{MARK}g"}, at=at(15)),
        EventDraft(ce.TURN_ERROR, {"code": f"{MARK}_code", "detail": "d"}, at=at(16)),
    ]
    await append_events(conversation_id, drafts, turn_id=turn)
    await append_events(
        conversation_id,
        [EventDraft(ce.CONFIRMATION_RESOLVED, {"confirmation_id": "c1", "status": f"{MARK}decision"}, at=at(17))],
        turn_id=None,
    )
    await append_events(conversation_id, [EventDraft(ce.TURN_ENDED, {"reason": f"{MARK}reason"}, at=at(20))], turn_id=turn)
    return turn


def _names(trace: dict[str, Any]) -> list[tuple[str, str]]:
    return [(n["kind"], n["name"]) for n in _walk(trace["nodes"])]


class TestNamesAdministratorsSee:
    async def test_no_name_a_model_or_server_chose_reaches_an_administrator(
        self, app: FastAPI, world: World
    ) -> None:
        turn = await _named_turn(world.conversation, world.org_a, world.agent_a)
        responses = {
            "admin_list": await _get(app, "/api/admin/traces", world.h("admin")),
            "admin_detail": await _get(app, f"/api/admin/traces/{world.conversation}/{turn}", world.h("admin")),
            "org_list": await _get(app, f"/api/orgs/{world.org_a}/traces", world.h("org_admin")),
            "org_detail": await _get(app, f"/api/orgs/{world.org_a}/traces/{world.conversation}/{turn}", world.h("org_admin")),
        }
        for label, resp in responses.items():
            assert resp.status_code == 200, (label, resp.text)
        # MCP tool names are the server owner's; a platform administrator sees them.
        admin_text = responses["admin_detail"].text.replace(f"{MARK}_mcp", "")
        assert MARK not in admin_text, admin_text
        for label in ("admin_list", "org_list", "org_detail"):
            assert MARK not in responses[label].text, (label, responses[label].text)

        admin = responses["admin_detail"].json()["data"]
        assert admin["mode"] is None and admin["outcome"] is None
        assert _names(admin) == [
            ("phase", "phase"),
            ("phase", "executing"),
            ("step", "step 1"),
            ("tool", "tool"),
            ("confirmation", "tool"),
            ("tool", f"{MARK}_mcp"),
            ("tool", "web_search"),
            ("verification", "verification"),
            ("step", "step 2"),
            ("blocked", "blocked"),
            ("error", "error"),
        ]
        org = responses["org_detail"].json()["data"]
        assert ("tool", "mcp tool") in _names(org) and ("tool", "web_search") in _names(org)

        owner = await _get(app, f"/api/conversations/{world.conversation}/turns/{turn}", world.h("owner"))
        names = _names(owner.json()["data"])
        assert ("step", f"{MARK}_step") in names and ("tool", f"{MARK}_madeup") in names

    async def test_server_written_values_stay(self, app: FastAPI, world: World) -> None:
        events = [
            _ev(1, ce.TURN_STARTED, 0, {"mode": "dag"}),
            _ev(2, ce.PHASE_CHANGED, 1, {"name": "planning", "status": "start", "round": 1}),
            _ev(3, ce.PHASE_CHANGED, 2, {"name": "planning", "status": "done", "round": 1}),
            _ev(4, ce.STEP_STARTED, 3, {"step_id": "s", "step_type": "llm_direct"}),
            _ev(5, ce.STEP_VERIFICATION, 4, {"step_id": "s", "event": "citation_verification"}),
            _ev(6, ce.STEP_FINISHED, 5, {"step_id": "s", "status": "skipped"}),
            _ev(7, ce.TURN_BLOCKED, 6, {"kind": "input", "guardrail_name": "jailbreak_detector"}),
            _ev(8, ce.TURN_ERROR, 7, {"code": "QUOTA_EXCEEDED"}),
            _ev(9, ce.TURN_ENDED, 8, {"reason": "blocked"}),
        ]
        trace = project_turn(events, [], with_content=False)
        assert trace["mode"] == "dag" and trace["outcome"] == "blocked"
        planning, step, blocked, error = trace["nodes"]
        assert planning["name"] == "planning"
        assert step["attrs"]["step_type"] == "llm_direct" and step["status"] == "skipped"
        assert step["children"][0]["name"] == "citation_verification"
        assert blocked["attrs"] == {"kind": "input", "guardrail_name": "jailbreak_detector"}
        assert error["attrs"] == {"code": "QUOTA_EXCEEDED"}

    def test_where_a_tool_comes_from(self) -> None:
        from fim_one.core.mcp.adapter import MCPToolAdapter
        from fim_one.core.tool.builtin.web_fetch import WebFetchTool

        assert ce.tool_source(None) == ce.TOOL_UNREGISTERED
        assert ce.tool_source(object()) == ce.TOOL_UNREGISTERED
        assert ce.tool_source(WebFetchTool.__new__(WebFetchTool)) == ce.TOOL_BUILTIN
        assert ce.tool_source(MCPToolAdapter.__new__(MCPToolAdapter)) == ce.TOOL_MCP

    async def test_the_agent_is_the_one_the_turn_ran_through(self, app: FastAPI, world: World) -> None:
        private = str(uuid.uuid4())
        async with create_session() as db:
            db.add(Agent(id=private, user_id=world.ids["owner"], org_id=None, name="Secret Merger Bot", status="draft"))
            await db.commit()
        # The conversation is bound to a private agent; the turn ran through A's.
        conversation = await _conversation(world.ids["owner"], private)
        through_a = await _write_turn(conversation, org_id=world.org_a, agent_id=world.agent_a)
        # A's turn through someone else's agent can only be named by a platform administrator.
        foreign = await _write_turn(world.conversation, org_id=world.org_a, agent_id=world.agent_b)

        async def org_items(**params: Any) -> dict[str, Any]:
            resp = await _get(app, f"/api/orgs/{world.org_a}/traces", world.h("org_admin"), **params)
            assert resp.status_code == 200, resp.text
            return {i["turn_id"]: i for i in resp.json()["items"]}

        items = await org_items()
        assert items[through_a]["agent_name"] == "Alpha helper"
        assert items[foreign]["agent_name"] is None and items[foreign]["agent_id"] is None
        assert "Merger" not in repr(items)
        assert await org_items(agent="Merger") == {}
        assert set(await org_items(agent="Alpha")) == {through_a}
        assert await org_items(agent="Beta") == {}

        resp = await _get(app, "/api/admin/traces", world.h("admin"), agent="Beta")
        assert [i["turn_id"] for i in resp.json()["items"]] == [foreign]
        resp = await _get(app, "/api/admin/traces", world.h("admin"), agent="Merger")
        assert resp.json()["items"] == []


class TestNonMembersInAnOrganization:
    async def test_their_turns_cannot_be_linked_or_opened(self, app: FastAPI, world: World) -> None:
        outsider_conv = await _conversation(world.ids["other_admin"], world.agent_a)
        first = await _write_turn(outsider_conv, org_id=world.org_a, agent_id=world.agent_a)
        second = await _write_turn(outsider_conv, org_id=world.org_a, agent_id=world.agent_a)
        resp = await _get(app, f"/api/orgs/{world.org_a}/traces", world.h("org_admin"))
        items = {i["turn_id"]: i for i in resp.json()["items"]}
        for turn in (first, second):
            assert items[turn]["conversation_id"] is None and items[turn]["user_id"] is None
            resp = await _get(app, f"/api/orgs/{world.org_a}/traces/{outsider_conv}/{turn}", world.h("org_admin"))
            assert resp.status_code == 404
        # A platform administrator opens them.
        resp = await _get(app, f"/api/admin/traces/{outsider_conv}/{first}", world.h("admin"))
        assert resp.status_code == 200


class TestOddInput:
    def test_numbers_that_are_not_finite_are_no_data(self) -> None:
        events = [
            _ev(1, ce.TURN_STARTED, 0, {}),
            _ev(2, ce.CONTEXT_COMPACTED, 1, {"original_messages": float("nan"), "kept_messages": float("inf")}),
            _ev(3, ce.PHASE_CHANGED, 2, {"name": "analyzing", "status": "start", "round": float("-inf")}),
            _ev(4, ce.PHASE_CHANGED, 3, {"name": "analyzing", "status": "done", "round": float("-inf"), "confidence": float("nan")}),
        ]
        trace = project_turn(events, [], with_content=True)
        compaction, phase = trace["nodes"]
        assert compaction["attrs"] == {"original_messages": None, "kept_messages": None}
        assert phase["attrs"] == {"round": None}

    def test_an_event_before_the_turn_counts_from_its_start(self) -> None:
        events = [
            _ev(1, ce.MODEL_STARTED, -500, {"iteration": 1}),
            _ev(2, ce.TURN_STARTED, 0, {}),
            _ev(3, ce.MODEL_FINISHED, 100, {"iteration": 1}),
            _ev(4, ce.TOOL_STARTED, 300, {"iteration": 1, "tool_name": "x"}),
            _ev(5, ce.TOOL_FINISHED, 200, {"iteration": 1, "tool_name": "x"}),
            _ev(6, ce.TURN_ENDED, 400, {}),
        ]
        trace = project_turn(events, [], with_content=True)
        model, tool = trace["nodes"]
        assert model["offset_ms"] == 0
        assert tool["duration_ms"] == 0
        assert trace["breakdown"]["model_ms"] == 100 and trace["breakdown"]["tool_ms"] == 0

    async def test_a_nul_is_refused_not_an_error(self, app: FastAPI, world: World) -> None:
        turn = await _write_turn(world.conversation, org_id=world.org_a)
        for who, path, params, expected in (
            ("owner", f"/api/conversations/{world.conversation}/turns/%00", {}, 404),
            ("owner", "/api/conversations/%00/turns", {}, 404),
            ("owner", f"/api/conversations/{world.conversation}/turns", {"message_id": "\x00"}, 422),
            ("admin", f"/api/admin/traces/{world.conversation}/%00", {}, 404),
            ("admin", f"/api/admin/traces/%00/{turn}", {}, 404),
            ("admin", "/api/admin/traces", {"user": "\x00"}, 422),
            ("admin", "/api/admin/traces", {"agent": "a\x00"}, 422),
            ("org_admin", f"/api/orgs/{world.org_a}/traces", {"user": "\x00"}, 422),
            ("org_admin", "/api/orgs/%00/traces", {}, 404),
            ("org_admin", f"/api/orgs/{world.org_a}/traces/%00/{turn}", {}, 404),
        ):
            resp = await _get(app, path, world.h(who), **params)
            assert resp.status_code == expected, (path, params, resp.text)


class TestLists:
    async def test_the_count_stops_at_the_cap(
        self, app: FastAPI, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(turn_traces, "COUNT_CAP", 2)
        for _ in range(3):
            await _write_turn(world.conversation, org_id=world.org_a)
        body = (await _get(app, "/api/admin/traces", world.h("admin"))).json()
        assert body["total"] == 2 and body["total_capped"] is True
        assert len(body["items"]) == 3
        monkeypatch.setattr(turn_traces, "COUNT_CAP", 3)
        body = (await _get(app, "/api/admin/traces", world.h("admin"))).json()
        assert body["total"] == 3 and body["total_capped"] is False

    async def test_a_message_finds_its_turn_however_old(self, app: FastAPI, world: World) -> None:
        old = await _write_turn(world.conversation, org_id=None, started=datetime.now(UTC) - timedelta(days=400))
        for _ in range(3):
            await _write_turn(world.conversation, org_id=None)
        path = f"/api/conversations/{world.conversation}/turns"
        data = (await _get(app, path, world.h("owner"), message_id=f"a-{old[:8]}", limit=1)).json()["data"]
        assert [i["turn_id"] for i in data["items"]] == [old]
        data = (await _get(app, path, world.h("owner"), message_id="nope")).json()["data"]
        assert data["items"] == []
        resp = await _get(app, path, world.h("stranger"), message_id=f"a-{old[:8]}")
        assert resp.status_code == 404
