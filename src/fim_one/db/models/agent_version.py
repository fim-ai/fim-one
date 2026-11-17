"""Agent version ORM model: a saved snapshot of an agent's settings."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy import JSON, Column, DateTime, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from fim_one.db.base import Base, UUIDPKMixin


class AgentVersion(UUIDPKMixin, Base):
    """The settings of an agent as one save left them.

    ``snapshot`` holds the versioned fields (see
    :data:`fim_one.web.services.agent_versions.VERSIONED_FIELDS`) with every
    secret value in ``model_config_json`` replaced by a mask. Only the
    agent's owner writes versions, so the rows go with the agent.
    """

    __tablename__ = "agent_versions"
    __table_args__ = (
        sa.UniqueConstraint("agent_id", "version_number", name="uq_agent_versions_agent_number"),
    )

    agent_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("agents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    snapshot: Any = Column(JSON, nullable=False)
    # What made the version: create, update, restore, baseline (the state
    # found before a save when it was not the latest version), copy.
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    # The version a restore went back to.
    restored_from: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # The fields that differ from the version before it.
    changed_fields: Any = Column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=sa.text("(CURRENT_TIMESTAMP)"),
        nullable=False,
    )
