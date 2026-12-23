"""Knowledge base searches are recorded and summed up for the owner.

``KnowledgeBaseManager.retrieve`` leaves one ``kb_retrieval_events`` row
per search of a knowledge base; ``GET /api/knowledge-bases/{id}/retrieval-stats``
reads them back for the owner only. The rows go with the knowledge base
and with the owner's account.

Runs on SQLite, and on PostgreSQL as well when ``FIM_TEST_PG_URL`` points
at an empty throwaway database. The migration ``t04m2a1b2c3d`` is run up,
again, down and up on both.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import os
import tempfile
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import make_url, select, text

import fim_one
import fim_one.db.models  # register all models with metadata
from fim_one.core import utils as core_utils
from fim_one.db import create_session, init_db, shutdown_db
from fim_one.db.base import Base
from fim_one.db.models import KBRetrievalEvent, KnowledgeBase, Organization, OrgMembership, User
from fim_one.rag import manager as manager_mod
from fim_one.rag.base import Document
from fim_one.rag.manager import KnowledgeBaseManager
from fim_one.rag.retrieval_log import (
    MAX_WINDOW_DAYS,
    QUERY_MAX_CHARS,
    TOP_ZERO_HIT_QUERIES,
    ZERO_HIT_MIN_SCORE,
    is_zero_hit,
    merge_by_score,
    record_retrieval,
    relevance,
    retrieval_stats,
)
from fim_one.web import create_app
from fim_one.web.auth import create_access_token
from fim_one.web.services.user_deletion import purge_user_data

from .usage.harness import Usage, usage  # noqa: F401
from .usage.provider import Provider, provider  # noqa: F401

_PG = os.environ.get("FIM_TEST_PG_URL")
_MIGRATION = "fim_one.migrations.versions.t04m2a1b2c3d_kb_retrieval_events"
_SCORE_SOURCE_MIGRATION = "fim_one.migrations.versions.t04m2e1b2c3d_kb_retrieval_score_source"
_TABLE = "kb_retrieval_events"
_INDEX = "ix_kb_retrieval_events_kb_created"


def _backends() -> list[Any]:
    return [
        pytest.param("sqlite", id="sqlite"),
        pytest.param(
            "postgresql",
            id="postgresql",
            marks=pytest.mark.skipif(not _PG, reason="FIM_TEST_PG_URL not set"),
        ),
    ]


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture(params=_backends())
async def db_env(request: pytest.FixtureRequest) -> AsyncIterator[str]:
    """The application's database, empty, with every table."""
    prev_url = os.environ.get("DATABASE_URL")
    path: str | None = None
    if request.param == "postgresql":
        assert _PG is not None
        url = make_url(_PG).set(drivername="postgresql+asyncpg")
        os.environ["DATABASE_URL"] = url.render_as_string(hide_password=False)
    else:
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{path}"
    await init_db()

    from fim_one.db import engine as engine_mod

    assert engine_mod._engine is not None
    async with engine_mod._engine.begin() as conn:
        if request.param == "postgresql":
            await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield request.param
    finally:
        if request.param == "postgresql":
            async with engine_mod._engine.begin() as conn:
                await conn.run_sync(Base.metadata.drop_all)
        await shutdown_db()
        if prev_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = prev_url
        if path is not None:
            os.unlink(path)


@pytest.fixture(scope="module")
def app() -> FastAPI:
    return create_app()


@pytest_asyncio.fixture()
async def client(app: FastAPI, db_env: str) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://api.test") as c:
        yield c


async def _user(*, is_admin: bool = False) -> tuple[User, dict[str, str]]:
    async with create_session() as session:
        user = User(
            id=str(uuid.uuid4()),
            email=f"{uuid.uuid4().hex[:8]}@example.com",
            username=f"u_{uuid.uuid4().hex[:8]}",
            password_hash="x",
            is_active=True,
            is_admin=is_admin,
        )
        session.add(user)
        await session.commit()
    token = create_access_token(user.id, user.email or "")
    return user, {"Authorization": f"Bearer {token}"}


async def _kb(owner: User, *, org_id: str | None = None) -> str:
    async with create_session() as session:
        kb = KnowledgeBase(id=str(uuid.uuid4()), user_id=owner.id, name="Handbook", org_id=org_id)
        session.add(kb)
        await session.commit()
        return kb.id


async def _org(owner: User, *members: User) -> str:
    async with create_session() as session:
        org = Organization(
            id=str(uuid.uuid4()),
            name=f"org-{uuid.uuid4().hex[:6]}",
            slug=f"org-{uuid.uuid4().hex[:8]}",
            owner_id=owner.id,
        )
        session.add(org)
        await session.flush()
        session.add(OrgMembership(org_id=org.id, user_id=owner.id, role="owner"))
        for member in members:
            session.add(OrgMembership(org_id=org.id, user_id=member.id, role="member"))
        await session.commit()
        return org.id


async def _settle() -> None:
    """Let the records of the searches made so far be written."""
    for _ in range(50):
        pending = [task for task in core_utils._BACKGROUND_TASKS if not task.done()]
        if not pending:
            return
        await asyncio.wait(pending, timeout=5)


async def _events(kb_id: str) -> list[KBRetrievalEvent]:
    await _settle()
    async with create_session() as session:
        rows = await session.execute(
            select(KBRetrievalEvent)
            .where(KBRetrievalEvent.kb_id == kb_id)
            .order_by(KBRetrievalEvent.created_at, KBRetrievalEvent.id)
        )
        return list(rows.scalars().all())


async def _add_event(
    kb_id: str,
    query: str,
    *,
    zero_hit: bool = False,
    entry: str = "agent",
    at: datetime | None = None,
    score_source: str = "hybrid",
) -> None:
    async with create_session() as session:
        session.add(
            KBRetrievalEvent(
                kb_id=kb_id,
                entry=entry,
                query=query,
                result_count=0 if zero_hit else 3,
                top_score=None if zero_hit else 0.8,
                zero_hit=zero_hit,
                score_source=score_source,
                created_at=at or datetime.now(UTC),
            )
        )
        await session.commit()


def _doc(score: float | None, **kwargs: Any) -> Document:
    return Document(content=f"chunk {uuid.uuid4().hex[:6]}", score=score, **kwargs)


