"""A turn cancelled while it writes its user message leaves no transaction open.

Its client goes away before the first frame, while the session that
stores the user message holds the database's write lock: the session is
closed, the turn's record is closed, and the next write goes through.
"""

from __future__ import annotations

import asyncio
import contextlib

import pytest
from sqlalchemy import text

from fim_one.db import create_session
from fim_one.db.models import User

from .test_chat_turns import _read_all, alice, finished, record, start, usage  # noqa: F401
from .usage.harness import Usage
from .usage.provider import Provider, provider  # noqa: F401

# ---------------------------------------------------------------------------
# A write cancelled half-way
# ---------------------------------------------------------------------------


class TestACancelledFirstWrite:
    @pytest.mark.parametrize("endpoint", ["react_endpoint", "dag_endpoint"])
    async def test_the_session_is_closed_and_the_turn_ends(
        self,
        endpoint: str,
        usage: Usage,
        provider: Provider,  # noqa: F811
        alice: User,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from sqlalchemy.ext.asyncio import AsyncSession

        from fim_one.db.models import Message

        conversation = await usage.conversation(alice)
        in_commit = asyncio.Event()
        real_commit = AsyncSession.commit

        async def commit(self: AsyncSession) -> None:
            if any(isinstance(row, Message) and row.role == "user" for row in self.new):
                await self.flush()  # holds the database's write lock from here
                in_commit.set()
                await asyncio.Event().wait()  # cancelled here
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
        monkeypatch.setattr(AsyncSession, "commit", real_commit)

        await finished(turn_id)
        assert (await record(turn_id)).status == "interrupted"

        async def write() -> None:
            async with create_session() as db:
                await db.execute(
                    text("INSERT INTO system_settings(key, value) VALUES ('probe', 'x')")
                )
                await db.commit()

        await asyncio.wait_for(write(), 5)
