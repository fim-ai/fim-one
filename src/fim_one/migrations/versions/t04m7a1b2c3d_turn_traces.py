"""Turn traces: the chat turn on a ledger row, and the indexes the traces read by

- ``conversation_events (turn_id, type)``: one turn's events, and the
  counts per turn on one page of a list.
- ``conversation_events (type, created_at)``: the turns started in a
  period, newest first.
- ``usage_ledger.turn_id``: the chat turn (``conversation_events.turn_id``)
  a row's usage was consumed in, so a turn's trace shows its tokens. Empty
  on rows written before, and on every source that is not a chat turn.
- ``usage_ledger (turn_id)``: the rows of the turns on one page of a list.

On PostgreSQL the indexes are built ``CONCURRENTLY``: every chat turn
writes events and ledger rows, and an ordinary build blocks those writes
for as long as it scans the table. A concurrent build
cannot run inside a transaction, so it runs in an autocommit block (which
commits what the migration run has done so far); one that failed earlier
left an invalid index behind, which is dropped and built again. The
ledger is changed last, so that the lock ``ADD COLUMN`` takes on it is
held for as short a time as the rest of the run allows.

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

_EVENTS = "conversation_events"
_LEDGER = "usage_ledger"
_EVENT_INDEXES = {
    "ix_conversation_events_turn_type": ["turn_id", "type"],
    "ix_conversation_events_type_created": ["type", "created_at"],
}
_LEDGER_INDEX = ("ix_usage_ledger_turn", ["turn_id"])


def _invalid_indexes(bind: sa.Connection, table: str) -> set[str]:
    """Indexes of *table* a failed concurrent build left behind."""
    rows = bind.execute(
        sa.text(
            "SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid"
            " JOIN pg_class t ON t.oid = i.indrelid"
            " WHERE t.relname = :table AND NOT i.indisvalid"
            " AND c.relnamespace = (SELECT oid FROM pg_namespace WHERE nspname = current_schema())"
        ),
        {"table": table},
    )
    return {row[0] for row in rows}


def _create_indexes(bind: sa.Connection, table: str, indexes: dict[str, list[str]]) -> None:
    if bind.dialect.name != "postgresql":
        for name, columns in indexes.items():
            if not index_exists(bind, table, name):
                op.create_index(name, table, columns)
        return
    invalid = _invalid_indexes(bind, table)
    missing = [name for name in indexes if name in invalid or not index_exists(bind, table, name)]
    if not missing:
        return
    with op.get_context().autocommit_block():
        for name in missing:
            if name in invalid:
                op.drop_index(name, table_name=table, postgresql_concurrently=True)
            op.create_index(name, table, indexes[name], postgresql_concurrently=True)


def upgrade() -> None:
    bind = op.get_bind()
    if table_exists(bind, _EVENTS):
        _create_indexes(bind, _EVENTS, _EVENT_INDEXES)
    if table_exists(bind, _LEDGER):
        if not table_has_column(bind, _LEDGER, "turn_id"):
            # A nullable column without a default: a change to the
            # catalogue only, under a lock held for no longer than that.
            op.add_column(_LEDGER, sa.Column("turn_id", sa.String(36), nullable=True))
        name, columns = _LEDGER_INDEX
        _create_indexes(bind, _LEDGER, {name: columns})


def downgrade() -> None:
    bind = op.get_bind()
    if table_exists(bind, _LEDGER):
        name, _ = _LEDGER_INDEX
        if index_exists(bind, _LEDGER, name):
            op.drop_index(name, table_name=_LEDGER)
        if table_has_column(bind, _LEDGER, "turn_id"):
            with op.batch_alter_table(_LEDGER) as batch:
                batch.drop_column("turn_id")
    if not table_exists(bind, _EVENTS):
        return
    present = [name for name in _EVENT_INDEXES if index_exists(bind, _EVENTS, name)]
    if not present:
        return
    if bind.dialect.name != "postgresql":
        for name in present:
            op.drop_index(name, table_name=_EVENTS)
        return
    with op.get_context().autocommit_block():
        for name in present:
            op.drop_index(name, table_name=_EVENTS, postgresql_concurrently=True)