def _manager(
    monkeypatch: pytest.MonkeyPatch,
    results: list[Document] | Exception,
    *,
    reranker: Any = None,
) -> KnowledgeBaseManager:
    """A manager whose retrievers return *results* without a vector store."""

    async def _retrieve(self: Any, query: str, *, top_k: int = 5) -> list[Document]:
        if isinstance(results, Exception):
            raise results
        return results[:top_k]

    for name in ("HybridRetriever", "DenseRetriever", "FTSRetriever"):
        monkeypatch.setattr(getattr(manager_mod, name), "retrieve", _retrieve)
    return KnowledgeBaseManager(store=object(), embedding=object(), reranker=reranker)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# The zero-hit rule
# ---------------------------------------------------------------------------


class TestZeroHitRule:
    @pytest.mark.parametrize("source", ["rerank", "dense", "fts", "hybrid"])
    def test_no_result_is_a_zero_hit(self, source: str) -> None:
        assert is_zero_hit(0, None, source)

    def test_a_rerankers_best_score_below_the_threshold_is_a_zero_hit(self) -> None:
        assert is_zero_hit(3, ZERO_HIT_MIN_SCORE - 0.01, "rerank")

    def test_a_rerankers_best_score_at_the_threshold_is_a_hit(self) -> None:
        assert not is_zero_hit(3, ZERO_HIT_MIN_SCORE, "rerank")

    @pytest.mark.parametrize("source", ["dense", "fts", "hybrid"])
    def test_any_other_score_is_never_compared_to_the_threshold(self, source: str) -> None:
        # A full-text score for a common word that matched five chunks.
        assert not is_zero_hit(5, 0.069, source)
        assert not is_zero_hit(1, 0.0, source)

    def test_results_without_a_score_are_a_hit(self) -> None:
        assert not is_zero_hit(2, None, "rerank")

    def test_a_rank_fused_score_is_not_compared_to_the_threshold(self) -> None:
        fused = _doc(0.03, rank_fused=True, vector_score=0.7, fts_score=0.2)
        assert relevance(fused) == 0.7
        assert relevance(_doc(0.03, rank_fused=True)) is None
        assert relevance(_doc(0.42)) == 0.42


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------


class TestResultsOfSeveralKnowledgeBases:
    def test_different_modes_are_compared_by_relevance(self) -> None:
        hybrid = Document(content="best", score=0.03, vector_score=0.9, rank_fused=True)
        dense = [Document(content=f"d{i}", score=0.5 - i / 10) for i in range(3)]
        found = [(doc.content, doc) for doc in [*dense, hybrid]]
        assert merge_by_score(found, 2) == ["best", "d0"]

    def test_hybrid_results_alone_keep_their_fused_order(self) -> None:
        first = Document(content="a", score=0.033, vector_score=0.4, rank_fused=True)
        second = Document(content="b", score=0.031, vector_score=0.9, rank_fused=True)
        assert merge_by_score([("b", second), ("a", first)], 5) == ["a", "b"]

    def test_a_result_without_a_score_comes_last(self) -> None:
        found = [("none", Document(content="n")), ("low", Document(content="l", score=0.1))]
        assert merge_by_score(found, 5) == ["low", "none"]


