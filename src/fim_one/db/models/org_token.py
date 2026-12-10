"""Organization tokens: a calling system acting as an organization.

An :class:`OrgToken` belongs to one organization and lets a system call the
platform's chat surface as that organization (``web/org_tokens.py``). Each
token acts through its own account (``service_user_id``): an account no one
signs in to, a member of the organization, placed in a department when the
token is limited to one. The account owns the conversations the token
creates and is what usage is recorded against; the organization is recorded
with every usage row. What the token consumes counts against the token quota
of the member who created it (``created_by``): a token has no quota of its
own to spend. The token's row survives its creator, but a token whose
creator was deleted (``created_by`` is then empty) or is switched off
refuses turns until it is created anew
(``web/services/quota_backend.py``).

The secret (``fimorg_…``) is stored only as its SHA-256 and shown once, when
the token is created or rotated.
"""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from fim_one.db.base import Base, TimestampMixin, UUIDPKMixin

# Prefix of the secret a calling system presents (``Authorization: Bearer``).
ORG_TOKEN_PREFIX = "fimorg_"


class OrgToken(UUIDPKMixin, TimestampMixin, Base):
    __tablename__ = "org_tokens"

    org_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    # First characters of the secret, shown in lists.
    key_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    # The account the token acts through.
    service_user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    # The organization's agents the token may run (ids).
    agent_ids: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    # Requests per minute and requests at once; ``None`` is the instance default.
    rate_limit_per_minute: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_concurrent: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=sa.text("TRUE")
    )
    created_by: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    total_requests: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
