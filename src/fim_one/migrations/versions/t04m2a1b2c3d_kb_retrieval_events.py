"""Knowledge base retrieval events

One row per search of a knowledge base: where it came from, the search
text (cut to a fixed length), how many results came back, the best
relevance and whether it counts as a zero-hit. The rows feed the
retrieval statistics on the knowledge base page and are deleted with the
knowledge base (``ON DELETE CASCADE``).

Safe to run again. Downgrade drops the table and its rows.

Revision ID: t04m2a1b2c3d
Revises: c2p5a1b2c3d4
Create Date: 2026-11-17
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from fim_one.migrations.helpers import index_exists, table_exists

revision: str = "t04m2a1b2c3d"
down_revision: str | None = "c2p5a1b2c3d4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "kb_retrieval_events"
_INDEX = "ix_kb_retrieval_events_kb_created"


def upgrade() -> None:
    bind = op.get_bind()
    if not table_exists(bind, _TABLE):
        op.create_table(
            _TABLE,
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("(CURRENT_TIMESTAMP)"),
            ),
            sa.Column(
                "kb_id",
                sa.String(36),
                sa.ForeignKey("knowledge_bases.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("entry", sa.String(20), nullable=False),
            sa.Column("query", sa.Text(), nullable=False),
            sa.Column("result_count", sa.Integer(), nullable=False),
            sa.Column("top_score", sa.Float(), nullable=True),
            sa.Column("zero_hit", sa.Boolean(), nullable=False, server_default=sa.text("FALSE")),
        )
    if not index_exists(bind, _TABLE, _INDEX):
        op.create_index(_INDEX, _TABLE, ["kb_id", "created_at"])


def downgrade() -> None:
    bind = op.get_bind()
    if table_exists(bind, _TABLE):
        if index_exists(bind, _TABLE, _INDEX):
            op.drop_index(_INDEX, table_name=_TABLE)
        op.drop_table(_TABLE)
