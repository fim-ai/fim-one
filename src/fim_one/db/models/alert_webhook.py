"""AlertWebhook ORM model: an address platform alerts are POSTed to."""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy import JSON, Boolean, DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from fim_one.core.security.encryption import EncryptedString
from fim_one.db.base import Base, TimestampMixin, UUIDPKMixin


class AlertWebhook(UUIDPKMixin, TimestampMixin, Base):
    """One receiver of platform alerts, configured by a platform administrator.

    ``url`` and ``secret`` are encrypted at rest and never returned by the
    API. ``categories`` lists the alert categories it receives
    (:data:`fim_one.web.alerts.CATEGORIES`). The ``last_delivery_*``
    columns describe the latest delivery; every delivery is also an
    ``alert_webhook.delivery`` audit event.

    No column refers to a user: who changed what is in the audit log.
    """

    __tablename__ = "alert_webhooks"

    name: Mapped[str] = mapped_column(String(100), nullable=False)
    url: Mapped[str] = mapped_column(EncryptedString(), nullable=False)
    # The HMAC-SHA256 key requests are signed with; no signature without it.
    secret: Mapped[str | None] = mapped_column(EncryptedString(), nullable=True)
    categories: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=sa.text("TRUE")
    )
    last_delivery_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_delivery_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    last_delivery_error: Mapped[str | None] = mapped_column(String(300), nullable=True)
