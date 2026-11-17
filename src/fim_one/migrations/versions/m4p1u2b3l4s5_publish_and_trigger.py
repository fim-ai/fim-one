"""Publishing agents and workflows, and review webhooks

- ``agents.mcp_enabled`` / ``workflows.mcp_enabled``: the owner offers the
  agent or workflow as a tool on the MCP endpoint. Off by default.
- ``organizations.review_webhook_url`` / ``review_webhook_secret``: where a
  publish waiting for review is announced, and the secret that signs the
  announcement and the reviewer system's answer. Encrypted text.
- ``chat_turn_runs.entry``: where a turn was asked for when not the
  portal's chat (``api``, ``mcp``). ``NULL`` for every existing row.

Safe to run again. Downgrade drops the columns.

Revision ID: m4p1u2b3l4s5
Revises: t9o2b3c4d5e6
Create Date: 2026-11-17
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

from fim_one.migrations.helpers import table_exists, table_has_column

revision: str = "m4p1u2b3l4s5"
down_revision: str | None = "t9o2b3c4d5e6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _columns() -> list[tuple[str, sa.Column[Any]]]:
    return [
        (
            "agents",
            sa.Column(
                "mcp_enabled", sa.Boolean(), nullable=False, server_default=sa.text("FALSE")
            ),
        ),
        (
            "workflows",
            sa.Column(
                "mcp_enabled", sa.Boolean(), nullable=False, server_default=sa.text("FALSE")
            ),
        ),
        ("organizations", sa.Column("review_webhook_url", sa.Text(), nullable=True)),
        ("organizations", sa.Column("review_webhook_secret", sa.Text(), nullable=True)),
        ("chat_turn_runs", sa.Column("entry", sa.String(20), nullable=True)),
    ]


def upgrade() -> None:
    bind = op.get_bind()
    for table, column in _columns():
        if table_exists(bind, table) and not table_has_column(bind, table, column.name):
            with op.batch_alter_table(table) as batch:
                batch.add_column(column)


def downgrade() -> None:
    bind = op.get_bind()
    for table, column in reversed(_columns()):
        if table_exists(bind, table) and table_has_column(bind, table, column.name):
            with op.batch_alter_table(table) as batch:
                batch.drop_column(column.name)
