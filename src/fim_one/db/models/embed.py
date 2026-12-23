"""Embed keys and the sessions issued with them.

An :class:`EmbedKey` lets a host system (a contract register, a ticket desk)
put a FIM One chat in its own pages. It belongs to one organization, names
the agents the embedded chat may use and the origins allowed to frame it.
The host's backend presents the key to exchange a host user for a
short-lived embed token; the host's browser never sees the key.

Each key has its own identity provider row of type ``embed``: the host's
users are linked to local accounts through ``external_identities`` under
it, so the same host user id under two keys is two different people.

An :class:`EmbedGrant` is the server-side half of one embed token: who it
was issued to and the permissions the host declared for that user. The
token names the grant; the grant cannot be changed from the browser.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, String, func
from sqlalchemy.orm import Mapped, mapped_column

from fim_one.db.base import Base, TimestampMixin, UUIDPKMixin

# Prefix of the secret a host backend presents (``Authorization: Bearer``).
EMBED_KEY_PREFIX = "femb_"


class EmbedKey(UUIDPKMixin, TimestampMixin, Base):
    __tablename__ = "embed_keys"

    org_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    # First characters of the secret, shown in lists; the secret itself is
    # stored only as its SHA-256.
    key_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    # The agents an embedded chat may use (ids, all of the key's organization).
    agent_ids: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    # Origins (``https://host.example.com``) allowed to frame the chat.
    allowed_origins: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=sa.text("TRUE")
    )
    # The identity provider the host's users are linked under.
    provider_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("identity_providers.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    created_by: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class EmbedGrant(UUIDPKMixin, Base):
    __tablename__ = "embed_grants"

    embed_key_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("embed_keys.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # The host's id for the user, as the host sent it.
    host_subject: Mapped[str] = mapped_column(String(255), nullable=False)
    # The permissions the host declared for this user: ``{"tools": [...]}``,
    # or ``None`` when it declared none (the agents' own permissions apply).
    permissions: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
