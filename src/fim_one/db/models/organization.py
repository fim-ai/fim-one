"""Organization and OrgMembership ORM models."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from fim_one.core.security.encryption import EncryptedString
from fim_one.db.base import Base, TimestampMixin, UUIDPKMixin

if TYPE_CHECKING:
    from .user import User


class Organization(UUIDPKMixin, TimestampMixin, Base):
    __tablename__ = "organizations"

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    slug: Mapped[str] = mapped_column(
        String(100), nullable=False, unique=True, index=True
    )
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    icon: Mapped[str | None] = mapped_column(String(100), nullable=True)
    owner_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id"), nullable=False, index=True
    )
    parent_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("organizations.id"), nullable=True
    )
    settings: Any = Column(JSON, nullable=True)
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False, server_default="TRUE"
    )
    review_agents: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, server_default=sa.text("FALSE")
    )
    review_connectors: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, server_default=sa.text("FALSE")
    )
    review_kbs: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, server_default=sa.text("FALSE")
    )
    review_mcp_servers: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, server_default=sa.text("FALSE")
    )
    review_workflows: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, server_default=sa.text("FALSE")
    )
    review_skills: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, server_default=sa.text("FALSE")
    )
    # Where a publish waiting for review is announced, and the secret that
    # signs the announcement and the reviewer system's answer
    # (``fim_one.web.review_webhook``). Encrypted at rest; never returned.
    review_webhook_url: Mapped[str | None] = mapped_column(EncryptedString(), nullable=True)
    review_webhook_secret: Mapped[str | None] = mapped_column(
        EncryptedString(), nullable=True
    )
    # Who set the webhook up, and when: a callback is accepted only while
    # that person may still review in the organization.
    review_webhook_configured_by: Mapped[str | None] = mapped_column(String(36), nullable=True)
    review_webhook_configured_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Whether the organization may narrow what its members can use: its
    # model limits, and its switches on Market skills. Off by default and
    # set by a platform administrator only: anyone can create an
    # organization and add anyone to it.
    model_limits_enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, server_default=sa.text("FALSE")
    )

    owner: Mapped[User] = relationship(foreign_keys=[owner_id], lazy="raise")
    memberships: Mapped[list[OrgMembership]] = relationship(
        back_populates="organization", cascade="all, delete-orphan", lazy="raise"
    )


class OrgMembership(UUIDPKMixin, TimestampMixin, Base):
    __tablename__ = "org_memberships"
    __table_args__ = (
        UniqueConstraint("org_id", "user_id", name="uq_org_membership"),
    )

    org_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id"), nullable=False, index=True
    )
    role: Mapped[str] = mapped_column(
        String(20), nullable=False, default="member"
    )  # owner / admin / member
    invited_by: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("users.id"), nullable=True
    )
    # A custom role of the same organization; when set it replaces the
    # built-in role's points (``role`` is then ``member``).
    role_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("org_roles.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # The member's department; ``None`` is the organization itself (no department).
    unit_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("org_units.id", ondelete="SET NULL"), nullable=True, index=True
    )

    organization: Mapped[Organization] = relationship(
        back_populates="memberships", lazy="raise"
    )
    user: Mapped[User] = relationship(foreign_keys=[user_id], lazy="raise")


#: ``OrgUnit.unit_type``: a department, a workspace or a user group.
UNIT_DEPARTMENT = "department"
UNIT_WORKSPACE = "workspace"
UNIT_GROUP = "group"
UNIT_TYPES = (UNIT_DEPARTMENT, UNIT_WORKSPACE, UNIT_GROUP)
#: The kinds of node whose members are listed in ``org_unit_members``.
MEMBER_SET_TYPES = (UNIT_WORKSPACE, UNIT_GROUP)


class OrgUnit(UUIDPKMixin, TimestampMixin, Base):
    """A node of an organization's tree.

    ``path`` lists the ids from the top-level node down to this one,
    ``/a/b/c/``; a node's subtree is every node whose path starts with its
    own. ``unit_type`` is one of :data:`UNIT_TYPES`:

    - ``department``: members are placed in it (``OrgMembership.unit_id``),
      and what is granted to it reaches its whole subtree of departments.
    - ``workspace``: a leaf, at the top or under a department. Its members
      are listed in ``org_unit_members`` and are not inherited from the
      department above it.
    - ``group``: a user group, at the top, members in ``org_unit_members``;
      one person may be in many.

    A node brought in from a directory names it (``external_provider_id``)
    and carries the directory's id for it (``external_id``). One that the
    directory no longer has is switched off (``is_active``) rather than
    deleted: what was limited to it stays limited, and it reaches nobody.
    """

    __tablename__ = "org_units"
    __table_args__ = (
        Index(
            "uq_org_units_external",
            "org_id",
            "external_provider_id",
            "unit_type",
            "external_id",
            unique=True,
        ),
    )

    org_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    parent_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("org_units.id", ondelete="CASCADE"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    unit_type: Mapped[str] = mapped_column(
        String(20), nullable=False, default="department", server_default="department"
    )
    path: Mapped[str] = mapped_column(String(400), nullable=False, index=True)
    depth: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=sa.text("TRUE")
    )
    # The identity provider the node was brought in from; no foreign key, so
    # that deleting the provider leaves the node as a local one.
    external_provider_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    external_id: Mapped[str | None] = mapped_column(String(255), nullable=True)


class OrgUnitMember(UUIDPKMixin, Base):
    """A member of a workspace or a user group.

    ``source`` is ``local`` for a member added here, or the id of the
    identity provider whose directory put them in. A directory sync adds and
    removes only its own rows; a local member stays.
    """

    __tablename__ = "org_unit_members"
    __table_args__ = (UniqueConstraint("unit_id", "user_id", name="uq_org_unit_member"),)

    org_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    unit_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("org_units.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source: Mapped[str] = mapped_column(
        String(36), nullable=False, default="local", server_default="local"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class OrgRole(UUIDPKMixin, TimestampMixin, Base):
    """A custom role of an organization: a name and its permission points."""

    __tablename__ = "org_roles"
    __table_args__ = (UniqueConstraint("org_id", "name", name="uq_org_role_name"),)

    org_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    permissions: Any = Column(JSON, nullable=False, default=list)


class OrgUnitGrant(UUIDPKMixin, Base):
    """Something of an organization limited to a node of its tree: a
    department and its subtree, a workspace or a user group.

    ``subject_type`` is a resource kind (``agent``, ``skill``, ``workflow``,
    ``connector``, ``mcp_server``) or ``model_config``. A subject with no
    row is available to the whole organization.
    """

    __tablename__ = "org_unit_grants"
    __table_args__ = (
        UniqueConstraint("subject_type", "subject_id", "unit_id", name="uq_org_unit_grant"),
        Index("ix_org_unit_grants_subject", "subject_type", "subject_id"),
    )

    org_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    subject_type: Mapped[str] = mapped_column(String(30), nullable=False)
    subject_id: Mapped[str] = mapped_column(String(36), nullable=False)
    # No ``ON DELETE``: a department that something is limited to is not
    # deleted (deleting it would open the subject to the whole organization).
    # Deleting the organization removes these through ``org_id``.
    unit_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("org_units.id"), nullable=False, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
