"""Conversation event log

``conversation_events`` holds, per conversation, an append-only list of
what happened in it: messages, tool calls, confirmations, compaction,
errors and how each turn ended. ``seq`` counts from 1 within a
conversation; the unique constraint on ``(conversation_id, seq)`` is
what the writer relies on to hand out each number once, and it is the
index reads use.

Rows go with their conversation (``ON DELETE CASCADE``).

Safe to run again. Downgrade drops the table.

Revision ID: d3r0e1v2n3t4
Revises: t04m2e1b2c3d
Create Date: 2026-11-17
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from fim_one.migrations.helpers import table_exists

revision: str = "d3r0e1v2n3t4"
down_revision: str | None = "t04m2e1b2c3d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "conversation_events"


def upgrade() -> None:
    bind = op.get_bind()
    if table_exists(bind, _TABLE):
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "conversation_id",
            sa.String(36),
            sa.ForeignKey("conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("type", sa.String(60), nullable=False),
        sa.Column("turn_id", sa.String(36), nullable=True),
        sa.Column("payload", sa.JSON(), nullable=True),
        sa.Column("truncated", sa.Boolean(), nullable=False, server_default=sa.text("FALSE")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
        ),
        sa.UniqueConstraint("conversation_id", "seq", name="uq_conversation_events_conv_seq"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    if table_exists(bind, _TABLE):
        op.drop_table(_TABLE)
