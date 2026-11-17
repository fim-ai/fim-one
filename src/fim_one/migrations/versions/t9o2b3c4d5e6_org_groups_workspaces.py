"""User groups, workspaces and directory sync on the organization tree

- ``org_units.is_active``: a node a directory no longer has is switched
  off, not deleted; ``TRUE`` for every existing department.
- ``org_units.external_provider_id`` / ``external_id``: the identity
  provider a node was brought in from and the directory's id for it; empty
  for every existing department. A unique index keeps one node per
  (organization, provider, type, external id).
- ``org_unit_members``: the members of a workspace or a user group, with
  where each came from (``local`` or the provider's id).

No existing row changes meaning: every department stays active and local,
and nothing is a member of a group or a workspace, so what everyone can
see is what it was. Every step checks first, so the migration can run
again. Downgrade drops the table, the index and the three columns.

Revision ID: t9o2b3c4d5e6
Revises: t9o1a2b3c4d5
Create Date: 2026-11-17
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from fim_one.migrations.helpers import index_exists, table_exists, table_has_column

revision: str = "t9o2b3c4d5e6"
down_revision: str | None = "t9o1a2b3c4d5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS = ("is_active", "external_provider_id", "external_id")


def upgrade() -> None:
    bind = op.get_bind()

    missing = [c for c in _COLUMNS if not table_has_column(bind, "org_units", c)]
    if missing:
        with op.batch_alter_table("org_units") as batch:
            if "is_active" in missing:
                batch.add_column(
                    sa.Column(
                        "is_active", sa.Boolean(), nullable=False, server_default=sa.text("TRUE")
                    )
                )
            if "external_provider_id" in missing:
                batch.add_column(sa.Column("external_provider_id", sa.String(36), nullable=True))
            if "external_id" in missing:
                batch.add_column(sa.Column("external_id", sa.String(255), nullable=True))
    if not index_exists(bind, "org_units", "uq_org_units_external"):
        op.create_index(
            "uq_org_units_external",
            "org_units",
            ["org_id", "external_provider_id", "unit_type", "external_id"],
            unique=True,
        )

    if not table_exists(bind, "org_unit_members"):
        op.create_table(
            "org_unit_members",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "org_id",
                sa.String(36),
                sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "unit_id",
                sa.String(36),
                sa.ForeignKey("org_units.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "user_id",
                sa.String(36),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("source", sa.String(36), nullable=False, server_default="local"),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("(CURRENT_TIMESTAMP)"),
            ),
            sa.UniqueConstraint("unit_id", "user_id", name="uq_org_unit_member"),
        )
    for name, column in (
        ("ix_org_unit_members_org_id", "org_id"),
        ("ix_org_unit_members_user_id", "user_id"),
    ):
        if not index_exists(bind, "org_unit_members", name):
            op.create_index(name, "org_unit_members", [column])


def downgrade() -> None:
    bind = op.get_bind()
    if table_exists(bind, "org_unit_members"):
        op.drop_table("org_unit_members")
    if index_exists(bind, "org_units", "uq_org_units_external"):
        op.drop_index("uq_org_units_external", table_name="org_units")
    present = [c for c in _COLUMNS if table_has_column(bind, "org_units", c)]
    if present:
        with op.batch_alter_table("org_units") as batch:
            for column in present:
                batch.drop_column(column)
