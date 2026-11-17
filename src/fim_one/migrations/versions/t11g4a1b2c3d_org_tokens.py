"""Organization tokens

- ``org_tokens``: one row per token a calling system uses to act as an
  organization (the organization, the account the token acts through, the
  agents it may run, its request limits). The secret is stored as its
  SHA-256 only.

Deleting the organization deletes its tokens; deleting the token's account
deletes the token. Downgrade drops the table; the accounts the tokens acted
through are left as they are.

Revision ID: t11g4a1b2c3d
Revises: m4p1u2b3l4s5
Create Date: 2026-11-17
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from fim_one.migrations.helpers import index_exists, table_exists

revision: str = "t11g4a1b2c3d"
down_revision: str | None = "m4p1u2b3l4s5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    if not table_exists(bind, "org_tokens"):
        op.create_table(
            "org_tokens",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "org_id",
                sa.String(36),
                sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("name", sa.String(100), nullable=False),
            sa.Column("key_prefix", sa.String(16), nullable=False),
            sa.Column("key_hash", sa.String(64), nullable=False, unique=True),
            sa.Column(
                "service_user_id",
                sa.String(36),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
                unique=True,
            ),
            sa.Column("agent_ids", sa.JSON(), nullable=False),
            sa.Column("rate_limit_per_minute", sa.Integer(), nullable=True),
            sa.Column("max_concurrent", sa.Integer(), nullable=True),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("TRUE")),
            sa.Column(
                "created_by",
                sa.String(36),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("total_requests", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("rotated_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("(CURRENT_TIMESTAMP)"),
            ),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        )
    if not index_exists(bind, "org_tokens", "ix_org_tokens_org_id"):
        op.create_index("ix_org_tokens_org_id", "org_tokens", ["org_id"])


def downgrade() -> None:
    bind = op.get_bind()
    if table_exists(bind, "org_tokens"):
        op.drop_table("org_tokens")