class TestRecording:
    async def test_a_search_leaves_one_row(
        self, db_env: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owner, _ = await _user()
        kb_id = await _kb(owner)
        manager = _manager(monkeypatch, [_doc(0.9), _doc(0.5)])

        found = await manager.retrieve(
            "  annual   leave\npolicy ", kb_id=kb_id, user_id=owner.id, entry="kb_test"
        )

        assert len(found) == 2
        (event,) = await _events(kb_id)
        assert event.entry == "kb_test"
        assert event.query == "annual leave policy"
        assert event.result_count == 2
        assert event.top_score == pytest.approx(0.9)
        assert (event.score_source, event.zero_hit) == ("hybrid", False)
        assert event.created_at is not None

    async def test_the_entry_defaults_to_agent(
        self, db_env: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owner, _ = await _user()
        kb_id = await _kb(owner)
        await _manager(monkeypatch, [_doc(0.9)]).retrieve("q", kb_id=kb_id, user_id=owner.id)
        (event,) = await _events(kb_id)
        assert event.entry == "agent"

    async def test_an_unknown_entry_is_stored_as_agent(self, db_env: str) -> None:
        owner, _ = await _user()
        kb_id = await _kb(owner)
        await record_retrieval(kb_id=kb_id, entry="x" * 50, query="q", documents=[])
        (event,) = await _events(kb_id)
        assert event.entry == "agent"

    async def test_no_result_is_recorded_as_a_zero_hit(
        self, db_env: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owner, _ = await _user()
        kb_id = await _kb(owner)
        assert await _manager(monkeypatch, []).retrieve("ghost", kb_id=kb_id, user_id=owner.id) == []
        (event,) = await _events(kb_id)
        assert (event.result_count, event.top_score, event.zero_hit) == (0, None, True)

    async def test_weak_reranked_results_are_recorded_as_a_zero_hit(
        self, db_env: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owner, _ = await _user()
        kb_id = await _kb(owner)
        # Reranked results carry the reranker's score, not a rank-fusion one.
        await _manager(monkeypatch, [_doc(0.1), _doc(0.05)], reranker=object()).retrieve(
            "weak", kb_id=kb_id, user_id=owner.id
        )
        (event,) = await _events(kb_id)
        assert (event.result_count, event.score_source, event.zero_hit) == (2, "rerank", True)

    @pytest.mark.parametrize(
        ("mode", "docs"),
        [
            # An unrelated vector scores 1 / (1 + 2) at worst.
            ("dense", [Document(content="a", score=0.333)]),
            # A common word: five matches, a small full-text score.
            ("fts", [Document(content=f"c{i}", score=0.069 - i / 1000) for i in range(5)]),
            ("hybrid", [Document(content="a", score=0.016, rank_fused=True, vector_score=0.333)]),
        ],
    )
    async def test_weak_results_that_were_not_reranked_are_a_hit(
        self, db_env: str, monkeypatch: pytest.MonkeyPatch, mode: str, docs: list[Document]
    ) -> None:
        owner, _ = await _user()
        kb_id = await _kb(owner)
        await _manager(monkeypatch, docs).retrieve("q", kb_id=kb_id, user_id=owner.id, mode=mode)
        (event,) = await _events(kb_id)
        assert (event.score_source, event.zero_hit) == (mode, False)
        assert event.top_score is not None and event.top_score < 0.34

    @pytest.mark.parametrize(
        ("mode", "reranker", "source"),
        [
            ("dense", object(), "dense"),
            ("fts", None, "fts"),
            ("hybrid", None, "hybrid"),
            # Nothing came back, so nothing was reranked.
            ("hybrid", object(), "hybrid"),
        ],
    )
    async def test_no_result_is_a_zero_hit_from_any_source(
        self, db_env: str, monkeypatch: pytest.MonkeyPatch, mode: str, reranker: Any, source: str
    ) -> None:
        owner, _ = await _user()
        kb_id = await _kb(owner)
        await _manager(monkeypatch, [], reranker=reranker).retrieve(
            "ghost", kb_id=kb_id, user_id=owner.id, mode=mode
        )
        (event,) = await _events(kb_id)
        assert (event.score_source, event.zero_hit) == (source, True)

    async def test_a_reranker_that_failed_leaves_a_hybrid_score(
        self, db_env: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owner, _ = await _user()
        kb_id = await _kb(owner)
        fused = _doc(0.016, rank_fused=True, vector_score=0.4)
        await _manager(monkeypatch, [fused], reranker=object()).retrieve(
            "q", kb_id=kb_id, user_id=owner.id
        )
        (event,) = await _events(kb_id)
        assert (event.score_source, event.zero_hit) == ("hybrid", False)

    async def test_an_unknown_score_source_is_stored_as_hybrid(self, db_env: str) -> None:
        owner, _ = await _user()
        kb_id = await _kb(owner)
        await record_retrieval(
            kb_id=kb_id, entry="agent", query="q", documents=[_doc(0.1)], score_source="x" * 40
        )
        (event,) = await _events(kb_id)
        assert (event.score_source, event.zero_hit) == ("hybrid", False)

    async def test_a_hybrid_result_is_scored_by_its_own_scores(
        self, db_env: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owner, _ = await _user()
        kb_id = await _kb(owner)
        fused = _doc(0.03, rank_fused=True, vector_score=0.6, fts_score=None)
        await _manager(monkeypatch, [fused]).retrieve("q", kb_id=kb_id, user_id=owner.id)
        (event,) = await _events(kb_id)
        assert event.top_score == pytest.approx(0.6)
        assert (event.score_source, event.zero_hit) == ("hybrid", False)

    async def test_the_search_text_is_cut(self, db_env: str) -> None:
        owner, _ = await _user()
        kb_id = await _kb(owner)
        await record_retrieval(
            kb_id=kb_id, entry="kb_chat", query="问" * (QUERY_MAX_CHARS + 100_000), documents=[]
        )
        (event,) = await _events(kb_id)
        assert event.query == "问" * QUERY_MAX_CHARS

    async def test_nul_characters_are_taken_out_of_the_search_text(self, db_env: str) -> None:
        # PostgreSQL refuses a NUL in text: the row would not be written.
        owner, _ = await _user()
        kb_id = await _kb(owner)
        await record_retrieval(kb_id=kb_id, entry="kb_test", query="a\x00b \x00", documents=[])
        (event,) = await _events(kb_id)
        assert event.query == "ab"

    @pytest.mark.parametrize("entry", ["agent", "workflow", "something-else"])
    async def test_a_search_through_an_agent_or_a_workflow_keeps_no_text(
        self, db_env: str, entry: str
    ) -> None:
        owner, _ = await _user()
        kb_id = await _kb(owner)
        await record_retrieval(
            kb_id=kb_id, entry=entry, query="my salary dispute\x00", documents=[_doc(0.9)]
        )
        (event,) = await _events(kb_id)
        assert event.query == ""
        assert (event.result_count, event.zero_hit) == (1, False)
        assert event.top_score == pytest.approx(0.9)

    @pytest.mark.parametrize("entry", ["kb_test", "kb_chat"])
    async def test_the_owners_own_search_keeps_its_text(self, db_env: str, entry: str) -> None:
        owner, _ = await _user()
        kb_id = await _kb(owner)
        await record_retrieval(kb_id=kb_id, entry=entry, query="parking", documents=[])
        (event,) = await _events(kb_id)
        assert (event.entry, event.query) == (entry, "parking")

    async def test_a_blank_search_text_is_still_counted(self, db_env: str) -> None:
        owner, _ = await _user()
        kb_id = await _kb(owner)
        await record_retrieval(kb_id=kb_id, entry="kb_test", query=" \n ", documents=[])
        (event,) = await _events(kb_id)
        assert (event.query, event.zero_hit) == ("", True)

    async def test_someone_elses_search_reads_nothing_and_leaves_nothing(
        self, db_env: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owner, _ = await _user()
        stranger, _ = await _user()
        kb_id = await _kb(owner)
        manager = _manager(monkeypatch, [_doc(0.9)])
        assert await manager.retrieve("q", kb_id=kb_id, user_id=stranger.id) == []
        assert await _events(kb_id) == []

    async def test_a_failed_search_leaves_nothing(
        self, db_env: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owner, _ = await _user()
        kb_id = await _kb(owner)
        manager = _manager(monkeypatch, RuntimeError("embedding is down"))
        with pytest.raises(RuntimeError):
            await manager.retrieve("q", kb_id=kb_id, user_id=owner.id)
        assert await _events(kb_id) == []

    async def test_a_slow_record_does_not_hold_the_search_back(
        self, db_env: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owner, _ = await _user()
        kb_id = await _kb(owner)
        manager = _manager(monkeypatch, [_doc(0.9)])
        release = asyncio.Event()
        started = asyncio.Event()

        async def _slow(**_: Any) -> None:
            started.set()
            await release.wait()

        monkeypatch.setattr(manager_mod, "record_retrieval", _slow)
        began = time.monotonic()
        found = await manager.retrieve("q", kb_id=kb_id, user_id=owner.id)
        took = time.monotonic() - began

        assert len(found) == 1 and took < 1.0
        await asyncio.wait_for(started.wait(), 5)  # the record is being written meanwhile
        release.set()
        await _settle()

    async def test_a_record_that_raises_is_logged_and_the_search_is_unaffected(
        self, db_env: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        owner, _ = await _user()
        kb_id = await _kb(owner)
        manager = _manager(monkeypatch, [_doc(0.9)])

        async def _broken(**_: Any) -> None:
            raise RuntimeError("the record store is gone")

        monkeypatch.setattr(manager_mod, "record_retrieval", _broken)
        with caplog.at_level(logging.WARNING, logger="fim_one.rag.manager"):
            found = await manager.retrieve("q", kb_id=kb_id, user_id=owner.id)
            await _settle()

        assert len(found) == 1
        assert any("could not be written" in record.getMessage() for record in caplog.records)

    @pytest.mark.timeout(60)
    async def test_a_caller_inside_a_write_transaction_is_not_made_to_wait(
        self, db_env: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """On SQLite a second writer waits for the first: the record used to
        wait 30 seconds for the caller's own transaction, inside the search."""
        owner, _ = await _user()
        kb_id = await _kb(owner)
        manager = _manager(monkeypatch, [_doc(0.9)])
        async with create_session() as caller:
            await caller.execute(
                sa.update(KnowledgeBase).where(KnowledgeBase.id == kb_id).values(name="renamed")
            )
            await caller.flush()  # the caller now holds the write lock on SQLite
            began = time.monotonic()
            found = await manager.retrieve("who holds the lock", kb_id=kb_id, user_id=owner.id)
            took = time.monotonic() - began
            await caller.commit()

        assert len(found) == 1 and took < 2.0
        (event,) = await _events(kb_id)  # written once the caller's transaction ended
        assert event.result_count == 1
        async with create_session() as db:
            name = await db.scalar(select(KnowledgeBase.name).where(KnowledgeBase.id == kb_id))
        assert name == "renamed"

    async def test_many_searches_at_once_are_all_recorded(
        self, db_env: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owner, _ = await _user()
        kb_id = await _kb(owner)
        manager = _manager(monkeypatch, [_doc(0.9)])
        results = await asyncio.gather(
            *(manager.retrieve(f"q{i}", kb_id=kb_id, user_id=owner.id) for i in range(50))
        )
        assert all(len(found) == 1 for found in results)
        assert len(await _events(kb_id)) == 50

    async def test_a_record_that_cannot_be_written_does_not_fail_the_search(
        self, db_env: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owner, _ = await _user()
        kb_id = await _kb(owner)
        manager = _manager(monkeypatch, [_doc(0.9)])

        async def _resolve(
            _kb_id: str, _caller: str | None, _viewer: str | None
        ) -> tuple[str, frozenset[str]]:
            return owner.id, frozenset()

        monkeypatch.setattr(manager, "_resolve_access", _resolve)
        # No such knowledge base: the insert breaks the foreign key.
        found = await manager.retrieve("q", kb_id=str(uuid.uuid4()), user_id=owner.id)
        assert len(found) == 1


class _FixedEmbedding:
    """Embeds every text as the same vector, and the query as ``query``."""

    def __init__(self) -> None:
        self.query = [1.0, 0, 0, 0, 0, 0, 0, 0]

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [[1.0, 0, 0, 0, 0, 0, 0, 0] for _ in texts]

    async def embed_query(self, query: str) -> list[float]:
        return self.query


class TestTheModeTheKnowledgeBaseIsSetTo:
    @pytest.mark.parametrize("mode", ["dense", "fts", "hybrid"])
    async def test_a_search_that_names_none_uses_it(
        self, db_env: str, tmp_path: Path, mode: str
    ) -> None:
        """What agents, grounded search and workflow steps do."""
        from fim_one.rag.store.lancedb import LanceDBVectorStore

        owner, _ = await _user()
        kb_id = await _kb(owner)
        async with create_session() as db:
            kb = await db.get(KnowledgeBase, kb_id)
            assert kb is not None
            kb.retrieval_mode = mode
            await db.commit()
        store = LanceDBVectorStore(base_dir=str(tmp_path / "vs"), embedding_dim=8)
        await store.add_documents(
            ["annual leave"],
            [[1.0, 0, 0, 0, 0, 0, 0, 0]],
            [{"chunk_index": 0}],
            kb_id=kb_id,
            user_id=owner.id,
            document_id="d1",
        )
        manager = KnowledgeBaseManager(store=store, embedding=_FixedEmbedding())  # type: ignore[arg-type]

        assert len(await manager.retrieve("leave", kb_id=kb_id, user_id=owner.id)) == 1

        (event,) = await _events(kb_id)
        assert event.score_source == mode


class TestRealStoreScores:
    """The rule against the scores the vector store really returns."""

    async def test_unrelated_and_common_word_searches_are_hits_and_no_match_is_a_zero_hit(
        self, db_env: str, tmp_path: Path
    ) -> None:
        if db_env != "sqlite":
            pytest.skip("the vector store is the same on either database")
        from fim_one.rag.store.lancedb import LanceDBVectorStore

        owner, _ = await _user()
        kb_id = await _kb(owner)
        store = LanceDBVectorStore(base_dir=str(tmp_path / "vs"), embedding_dim=8)
        topics = ["annual leave", "expense claims", "vpn access", "payroll dates", "parking"]
        texts = [f"Section {i}. This explains {t} for all employees of the company." for i, t in enumerate(topics)]
        await store.add_documents(
            texts,
            [[1.0, 0, 0, 0, 0, 0, 0, 0]] * len(texts),
            [{"chunk_index": i} for i in range(len(texts))],
            kb_id=kb_id,
            user_id=owner.id,
            document_id="d1",
        )
        embedding = _FixedEmbedding()
        manager = KnowledgeBaseManager(store=store, embedding=embedding)  # type: ignore[arg-type]

        # The worst a vector can score: pointing the opposite way.
        embedding.query = [-1.0, 0, 0, 0, 0, 0, 0, 0]
        await manager.retrieve("unrelated", kb_id=kb_id, user_id=owner.id, mode="dense")
        # A word every chunk holds: many matches, each with a small score.
        await manager.retrieve("employees", kb_id=kb_id, user_id=owner.id, mode="fts")
        await manager.retrieve("zzzqqq", kb_id=kb_id, user_id=owner.id, mode="fts")

        dense, common, nothing = await _events(kb_id)
        assert (dense.score_source, dense.zero_hit) == ("dense", False)
        # 1 / (1 + distance): 0.2 here (squared L2 of opposite unit vectors),
        # which the old rule would have counted as a zero-hit.
        assert dense.top_score is not None and dense.top_score < ZERO_HIT_MIN_SCORE
        assert (common.score_source, common.result_count, common.zero_hit) == ("fts", 5, False)
        assert common.top_score is not None and common.top_score < ZERO_HIT_MIN_SCORE
        assert (nothing.result_count, nothing.zero_hit) == (0, True)


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------


class TestStats:
    async def test_an_unsearched_knowledge_base_has_a_day_for_every_day(self, db_env: str) -> None:
        owner, _ = await _user()
        kb_id = await _kb(owner)
        async with create_session() as db:
            stats = await retrieval_stats(db, kb_id, 7, today=date(2026, 11, 17))
        assert stats.total == 0 and stats.zero_hits == 0 and stats.zero_hit_rate == 0.0
        assert [d["date"] for d in stats.daily] == [
            f"2026-11-{day}" for day in range(11, 18)
        ]
        assert all(d["total"] == 0 for d in stats.daily)
        assert stats.by_entry == [] and stats.zero_hit_queries == []
        assert stats.by_score_source == []

    async def test_counts_rate_days_entries_and_zero_hit_texts(self, db_env: str) -> None:
        owner, _ = await _user()
        kb_id = await _kb(owner)
        other_kb = await _kb(owner)
        today = date(2026, 11, 17)
        noon = datetime(2026, 11, 17, 12, tzinfo=UTC)
        await _add_event(kb_id, "leave policy", at=noon, score_source="rerank")
        await _add_event(kb_id, "parking", zero_hit=True, entry="workflow", at=noon)
        await _add_event(kb_id, "parking", zero_hit=True, at=noon - timedelta(days=1))
        await _add_event(kb_id, "canteen", zero_hit=True, entry="kb_test", at=noon - timedelta(days=2))
        await _add_event(kb_id, "old", zero_hit=True, at=noon - timedelta(days=7))
        await _add_event(other_kb, "elsewhere", zero_hit=True, at=noon)

        async with create_session() as db:
            stats = await retrieval_stats(db, kb_id, 7, today=today)

        assert (stats.total, stats.zero_hits) == (4, 3)
        assert stats.zero_hit_rate == pytest.approx(0.75)
        assert stats.daily[-1] == {"date": "2026-11-17", "total": 2, "zero_hits": 1}
        assert stats.daily[-2] == {"date": "2026-11-16", "total": 1, "zero_hits": 1}
        assert stats.daily[-3] == {"date": "2026-11-15", "total": 1, "zero_hits": 1}
        assert stats.daily[0] == {"date": "2026-11-11", "total": 0, "zero_hits": 0}
        assert stats.by_entry == [
            {"entry": "agent", "total": 2, "zero_hits": 1},
            {"entry": "kb_test", "total": 1, "zero_hits": 1},
            {"entry": "workflow", "total": 1, "zero_hits": 1},
        ]
        assert [(q["query"], q["count"]) for q in stats.zero_hit_queries] == [
            ("parking", 2),
            ("canteen", 1),
        ]
        assert stats.zero_hit_queries[0]["last_at"].startswith("2026-11-17T12:00:00")
        assert stats.by_score_source == [
            {"score_source": "hybrid", "total": 3},
            {"score_source": "rerank", "total": 1},
        ]

    async def test_searches_without_text_are_counted_and_not_listed(self, db_env: str) -> None:
        owner, _ = await _user()
        kb_id = await _kb(owner)
        await record_retrieval(kb_id=kb_id, entry="agent", query="someone's question", documents=[])
        await record_retrieval(kb_id=kb_id, entry="workflow", query="a run's input", documents=[])
        await record_retrieval(kb_id=kb_id, entry="kb_test", query="parking", documents=[])

        async with create_session() as db:
            stats = await retrieval_stats(db, kb_id, 1)

        assert (stats.total, stats.zero_hits) == (3, 3)
        assert [(q["query"], q["count"]) for q in stats.zero_hit_queries] == [("parking", 1)]
        assert "someone" not in str(stats.as_dict()) and "a run" not in str(stats.as_dict())

    async def test_a_day_is_the_utc_day(self, db_env: str) -> None:
        owner, _ = await _user()
        kb_id = await _kb(owner)
        await _add_event(kb_id, "late", at=datetime(2026, 11, 16, 23, 59, tzinfo=UTC))
        await _add_event(kb_id, "early", at=datetime(2026, 11, 17, 0, 1, tzinfo=UTC))
        async with create_session() as db:
            stats = await retrieval_stats(db, kb_id, 2, today=date(2026, 11, 17))
        assert [d["total"] for d in stats.daily] == [1, 1]

    async def test_the_zero_hit_list_is_capped(self, db_env: str) -> None:
        owner, _ = await _user()
        kb_id = await _kb(owner)
        for i in range(TOP_ZERO_HIT_QUERIES + 5):
            await _add_event(kb_id, f"q{i}", zero_hit=True)
        async with create_session() as db:
            stats = await retrieval_stats(db, kb_id, 1)
        assert len(stats.zero_hit_queries) == TOP_ZERO_HIT_QUERIES

    async def test_the_period_is_clamped(self, db_env: str) -> None:
        owner, _ = await _user()
        kb_id = await _kb(owner)
        async with create_session() as db:
            assert (await retrieval_stats(db, kb_id, 10_000)).days == MAX_WINDOW_DAYS
            assert (await retrieval_stats(db, kb_id, 0)).days == 1


# ---------------------------------------------------------------------------
# The endpoint and who may read it
# ---------------------------------------------------------------------------


def _url(kb_id: str) -> str:
    return f"/api/knowledge-bases/{kb_id}/retrieval-stats"


class TestEndpoint:
    async def test_the_owner_reads_the_statistics(self, client: AsyncClient) -> None:
        owner, headers = await _user()
        kb_id = await _kb(owner)
        await _add_event(kb_id, "leave policy")
        await _add_event(kb_id, "parking", zero_hit=True)

        resp = await client.get(_url(kb_id), headers=headers, params={"days": 7})

        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["days"] == 7
        assert (data["total"], data["zero_hits"]) == (2, 1)
        assert data["zero_hit_rate"] == pytest.approx(0.5)
        assert data["zero_hit_min_score"] == ZERO_HIT_MIN_SCORE
        assert len(data["daily"]) == 7
        assert [q["query"] for q in data["zero_hit_queries"]] == ["parking"]

    async def test_the_default_period_is_thirty_days(self, client: AsyncClient) -> None:
        owner, headers = await _user()
        kb_id = await _kb(owner)
        data = (await client.get(_url(kb_id), headers=headers)).json()["data"]
        assert data["days"] == 30 and len(data["daily"]) == 30

    @pytest.mark.parametrize("days", [0, -1, MAX_WINDOW_DAYS + 1, "x"])
    async def test_a_period_out_of_range_is_refused(self, client: AsyncClient, days: Any) -> None:
        owner, headers = await _user()
        kb_id = await _kb(owner)
        resp = await client.get(_url(kb_id), headers=headers, params={"days": days})
        assert resp.status_code == 422

    async def test_it_needs_a_sign_in(self, client: AsyncClient) -> None:
        owner, _ = await _user()
        kb_id = await _kb(owner)
        assert (await client.get(_url(kb_id))).status_code == 401

    async def test_a_user_of_another_organization_gets_not_found(self, client: AsyncClient) -> None:
        owner, _ = await _user()
        outsider, outsider_headers = await _user()
        org_x = await _org(owner)
        await _org(outsider)
        kb_id = await _kb(owner, org_id=org_x)
        await _add_event(kb_id, "secret project", zero_hit=True)

        resp = await client.get(_url(kb_id), headers=outsider_headers)

        assert resp.status_code == 404
        assert "secret project" not in resp.text

    async def test_a_member_of_the_same_organization_gets_not_found(
        self, client: AsyncClient
    ) -> None:
        owner, _ = await _user()
        colleague, colleague_headers = await _user()
        org_x = await _org(owner, colleague)
        kb_id = await _kb(owner, org_id=org_x)
        await _add_event(kb_id, "secret project", zero_hit=True)

        resp = await client.get(_url(kb_id), headers=colleague_headers)

        assert resp.status_code == 404
        assert "secret project" not in resp.text

    async def test_a_system_admin_who_is_not_the_owner_gets_not_found(
        self, client: AsyncClient
    ) -> None:
        owner, _ = await _user()
        _, admin_headers = await _user(is_admin=True)
        kb_id = await _kb(owner)
        assert (await client.get(_url(kb_id), headers=admin_headers)).status_code == 404

    async def test_an_unknown_knowledge_base_is_not_found(self, client: AsyncClient) -> None:
        _, headers = await _user()
        assert (await client.get(_url(str(uuid.uuid4())), headers=headers)).status_code == 404

    @pytest.mark.usefixtures("nested_checkouts")
    async def test_the_retrieval_test_is_counted_as_kb_test(
        self, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fim_one.web.api import knowledge_bases as api_mod

        owner, headers = await _user()
        kb_id = await _kb(owner)
        manager = _manager(monkeypatch, [])
        monkeypatch.setattr(api_mod, "get_kb_manager", lambda: manager)

        resp = await client.post(
            f"/api/knowledge-bases/{kb_id}/retrieve", headers=headers, json={"query": "parking"}
        )
        assert resp.status_code == 200, resp.text
        await _settle()

        data = (await client.get(_url(kb_id), headers=headers)).json()["data"]
        assert data["by_entry"] == [{"entry": "kb_test", "total": 1, "zero_hits": 1}]
        assert data["by_score_source"] == [{"score_source": "hybrid", "total": 1}]
        assert data["zero_hit_queries"][0]["query"] == "parking"


class TestOtherPeoplesSearches:
    """What a subscriber asks a shared agent never reaches the owner as text."""

    @pytest.mark.timeout(120)
    async def test_a_subscribers_question_is_counted_without_its_text(
        self, usage: Usage, provider: Provider, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        async def _nothing(self: Any, query: str, *, top_k: int = 5) -> list[Document]:
            return []

        for name in ("HybridRetriever", "DenseRetriever", "FTSRetriever"):
            monkeypatch.setattr(getattr(manager_mod, name), "retrieve", _nothing)

        alice, bob = await usage.user("alice"), await usage.user("bob")
        org = await usage.org("acme", alice, bob)
        kb_id = str(uuid.uuid4())
        await usage.add(KnowledgeBase(id=kb_id, user_id=alice.id, name="Handbook", org_id=org.id))
        agent = await usage.agent(alice, org=org, kb_ids=[kb_id], tool_categories=["knowledge"])
        await usage.subscribe(bob, "agent", agent)
        secret = "bob: my salary dispute with manager Zhang"
        for tool in ("kb_retrieve", "grounded_retrieve"):
            provider.use_tool(tool, {"query": secret})

        await usage.turn("/api/react", bob, agent=agent, q="help me with something private")
        await usage.settle()

        rows = await _events(kb_id)
        assert rows, "the agent's searches were not recorded"
        assert {(row.entry, row.query, row.zero_hit) for row in rows} == {("agent", "", True)}
        stats = await usage.call("GET", f"/api/knowledge-bases/{kb_id}/retrieval-stats", by=alice)
        data = stats.json()["data"]
        assert data["total"] == len(rows) and data["zero_hits"] == len(rows)
        assert data["zero_hit_queries"] == []
        assert "salary" not in stats.text
        async with create_session() as db:
            stored = (await db.execute(select(KBRetrievalEvent.query))).scalars().all()
        assert set(stored) == {""}


# ---------------------------------------------------------------------------
# The rows go with the knowledge base and with the account
# ---------------------------------------------------------------------------


class TestRemoval:
    async def test_deleting_the_knowledge_base_removes_its_rows(
        self, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fim_one.web.api import knowledge_bases as api_mod

        class _NoVectors:
            async def delete_kb(self, **_: Any) -> None:
                return None

        monkeypatch.setattr(api_mod, "get_kb_manager", lambda: _NoVectors())
        monkeypatch.setattr(api_mod, "_UPLOADS_DIR", Path(tempfile.gettempdir()) / uuid.uuid4().hex)
        owner, headers = await _user()
        kb_id = await _kb(owner)
        kept_kb = await _kb(owner)
        await _add_event(kb_id, "parking", zero_hit=True)
        await _add_event(kept_kb, "kept")

        resp = await client.delete(f"/api/knowledge-bases/{kb_id}", headers=headers)

        assert resp.status_code == 200, resp.text
        assert await _events(kb_id) == []
        assert len(await _events(kept_kb)) == 1

    async def test_deleting_the_account_removes_its_rows(self, db_env: str) -> None:
        owner, _ = await _user()
        bystander, _ = await _user()
        kb_id = await _kb(owner)
        kept_kb = await _kb(bystander)
        await _add_event(kb_id, "my private question", zero_hit=True)
        await _add_event(kept_kb, "kept")

        async with create_session() as db:
            await purge_user_data(db, owner.id)
            await db.commit()

        assert await _events(kb_id) == []
        assert len(await _events(kept_kb)) == 1
        async with create_session() as db:
            left = (await db.execute(select(KBRetrievalEvent.query))).scalars().all()
        assert list(left) == ["kept"]


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------


def _engine_urls() -> list[Any]:
    return [
        pytest.param("sqlite://", id="sqlite"),
        pytest.param(
            _PG or "", id="postgresql", marks=pytest.mark.skipif(not _PG, reason="FIM_TEST_PG_URL not set")
        ),
    ]


@pytest.fixture(params=_engine_urls())
def legacy_db(request: pytest.FixtureRequest) -> Iterator[sa.Engine]:
    """A database from before the migration: ``knowledge_bases`` with one row."""
    url = make_url(request.param)
    if url.get_backend_name() == "postgresql":
        url = url.set(drivername="postgresql+psycopg2")
    engine = sa.create_engine(url, future=True)
    schema = None
    if engine.dialect.name == "postgresql":
        schema = f"kb_events_migration_{uuid.uuid4().hex[:12]}"
        with engine.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        engine.dispose()
        engine = sa.create_engine(
            url, future=True, connect_args={"options": f"-csearch_path={schema}"}
        )
    else:
        sa.event.listen(
            engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON")
        )
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE knowledge_bases (id VARCHAR(36) PRIMARY KEY)"))
        conn.execute(text("INSERT INTO knowledge_bases (id) VALUES ('kb-1')"))
    yield engine
    if schema is not None:
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    engine.dispose()


def _migrate(engine: sa.Engine, direction: str, migration: str = _MIGRATION) -> None:
    module = importlib.import_module(migration)
    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            getattr(module, direction)()
        conn.commit()


def _shape(engine: sa.Engine) -> dict[str, Any]:
    inspector = sa.inspect(engine)
    if not inspector.has_table(_TABLE):
        return {}
    columns = {c["name"]: c for c in inspector.get_columns(_TABLE)}
    return {
        "columns": set(columns),
        "nullable": {name for name, c in columns.items() if c["nullable"]},
        "foreign_keys": [
            (tuple(fk["constrained_columns"]), fk["referred_table"], fk["options"].get("ondelete"))
            for fk in inspector.get_foreign_keys(_TABLE)
        ],
        "indexes": {i["name"]: tuple(i["column_names"]) for i in inspector.get_indexes(_TABLE)},
    }


class TestMigration:
    def test_upgrade_creates_the_table(self, legacy_db: sa.Engine) -> None:
        _migrate(legacy_db, "upgrade")
        shape = _shape(legacy_db)
        assert shape["columns"] == {
            "id", "created_at", "kb_id", "entry", "query", "result_count", "top_score", "zero_hit",
        }
        assert shape["nullable"] == {"top_score"}
        assert shape["foreign_keys"] == [(("kb_id",), "knowledge_bases", "CASCADE")]
        assert shape["indexes"][_INDEX] == ("kb_id", "created_at")

    def test_upgrade_twice_changes_nothing_more(self, legacy_db: sa.Engine) -> None:
        _migrate(legacy_db, "upgrade")
        once = _shape(legacy_db)
        _migrate(legacy_db, "upgrade")
        assert _shape(legacy_db) == once

    def test_down_then_up_again(self, legacy_db: sa.Engine) -> None:
        _migrate(legacy_db, "upgrade")
        upgraded = _shape(legacy_db)
        _migrate(legacy_db, "downgrade")
        assert _shape(legacy_db) == {}
        _migrate(legacy_db, "downgrade")  # nothing left to remove
        assert _shape(legacy_db) == {}
        _migrate(legacy_db, "upgrade")
        assert _shape(legacy_db) == upgraded

    def test_rows_take_the_defaults_and_go_with_the_knowledge_base(
        self, legacy_db: sa.Engine
    ) -> None:
        _migrate(legacy_db, "upgrade")
        with legacy_db.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO kb_retrieval_events (id, kb_id, entry, query, result_count)"
                    " VALUES ('e-1', 'kb-1', 'agent', 'parking', 0)"
                )
            )
        with legacy_db.connect() as conn:
            row = conn.execute(
                text("SELECT zero_hit, created_at, top_score FROM kb_retrieval_events")
            ).one()
            assert not row[0] and row[1] is not None and row[2] is None
        with legacy_db.begin() as conn:
            conn.execute(text("DELETE FROM knowledge_bases WHERE id = 'kb-1'"))
        with legacy_db.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM kb_retrieval_events")).scalar() == 0


class TestScoreSourceMigration:
    def _seed(self, engine: sa.Engine) -> None:
        _migrate(engine, "upgrade")
        with engine.begin() as conn:
            for row_id, count, zero in (("none", 0, "TRUE"), ("weak", 3, "TRUE"), ("hit", 3, "FALSE")):
                conn.execute(
                    text(
                        "INSERT INTO kb_retrieval_events"
                        " (id, kb_id, entry, query, result_count, zero_hit)"
                        f" VALUES ('{row_id}', 'kb-1', 'agent', 'q', {count}, {zero})"
                    )
                )

    def _rows(self, engine: sa.Engine) -> dict[str, tuple[Any, ...]]:
        with engine.connect() as conn:
            return {
                r[0]: (r[1], bool(r[2]))
                for r in conn.execute(
                    text("SELECT id, score_source, zero_hit FROM kb_retrieval_events")
                )
            }

    def test_existing_rows_read_hybrid_and_keep_only_empty_searches_as_zero_hits(
        self, legacy_db: sa.Engine
    ) -> None:
        self._seed(legacy_db)
        _migrate(legacy_db, "upgrade", _SCORE_SOURCE_MIGRATION)
        assert self._rows(legacy_db) == {
            "none": ("hybrid", True),
            "weak": ("hybrid", False),
            "hit": ("hybrid", False),
        }
        column = next(
            c for c in sa.inspect(legacy_db).get_columns(_TABLE) if c["name"] == "score_source"
        )
        assert not column["nullable"]

    def test_upgrade_twice_then_down_and_up(self, legacy_db: sa.Engine) -> None:
        self._seed(legacy_db)
        _migrate(legacy_db, "upgrade", _SCORE_SOURCE_MIGRATION)
        with legacy_db.begin() as conn:
            conn.execute(text("UPDATE kb_retrieval_events SET zero_hit = TRUE WHERE id = 'weak'"))
        _migrate(legacy_db, "upgrade", _SCORE_SOURCE_MIGRATION)  # changes nothing more
        assert self._rows(legacy_db)["weak"] == ("hybrid", True)

        _migrate(legacy_db, "downgrade", _SCORE_SOURCE_MIGRATION)
        assert "score_source" not in _shape(legacy_db)["columns"]
        assert _shape(legacy_db)["indexes"][_INDEX] == ("kb_id", "created_at")
        _migrate(legacy_db, "downgrade", _SCORE_SOURCE_MIGRATION)
        _migrate(legacy_db, "upgrade", _SCORE_SOURCE_MIGRATION)
        assert "score_source" in _shape(legacy_db)["columns"]

    def test_it_does_nothing_without_the_table(self, legacy_db: sa.Engine) -> None:
        _migrate(legacy_db, "upgrade", _SCORE_SOURCE_MIGRATION)
        _migrate(legacy_db, "downgrade", _SCORE_SOURCE_MIGRATION)
        assert _shape(legacy_db) == {}


def test_the_model_and_the_migration_agree() -> None:
    engine = sa.create_engine("sqlite://", future=True)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE knowledge_bases (id VARCHAR(36) PRIMARY KEY)"))
    _migrate(engine, "upgrade")
    _migrate(engine, "upgrade", _SCORE_SOURCE_MIGRATION)
    migrated = _shape(engine)
    table = Base.metadata.tables[_TABLE]
    assert migrated["columns"] == {c.name for c in table.columns}
    assert migrated["nullable"] == {c.name for c in table.columns if c.nullable}
    index = next(i for i in table.indexes if i.name == _INDEX)
    assert tuple(c.name for c in index.columns) == migrated["indexes"][_INDEX]
    (fk,) = table.c["kb_id"].foreign_keys
    assert fk.ondelete == "CASCADE"


def test_it_is_on_the_single_line_after_c2p5() -> None:
    script = ScriptDirectory(str(Path(fim_one.__file__).parent / "migrations"))
    heads = script.get_heads()
    assert len(heads) == 1
    revision = script.get_revision("t04m2a1b2c3d")
    assert revision is not None and revision.down_revision == "c2p5a1b2c3d4"
    later = script.get_revision("t04m2e1b2c3d")
    assert later is not None and later.down_revision == "t04m2d1b2c3d"


class TestTheRecordQueue:
    """Records are written by one task, and the queue behind it is bounded."""

    async def test_a_full_queue_drops_the_record_and_keeps_the_search(
        self, db_env: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fim_one.rag import manager as manager_module

        owner, _ = await _user()
        kb_id = await _kb(owner)
        manager = _manager(monkeypatch, [_doc(0.9)])
        monkeypatch.setattr(manager_module, "_MAX_PENDING_RECORDS", 0)
        found = await manager.retrieve("q", kb_id=kb_id, user_id=owner.id)
        assert len(found) == 1
        assert await _events(kb_id) == []
        assert not manager_module._pending_records

    async def test_a_burst_is_written_by_one_task(
        self, db_env: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fim_one.core import utils
        from fim_one.rag import manager as manager_module

        owner, _ = await _user()
        kb_id = await _kb(owner)
        manager = _manager(monkeypatch, [_doc(0.9)])
        await asyncio.gather(
            *(manager.retrieve(f"q{i}", kb_id=kb_id, user_id=owner.id) for i in range(30))
        )
        writers = [t for t in utils._BACKGROUND_TASKS if t.get_name() == "kb-retrieval-events"]
        assert len([t for t in writers if not t.done()]) <= 1
        assert len(await _events(kb_id)) == 30
        assert not manager_module._pending_records

    async def test_records_are_written_one_at_a_time(
        self, db_env: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fim_one.rag import manager as manager_module

        owner, _ = await _user()
        kb_id = await _kb(owner)
        manager = _manager(monkeypatch, [_doc(0.9)])
        real = manager_module.record_retrieval
        now = 0
        most = 0

        async def counted(**record: Any) -> None:
            nonlocal now, most
            now += 1
            most = max(most, now)
            try:
                await asyncio.sleep(0.01)
                await real(**record)
            finally:
                now -= 1

        monkeypatch.setattr(manager_module, "record_retrieval", counted)
        await asyncio.gather(
            *(manager.retrieve(f"q{i}", kb_id=kb_id, user_id=owner.id) for i in range(30))
        )
        assert len(await _events(kb_id)) == 30
        assert most == 1

    async def test_a_record_is_dated_when_the_search_ran(
        self, db_env: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fim_one.rag import manager as manager_module

        owner, _ = await _user()
        kb_id = await _kb(owner)
        manager = _manager(monkeypatch, [_doc(0.9)])
        real = manager_module.record_retrieval

        async def late(**record: Any) -> None:
            await asyncio.sleep(0.5)
            await real(**record)

        monkeypatch.setattr(manager_module, "record_retrieval", late)
        before = datetime.now(UTC)
        await manager.retrieve("q", kb_id=kb_id, user_id=owner.id)
        (event,) = await _events(kb_id)
        at = event.created_at if event.created_at.tzinfo else event.created_at.replace(tzinfo=UTC)
        assert (at - before).total_seconds() < 0.4

    async def test_a_failed_record_does_not_hold_up_the_rest(
        self, db_env: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fim_one.rag import manager as manager_module

        owner, _ = await _user()
        kb_id = await _kb(owner)
        manager = _manager(monkeypatch, [_doc(0.9)])
        real = manager_module.record_retrieval

        async def flaky(**record: Any) -> None:
            if record["query"] == "bad":
                raise RuntimeError("boom")
            await real(**record)

        monkeypatch.setattr(manager_module, "record_retrieval", flaky)
        del manager
        # Queued together, before the writer has run: nothing after "bad"
        # starts another writer.
        for q in ("a", "bad", "c"):
            manager_module._queue_record(
                kb_id=kb_id, entry="kb_test", query=q, documents=[], score_source="hybrid"
            )
        assert len(await _events(kb_id)) == 2
        assert not manager_module._pending_records
