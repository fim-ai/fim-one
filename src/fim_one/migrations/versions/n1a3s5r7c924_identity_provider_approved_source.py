"""identity providers: what a platform administrator let stand; NUL out of stored events

Revision ID: n1a3s5r7c924
Revises: m9e1r3g5e712
Create Date: 2026-12-23
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from fim_one.migrations.helpers import table_exists, table_has_column

revision: str = "n1a3s5r7c924"
down_revision: str | None = "m9e1r3g5e712"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    if not table_has_column(bind, "identity_providers", "approved_source"):
        op.add_column(
            "identity_providers", sa.Column("approved_source", sa.String(64), nullable=True)
        )
    # PostgreSQL keeps an escaped NUL in a json column and then fails every
    # query that reads a field of the row as text. New events have none.
    if bind.dialect.name == "postgresql" and table_exists(bind, "conversation_events"):
        op.execute(
            sa.text(
                r"""
                UPDATE conversation_events
                SET payload = regexp_replace(
                    payload::text, '(?<!\\)((?:\\\\)*)\\u0000', '\1\\ufffd', 'g'
                )::json
                WHERE payload::text LIKE '%u0000%'
                """
            )
        )


def downgrade() -> None:
    bind = op.get_bind()
    if table_has_column(bind, "identity_providers", "approved_source"):
        with op.batch_alter_table("identity_providers") as batch:
            batch.drop_column("approved_source")
