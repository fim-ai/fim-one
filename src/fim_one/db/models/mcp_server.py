"""MCPServer ORM model."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy import JSON, Boolean, Column, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from fim_one.core.security.encryption import EncryptedJSON
from fim_one.db.base import Base, TimestampMixin, UUIDPKMixin

if TYPE_CHECKING:
    from .user import User

__all__ = ["MCPServer"]


class MCPServer(UUIDPKMixin, TimestampMixin, Base):
    __tablename__ = "mcp_servers"

    user_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("users.id"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    transport: Mapped[str] = mapped_column(String(20), default="stdio")
    command: Mapped[str | None] = mapped_column(String(500), nullable=True)
    args: Any = Column(JSON, nullable=True)
    env: Any = Column(EncryptedJSON, nullable=True)
    url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    working_dir: Mapped[str | None] = mapped_column(String(500), nullable=True)
    headers: Any = Column(EncryptedJSON, nullable=True)  # dict[str, str] for SSE/Streamable HTTP
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    tool_count: Mapped[int] = mapped_column(Integer, default=0)
    visibility: Mapped[str] = mapped_column(
        String(20), nullable=False, default="personal", server_default="personal"
    )
    org_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("organizations.id"), nullable=True, index=True
    )
    allow_fallback: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, server_default=sa.text("FALSE")
    )

    forked_from: Mapped[str | None] = mapped_column(String(36), nullable=True)

    # "none" or "oauth2". An OAuth 2 server is sent each user's own access
    # token (``oauth_tokens``); ``oauth_config`` holds the client and its
    # endpoints (``fim_one.core.oauth2.config``), encrypted for the secret.
    auth_type: Mapped[str] = mapped_column(
        String(20), nullable=False, default="none", server_default="none"
    )
    oauth_config: Any = Column(EncryptedJSON, nullable=True)
    # Names of the server's tools (as ``tools/list`` gives them) that are not
    # offered to the model, in a workflow step or anywhere else.
    disabled_tools: Any = Column(JSON, nullable=True)
    # Seconds one tool call may wait for its result; ``None`` leaves it to
    # the caller's own limit.
    tool_timeout_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Connection attempts in a row that failed; back to 0 on the next success.
    connect_failures: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )

    # Publish review fields
    publish_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    reviewed_by: Mapped[str | None] = mapped_column(String(36), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    review_note: Mapped[str | None] = mapped_column(Text, nullable=True)

    user: Mapped[User | None] = relationship(back_populates="mcp_servers", lazy="raise")
