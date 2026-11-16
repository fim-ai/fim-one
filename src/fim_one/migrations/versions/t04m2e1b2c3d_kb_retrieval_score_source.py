"""Knowledge base retrieval events: what kind of score was recorded

``kb_retrieval_events.score_source`` says whether a row's ``top_score``
is a reranker's relevance (``rerank``), a vector similarity (``dense``), a
full-text score (``fts``) or the better of the two for a fused result
that was not reranked (``hybrid``). Only a reranker's score is compared
to the zero-hit threshold. Rows written before the column existed read
``hybrid``; their ``zero_hit`` is recomputed to the rule that holds for a
score that is not a reranker's: zero results only.

Safe to run again. Downgrade drops the column.

Revision ID: t04m2e1b2c3d
Revises: t04m2d1b2c3d
Create Date: 2026-11-17
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from fim_one.migrations.helpers import table_exists, table_has_column

revision: str = "t04m2e1b2c3d"
down_revision: str | None = "t04m2d1b2c3d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "kb_retrieval_events"
_COLUMN = "score_source"


def upgrade() -> None:
    bind = op.get_bind()
    if not table_exists(bind, _TABLE) or table_has_column(bind, _TABLE, _COLUMN):
        return
    op.add_column(
        _TABLE,
        sa.Column(_COLUMN, sa.String(10), nullable=False, server_default="hybrid"),
    )
    # None of the existing rows is known to carry a reranker's score.
    op.execute(
        sa.text(
            "UPDATE kb_retrieval_events SET zero_hit = FALSE"
            " WHERE zero_hit = TRUE AND result_count > 0"
        )
    )


def downgrade() -> None:
    bind = op.get_bind()
    if table_exists(bind, _TABLE) and table_has_column(bind, _TABLE, _COLUMN):
        with op.batch_alter_table(_TABLE) as batch:
            batch.drop_column(_COLUMN)
