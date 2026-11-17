"""OAuth 2 tokens a user obtained for a connector or an MCP server.

One row per user and resource. ``access_token`` and ``refresh_token`` are
encrypted at rest and never returned by the API. While an authorization is
under way the row also holds the flow: the SHA-256 of its ``state`` (the
value itself is never stored), the PKCE verifier (encrypted) and when the
flow expires. The callback finds the row by the state's hash and accepts it
only from the user the row belongs to.

``resource_id`` is a plain id: the resource is either a connector or an MCP
server (``resource_type``). Deleting the resource deletes its rows
(:func:`fim_one.core.oauth2.store.forget_resource`); deleting the user
deletes them by the foreign key's cascade.
"""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy import DateTime, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from fim_one.core.security.encryption import EncryptedString
from fim_one.db.base import Base, TimestampMixin, UUIDPKMixin

__all__ = ["OAuthToken"]


class OAuthToken(UUIDPKMixin, TimestampMixin, Base):
    __tablename__ = "oauth_tokens"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "resource_type", "resource_id", name="uq_oauth_tokens_user_resource"
        ),
        sa.Index("ix_oauth_tokens_resource", "resource_type", "resource_id"),
    )

    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # "connector" or "mcp_server".
    resource_type: Mapped[str] = mapped_column(String(20), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(36), nullable=False)

    access_token: Mapped[str | None] = mapped_column(EncryptedString(), nullable=True)
    refresh_token: Mapped[str | None] = mapped_column(EncryptedString(), nullable=True)
    token_type: Mapped[str | None] = mapped_column(String(40), nullable=True)
    scope: Mapped[str | None] = mapped_column(Text, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # The authorization in progress, if any.
    flow_state_hash: Mapped[str | None] = mapped_column(
        String(64), nullable=True, unique=True
    )
    flow_verifier: Mapped[str | None] = mapped_column(EncryptedString(), nullable=True)
    flow_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
