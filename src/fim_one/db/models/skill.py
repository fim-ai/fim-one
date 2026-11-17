"""Skill ORM model — reusable agent skill / SOP definitions."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, LargeBinary, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import JSON

from fim_one.db.base import Base, TimestampMixin, UUIDPKMixin

if TYPE_CHECKING:
    from .user import User


class Skill(UUIDPKMixin, TimestampMixin, Base):
    """A reusable skill / SOP that can be bound to agents."""

    __tablename__ = "skills"

    user_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("users.id"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    script: Mapped[str | None] = mapped_column(Text, nullable=True)
    script_type: Mapped[str | None] = mapped_column(String(20), nullable=True)
    visibility: Mapped[str] = mapped_column(
        String(20), nullable=False, default="personal", server_default="personal"
    )
    org_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("organizations.id"), nullable=True, index=True
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False, server_default=sa.text("TRUE")
    )
    status: Mapped[str] = mapped_column(String(20), default="draft")

    forked_from: Mapped[str | None] = mapped_column(String(36), nullable=True)

    # Publish review fields (same as Workflow/Agent)
    publish_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    reviewed_by: Mapped[str | None] = mapped_column(String(36), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    review_note: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Resource references: [{"type": "connector", "id": "xxx", "name": "...", "alias": "@..."}]
    resource_refs: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, nullable=True)

    # Attached files of the current content, for a skill uploaded as a
    # package: ``[{"path": "scripts/x.py", "size": 12, "sha256": "..."}]``.
    # The bytes are in ``skill_blobs``. ``None`` for a single-file skill.
    files: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, nullable=True)

    # Canary rollout: users whose bucket (0-99, from the skill and user ids)
    # is below ``canary_percent`` get version ``canary_version`` instead of
    # the current content. ``None`` / 0: no canary.
    canary_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    canary_percent: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )

    # The platform administrator's switch. Off: nobody can use the skill,
    # whatever its owner or an organization set.
    platform_enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False, server_default=sa.text("TRUE")
    )

    user: Mapped[User | None] = relationship(back_populates="skills", lazy="raise")


class SkillVersion(UUIDPKMixin, Base):
    """The content of a skill as one save or upload left it.

    ``snapshot`` holds :data:`fim_one.web.services.skill_versions.VERSIONED_FIELDS`;
    its ``files`` list names blobs in ``skill_blobs`` by hash. The rows go
    with the skill.
    """

    __tablename__ = "skill_versions"
    __table_args__ = (
        sa.UniqueConstraint("skill_id", "version_number", name="uq_skill_versions_skill_number"),
    )

    skill_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("skills.id", ondelete="CASCADE"), nullable=False, index=True
    )
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    snapshot: Any = Column(JSON, nullable=False)
    # create, update, upload, restore, baseline, copy.
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    restored_from: Mapped[int | None] = mapped_column(Integer, nullable=True)
    changed_fields: Any = Column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=sa.text("(CURRENT_TIMESTAMP)"),
        nullable=False,
    )


class SkillBlob(UUIDPKMixin, Base):
    """One attached file's bytes, stored once per skill and content hash."""

    __tablename__ = "skill_blobs"
    __table_args__ = (
        sa.UniqueConstraint("skill_id", "sha256", name="uq_skill_blobs_skill_sha"),
    )

    skill_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("skills.id", ondelete="CASCADE"), nullable=False, index=True
    )
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    size: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)


class SkillOrgSetting(UUIDPKMixin, Base):
    """An organization's switch for one skill. No row: on."""

    __tablename__ = "skill_org_settings"
    __table_args__ = (
        sa.UniqueConstraint("org_id", "skill_id", name="uq_skill_org_settings_org_skill"),
    )

    org_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    skill_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("skills.id", ondelete="CASCADE"), nullable=False, index=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False)
    updated_by: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=sa.text("(CURRENT_TIMESTAMP)"),
        nullable=False,
    )
