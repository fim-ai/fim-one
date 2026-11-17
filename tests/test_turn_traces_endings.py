"""A turn's trace however the turn ends, with turns run in tasks of their own.

Every way a chat turn can end (finished after its client left, cut off with
its client, stopped, cut short by shutdown) leaves one ``turn.ended``, a
trace with that ending, and ledger rows that name the turn. The application
and model provider are those of ``tests/test_chat_turns.py``.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from fim_one.db import create_session
from fim_one.db.models import User
from fim_one.db.models.usage_ledger import UsageLedger
from fim_one.web.services import chat_turns, turn_traces

from .test_chat_turns import (  # noqa: F401
    alice,
    disconnect_mid_turn,
    finished,
    start,
    turn_events,
    until,
    usage,
)
from .usage.harness import Usage
from .usage.provider import Provider, provider  # noqa: F401


async def _trace(conversation_id: str, turn_id: str) -> dict[str, Any]:
    events = await turn_events(conversation_id, turn_id)
    assert [kind for kind, _ in events].count("turn.ended") == 1, events
    async with create_session() as db:
        trace = await turn_traces.load_turn_trace(db, conversation_id, turn_id, with_content=True)
    assert trace is not None
    return trace


async def _ledger_turns(conversation_id: str) -> set[str | None]:
    async with create_session() as db:
        rows = (
            await db.execute(select(UsageLedger).where(UsageLedger.source_id == conversation_id))
        ).scalars().all()
    return {row.turn_id for row in rows}


class TestEveryEnding:
    async def test_a_turn_that_keeps_running_after_its_client_left(
        self, usage: Usage, provider: Provider, alice: User  # noqa: F811
    ) -> None:
        conversation = await usage.conversation(alice)
        provider.delay = 0.2
        headers = await disconnect_mid_turn(
            usage.app,
            "/api/react",
            {"q": "say pong", "conversation_id": conversation.id, "token": usage.token(alice), "keep_running": True},
            b"event: phase",
        )
        turn_id = headers["x-turn-id"]
        await finished(turn_id)
        await usage.settle()
        trace = await _trace(conversation.id, turn_id)
        assert trace["outcome"] == "completed" and trace["closed_because"] is None
        assert trace["nodes"][-1]["kind"] == "answer"
        assert trace["usage"] is not None and trace["usage"]["total_tokens"] > 0
        assert await _ledger_turns(conversation.id) == {turn_id}

    async def test_a_turn_cut_off_with_its_client(
        self, usage: Usage, provider: Provider, alice: User  # noqa: F811
    ) -> None:
        conversation = await usage.conversation(alice)
        provider.delay = 0.2
        headers = await disconnect_mid_turn(
            usage.app,
            "/api/react",
            {"q": "say pong", "conversation_id": conversation.id, "token": usage.token(alice)},
            b"event: phase",
        )
        turn_id = headers["x-turn-id"]
        await finished(turn_id)
        await usage.settle()
        trace = await _trace(conversation.id, turn_id)
        assert trace["outcome"] == "interrupted"
        assert await _ledger_turns(conversation.id) <= {turn_id}

    async def test_a_stopped_turn(
        self, usage: Usage, provider: Provider, alice: User  # noqa: F811
    ) -> None:
        conversation = await usage.conversation(alice)
        provider.hang_at = 3
        turn_id, body = await start(usage, alice, conversation.id)
        await body.aclose()
        await until(provider.hung.is_set, "the model call that hangs")
        await usage.call("POST", "/api/chat/stop", by=alice, json={"conversation_id": conversation.id})
        await finished(turn_id)
        await usage.settle()
        trace = await _trace(conversation.id, turn_id)
        assert trace["outcome"] == "cancelled"
        model = next(n for n in trace["nodes"] if n["kind"] == "model")
        assert model["status"] in ("ok", "unfinished")
        assert await _ledger_turns(conversation.id) == {turn_id}

    async def test_a_turn_cut_short_by_shutdown(
        self, usage: Usage, provider: Provider, alice: User  # noqa: F811
    ) -> None:
        conversation = await usage.conversation(alice)
        provider.hang_at = 3
        turn_id, body = await start(usage, alice, conversation.id)
        await body.aclose()
        await until(provider.hung.is_set, "the model call that hangs")
        await chat_turns.stop_local_turns()
        await usage.settle()
        trace = await _trace(conversation.id, turn_id)
        assert (trace["outcome"], trace["closed_because"]) == ("interrupted", "server_stopped")
