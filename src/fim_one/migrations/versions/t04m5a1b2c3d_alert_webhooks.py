"""Alert webhooks

Addresses a platform administrator configured to receive platform alerts
(quota used up, repeated call failures, account locks, retention sweeps,
background loops that stopped): the address and signing key (encrypted),
the categories each receives, whether it is on, and how the latest
delivery went. No column refers to a user.

Also ``connector_call_logs (connector_id, created_at)``: after a failed
call the repeated-failure alert reads a connector's newest calls; the
MCP counterpart is ``ix_connector_call_logs_mcp_created`` (d3q6b2c3d4e5).

Safe to run again. Downgrade drops the table, its rows and the index.

Revision ID: t04m5a1b2c3d
Revises: d3q6b2c3d4e5
Create Date: 2026-11-17
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from fim_one.migrations.helpers import index_exists, table_exists

revision: str = "t04m5a1b2c3d"
down_revision: str | None = "d3q6b2c3d4e5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "alert_webhooks"
_CALLS = "connector_call_logs"
_CALLS_INDEX = "ix_connector_call_logs_connector_created"


def upgrade() -> None:
    bind = op.get_bind()
    if table_exists(bind, _CALLS) and not index_exists(bind, _CALLS, _CALLS_INDEX):
        op.create_index(_CALLS_INDEX, _CALLS, ["connector_id", "created_at"])
    if table_exists(bind, _TABLE):
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("secret", sa.Text(), nullable=True),
        sa.Column("categories", sa.JSON(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("TRUE")),
        sa.Column("last_delivery_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_delivery_ok", sa.Boolean(), nullable=True),
        sa.Column("last_delivery_error", sa.String(300), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    bind = op.get_bind()
    if table_exists(bind, _TABLE):
        op.drop_table(_TABLE)
    if table_exists(bind, _CALLS) and index_exists(bind, _CALLS, _CALLS_INDEX):
        op.drop_index(_CALLS_INDEX, table_name=_CALLS)
