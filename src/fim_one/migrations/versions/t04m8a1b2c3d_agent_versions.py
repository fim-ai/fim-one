"""Agent versions

- ``agent_versions``: one row per save of an agent's settings, so an
  earlier version can be compared with the current one and restored. The
  rows go with the agent (``ON DELETE CASCADE``).

Downgrade drops the table.

Revision ID: t04m8a1b2c3d
Revises: d3s1c2t3r4n5
Create Date: 2026-11-17
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from fim_one.migrations.helpers import index_exists, table_exists

revision: str = "t04m8a1b2c3d"
down_revision: str | None = "d3s1c2t3r4n5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    if not table_exists(bind, "agent_versions"):
        op.create_table(
            "agent_versions",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "agent_id",
                sa.String(36),
                sa.ForeignKey("agents.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("version_number", sa.Integer(), nullable=False),
            sa.Column("snapshot", sa.JSON(), nullable=False),
            sa.Column("source", sa.String(20), nullable=False),
            sa.Column("restored_from", sa.Integer(), nullable=True),
            sa.Column("changed_fields", sa.JSON(), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("(CURRENT_TIMESTAMP)"),
            ),
            sa.UniqueConstraint(
                "agent_id", "version_number", name="uq_agent_versions_agent_number"
            ),
        )
    if not index_exists(bind, "agent_versions", "ix_agent_versions_agent_id"):
        op.create_index("ix_agent_versions_agent_id", "agent_versions", ["agent_id"])


def downgrade() -> None:
    bind = op.get_bind()
    if table_exists(bind, "agent_versions"):
        op.drop_table("agent_versions")
