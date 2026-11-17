"""Records of chat turns go 30 days after the turn ended; a running turn's stays."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select

from fim_one.db import create_session
from fim_one.db.models import ChatTurnRun, User

from .test_chat_turns import alice, usage  # noqa: F401
from .usage.harness import Usage

# ---------------------------------------------------------------------------
# Records that ended long ago
# ---------------------------------------------------------------------------


class TestRetention:
    async def test_records_of_turns_that_ended_30_days_ago_go(
        self, usage: Usage, alice: User
    ) -> None:
        from fim_one.core.audit.retention import AuditRetentionSweeper

        conversation = await usage.conversation(alice)
        now = datetime.now(UTC)
        rows = {
            "old": ("completed", now - timedelta(days=31)),
            "recent": ("cancelled", now - timedelta(days=29)),
            "running": ("running", None),
        }
        async with create_session() as db:
            for turn_id, (status, ended) in rows.items():
                db.add(
                    ChatTurnRun(
                        id=turn_id,
                        turn_id=turn_id,
                        conversation_id=conversation.id,
                        user_id=alice.id,
                        mode="react",
                        keep_running=False,
                        status=status,
                        worker_id="w",
                        started_at=now - timedelta(days=40),
                        ended_at=ended,
                    )
                )
            await db.commit()

        counts, failed, _ = await AuditRetentionSweeper()._remove_expired(now)

        assert failed == [] and counts["chat_turn_runs"] == 1
        async with create_session() as db:
            left = set((await db.execute(select(ChatTurnRun.turn_id))).scalars().all())
            assert left == {"recent", "running"}
            assert (
                await db.execute(select(func.count()).select_from(ChatTurnRun))
            ).scalar_one() == 2
