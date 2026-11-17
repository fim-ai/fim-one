"""Chat turn runs

``chat_turn_runs`` holds one row per turn of a conversation: the turn's id
(the one its events carry in ``conversation_events``), who runs it, the
server process executing it and that process's heartbeat, and how the
turn ended. The partial unique index on ``conversation_id`` where
``status = 'running' AND keep_running`` keeps a conversation to one turn
that runs without its client, across server processes.

Rows go with their conversation and their user (``ON DELETE CASCADE``).

Safe to run again. Downgrade drops the table.

Revision ID: d3s1c2t3r4n5
Revises: t08e1a2b3c4d
Create Date: 2026-11-17
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from fim_one.migrations.helpers import index_exists, table_exists

revision: str = "d3s1c2t3r4n5"
down_revision: str | None = "t08e1a2b3c4d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "chat_turn_runs"
_RUNNING = "uq_chat_turn_runs_one_kept_running"
_BY_USER = "ix_chat_turn_runs_user_status"
_BY_CONVERSATION = "ix_chat_turn_runs_conversation_status"


def upgrade() -> None:
    bind = op.get_bind()
    if not table_exists(bind, _TABLE):
        op.create_table(
            _TABLE,
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("turn_id", sa.String(36), nullable=False, unique=True),
            sa.Column(
                "conversation_id",
                sa.String(36),
                sa.ForeignKey("conversations.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "user_id",
                sa.String(36),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("mode", sa.String(10), nullable=False),
            sa.Column(
                "keep_running", sa.Boolean(), nullable=False, server_default=sa.text("FALSE")
            ),
            sa.Column("status", sa.String(20), nullable=False),
            sa.Column("worker_id", sa.String(80), nullable=False),
            sa.Column(
                "started_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("(CURRENT_TIMESTAMP)"),
            ),
            sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("error_code", sa.String(64), nullable=True),
        )
    if not index_exists(bind, _TABLE, _BY_USER):
        op.create_index(_BY_USER, _TABLE, ["user_id", "status"])
    if not index_exists(bind, _TABLE, _BY_CONVERSATION):
        op.create_index(_BY_CONVERSATION, _TABLE, ["conversation_id", "status"])
    if not index_exists(bind, _TABLE, _RUNNING):
        op.create_index(
            _RUNNING,
            _TABLE,
            ["conversation_id"],
            unique=True,
            sqlite_where=sa.text("status = 'running' AND keep_running"),
            postgresql_where=sa.text("status = 'running' AND keep_running"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    if table_exists(bind, _TABLE):
        op.drop_table(_TABLE)
