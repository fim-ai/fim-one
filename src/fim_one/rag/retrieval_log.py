"""The record of knowledge base searches, and the statistics read from it.

:func:`record_retrieval` writes one ``kb_retrieval_events`` row per search
of one knowledge base; ``KnowledgeBaseManager.retrieve`` calls it, so every
entry point (agent tools, the workflow step, the knowledge base page) is
covered in one place. :func:`retrieval_stats` reads the rows back for the
knowledge base's owner.

Search text is kept only for the owner's own entries
(:data:`OWNER_ENTRIES`: the retrieval test and the AI assistant on the
knowledge base page). A search through an agent or a workflow can carry
what someone else asked, so its row holds the counts and the score and an
empty text. Rows are removed after 90 days by the retention sweep
(``core/audit/retention.py``).

Zero-hit rule: a search is a zero-hit when it returned no chunk, or when
a reranker scored its results and the best of them is below
:data:`ZERO_HIT_MIN_SCORE`. Only a reranker's score is an absolute
relevance: a vector similarity is ``1 / (1 + distance)``, whose value for
unrelated text depends on the distance metric (0.2 to 0.33 in practice),
and a full-text score is small for a common word that matches well. Those searches are zero-hits only when
they return nothing; their best score is still recorded, with what kind of
score it is (``score_source``).
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, TypeVar

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core.audit.retention import KB_SEARCH_RETENTION_DAYS
from fim_one.rag.base import Document

T = TypeVar("T")

logger = logging.getLogger(__name__)

__all__ = [
    "ENTRIES",
    "MAX_WINDOW_DAYS",
    "OWNER_ENTRIES",
    "QUERY_MAX_CHARS",
    "SCORE_SOURCES",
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
# The entries only the knowledge base's owner can search through: the ones
# whose search text is kept.
OWNER_ENTRIES = ("kb_test", "kb_chat")
# What kind of score a row's best score is; anything else is stored as ``hybrid``.
SCORE_SOURCES = ("rerank", "dense", "fts", "hybrid")
# The longest period the statistics cover (rows older than that are removed
# by the retention sweep), and how many zero-hit search texts they list.
MAX_WINDOW_DAYS = KB_SEARCH_RETENTION_DAYS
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


def merge_by_score(found: Sequence[tuple[T, Document]], top_k: int) -> list[T]:
    """The best *top_k* of what several knowledge bases returned.

    Knowledge bases searched in different modes score on different scales:
    a rank-fusion value is always below a dense or full-text score. When
    both kinds are present the results are compared by :func:`relevance`.
    """
    fused = {doc.rank_fused for _, doc in found}

    def key(pair: tuple[T, Document]) -> float:
        doc = pair[1]
        return (relevance(doc) if len(fused) > 1 else doc.score) or 0.0

    return [item for item, _ in sorted(found, key=key, reverse=True)[:top_k]]


def _top_score(documents: Sequence[Document]) -> float | None:
    scores = [s for s in (relevance(doc) for doc in documents) if s is not None]
    return max(scores) if scores else None


def is_zero_hit(result_count: int, top_score: float | None, score_source: str) -> bool:
    """Whether a search with these results counts as a zero-hit.

    No result always does. A best score below the threshold does only when
    it is a reranker's (see the module docstring).
    """
    if result_count == 0:
        return True
    return score_source == "rerank" and top_score is not None and top_score < ZERO_HIT_MIN_SCORE


async def record_retrieval(
    *,
    kb_id: str,
    entry: str,
    query: str,
    documents: Sequence[Document],
    score_source: str = "hybrid",
    created_at: datetime | None = None,
) -> None:
    """Record one search of *kb_id*, in a session and transaction of its own.

    Never raises: a search whose record could not be written still returns
    its results. The search text is stored only for :data:`OWNER_ENTRIES`
    (cut to :data:`QUERY_MAX_CHARS`, without NUL characters, which
    PostgreSQL refuses in text); any other entry stores an empty text.
    """
    name = entry if entry in ENTRIES else "agent"
    text = ""
    if name in OWNER_ENTRIES:
        text = " ".join(query.replace("\x00", "").split())[:QUERY_MAX_CHARS]
    top = _top_score(documents)
    source = score_source if score_source in SCORE_SOURCES else "hybrid"
    try:
        from fim_one.db import create_session
        from fim_one.db.models.kb_retrieval_event import KBRetrievalEvent

        async with create_session() as db:
            db.add(
                KBRetrievalEvent(
                    kb_id=kb_id,
                    entry=name,
                    query=text,
                    result_count=len(documents),
                    top_score=top,
                    score_source=source,
                    zero_hit=is_zero_hit(len(documents), top, source),
                    created_at=created_at or datetime.now(UTC),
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
    # ``{"query": text, "count": n, "last_at": iso}``, most frequent first:
    # the owner's own zero-hit searches (see :data:`OWNER_ENTRIES`).
    zero_hit_queries: list[dict[str, Any]]
    # ``{"score_source": name, "total": n}``, most searches first. With no
    # ``rerank`` row, only searches that returned nothing were zero-hits.
    by_score_source: list[dict[str, Any]]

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
            "retention_days": KB_SEARCH_RETENTION_DAYS,
            "daily": self.daily,
            "by_entry": self.by_entry,
            "by_score_source": self.by_score_source,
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

    by_score_source = [
        {"score_source": str(name), "total": int(total)}
        for name, total in (
            await db.execute(
                select(Event.score_source, func.count())
                .where(*window)
                .group_by(Event.score_source)
                .order_by(func.count().desc(), Event.score_source)
            )
        ).all()
    ]

    latest = func.max(Event.created_at)
    zero_hit_queries = [
        {"query": str(text), "count": int(count), "last_at": _iso(last_at)}
        for text, count, last_at in (
            await db.execute(
                select(Event.query, func.count(), latest)
                # Rows of the owner's own searches: the others hold no text.
                .where(*window, Event.zero_hit.is_(True), Event.query != "")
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
        by_score_source=by_score_source,
    )
