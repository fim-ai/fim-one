"""users.password_hash nullable on SQLite

``k1m3o5q7s890`` dropped NOT NULL from ``users.password_hash`` on PostgreSQL
only, on the grounds that a SQLite database built by ``create_all()``
already had the column nullable. A SQLite database built by the migration
chain keeps the NOT NULL of the initial migration, and every write that
clears the password (an account without one, the first proof of an address)
fails there.

SQLite only; PostgreSQL already has the column nullable. Nothing to undo on
the way down: rows without a password may exist by then.

Revision ID: u1s2r3p4w5h6
Revises: t05r4a1b2c3d
Create Date: 2026-12-01 02:10:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "u1s2r3p4w5h6"
down_revision: str | None = "t05r4a1b2c3d"
branch_labels: str | None = None
depends_on: str | None = None


def _is_nullable(bind: sa.Connection, table: str, column: str) -> bool:
    for col in sa.inspect(bind).get_columns(table):
        if col["name"] == column:
            return bool(col.get("nullable", False))
    return True


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "sqlite":
        return
    if _is_nullable(bind, "users", "password_hash"):
        return
    with op.batch_alter_table("users") as batch:
        batch.alter_column("password_hash", existing_type=sa.String(255), nullable=True)


def downgrade() -> None:
    # Rows without a password may exist; NOT NULL cannot be put back.
    return
