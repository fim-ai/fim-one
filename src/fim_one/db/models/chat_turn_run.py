"""The run record of one chat turn."""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy import Boolean, DateTime, ForeignKey, String, func
from sqlalchemy.orm import Mapped, mapped_column

from fim_one.db.base import Base, UUIDPKMixin


class ChatTurnRun(UUIDPKMixin, Base):
    """One turn of a conversation: who runs it, where, and how it ended.

    ``turn_id`` is the id the turn's events carry in ``conversation_events``.
    While the turn runs, the server process named in ``worker_id`` stamps
    ``heartbeat_at`` with the database's clock; a ``running`` row whose
    stamp is too old belongs to a process that is gone and is closed as
    ``interrupted`` by the sweep (``fim_one.web.services.chat_turns``).

    At most one running row of a conversation keeps running: the partial
    unique index refuses a second one, from any process. That such a turn
    is alone in its conversation is checked at admission
    (``fim_one.web.services.chat_turns.open_turn``).
    """

    __tablename__ = "chat_turn_runs"
    __table_args__ = (
        sa.Index("ix_chat_turn_runs_user_status", "user_id", "status"),
        sa.Index("ix_chat_turn_runs_conversation_status", "conversation_id", "status"),
        sa.Index(
            "uq_chat_turn_runs_one_kept_running",
            "conversation_id",
            unique=True,
            sqlite_where=sa.text("status = 'running' AND keep_running"),
            postgresql_where=sa.text("status = 'running' AND keep_running"),
        ),
    )

    turn_id: Mapped[str] = mapped_column(String(36), nullable=False, unique=True)
    conversation_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    # ``react`` or ``dag``: the endpoint that runs the turn (Auto mode has
    # routed it by then).
    mode: Mapped[str] = mapped_column(String(10), nullable=False)
    # Where the turn was asked for, when not the portal's chat: ``api``
    # (the published API) or ``mcp`` (the MCP endpoint).
    entry: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # The turn goes on when its client disconnects.
    keep_running: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa.text("FALSE")
    )
    # running / completed / failed / cancelled / interrupted
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    # The server process executing the turn.
    worker_id: Mapped[str] = mapped_column(String(80), nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Why a turn that did not complete ended (``process_lost``, ``turn_failed``...).
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
