"""Conversation event log ORM model."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy import JSON, Boolean, Column, DateTime, ForeignKey, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from fim_one.db.base import Base, UUIDPKMixin


class ConversationEvent(UUIDPKMixin, Base):
    """One entry of a conversation's append-only event log.

    Rows are only ever inserted. ``seq`` starts at 1 and rises by one per
    event within a conversation; the unique constraint is what keeps two
    writers from taking the same number (see
    ``fim_one.core.conversation_events.append_events``).
    """

    __tablename__ = "conversation_events"
    __table_args__ = (
        sa.UniqueConstraint("conversation_id", "seq", name="uq_conversation_events_conv_seq"),
        # A turn's events (its trace, and the counts of a list of turns).
        sa.Index("ix_conversation_events_turn_type", "turn_id", "type"),
        # The turns started in a period, newest first (the list of turns).
        sa.Index("ix_conversation_events_type_created", "type", "created_at"),
    )

    conversation_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    type: Mapped[str] = mapped_column(String(60), nullable=False)
    # The turn (one request to a chat endpoint) the event belongs to; NULL
    # for events written outside a turn's own stream.
    turn_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    payload: Any = Column(JSON, nullable=True)
    # The payload was cut to fit the size limit.
    truncated: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa.text("FALSE")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
