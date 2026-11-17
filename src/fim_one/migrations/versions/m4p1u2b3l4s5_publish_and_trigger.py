"""Publishing agents and workflows, and review webhooks

- ``agents.mcp_enabled`` / ``workflows.mcp_enabled``: the owner offers the
  agent or workflow as a tool on the MCP endpoint. Off by default.
- ``organizations.review_webhook_url`` / ``review_webhook_secret``: where a
  publish waiting for review is announced, and the secret that signs the
  announcement and the reviewer system's answer. Encrypted text.
  ``review_webhook_configured_by`` / ``_at``: who set it up, and when.
- ``review_webhook_deliveries``: each review request sent, so that an
  answer is accepted once and only for the latest request of a resource.
  Rows go with their organization (``ON DELETE CASCADE``).
- ``chat_turn_runs.entry``: where a turn was asked for when not the
  portal's chat (``api``, ``mcp``). ``NULL`` for every existing row.

Safe to run again. Downgrade drops the table and the columns.

Revision ID: m4p1u2b3l4s5
Revises: o4a2m5c6p7r8
Create Date: 2026-11-17
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

from fim_one.migrations.helpers import index_exists, table_exists, table_has_column

revision: str = "m4p1u2b3l4s5"
down_revision: str | None = "o4a2m5c6p7r8"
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
        (
            "organizations",
            sa.Column("review_webhook_configured_by", sa.String(36), nullable=True),
        ),
        (
            "organizations",
            sa.Column("review_webhook_configured_at", sa.DateTime(timezone=True), nullable=True),
        ),
        ("chat_turn_runs", sa.Column("entry", sa.String(20), nullable=True)),
    ]


_DELIVERIES = "review_webhook_deliveries"
_DELIVERIES_INDEX = "ix_review_webhook_deliveries_resource"


def upgrade() -> None:
    bind = op.get_bind()
    for table, column in _columns():
        if table_exists(bind, table) and not table_has_column(bind, table, column.name):
            with op.batch_alter_table(table) as batch:
                batch.add_column(column)
    if not table_exists(bind, _DELIVERIES):
        op.create_table(
            _DELIVERIES,
            sa.Column("delivery_id", sa.String(36), primary_key=True),
            sa.Column(
                "org_id",
                sa.String(36),
                sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("resource_type", sa.String(30), nullable=False),
            sa.Column("resource_id", sa.String(36), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        )
    if not index_exists(bind, _DELIVERIES, _DELIVERIES_INDEX):
        op.create_index(
            _DELIVERIES_INDEX,
            _DELIVERIES,
            ["org_id", "resource_type", "resource_id", "created_at"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    if table_exists(bind, _DELIVERIES):
        op.drop_table(_DELIVERIES)
    for table, column in reversed(_columns()):
        if table_exists(bind, table) and table_has_column(bind, table, column.name):
            with op.batch_alter_table(table) as batch:
                batch.drop_column(column.name)
