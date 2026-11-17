"""Organization structure: departments, custom roles and department scopes

- ``org_units``: the department tree of an organization (``path`` holds the
  ids from the top down, ``unit_type`` is ``department``).
- ``org_roles``: an organization's custom roles and their permission points.
- ``org_unit_grants``: a shared resource or a platform model limited to
  departments of an organization.
- ``organizations.model_limits_enabled``: whether the organization's model
  limits apply; off, and switched by a platform administrator only.
- ``org_memberships.role_id`` / ``unit_id``: a member's custom role and
  department; both empty for every existing member, so each keeps its
  built-in role and sits in no department, and nothing is limited: what
  everyone can see and do is what it was.

Every step checks first, so the migration can run again. Downgrade drops
the three columns and the three tables.

Revision ID: t9o1a2b3c4d5
Revises: t08e1a2b3c4d
Create Date: 2026-11-17
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

from fim_one.migrations.helpers import index_exists, table_exists, table_has_column

revision: str = "t9o1a2b3c4d5"
down_revision: str | None = "t08e1a2b3c4d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _timestamps() -> list[sa.Column[Any]]:
    return [
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
    ]


def upgrade() -> None:
    bind = op.get_bind()

    if not table_exists(bind, "org_units"):
        op.create_table(
            "org_units",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "org_id",
                sa.String(36),
                sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "parent_id",
                sa.String(36),
                sa.ForeignKey("org_units.id", ondelete="CASCADE"),
                nullable=True,
            ),
            sa.Column("name", sa.String(100), nullable=False),
            sa.Column("unit_type", sa.String(20), nullable=False, server_default="department"),
            sa.Column("path", sa.String(400), nullable=False),
            sa.Column("depth", sa.Integer(), nullable=False, server_default="1"),
            *_timestamps(),
        )
    for name, column in (
        ("ix_org_units_org_id", "org_id"),
        ("ix_org_units_parent_id", "parent_id"),
        ("ix_org_units_path", "path"),
    ):
        if not index_exists(bind, "org_units", name):
            op.create_index(name, "org_units", [column])

    if not table_exists(bind, "org_roles"):
        op.create_table(
            "org_roles",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "org_id",
                sa.String(36),
                sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("name", sa.String(100), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("permissions", sa.JSON(), nullable=False),
            *_timestamps(),
            sa.UniqueConstraint("org_id", "name", name="uq_org_role_name"),
        )
    if not index_exists(bind, "org_roles", "ix_org_roles_org_id"):
        op.create_index("ix_org_roles_org_id", "org_roles", ["org_id"])

    if not table_exists(bind, "org_unit_grants"):
        op.create_table(
            "org_unit_grants",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "org_id",
                sa.String(36),
                sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("subject_type", sa.String(30), nullable=False),
            sa.Column("subject_id", sa.String(36), nullable=False),
            # No ON DELETE: a department something is limited to is not
            # deleted; the organization's deletion removes these via org_id.
            sa.Column(
                "unit_id",
                sa.String(36),
                sa.ForeignKey("org_units.id"),
                nullable=False,
            ),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("(CURRENT_TIMESTAMP)"),
            ),
            sa.UniqueConstraint("subject_type", "subject_id", "unit_id", name="uq_org_unit_grant"),
        )
    for name, columns in (
        ("ix_org_unit_grants_org_id", ["org_id"]),
        ("ix_org_unit_grants_unit_id", ["unit_id"]),
        ("ix_org_unit_grants_subject", ["subject_type", "subject_id"]),
    ):
        if not index_exists(bind, "org_unit_grants", name):
            op.create_index(name, "org_unit_grants", columns)

    if not table_has_column(bind, "organizations", "model_limits_enabled"):
        op.add_column(
            "organizations",
            sa.Column(
                "model_limits_enabled",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("FALSE"),
            ),
        )

    missing = [
        column
        for column in ("role_id", "unit_id")
        if not table_has_column(bind, "org_memberships", column)
    ]
    if missing:
        with op.batch_alter_table("org_memberships") as batch:
            if "role_id" in missing:
                batch.add_column(sa.Column("role_id", sa.String(36), nullable=True))
                batch.create_foreign_key(
                    "fk_org_memberships_role_id",
                    "org_roles",
                    ["role_id"],
                    ["id"],
                    ondelete="SET NULL",
                )
            if "unit_id" in missing:
                batch.add_column(sa.Column("unit_id", sa.String(36), nullable=True))
                batch.create_foreign_key(
                    "fk_org_memberships_unit_id",
                    "org_units",
                    ["unit_id"],
                    ["id"],
                    ondelete="SET NULL",
                )
    for name, column in (
        ("ix_org_memberships_role_id", "role_id"),
        ("ix_org_memberships_unit_id", "unit_id"),
    ):
        if not index_exists(bind, "org_memberships", name):
            op.create_index(name, "org_memberships", [column])


def downgrade() -> None:
    bind = op.get_bind()
    for name in ("ix_org_memberships_role_id", "ix_org_memberships_unit_id"):
        if index_exists(bind, "org_memberships", name):
            op.drop_index(name, table_name="org_memberships")
    present = [
        column
        for column in ("role_id", "unit_id")
        if table_has_column(bind, "org_memberships", column)
    ]
    if present:
        with op.batch_alter_table("org_memberships") as batch:
            for column in present:
                batch.drop_constraint(f"fk_org_memberships_{column}", type_="foreignkey")
                batch.drop_column(column)
    for table in ("org_unit_grants", "org_roles", "org_units"):
        if table_exists(bind, table):
            op.drop_table(table)
    if table_has_column(bind, "organizations", "model_limits_enabled"):
        with op.batch_alter_table("organizations") as batch:
            batch.drop_column("model_limits_enabled")
