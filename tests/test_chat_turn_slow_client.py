"""A client that reads a turn that keeps running too slowly loses its stream, not the turn."""

from __future__ import annotations

import pytest

from fim_one.db.models import User
from fim_one.web.api import chat
from fim_one.web.services import chat_turns

from .test_chat_turns import alice, finished, record, start, usage  # noqa: F401
from .usage.harness import Usage, events
from .usage.provider import Provider, provider  # noqa: F401

# ---------------------------------------------------------------------------
# A client that reads too slowly
# ---------------------------------------------------------------------------


class TestASlowClient:
    async def test_the_stream_of_a_turn_that_keeps_running_ends_and_the_turn_goes_on(
        self,
        usage: Usage,
        provider: Provider,
        alice: User,
        monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    ) -> None:
        monkeypatch.setattr(chat, "_OUTBOX_FRAMES", 5)
        provider.pieces = 40
        conversation = await usage.conversation(alice)
        turn_id, body = await start(usage, alice, conversation.id)
        handle = chat_turns.local_turn(turn_id)
        assert handle is not None
        # Nobody reads until the turn is over.
        await finished(turn_id)

        sent = events("".join([str(chunk) async for chunk in body]))

        assert not handle.watched
        assert len(sent) <= 5 and "end" not in [name for name, _ in sent]
        assert (await record(turn_id)).status == "completed"
        assert handle.events is None  # the frames are let go with the turn
        followed = events(
            (
                await usage.call(
                    "POST",
                    "/api/chat/resume",
                    by=alice,
                    json={"conversation_id": conversation.id, "turn_id": turn_id},
                )
            ).text
        )
        assert "done" in [name for name, _ in followed]
