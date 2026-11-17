"""Turn traces: the chat turn on a ledger row, and the indexes the traces read by

- ``usage_ledger.turn_id``: the chat turn (``conversation_events.turn_id``)
  a row's usage was consumed in, so a turn's trace shows its tokens. Empty
  on rows written before, and on every source that is not a chat turn.
- ``usage_ledger (turn_id)``: the rows of the turns on one page of a list.
- ``conversation_events (turn_id, type)``: one turn's events, and the
  counts per turn on one page of a list.
- ``conversation_events (type, created_at)``: the turns started in a
  period, newest first.

Safe to run again. Downgrade drops the indexes and the column.

Revision ID: t04m7a1b2c3d
Revises: d3q6b2c3d4e5
Create Date: 2026-11-17
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from fim_one.migrations.helpers import index_exists, table_exists, table_has_column

revision: str = "t04m7a1b2c3d"
down_revision: str | None = "d3q6b2c3d4e5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LEDGER = "usage_ledger"
_INDEXES = (
    (_LEDGER, "ix_usage_ledger_turn", ["turn_id"]),
    ("conversation_events", "ix_conversation_events_turn_type", ["turn_id", "type"]),
    ("conversation_events", "ix_conversation_events_type_created", ["type", "created_at"]),
)


def upgrade() -> None:
    bind = op.get_bind()
    if table_exists(bind, _LEDGER) and not table_has_column(bind, _LEDGER, "turn_id"):
        op.add_column(_LEDGER, sa.Column("turn_id", sa.String(36), nullable=True))
    for table, name, columns in _INDEXES:
        if table_exists(bind, table) and not index_exists(bind, table, name):
            op.create_index(name, table, columns)


def downgrade() -> None:
    bind = op.get_bind()
    for table, name, _ in _INDEXES:
        if table_exists(bind, table) and index_exists(bind, table, name):
            op.drop_index(name, table_name=table)
    if table_exists(bind, _LEDGER) and table_has_column(bind, _LEDGER, "turn_id"):
        with op.batch_alter_table(_LEDGER) as batch:
            batch.drop_column("turn_id")
