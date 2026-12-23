"""KBRetrievalEvent ORM model: one row per search of one knowledge base."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from fim_one.db.base import Base


def _now() -> datetime:
    return datetime.now(UTC)


class KBRetrievalEvent(Base):
    """What one search of a knowledge base returned.

    Written by :mod:`fim_one.rag.retrieval_log` each time
    ``KnowledgeBaseManager.retrieve`` reads a knowledge base. The row
    belongs to the knowledge base and goes with it (``ON DELETE CASCADE``),
    which is also how it goes when the owner's account is deleted. It names
    no user: a search made through a shared agent is counted for the
    knowledge base, not for the person who asked, and its text is not
    kept. Rows older than 90 days are removed by the retention sweep.
    """

    __tablename__ = "kb_retrieval_events"
    __table_args__ = (Index("ix_kb_retrieval_events_kb_created", "kb_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_now,
        server_default=text("(CURRENT_TIMESTAMP)"),
    )
    kb_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("knowledge_bases.id", ondelete="CASCADE"), nullable=False
    )
    # Where the search came from: ``agent`` (a retrieval tool in a chat or
    # agent run), ``workflow`` (a knowledge retrieval step), ``kb_test``
    # (the retrieval test on the knowledge base page) or ``kb_chat`` (the
    # page's AI assistant).
    entry: Mapped[str] = mapped_column(String(20), nullable=False)
    # The search text, cut to ``QUERY_MAX_CHARS``, for the owner's own
    # entries (``kb_test``, ``kb_chat``); empty for the others, which can
    # carry what someone else asked.
    query: Mapped[str] = mapped_column(Text, nullable=False)
    result_count: Mapped[int] = mapped_column(Integer, nullable=False)
    # The best result's relevance on the 0-1 scale; empty with no results.
    top_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    # What kind of score ``top_score`` is: ``rerank`` (a reranker's
    # relevance), ``dense`` (vector similarity), ``fts`` (full-text) or
    # ``hybrid`` (fused, not reranked: the better of the dense and
    # full-text scores). Only a ``rerank`` score is compared to the
    # zero-hit threshold.
    score_source: Mapped[str] = mapped_column(
        String(10), nullable=False, default="hybrid", server_default="hybrid"
    )
    zero_hit: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("FALSE")
    )
