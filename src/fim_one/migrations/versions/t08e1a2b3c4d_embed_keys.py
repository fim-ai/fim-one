"""Embed keys and embed grants

- ``embed_keys``: one row per key a host system uses to put a FIM One chat
  in its pages (organization, bound agents, allowed origins, the identity
  provider its users are linked under).
- ``embed_grants``: the server-side record of each embed token issued
  (the account, the host's user id, the permissions the host declared).

Downgrade drops both tables. The identity providers of type ``embed`` and
the accounts linked under them are left as they are.

Revision ID: t08e1a2b3c4d
Revises: t04m5a1b2c3d
Create Date: 2026-11-17
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from fim_one.migrations.helpers import index_exists, table_exists

revision: str = "t08e1a2b3c4d"
down_revision: str | None = "t04m5a1b2c3d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    if not table_exists(bind, "embed_keys"):
        op.create_table(
            "embed_keys",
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
            sa.Column("agent_ids", sa.JSON(), nullable=False),
            sa.Column("allowed_origins", sa.JSON(), nullable=False),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("TRUE")),
            sa.Column(
                "provider_id",
                sa.String(36),
                sa.ForeignKey("identity_providers.id", ondelete="CASCADE"),
                nullable=False,
                unique=True,
            ),
            sa.Column(
                "created_by",
                sa.String(36),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("(CURRENT_TIMESTAMP)"),
            ),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        )
    if not index_exists(bind, "embed_keys", "ix_embed_keys_org_id"):
        op.create_index("ix_embed_keys_org_id", "embed_keys", ["org_id"])

    if not table_exists(bind, "embed_grants"):
        op.create_table(
            "embed_grants",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "embed_key_id",
                sa.String(36),
                sa.ForeignKey("embed_keys.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "user_id",
                sa.String(36),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("host_subject", sa.String(255), nullable=False),
            sa.Column("permissions", sa.JSON(), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("(CURRENT_TIMESTAMP)"),
            ),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        )
    if not index_exists(bind, "embed_grants", "ix_embed_grants_embed_key_id"):
        op.create_index("ix_embed_grants_embed_key_id", "embed_grants", ["embed_key_id"])
    if not index_exists(bind, "embed_grants", "ix_embed_grants_user_id"):
        op.create_index("ix_embed_grants_user_id", "embed_grants", ["user_id"])


def downgrade() -> None:
    bind = op.get_bind()
    if table_exists(bind, "embed_grants"):
        op.drop_table("embed_grants")
    if table_exists(bind, "embed_keys"):
        op.drop_table("embed_keys")
