"""Skill packages, versions, canary rollout and the platform / organization switches

- ``skills``: ``files`` (attached files of the current content),
  ``canary_version`` / ``canary_percent`` (canary rollout) and
  ``platform_enabled`` (the administrator's switch, on by default).
- ``skill_versions``: one row per save or upload of a skill's content
  (``ON DELETE CASCADE`` from ``skills``).
- ``skill_blobs``: attached file bytes, once per skill and hash
  (``ON DELETE CASCADE`` from ``skills``).
- ``skill_org_settings``: an organization's switch for one skill
  (``ON DELETE CASCADE`` from ``organizations`` and ``skills``;
  ``updated_by`` ``ON DELETE SET NULL``).

Existing skills keep working unchanged: no files, no canary, switched on.

Revision ID: t05r4a1b2c3d
Revises: t9o2b3c4d5e6
Create Date: 2026-11-17
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from fim_one.migrations.helpers import index_exists, table_exists, table_has_column

revision: str = "t05r4a1b2c3d"
down_revision: str | None = "t9o2b3c4d5e6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()

    if not table_has_column(bind, "skills", "files"):
        op.add_column("skills", sa.Column("files", sa.JSON(), nullable=True))
    if not table_has_column(bind, "skills", "canary_version"):
        op.add_column("skills", sa.Column("canary_version", sa.Integer(), nullable=True))
    if not table_has_column(bind, "skills", "canary_percent"):
        op.add_column(
            "skills",
            sa.Column("canary_percent", sa.Integer(), nullable=False, server_default="0"),
        )
    if not table_has_column(bind, "skills", "platform_enabled"):
        op.add_column(
            "skills",
            sa.Column(
                "platform_enabled", sa.Boolean(), nullable=False, server_default=sa.text("TRUE")
            ),
        )

    if not table_exists(bind, "skill_versions"):
        op.create_table(
            "skill_versions",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "skill_id",
                sa.String(36),
                sa.ForeignKey("skills.id", ondelete="CASCADE"),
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
                "skill_id", "version_number", name="uq_skill_versions_skill_number"
            ),
        )
    if not index_exists(bind, "skill_versions", "ix_skill_versions_skill_id"):
        op.create_index("ix_skill_versions_skill_id", "skill_versions", ["skill_id"])

    if not table_exists(bind, "skill_blobs"):
        op.create_table(
            "skill_blobs",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "skill_id",
                sa.String(36),
                sa.ForeignKey("skills.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("sha256", sa.String(64), nullable=False),
            sa.Column("size", sa.Integer(), nullable=False),
            sa.Column("content", sa.LargeBinary(), nullable=False),
            sa.UniqueConstraint("skill_id", "sha256", name="uq_skill_blobs_skill_sha"),
        )
    if not index_exists(bind, "skill_blobs", "ix_skill_blobs_skill_id"):
        op.create_index("ix_skill_blobs_skill_id", "skill_blobs", ["skill_id"])

    if not table_exists(bind, "skill_org_settings"):
        op.create_table(
            "skill_org_settings",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "org_id",
                sa.String(36),
                sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "skill_id",
                sa.String(36),
                sa.ForeignKey("skills.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("enabled", sa.Boolean(), nullable=False),
            sa.Column(
                "updated_by",
                sa.String(36),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("(CURRENT_TIMESTAMP)"),
            ),
            sa.UniqueConstraint("org_id", "skill_id", name="uq_skill_org_settings_org_skill"),
        )
    if not index_exists(bind, "skill_org_settings", "ix_skill_org_settings_org_id"):
        op.create_index("ix_skill_org_settings_org_id", "skill_org_settings", ["org_id"])
    if not index_exists(bind, "skill_org_settings", "ix_skill_org_settings_skill_id"):
        op.create_index("ix_skill_org_settings_skill_id", "skill_org_settings", ["skill_id"])


def downgrade() -> None:
    bind = op.get_bind()
    for table in ("skill_org_settings", "skill_blobs", "skill_versions"):
        if table_exists(bind, table):
            op.drop_table(table)
    with op.batch_alter_table("skills") as batch:
        for column in ("platform_enabled", "canary_percent", "canary_version", "files"):
            if table_has_column(bind, "skills", column):
                batch.drop_column(column)
