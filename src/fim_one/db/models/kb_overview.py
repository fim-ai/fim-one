"""KBOverview ORM model: the generated, read-only overview of a knowledge base."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from fim_one.db.base import Base, TimestampMixin, UUIDPKMixin


class KBOverview(UUIDPKMixin, TimestampMixin, Base):
    """The last overview generated for a knowledge base: at most one per knowledge base.

    Written by ``POST /api/knowledge-bases/{id}/overview/generate`` from
    :mod:`fim_one.rag.overview`, replaced on every regeneration and never
    edited. It goes with the knowledge base (``ON DELETE CASCADE``).
    """

    __tablename__ = "kb_overviews"
    __table_args__ = (UniqueConstraint("kb_id", name="uq_kb_overviews_kb_id"),)

    kb_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("knowledge_bases.id", ondelete="CASCADE"), nullable=False
    )
    # A page of plain text about what the knowledge base holds.
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    # The document index: ``[{"id", "filename", "summary", "keywords": [...]}]``.
    documents: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False)
    # The links between documents: ``[{"source", "target", "shared": [...]}]``,
    # ``source`` and ``target`` being document ids of the index.
    links: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False)
    # How many documents the overview was made from, and how many ready
    # documents the knowledge base held at that moment.
    documents_used: Mapped[int] = mapped_column(Integer, nullable=False)
    documents_total: Mapped[int] = mapped_column(Integer, nullable=False)
    model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
