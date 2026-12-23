"""A turn answered in one piece (a synchronous invoke, an MCP tool call) is
tied to its caller: it stops when the caller goes away, it stops at the
time limit of an invoke, and a caller has only so many of them at once.

The application runs as it is assembled for production (its HTTP
middleware included: behind it a handler that is not streaming cannot ask
the request whether its client left), on SQLite and (with
``FIM_TEST_PG_URL``) on PostgreSQL.
"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select

from fim_one.db import create_session
from fim_one.db.models import ApiKey, ChatTurnRun, Conversation, SystemSetting, User
from fim_one.db.models.sensitive_word import SensitiveWord
from fim_one.db.models.usage_ledger import UsageLedger
from fim_one.db.models.workflow import Workflow, WorkflowRun
from fim_one.web.exceptions import AppError
from fim_one.web.services import chat_turns, published_runs

from .held_request import HeldRequest
from .test_chat_turns import alice, until, usage  # noqa: F401
from .usage.harness import Usage
from .usage.provider import Provider, provider  # noqa: F401
from .usage.test_entry_matrix import _blueprint, _llm

# No request of these holds one connection while it asks for another (tests/pool_guard.py).
pytestmark = [pytest.mark.timeout(120), pytest.mark.usefixtures("nested_checkouts")]


async def _key(usage: Usage, user: User) -> dict[str, str]:  # noqa: F811
    raw = "fim_" + secrets.token_hex(24)
    await usage.add(
        ApiKey(
            id=str(uuid.uuid4()),
            user_id=user.id,
            name="published",
            key_prefix=raw[:8],
            key_hash=hashlib.sha256(raw.encode()).hexdigest(),
            scopes="agents:invoke",
            is_active=True,
        )
    )
    return {"Authorization": f"Bearer {raw}"}


async def _records(**where: Any) -> list[ChatTurnRun]:
    async with create_session() as db:
        rows = (await db.execute(select(ChatTurnRun))).scalars().all()
    return [r for r in rows if all(getattr(r, k) == v for k, v in where.items())]


async def _running() -> int:
    return len(await _records(status="running"))


async def _no_turn_is_registered() -> None:
    """The process has let go of every turn.

    A turn's record is closed a moment before its handle leaves the
    registry (the task that ran it is still returning): waited for, not
    asserted on the spot.
    """
    await until(lambda: not chat_turns._TURNS, "the turn to leave the registry", 10)
    assert chat_turns._TURNS == {}


async def _mcp_tool(usage: Usage, key: dict[str, str]) -> str:  # noqa: F811
    listed = await usage.call(
        "POST",
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers=key,
    )
    return str(listed.json()["result"]["tools"][0]["name"])


def _mcp_call(tool: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": tool, "arguments": {"input": "say pong"}},
    }


async def _left_behind(provider: Provider) -> tuple[int, int, int]:  # noqa: F811
    """Conversations, model calls and ledger rows so far."""
    async with create_session() as db:
        conversations = (
            await db.execute(select(func.count()).select_from(Conversation))
        ).scalar_one()
        metered = (await db.execute(select(func.count()).select_from(UsageLedger))).scalar_one()
    return int(conversations), provider.calls, int(metered)


async def _frozen(provider: Provider) -> None:  # noqa: F811
    """The turns that are running stop asking the model: what moves now is new."""
    provider.chunk_delay = 60.0
    await asyncio.sleep(1.0)


def _slow(provider: Provider) -> None:  # noqa: F811
    """Every model call takes many seconds: a turn is still running when looked at."""
    provider.pieces = 40
    provider.chunk_delay = 0.5


class TestTheCallerGoesAway:
    async def test_a_synchronous_invoke_stops(
        self, usage: Usage, provider: Provider, alice: User  # noqa: F811
    ) -> None:
        agent = await usage.agent(alice)
        key = await _key(usage, alice)
        _slow(provider)
        request = HeldRequest(
            usage.app, "POST", f"/api/v1/agents/{agent.id}/invoke", {"input": "say pong"}, key
        )
        await until(_running, "the turn to be running")
        await until(lambda: len(provider.streamed) > 2, "the model to be answering")
        assert request.status is None

        request.leave.set()

        await until(
            lambda: _records(status="interrupted", entry="api"), "the turn to be stopped", 10
        )
        await _no_turn_is_registered()
        calls, chunks = provider.calls, len(provider.streamed)
        await asyncio.sleep(1.5)
        # Nothing of the turn goes on: no further model call, no further output.
        assert (provider.calls, len(provider.streamed)) == (calls, chunks)
        await request.end()
        [record] = await _records()
        assert (record.status, record.error_code) == ("interrupted", None)

    async def test_an_mcp_tool_call_stops(
        self, usage: Usage, provider: Provider, alice: User  # noqa: F811
    ) -> None:
        await usage.agent(alice, mcp_enabled=True)
        key = await _key(usage, alice)
        tool = await _mcp_tool(usage, key)
        _slow(provider)
        request = HeldRequest(usage.app, "POST", "/api/mcp", _mcp_call(tool), key)
        await until(_running, "the turn to be running")
        await until(lambda: len(provider.streamed) > 2, "the model to be answering")

        request.leave.set()

        await until(
            lambda: _records(status="interrupted", entry="mcp"), "the turn to be stopped", 10
        )
        await _no_turn_is_registered()
        calls = provider.calls
        await asyncio.sleep(1.5)
        assert provider.calls == calls
        await request.end()

    async def test_a_caller_that_stays_gets_the_answer(
        self, usage: Usage, provider: Provider, alice: User  # noqa: F811
    ) -> None:
        agent = await usage.agent(alice)
        key = await _key(usage, alice)
        request = HeldRequest(
            usage.app, "POST", f"/api/v1/agents/{agent.id}/invoke", {"input": "say pong"}, key
        )
        await until(lambda: request.task.done() or request.status is not None, "the answer")
        await request.end()
        assert request.status == 200
        assert request.json()["status"] == "completed"
        assert "pong" in request.json()["answer"]


    async def test_a_receive_channel_that_fails_does_not_stop_the_turn(
        self,
        usage: Usage,  # noqa: F811
        provider: Provider,  # noqa: F811
        alice: User,  # noqa: F811
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        agent = await usage.agent(alice)
        key = await _key(usage, alice)
        provider.pieces = 8
        provider.chunk_delay = 0.1
        request = HeldRequest(
            usage.app, "POST", f"/api/v1/agents/{agent.id}/invoke", {"input": "say pong"}, key
        )
        request.fail = RuntimeError("Unexpected message received: http.request")
        with caplog.at_level("WARNING", logger="fim_one.web.services.published_runs"):
            await until(lambda: request.status is not None, "the answer")
            await request.end()
        assert request.status == 200
        assert request.json()["status"] == "completed"
        told = [r.getMessage() for r in caplog.records if "still there" in r.getMessage()]
        assert len(told) == 1 and "RuntimeError" in told[0]
        [record] = await _records()
        assert record.status == "completed"


class TestTheLimitOfCallsAtOnce:
    async def test_one_call_too_many_is_refused_on_every_entry(
        self,
        usage: Usage,  # noqa: F811
        provider: Provider,  # noqa: F811
        alice: User,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(chat_turns, "MAX_INVOKES_PER_USER", 2)
        agent = await usage.agent(alice, mcp_enabled=True)
        key = await _key(usage, alice)
        tool = await _mcp_tool(usage, key)
        bob = await usage.user("bob")
        bobs = await usage.agent(bob)
        bob_key = await _key(usage, bob)
        _slow(provider)
        invoke = f"/api/v1/agents/{agent.id}/invoke"
        held = [
            HeldRequest(usage.app, "POST", invoke, {"input": "say pong"}, key),
            HeldRequest(usage.app, "POST", "/api/mcp", _mcp_call(tool), key),
        ]
        try:
            await until(lambda: _records(status="running", entry="api"), "the invoke to run")
            await until(lambda: _records(status="running", entry="mcp"), "the tool call to run")

            refused = await usage.call(
                "POST", invoke, json={"input": "say pong"}, headers=key, expect=429
            )
            assert refused.json()["error_code"] == "too_many_concurrent_invokes"
            assert refused.json()["error_args"] == {"limit": 2}
            assert refused.headers["retry-after"] == "5"
            streamed = await usage.call(
                "POST", f"{invoke}/stream", json={"input": "say pong"}, headers=key, expect=429
            )
            assert streamed.json()["error_code"] == "too_many_concurrent_invokes"
            tool_call = await usage.call("POST", "/api/mcp", json=_mcp_call(tool), headers=key)
            result = tool_call.json()["result"]
            assert result["isError"] is True
            assert "too_many_concurrent_invokes" in result["content"][0]["text"]
            # A refused call left no record and no conversation running.
            assert await _running() == 2

            # Someone else's calls are their own; a submitted turn has its own limit.
            other = HeldRequest(
                usage.app,
                "POST",
                f"/api/v1/agents/{bobs.id}/invoke",
                {"input": "say pong"},
                bob_key,
            )
            held.append(other)
            await until(
                lambda: _records(status="running", user_id=bob.id), "the other user's call"
            )
            submitted = await usage.call(
                "POST", f"{invoke}/async", json={"input": "say pong"}, headers=key, expect=202
            )
            assert submitted.json()["status"] == "running"
        finally:
            for request in held:
                request.leave.set()
            await chat_turns.stop_local_turns(timeout=10)
            for request in held:
                await request.end()

        # The calls ended: the next one is admitted.
        provider.chunk_delay = 0.0
        again = await usage.call("POST", invoke, json={"input": "say pong"}, headers=key)
        assert again.json()["status"] == "completed"

    async def test_a_refused_call_leaves_nothing_behind(
        self,
        usage: Usage,  # noqa: F811
        provider: Provider,  # noqa: F811
        alice: User,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """No conversation, no model call, nothing metered: a caller that
        sends again and again while refused costs nothing."""
        monkeypatch.setattr(chat_turns, "MAX_INVOKES_PER_USER", 1)
        agent = await usage.agent(alice, mcp_enabled=True)
        key = await _key(usage, alice)
        tool = await _mcp_tool(usage, key)
        _slow(provider)
        invoke = f"/api/v1/agents/{agent.id}/invoke"
        held = HeldRequest(usage.app, "POST", invoke, {"input": "say pong"}, key)
        try:
            await until(lambda: _records(status="running", entry="api"), "the invoke to run")
            await _frozen(provider)
            before = await _left_behind(provider)
            assert before[0] == 1

            for _ in range(3):
                refused = await usage.call(
                    "POST", invoke, json={"input": "again"}, headers=key, expect=429
                )
                assert refused.json()["error_code"] == "too_many_concurrent_invokes"
                assert refused.json()["error_args"] == {"limit": 1}
                assert refused.headers["retry-after"] == "5"
            await usage.call(
                "POST", f"{invoke}/stream", json={"input": "again"}, headers=key, expect=429
            )
            tool_call = await usage.call("POST", "/api/mcp", json=_mcp_call(tool), headers=key)
            result = tool_call.json()["result"]
            assert result["isError"] is True
            assert "too_many_concurrent_invokes" in result["content"][0]["text"]

            assert await _left_behind(provider) == before
            assert len(await _records()) == 1
        finally:
            held.leave.set()
            await chat_turns.stop_local_turns(timeout=10)
            await held.end()

    async def test_a_call_the_admission_refuses_after_all_keeps_no_conversation(
        self,
        usage: Usage,  # noqa: F811
        provider: Provider,  # noqa: F811
        alice: User,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Two calls passed the early look together: the admission, under its
        lock, refuses one, and the conversation made for it is removed."""
        monkeypatch.setattr(chat_turns, "MAX_INVOKES_PER_USER", 1)
        agent = await usage.agent(alice, mcp_enabled=True)
        key = await _key(usage, alice)
        tool = await _mcp_tool(usage, key)
        _slow(provider)
        invoke = f"/api/v1/agents/{agent.id}/invoke"
        held = HeldRequest(usage.app, "POST", invoke, {"input": "say pong"}, key)
        try:
            await until(lambda: _records(status="running", entry="api"), "the invoke to run")
            await _frozen(provider)
            conversations = (await _left_behind(provider))[0]

            async def _passes(**_kwargs: Any) -> None:
                return None

            monkeypatch.setattr(published_runs, "_refuse_early", _passes)
            refused = await usage.call(
                "POST", invoke, json={"input": "again"}, headers=key, expect=429
            )
            assert refused.json()["error_code"] == "too_many_concurrent_invokes"
            await usage.call(
                "POST", f"{invoke}/stream", json={"input": "again"}, headers=key, expect=429
            )
            tool_call = await usage.call("POST", "/api/mcp", json=_mcp_call(tool), headers=key)
            assert tool_call.json()["result"]["isError"] is True

            assert (await _left_behind(provider))[0] == conversations
            assert len(await _records()) == 1
        finally:
            held.leave.set()
            await chat_turns.stop_local_turns(timeout=10)
            await held.end()

    async def test_one_background_turn_too_many_leaves_nothing_behind(
        self,
        usage: Usage,  # noqa: F811
        provider: Provider,  # noqa: F811
        alice: User,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(chat_turns, "MAX_KEEP_RUNNING_PER_USER", 1)
        agent = await usage.agent(alice)
        key = await _key(usage, alice)
        _slow(provider)
        submit = f"/api/v1/agents/{agent.id}/invoke/async"
        try:
            await usage.call("POST", submit, json={"input": "say pong"}, headers=key, expect=202)
            await until(lambda: len(provider.streamed) > 1, "the model to be answering")
            await _frozen(provider)
            before = await _left_behind(provider)

            refused = await usage.call(
                "POST", submit, json={"input": "again"}, headers=key, expect=429
            )
            assert refused.json()["error_code"] == "too_many_background_turns"
            assert await _left_behind(provider) == before
        finally:
            await chat_turns.stop_local_turns(timeout=10)

    async def test_a_call_into_a_busy_conversation_asks_no_model(
        self,
        usage: Usage,  # noqa: F811
        provider: Provider,  # noqa: F811
        alice: User,  # noqa: F811
    ) -> None:
        """409 ``turn_already_running`` is answered before the turn's first model call."""
        agent = await usage.agent(alice)
        key = await _key(usage, alice)
        _slow(provider)
        invoke = f"/api/v1/agents/{agent.id}/invoke"
        try:
            submitted = await usage.call(
                "POST", f"{invoke}/async", json={"input": "say pong"}, headers=key, expect=202
            )
            conversation_id = submitted.json()["conversation_id"]
            await until(lambda: len(provider.streamed) > 1, "the model to be answering")
            await _frozen(provider)
            before = await _left_behind(provider)

            for path in ("", "/stream"):
                refused = await usage.call(
                    "POST",
                    invoke + path,
                    json={"input": "again", "conversation_id": conversation_id},
                    headers=key,
                    expect=409,
                )
                assert refused.json()["error_code"] == "turn_already_running"
            assert await _left_behind(provider) == before
        finally:
            await chat_turns.stop_local_turns(timeout=10)

    async def test_records_of_a_process_that_is_gone_do_not_count(
        self,
        usage: Usage,  # noqa: F811
        provider: Provider,  # noqa: F811
        alice: User,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(chat_turns, "MAX_INVOKES_PER_USER", 1)
        agent = await usage.agent(alice)
        key = await _key(usage, alice)
        conversation = await usage.conversation(alice, agent=agent)
        long_ago = datetime.now(UTC) - timedelta(seconds=chat_turns.STALE_SECONDS + 600)
        lost = str(uuid.uuid4())
        await usage.add(
            ChatTurnRun(
                id=lost,
                turn_id=lost,
                conversation_id=conversation.id,
                user_id=alice.id,
                mode="react",
                entry="api",
                keep_running=False,
                status="running",
                worker_id="a-process-that-died",
                started_at=long_ago,
                heartbeat_at=long_ago,
            )
        )
        answered = await usage.call(
            "POST",
            f"/api/v1/agents/{agent.id}/invoke",
            json={"input": "say pong"},
            headers=key,
        )
        assert answered.json()["status"] == "completed"


class TestTheTimeLimit:
    async def test_a_synchronous_invoke_is_stopped_at_it(
        self,
        usage: Usage,  # noqa: F811
        provider: Provider,  # noqa: F811
        alice: User,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(chat_turns, "MAX_INVOKE_SECONDS", 1.5)
        agent = await usage.agent(alice)
        key = await _key(usage, alice)
        _slow(provider)
        answered = await asyncio.wait_for(
            usage.call(
                "POST",
                f"/api/v1/agents/{agent.id}/invoke",
                json={"input": "say pong"},
                headers=key,
            ),
            30,
        )
        body = answered.json()
        assert (body["status"], body["error_code"], body["answer"]) == (
            "interrupted",
            "time_limit",
            None,
        )
        [record] = await _records()
        assert (record.status, record.error_code) == ("interrupted", "time_limit")
        await _no_turn_is_registered()

    async def test_an_mcp_tool_call_is_stopped_at_it(
        self,
        usage: Usage,  # noqa: F811
        provider: Provider,  # noqa: F811
        alice: User,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await usage.agent(alice, mcp_enabled=True)
        key = await _key(usage, alice)
        tool = await _mcp_tool(usage, key)
        monkeypatch.setattr(chat_turns, "MAX_INVOKE_SECONDS", 1.5)
        _slow(provider)
        answered = await asyncio.wait_for(
            usage.call("POST", "/api/mcp", json=_mcp_call(tool), headers=key), 30
        )
        result = answered.json()["result"]
        assert result["isError"] is True
        assert "interrupted, time_limit" in result["content"][0]["text"]
        [record] = await _records()
        assert (record.status, record.error_code) == ("interrupted", "time_limit")


# ---------------------------------------------------------------------------
# Workflow runs answered in one piece
# ---------------------------------------------------------------------------

THREE_STEPS = _blueprint(_llm("llm_1"), _llm("llm_2"), _llm("llm_3"))


@pytest.fixture
async def service(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Any:
    """The run service with its limits out of the way."""
    from fim_one.core.workflow import run_service as rs
    from fim_one.core.workflow.rate_limiter import WorkflowRateLimiter

    svc = rs.WorkflowRunService(
        rate_limiter=WorkflowRateLimiter(max_runs_per_minute=100_000, max_concurrent_runs=1000)
    )
    monkeypatch.setattr(rs, "_default_service", svc)
    monkeypatch.setattr("fim_one.core.assembly.sandbox._BASE", tmp_path / "run-sandboxes")
    yield svc
    for _ in range(200):
        if not svc.active_run_ids():
            break
        await asyncio.sleep(0.02)


async def _workflow(usage: Usage, owner: User) -> Workflow:  # noqa: F811
    row = Workflow(
        id=str(uuid.uuid4()),
        user_id=owner.id,
        name="Three steps",
        blueprint=THREE_STEPS,
        status="active",
        is_active=True,
        mcp_enabled=True,
    )
    await usage.add(row, SystemSetting(key="feature.workflows", value="true"))
    return row


async def _runs() -> list[WorkflowRun]:
    async with create_session() as db:
        return list((await db.execute(select(WorkflowRun))).scalars().all())


async def _ended_runs() -> list[WorkflowRun]:
    return [r for r in await _runs() if r.status not in ("pending", "running")]


def _steps_run(run: WorkflowRun) -> set[str]:
    results = run.node_results if isinstance(run.node_results, dict) else {}
    return {
        node
        for node, result in results.items()
        if node.startswith("llm_") and isinstance(result, dict) and result.get("status") == "completed"
    }


class TestAWorkflowRunWhoseCallerGoesAway:
    async def _leave_during_the_first_step(
        self,
        usage: Usage,  # noqa: F811
        provider: Provider,  # noqa: F811
        service: Any,
        request: HeldRequest,
        before: int,
    ) -> WorkflowRun:
        await until(lambda: provider.calls > before, "the first step to ask the model")
        assert request.status is None
        calls = provider.calls

        request.leave.set()

        await until(_ended_runs, "the run to end", 15)
        await request.end()
        assert service.active_run_ids() == []
        await asyncio.sleep(4.0)
        # No further step: no model call after the one that was under way.
        assert provider.calls == calls
        [run] = await _runs()
        assert run.status == "cancelled"
        # The step that was under way ran to its end; the later ones never started.
        assert _steps_run(run) == {"llm_1"}
        return run

    async def test_a_synchronous_invoke_is_cancelled(
        self,
        usage: Usage,  # noqa: F811
        provider: Provider,  # noqa: F811
        alice: User,  # noqa: F811
        service: Any,
    ) -> None:
        wf = await _workflow(usage, alice)
        key = await _key(usage, alice)
        # Every model call takes a while: the first step is under way when
        # the caller leaves.
        provider.delay = 3.0
        before = provider.calls
        request = HeldRequest(
            usage.app, "POST", f"/api/v1/workflows/{wf.id}/invoke", {"inputs": {}}, key
        )
        await self._leave_during_the_first_step(usage, provider, service, request, before)

    async def test_an_mcp_tool_call_is_cancelled(
        self,
        usage: Usage,  # noqa: F811
        provider: Provider,  # noqa: F811
        alice: User,  # noqa: F811
        service: Any,
    ) -> None:
        await _workflow(usage, alice)
        key = await _key(usage, alice)
        tool = await _mcp_tool(usage, key)
        provider.delay = 3.0
        before = provider.calls
        message = _mcp_call(tool)
        message["params"]["arguments"] = {}
        request = HeldRequest(usage.app, "POST", "/api/mcp", message, key)
        await self._leave_during_the_first_step(usage, provider, service, request, before)

    async def test_a_caller_that_stays_gets_the_outputs(
        self,
        usage: Usage,  # noqa: F811
        provider: Provider,  # noqa: F811
        alice: User,  # noqa: F811
        service: Any,
    ) -> None:
        wf = await _workflow(usage, alice)
        key = await _key(usage, alice)
        tool = await _mcp_tool(usage, key)
        request = HeldRequest(
            usage.app, "POST", f"/api/v1/workflows/{wf.id}/invoke", {"inputs": {}}, key
        )
        await until(lambda: request.status is not None, "the answer")
        await request.end()
        assert request.status == 200
        assert request.json()["status"] == "completed", request.json()
        message = _mcp_call(tool)
        message["params"]["arguments"] = {}
        called = HeldRequest(usage.app, "POST", "/api/mcp", message, key)
        await until(lambda: called.status is not None, "the tool result")
        await called.end()
        assert called.json()["result"]["isError"] is False
        assert {r.status for r in await _runs()} == {"completed"}
        assert all(_steps_run(r) == {"llm_1", "llm_2", "llm_3"} for r in await _runs())

    async def test_a_submitted_run_goes_on_without_its_caller(
        self,
        usage: Usage,  # noqa: F811
        provider: Provider,  # noqa: F811
        alice: User,  # noqa: F811
        service: Any,
    ) -> None:
        wf = await _workflow(usage, alice)
        key = await _key(usage, alice)
        submitted = await usage.call(
            "POST",
            f"/api/v1/workflows/{wf.id}/invoke/async",
            json={"inputs": {}},
            headers=key,
            expect=202,
        )
        assert submitted.json()["status"] == "running"
        await until(_ended_runs, "the run to end")
        [run] = await _runs()
        assert run.status == "completed"


# ---------------------------------------------------------------------------
# A refused call leaves nothing behind
# ---------------------------------------------------------------------------


class TestACallRefusedForABlockedWord:
    @pytest.mark.parametrize("mode", ["react", "dag", "auto"])
    async def test_it_leaves_no_conversation(
        self,
        usage: Usage,  # noqa: F811
        provider: Provider,  # noqa: F811
        alice: User,  # noqa: F811
        mode: str,
    ) -> None:
        agent = await usage.agent(alice, execution_mode=mode, mcp_enabled=True)
        key = await _key(usage, alice)
        tool = await _mcp_tool(usage, key)
        await usage.add(SensitiveWord(word="forbiddenword", is_active=True))
        calls = provider.calls

        refused = await usage.call(
            "POST",
            f"/api/v1/agents/{agent.id}/invoke",
            json={"input": "tell me about ForbiddenWord"},
            headers=key,
            expect=400,
        )
        assert refused.json()["error_code"] == "sensitive_word_blocked"
        for path in ("stream", "async"):
            again = await usage.call(
                "POST",
                f"/api/v1/agents/{agent.id}/invoke/{path}",
                json={"input": "forbiddenword"},
                headers=key,
                expect=400,
            )
            assert again.json()["error_code"] == "sensitive_word_blocked"
        message = _mcp_call(tool)
        message["params"]["arguments"] = {"input": "x forbiddenword y"}
        called = await usage.call("POST", "/api/mcp", json=message, headers=key)
        result = called.json()["result"]
        assert result["isError"] is True
        assert "sensitive_word_blocked" in result["content"][0]["text"]

        async with create_session() as db:
            left = (await db.execute(select(Conversation.title))).scalars().all()
        assert left == []
        assert await _records() == []
        assert provider.calls == calls


class TestACallThatFailsBeforeItsTurnStarts:
    """Between its admission and its turn starting, a call holds a place
    among the caller's turns at once. Whatever stops it there gives the
    place back at once and leaves no conversation."""

    async def _nothing_is_left(self, provider: Provider, calls: int) -> None:  # noqa: F811
        assert chat_turns._RESERVED == {}
        async with create_session() as db:
            assert (await db.execute(select(Conversation.id))).scalars().all() == []
        assert await _records() == []
        assert provider.calls == calls

    async def test_the_conversation_cannot_be_made(
        self,
        usage: Usage,  # noqa: F811
        provider: Provider,  # noqa: F811
        alice: User,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        agent = await usage.agent(alice, mcp_enabled=True)
        key = await _key(usage, alice)
        tool = await _mcp_tool(usage, key)
        calls = provider.calls

        async def _fails(*_args: Any, **_kwargs: Any) -> str:
            assert chat_turns._RESERVED != {}, "the place is held while the call is prepared"
            raise AppError("invoke_unavailable", status_code=503)

        monkeypatch.setattr(published_runs, "_new_conversation", _fails)
        for path in ("", "/stream", "/async"):
            await usage.call(
                "POST",
                f"/api/v1/agents/{agent.id}/invoke{path}",
                json={"input": "say pong"},
                headers=key,
                expect=503,
            )
            assert chat_turns._RESERVED == {}
        called = await usage.call("POST", "/api/mcp", json=_mcp_call(tool), headers=key)
        assert called.json()["result"]["isError"] is True
        await self._nothing_is_left(provider, calls)

    async def test_the_turn_fails_before_it_is_admitted(
        self,
        usage: Usage,  # noqa: F811
        provider: Provider,  # noqa: F811
        alice: User,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The conversation exists by then: it is removed, the place given back."""
        from fim_one.web.api import chat

        key = await _key(usage, alice)
        calls = provider.calls

        async def _fails(*_args: Any, **_kwargs: Any) -> Any:
            assert chat_turns._RESERVED != {}
            raise AppError("agent_config_error", status_code=500)

        for mode, starter in (("react", "_react_turn"), ("dag", "_dag_turn"), ("auto", "_auto_turn")):
            agent = await usage.agent(alice, execution_mode=mode)
            monkeypatch.setattr(chat, starter, _fails)
            await usage.call(
                "POST",
                f"/api/v1/agents/{agent.id}/invoke",
                json={"input": "say pong"},
                headers=key,
                expect=500,
            )
            assert chat_turns._RESERVED == {}
        await self._nothing_is_left(provider, calls)

    async def test_a_call_refused_early_gives_its_place_back(
        self,
        usage: Usage,  # noqa: F811
        provider: Provider,  # noqa: F811
        alice: User,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(chat_turns, "MAX_INVOKES_PER_USER", 0)
        agent = await usage.agent(alice)
        key = await _key(usage, alice)
        calls = provider.calls
        refused = await usage.call(
            "POST",
            f"/api/v1/agents/{agent.id}/invoke",
            json={"input": "say pong"},
            headers=key,
            expect=429,
        )
        assert refused.json()["error_code"] == "too_many_concurrent_invokes"
        await self._nothing_is_left(provider, calls)

    async def test_a_token_whose_creator_is_switched_off(
        self,
        usage: Usage,  # noqa: F811
        provider: Provider,  # noqa: F811
        alice: User,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """403 ``org_token_creator_inactive`` comes from the quota check of the
        admission: before a conversation is made, and the place is given back."""
        from fim_one.web.api import chat

        agent = await usage.agent(alice, mcp_enabled=True)
        key = await _key(usage, alice)
        tool = await _mcp_tool(usage, key)
        calls = provider.calls

        async def _creator_off(*_args: Any, **_kwargs: Any) -> Any:
            raise AppError("org_token_creator_inactive", status_code=403)

        monkeypatch.setattr(chat, "check_quota", _creator_off)
        for path in ("", "/stream", "/async"):
            refused = await usage.call(
                "POST",
                f"/api/v1/agents/{agent.id}/invoke{path}",
                json={"input": "say pong"},
                headers=key,
                expect=403,
            )
            assert refused.json()["error_code"] == "org_token_creator_inactive"
        called = await usage.call("POST", "/api/mcp", json=_mcp_call(tool), headers=key)
        result = called.json()["result"]
        assert result["isError"] is True
        assert "org_token_creator_inactive" in result["content"][0]["text"]
        await self._nothing_is_left(provider, calls)
