"""A turn cancelled while it writes its user message leaves no transaction open.

Its client goes away before the first frame, while the session that
stores the user message holds the database's write lock. The write is
not interrupted (an interrupted commit can leave its connection checked
out with the lock held): it finishes, its session is closed, the turn
stops and its record is closed, and the next write goes through.
"""

from __future__ import annotations

import asyncio
import contextlib

import pytest
from sqlalchemy import select, text

from fim_one.db import create_session
from fim_one.db.models import User

from .test_chat_turns import (  # noqa: F401
    _read_all,
    alice,
    finished,
    record,
    start,
    turn_events,
    usage,
)
from .usage.harness import Usage
from .usage.provider import Provider, provider  # noqa: F401

# ---------------------------------------------------------------------------
# A write cancelled half-way
# ---------------------------------------------------------------------------


class TestACancelledFirstWrite:
    @pytest.mark.parametrize("late", [False, True])
    @pytest.mark.parametrize("endpoint", ["react_endpoint", "dag_endpoint"])
    async def test_the_session_is_closed_and_the_turn_ends(
        self,
        endpoint: str,
        late: bool,
        usage: Usage,
        provider: Provider,  # noqa: F811
        alice: User,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from sqlalchemy.ext.asyncio import AsyncSession

        from fim_one.db.models import Message

        conversation = await usage.conversation(alice)
        in_commit = asyncio.Event()
        release = asyncio.Event()
        real_commit = AsyncSession.commit

        async def commit(self: AsyncSession) -> None:
            if any(isinstance(row, Message) and row.role == "user" for row in self.new):
                await self.flush()  # holds the database's write lock from here
                in_commit.set()
                await release.wait()  # the client goes away meanwhile
            await real_commit(self)

        monkeypatch.setattr(AsyncSession, "commit", commit)
        turn_id, body = await start(
            usage, alice, conversation.id, endpoint=endpoint, keep_running=False
        )
        reader = asyncio.create_task(_read_all(body))
        await asyncio.wait_for(in_commit.wait(), 30)
        # The client goes away before the first frame.
        reader.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await reader
        if late:
            # The write ends after the turn's own grace period is over.
            from fim_one.web.api import chat

            monkeypatch.setattr(chat, "_TURN_STOP_GRACE", 0.1)
            asyncio.get_running_loop().call_later(1.0, release.set)
        else:
            release.set()
        await asyncio.wait_for(release.wait(), 30)
        monkeypatch.setattr(AsyncSession, "commit", real_commit)

        await finished(turn_id)
        assert (await record(turn_id)).status == "interrupted"
        # The write finished: the user message is stored.
        async with create_session() as db:
            stored = (
                await db.execute(
                    select(Message.role).where(Message.conversation_id == conversation.id)
                )
            ).scalars().all()
        assert list(stored) == ["user"]
        # And it is in the turn's log, before the turn's end.
        kinds = [kind for kind, _ in await turn_events(conversation.id, turn_id)]
        assert "message.user" in kinds
        assert kinds[-1] == "turn.ended" and kinds.count("turn.ended") == 1

        async def write() -> None:
            async with create_session() as db:
                await db.execute(
                    text("INSERT INTO system_settings(key, value) VALUES ('probe', 'x')")
                )
                await db.commit()

        await asyncio.wait_for(write(), 5)
