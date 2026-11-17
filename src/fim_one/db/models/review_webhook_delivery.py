"""One review request sent to an organization's review webhook."""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy import DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from fim_one.db.base import Base


class ReviewWebhookDelivery(Base):
    """A review request the platform sent out, and whether its answer was used.

    The outside approval system answers with the request's ``delivery_id``
    (``fim_one.web.review_webhook``). Only the latest request of a resource
    that has not been answered yet is accepted, once: an answer to an
    earlier request (the resource was resubmitted or edited since) is not.
    Rows go with their organization.
    """

    __tablename__ = "review_webhook_deliveries"
    __table_args__ = (
        sa.Index(
            "ix_review_webhook_deliveries_resource",
            "org_id",
            "resource_type",
            "resource_id",
            "created_at",
        ),
    )

    delivery_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    resource_type: Mapped[str] = mapped_column(String(30), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(36), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
