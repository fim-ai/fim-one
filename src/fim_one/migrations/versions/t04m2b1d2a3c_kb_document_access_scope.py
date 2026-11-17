"""Knowledge base documents: who may retrieve each one

- ``kb_documents.access_scope``: the departments and people a document is
  limited to, ``{"unit_ids": [...], "user_ids": [...]}``. Empty on every
  existing row, which keeps them retrievable by everyone who can use the
  knowledge base, as before.

A nullable column without a default: on PostgreSQL a change to the
catalogue only. Safe to run again. Downgrade drops the column.

Revision ID: t04m2b1d2a3c
Revises: t04m7a1b2c3d
Create Date: 2026-11-17
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from fim_one.migrations.helpers import table_exists, table_has_column

revision: str = "t04m2b1d2a3c"
down_revision: str | None = "t04m7a1b2c3d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "kb_documents"
_COLUMN = "access_scope"


def upgrade() -> None:
    bind = op.get_bind()
    if table_exists(bind, _TABLE) and not table_has_column(bind, _TABLE, _COLUMN):
        op.add_column(_TABLE, sa.Column(_COLUMN, sa.JSON(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    if table_exists(bind, _TABLE) and table_has_column(bind, _TABLE, _COLUMN):
        with op.batch_alter_table(_TABLE) as batch:
            batch.drop_column(_COLUMN)
