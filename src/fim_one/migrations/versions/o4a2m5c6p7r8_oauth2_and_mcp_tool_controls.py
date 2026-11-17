"""OAuth 2 for connectors and MCP servers; MCP tool switches, timeout, failures

``oauth_tokens`` holds one row per user and resource (a connector or an MCP
server): the user's access and refresh token, encrypted, and the
authorization in progress. Rows go with their user (``ON DELETE CASCADE``).

``mcp_servers`` gains ``auth_type`` (``none`` / ``oauth2``), ``oauth_config``
(encrypted), ``disabled_tools``, ``tool_timeout_seconds`` and
``connect_failures``; ``connectors`` gains ``oauth_config`` (encrypted).

Safe to run again. Downgrade drops the table and the columns.

Revision ID: o4a2m5c6p7r8
Revises: d3s1c2t3r4n5
Create Date: 2026-11-17
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from fim_one.migrations.helpers import index_exists, table_exists, table_has_column

revision: str = "o4a2m5c6p7r8"
down_revision: str | None = "d3s1c2t3r4n5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "oauth_tokens"
_BY_USER = "ix_oauth_tokens_user_id"
_BY_RESOURCE = "ix_oauth_tokens_resource"

def _mcp_columns() -> list[sa.Column[object]]:
    return [
        sa.Column("auth_type", sa.String(20), nullable=False, server_default="none"),
        sa.Column("oauth_config", sa.Text(), nullable=True),
        sa.Column("disabled_tools", sa.JSON(), nullable=True),
        sa.Column("tool_timeout_seconds", sa.Integer(), nullable=True),
        sa.Column("connect_failures", sa.Integer(), nullable=False, server_default="0"),
    ]


def upgrade() -> None:
    bind = op.get_bind()
    if not table_exists(bind, _TABLE):
        op.create_table(
            _TABLE,
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "user_id",
                sa.String(36),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("resource_type", sa.String(20), nullable=False),
            sa.Column("resource_id", sa.String(36), nullable=False),
            sa.Column("access_token", sa.Text(), nullable=True),
            sa.Column("refresh_token", sa.Text(), nullable=True),
            sa.Column("token_type", sa.String(40), nullable=True),
            sa.Column("scope", sa.Text(), nullable=True),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("flow_state_hash", sa.String(64), nullable=True, unique=True),
            sa.Column("flow_verifier", sa.Text(), nullable=True),
            sa.Column("flow_expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("(CURRENT_TIMESTAMP)"),
            ),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
            sa.UniqueConstraint(
                "user_id", "resource_type", "resource_id", name="uq_oauth_tokens_user_resource"
            ),
        )
    if not index_exists(bind, _TABLE, _BY_USER):
        op.create_index(_BY_USER, _TABLE, ["user_id"])
    if not index_exists(bind, _TABLE, _BY_RESOURCE):
        op.create_index(_BY_RESOURCE, _TABLE, ["resource_type", "resource_id"])

    for column in _mcp_columns():
        if not table_has_column(bind, "mcp_servers", column.name):
            op.add_column("mcp_servers", column)
    if not table_has_column(bind, "connectors", "oauth_config"):
        op.add_column("connectors", sa.Column("oauth_config", sa.Text(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    if table_has_column(bind, "connectors", "oauth_config"):
        with op.batch_alter_table("connectors") as batch:
            batch.drop_column("oauth_config")
    present = [c.name for c in _mcp_columns() if table_has_column(bind, "mcp_servers", c.name)]
    if present:
        with op.batch_alter_table("mcp_servers") as batch:
            for name in present:
                batch.drop_column(name)
    if table_exists(bind, _TABLE):
        op.drop_table(_TABLE)
