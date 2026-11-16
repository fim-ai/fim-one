"""The record of knowledge base searches, and the statistics read from it.

:func:`record_retrieval` writes one ``kb_retrieval_events`` row per search
of one knowledge base; ``KnowledgeBaseManager.retrieve`` calls it, so every
entry point (agent tools, the workflow step, the knowledge base page) is
covered in one place. :func:`retrieval_stats` reads the rows back for the
knowledge base's owner.

Zero-hit rule: a search is a zero-hit when it returned no chunk, or when
its best chunk's relevance is below :data:`ZERO_HIT_MIN_SCORE`. Relevance
is the score a threshold can be compared against (:func:`relevance`): the
reranker's, the dense or the full-text score; for a rank-fused hybrid
result, the better of its dense and full-text scores.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.rag.base import Document

logger = logging.getLogger(__name__)

__all__ = [
    "ENTRIES",
    "MAX_WINDOW_DAYS",
    "QUERY_MAX_CHARS",
    "TOP_ZERO_HIT_QUERIES",
    "ZERO_HIT_MIN_SCORE",
    "RetrievalStats",
    "record_retrieval",
    "relevance",
    "retrieval_stats",
]

# How much of a search text is kept.
QUERY_MAX_CHARS = 500
# Below this best relevance a search counts as a zero-hit. The same value
# the grounding pipeline drops chunks at.
ZERO_HIT_MIN_SCORE = 0.3
# The entry points a row can name; anything else is stored as ``agent``.
ENTRIES = ("agent", "workflow", "kb_test", "kb_chat")
# The longest period the statistics cover, and how many zero-hit search
# texts they list.
MAX_WINDOW_DAYS = 90
TOP_ZERO_HIT_QUERIES = 20


def relevance(doc: Document) -> float | None:
    """The score of *doc* that a threshold can be compared against.

    Reranked, dense and full-text scores are absolute relevances. A hybrid
    result that was never reranked carries a rank-fusion value instead
    (at most about 0.033), so the better of its dense and full-text scores
    stands in for it.
    """
    if not doc.rank_fused:
        return doc.score
    known = [s for s in (doc.vector_score, doc.fts_score) if s is not None]
    return max(known) if known else None


def _top_score(documents: Sequence[Document]) -> float | None:
    scores = [s for s in (relevance(doc) for doc in documents) if s is not None]
    return max(scores) if scores else None


def is_zero_hit(result_count: int, top_score: float | None) -> bool:
    """Whether a search with these results counts as a zero-hit."""
    if result_count == 0:
        return True
    return top_score is not None and top_score < ZERO_HIT_MIN_SCORE


async def record_retrieval(
    *, kb_id: str, entry: str, query: str, documents: Sequence[Document]
) -> None:
    """Record one search of *kb_id*, in a session and transaction of its own.

    Never raises: a search whose record could not be written still returns
    its results. A blank search text is not recorded.
    """
    text = " ".join(query.split())[:QUERY_MAX_CHARS]
    if not text:
        return
    top = _top_score(documents)
    try:
        from fim_one.db import create_session
        from fim_one.db.models.kb_retrieval_event import KBRetrievalEvent

        async with create_session() as db:
            db.add(
                KBRetrievalEvent(
                    kb_id=kb_id,
                    entry=entry if entry in ENTRIES else "agent",
                    query=text,
                    result_count=len(documents),
                    top_score=top,
                    zero_hit=is_zero_hit(len(documents), top),
                )
            )
            await db.commit()
    except Exception:
        logger.warning("Retrieval of knowledge base %s was not recorded", kb_id, exc_info=True)


@dataclass(frozen=True)
class RetrievalStats:
    """What a knowledge base was searched for over a period."""

    days: int
    total: int
    zero_hits: int
    # ``{"date": "YYYY-MM-DD", "total": n, "zero_hits": n}`` for every UTC
    # day of the period, oldest first, including the days with no search.
    daily: list[dict[str, Any]]
    # ``{"entry": name, "total": n, "zero_hits": n}``, most searches first.
    by_entry: list[dict[str, Any]]
    # ``{"query": text, "count": n, "last_at": iso}``, most frequent first.
    zero_hit_queries: list[dict[str, Any]]

    @property
    def zero_hit_rate(self) -> float:
        return self.zero_hits / self.total if self.total else 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "days": self.days,
            "total": self.total,
            "zero_hits": self.zero_hits,
            "zero_hit_rate": self.zero_hit_rate,
            "zero_hit_min_score": ZERO_HIT_MIN_SCORE,
            "query_max_chars": QUERY_MAX_CHARS,
            "zero_hit_queries_limit": TOP_ZERO_HIT_QUERIES,
            "daily": self.daily,
            "by_entry": self.by_entry,
            "zero_hit_queries": self.zero_hit_queries,
        }


def _iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()
    return str(value) if value is not None else None


async def retrieval_stats(
    db: AsyncSession, kb_id: str, days: int, *, today: date | None = None
) -> RetrievalStats:
    """The searches of *kb_id* over the last *days* UTC days, today included.

    The caller has already checked that the reader may manage the
    knowledge base.
    """
    from fim_one.db.dates import utc_date
    from fim_one.db.models.kb_retrieval_event import KBRetrievalEvent as Event

    days = max(1, min(days, MAX_WINDOW_DAYS))
    last = today or datetime.now(UTC).date()
    first = last - timedelta(days=days - 1)
    since = datetime(first.year, first.month, first.day, tzinfo=UTC)
    window = (Event.kb_id == kb_id, Event.created_at >= since)
    zero = func.coalesce(func.sum(case((Event.zero_hit.is_(True), 1), else_=0)), 0)

    day = utc_date(Event.created_at)
    per_day = {
        str(found): (int(total), int(zeros))
        for found, total, zeros in (
            await db.execute(select(day, func.count(), zero).where(*window).group_by(day))
        ).all()
    }
    daily: list[dict[str, Any]] = []
    searched = zero_hits = 0
    for offset in range(days):
        key = (first + timedelta(days=offset)).isoformat()
        total, zeros = per_day.get(key, (0, 0))
        daily.append({"date": key, "total": total, "zero_hits": zeros})
        searched += total
        zero_hits += zeros

    by_entry = [
        {"entry": str(name), "total": int(total), "zero_hits": int(zeros)}
        for name, total, zeros in (
            await db.execute(
                select(Event.entry, func.count(), zero)
                .where(*window)
                .group_by(Event.entry)
                .order_by(func.count().desc(), Event.entry)
            )
        ).all()
    ]

    latest = func.max(Event.created_at)
    zero_hit_queries = [
        {"query": str(text), "count": int(count), "last_at": _iso(last_at)}
        for text, count, last_at in (
            await db.execute(
                select(Event.query, func.count(), latest)
                .where(*window, Event.zero_hit.is_(True))
                .group_by(Event.query)
                .order_by(func.count().desc(), latest.desc(), Event.query)
                .limit(TOP_ZERO_HIT_QUERIES)
            )
        ).all()
    ]

    return RetrievalStats(
        days=days,
        total=searched,
        zero_hits=zero_hits,
        daily=daily,
        by_entry=by_entry,
        zero_hit_queries=zero_hit_queries,
    )
