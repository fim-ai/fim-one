"""The generated overview of a knowledge base.

Covers the generation module (:mod:`fim_one.rag.overview`: bounds, the
document index, the link rule), the two endpoints (who may read and
generate, what is stored, what a regeneration replaces), the quota check
(an exhausted quota answers before any model call) and the usage record,
the removal with the knowledge base and the account, and the migration
``t04m2d1b2c3d`` (up, again, down and up, on SQLite and, with
``FIM_TEST_PG_URL``, on PostgreSQL).
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import make_url, select, text

import fim_one
from fim_one.db import create_session
from fim_one.db.base import Base
from fim_one.db.models import KBDocument, KBOverview, KnowledgeBase, User
from fim_one.rag import overview as overview_mod
from fim_one.rag.overview import (
    BATCH_SIZE,
    CHARS_PER_DOCUMENT,
    KEYWORDS_PER_DOCUMENT,
    LINKS_PER_DOCUMENT,
    MAX_DOCUMENTS,
    SUMMARY_MAX_CHARS,
    DocumentExcerpt,
    OverviewError,
    build_links,
    generate_overview,
)
from fim_one.web.services.user_deletion import purge_user_data

from .usage.harness import Usage, usage  # noqa: F401
from .usage.provider import UNIT, Provider, provider  # noqa: F401

_PG = os.environ.get("FIM_TEST_PG_URL")
_MIGRATION = "fim_one.migrations.versions.t04m2d1b2c3d_kb_overviews"
_TABLE = "kb_overviews"


# ---------------------------------------------------------------------------
# The link rule
# ---------------------------------------------------------------------------


def _entry(doc_id: str, *keywords: str) -> dict[str, Any]:
    return {"id": doc_id, "filename": f"{doc_id}.md", "summary": "", "keywords": list(keywords)}


class TestLinks:
    def test_documents_sharing_a_term_are_linked(self) -> None:
        links = build_links([_entry("a", "Leave", "Payroll"), _entry("b", "payroll"), _entry("c", "Parking")])
        assert links == [{"source": "a", "target": "b", "shared": ["Payroll"]}]

    def test_no_shared_term_no_link(self) -> None:
        assert build_links([_entry("a", "x"), _entry("b", "y")]) == []
        assert build_links([_entry("a"), _entry("b")]) == []
        assert build_links([]) == []

    def test_the_most_shared_terms_come_first(self) -> None:
        links = build_links(
            [_entry("a", "x", "y", "z"), _entry("b", "x"), _entry("c", "x", "y", "z")]
        )
        assert [(link["source"], link["target"], len(link["shared"])) for link in links] == [
            ("a", "c", 3),
            ("a", "b", 1),
            ("b", "c", 1),
        ]

    def test_a_link_is_dropped_when_both_ends_are_full(self) -> None:
        # Two hubs that each have LINKS_PER_DOCUMENT stronger links, and a
        # weaker one between them.
        hub_a = _entry("hub-a", "shared", *[f"a{i}" for i in range(LINKS_PER_DOCUMENT)])
        hub_b = _entry("hub-b", "shared", *[f"b{i}" for i in range(LINKS_PER_DOCUMENT)])
        hub_a["keywords"] += [f"a{i}-2" for i in range(LINKS_PER_DOCUMENT)]
        hub_b["keywords"] += [f"b{i}-2" for i in range(LINKS_PER_DOCUMENT)]
        leaves = [
            _entry(f"{side}-leaf-{i}", f"{side}{i}", f"{side}{i}-2")
            for side in ("a", "b")
            for i in range(LINKS_PER_DOCUMENT)
        ]
        links = build_links([hub_a, hub_b, *leaves])
        pairs = {(link["source"], link["target"]) for link in links}
        assert ("hub-a", "hub-b") not in pairs
        assert len(pairs) == 2 * LINKS_PER_DOCUMENT


# ---------------------------------------------------------------------------
# Generation
# ---------------------------------------------------------------------------


class _Model:
    """Stands in for the model: answers the index and the summary calls."""

    def __init__(self, *, summary: str = "It is about work.", fail_batch: int = 0) -> None:
        self.index_calls: list[str] = []
        self.summary_calls: list[str] = []
        self.summary = summary
        self.fail_batch = fail_batch

    async def structured(self, llm: Any, messages: list[Any], **_: Any) -> Any:
        user = messages[-1].content
        self.index_calls.append(user)
        if self.fail_batch and len(self.index_calls) == self.fail_batch:
            raise RuntimeError("the provider is down")
        count = user.count("File name:")
        return SimpleNamespace(
            value={
                "documents": [
                    {
                        "number": n,
                        "summary": f"  About   doc {n}. ",
                        "keywords": ["Payroll", "payroll", f"topic-{n}", *["x"] * 20],
                    }
                    for n in range(1, count + 1)
                ]
            }
        )

    async def chat(self, messages: list[Any]) -> Any:
        self.summary_calls.append(messages[-1].content)
        return SimpleNamespace(message=SimpleNamespace(content=self.summary))


def _excerpts(count: int, text_len: int = 20) -> list[DocumentExcerpt]:
    return [DocumentExcerpt(id=f"d{i}", filename=f"f{i}.md", text="字" * text_len) for i in range(count)]


@pytest.fixture()
def model(monkeypatch: pytest.MonkeyPatch) -> _Model:
    fake = _Model()
    monkeypatch.setattr(overview_mod, "structured_llm_call", fake.structured)
    return fake


class TestGeneration:
    async def test_summary_index_and_links(self, model: _Model) -> None:
        result = await generate_overview(
            model,  # type: ignore[arg-type]
            kb_name="Handbook",
            kb_description=None,
            excerpts=_excerpts(3),
        )
        assert result.summary == "It is about work."
        assert [d["id"] for d in result.documents] == ["d0", "d1", "d2"]
        first = result.documents[0]
        assert first["filename"] == "f0.md"
        assert first["summary"] == "About doc 1."
        # Deduplicated without case, then cut to the per-document bound.
        assert first["keywords"][:3] == ["Payroll", "topic-1", "x"]
        assert len(first["keywords"]) <= KEYWORDS_PER_DOCUMENT
        assert {(link["source"], link["target"]) for link in result.links} == {
            ("d0", "d1"),
            ("d0", "d2"),
            ("d1", "d2"),
        }
        assert len(model.summary_calls) == 1 and "Handbook" in model.summary_calls[0]

    async def test_documents_are_read_in_batches_up_to_the_cap(self, model: _Model) -> None:
        result = await generate_overview(
            model,  # type: ignore[arg-type]
            kb_name="kb",
            kb_description="d",
            excerpts=_excerpts(MAX_DOCUMENTS + 7),
        )
        assert len(result.documents) == MAX_DOCUMENTS
        assert len(model.index_calls) == MAX_DOCUMENTS // BATCH_SIZE
        assert all(call.count("File name:") <= BATCH_SIZE for call in model.index_calls)

    async def test_only_the_start_of_a_document_is_sent(self, model: _Model) -> None:
        await generate_overview(
            model,  # type: ignore[arg-type]
            kb_name="kb",
            kb_description=None,
            excerpts=_excerpts(1, text_len=CHARS_PER_DOCUMENT * 3),
        )
        assert model.index_calls[0].count("字") == CHARS_PER_DOCUMENT

    async def test_the_summary_is_cut(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = _Model(summary="长" * (SUMMARY_MAX_CHARS + 50))
        monkeypatch.setattr(overview_mod, "structured_llm_call", fake.structured)
        result = await generate_overview(
            fake, kb_name="kb", kb_description=None, excerpts=_excerpts(1)  # type: ignore[arg-type]
        )
        assert len(result.summary) == SUMMARY_MAX_CHARS

    async def test_a_document_the_model_skipped_stays_in_the_index(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = _Model()

        async def _nothing(llm: Any, messages: list[Any], **_: Any) -> Any:
            return SimpleNamespace(value={"documents": [{"number": "one"}, "junk"]})

        monkeypatch.setattr(overview_mod, "structured_llm_call", _nothing)
        result = await generate_overview(
            fake, kb_name="kb", kb_description=None, excerpts=_excerpts(2)  # type: ignore[arg-type]
        )
        assert [(d["id"], d["summary"], d["keywords"]) for d in result.documents] == [
            ("d0", "", []),
            ("d1", "", []),
        ]
        assert result.links == []

    async def test_no_document_is_refused(self, model: _Model) -> None:
        with pytest.raises(OverviewError):
            await generate_overview(model, kb_name="kb", kb_description=None, excerpts=[])  # type: ignore[arg-type]
        assert model.index_calls == [] and model.summary_calls == []

    async def test_an_empty_summary_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = _Model(summary="  ")
        monkeypatch.setattr(overview_mod, "structured_llm_call", fake.structured)
        with pytest.raises(OverviewError):
            await generate_overview(
                fake, kb_name="kb", kb_description=None, excerpts=_excerpts(1)  # type: ignore[arg-type]
            )

    async def test_before_call_runs_before_every_model_call_and_can_stop_the_work(
        self, model: _Model, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[tuple[int, int]] = []

        async def _before() -> None:
            seen.append((len(model.index_calls), len(model.summary_calls)))

        await generate_overview(
            model,  # type: ignore[arg-type]
            kb_name="kb",
            kb_description=None,
            excerpts=_excerpts(BATCH_SIZE * 2),
            before_call=_before,
        )
        assert len(seen) == 3 and seen[-1] == (2, 0)

        class _Stop(Exception):
            pass

        calls = 0

        async def _stop_after_two() -> None:
            nonlocal calls
            calls += 1
            if calls > 2:
                raise _Stop

        fresh = _Model()
        monkeypatch.setattr(overview_mod, "structured_llm_call", fresh.structured)
        with pytest.raises(_Stop):
            await generate_overview(
                fresh,  # type: ignore[arg-type]
                kb_name="kb",
                kb_description=None,
                excerpts=_excerpts(MAX_DOCUMENTS),
                before_call=_stop_after_two,
            )
        assert len(fresh.index_calls) == 2 and fresh.summary_calls == []

    async def test_a_failed_model_call_fails_the_generation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = _Model(fail_batch=2)
        monkeypatch.setattr(overview_mod, "structured_llm_call", fake.structured)
        with pytest.raises(RuntimeError):
            await generate_overview(
                fake, kb_name="kb", kb_description=None, excerpts=_excerpts(BATCH_SIZE * 2)  # type: ignore[arg-type]
            )
        assert fake.summary_calls == []


# ---------------------------------------------------------------------------
# The endpoints
# ---------------------------------------------------------------------------

_ANSWER = json.dumps(
    {
        "documents": [
            {"number": 1, "summary": "Leave rules.", "keywords": ["HR", "Leave"]},
            {"number": 2, "summary": "Pay dates.", "keywords": ["hr", "Payroll"]},
        ]
    }
)


class _Chunks:
    """Stands in for the vector store: every document reads as the same text."""

    def __init__(self) -> None:
        self.read: list[tuple[str, str]] = []

    async def get_chunks_by_document(
        self, *, kb_id: str, user_id: str, document_id: str, page: int = 1, size: int = 20, **_: Any
    ) -> tuple[list[dict[str, Any]], int]:
        self.read.append((user_id, document_id))
        return [{"text": "first part"}, {"text": "second part"}], 2


@pytest.fixture()
def chunks(monkeypatch: pytest.MonkeyPatch) -> _Chunks:
    from fim_one.web.api import knowledge_bases as api_mod

    fake = _Chunks()
    monkeypatch.setattr(api_mod, "get_kb_manager", lambda: fake)
    return fake


async def _kb_with_documents(
    usage: Usage,  # noqa: F811
    owner: User,
    *,
    ready: int = 2,
    failed: int = 0,
    org_id: str | None = None,
) -> str:
    kb_id = str(uuid.uuid4())
    rows: list[Any] = [KnowledgeBase(id=kb_id, user_id=owner.id, name="Handbook", org_id=org_id)]
    for i in range(ready + failed):
        rows.append(
            KBDocument(
                id=f"{kb_id[:8]}-doc-{i}",
                kb_id=kb_id,
                filename=f"file-{i}.md",
                file_path=f"/nowhere/{i}.md",
                file_type="md",
                status="ready" if i < ready else "failed",
            )
        )
    await usage.add(*rows)
    return kb_id


def _path(kb_id: str, generate: bool = False) -> str:
    return f"/api/knowledge-bases/{kb_id}/overview" + ("/generate" if generate else "")


async def _stored(kb_id: str) -> list[KBOverview]:
    async with create_session() as db:
        rows = await db.execute(select(KBOverview).where(KBOverview.kb_id == kb_id))
        return list(rows.scalars().all())


class TestEndpoints:
    async def test_nothing_generated_yet(self, usage: Usage, provider: Provider) -> None:  # noqa: F811
        alice = await usage.user("alice")
        kb_id = await _kb_with_documents(usage, alice, ready=2, failed=1)

        data = (await usage.call("GET", _path(kb_id), by=alice)).json()["data"]

        assert data["overview"] is None
        assert data["ready_documents"] == 2
        assert data["limits"]["max_documents"] == MAX_DOCUMENTS
        assert data["limits"]["chars_per_document"] == CHARS_PER_DOCUMENT
        assert provider.calls == 0

    async def test_generate_stores_and_returns_the_overview(
        self, usage: Usage, provider: Provider, chunks: _Chunks  # noqa: F811
    ) -> None:
        provider.text = _ANSWER
        alice = await usage.user("alice")
        kb_id = await _kb_with_documents(usage, alice, ready=2, failed=1)

        data = (await usage.call("POST", _path(kb_id, generate=True), by=alice)).json()["data"]

        overview = data["overview"]
        assert overview["documents_used"] == 2 and overview["documents_total"] == 2
        assert overview["model"] == "fast-model"
        assert overview["generated_at"]
        assert [d["filename"] for d in overview["documents"]] == ["file-0.md", "file-1.md"]
        assert overview["documents"][0]["summary"] == "Leave rules."
        assert overview["links"] == [
            {
                "source": overview["documents"][0]["id"],
                "target": overview["documents"][1]["id"],
                "shared": ["HR"],
            }
        ]
        assert overview["summary"]
        # Only the ready documents were read, from the owner's store.
        assert [user_id for user_id, _ in chunks.read] == [alice.id, alice.id]
        # One index call and one summary call, both recorded once.
        assert provider.calls == 2
        rows = await usage.rows()
        assert sum(row.total_tokens for row in rows) == 2 * UNIT
        assert {(row.user_id, row.entry, row.source_type, row.source_id) for row in rows} == {
            (alice.id, "kb_overview", "endpoint", kb_id)
        }
        # What GET returns is what was stored.
        again = (await usage.call("GET", _path(kb_id), by=alice)).json()["data"]
        assert again["overview"] == overview

    async def test_regenerating_replaces_the_overview(
        self, usage: Usage, provider: Provider, chunks: _Chunks  # noqa: F811
    ) -> None:
        provider.text = _ANSWER
        alice = await usage.user("alice")
        kb_id = await _kb_with_documents(usage, alice)
        first = (await usage.call("POST", _path(kb_id, generate=True), by=alice)).json()["data"]

        await usage.add(
            KBDocument(
                id="late-doc", kb_id=kb_id, filename="late.md", file_path="/x", file_type="md",
                status="ready",
            )
        )
        second = (await usage.call("POST", _path(kb_id, generate=True), by=alice)).json()["data"]

        assert second["overview"]["documents_used"] == 3
        assert second["overview"]["generated_at"] >= first["overview"]["generated_at"]
        assert len(await _stored(kb_id)) == 1

    async def test_an_organizations_knowledge_base_puts_its_organization_on_the_usage(
        self, usage: Usage, provider: Provider, chunks: _Chunks  # noqa: F811
    ) -> None:
        alice = await usage.user("alice")
        org = await usage.org("acme", alice)
        kb_id = await _kb_with_documents(usage, alice, org_id=org.id)
        await usage.call("POST", _path(kb_id, generate=True), by=alice, expect=tuple(range(200, 600)))
        rows = await usage.rows()
        assert rows and {row.org_id for row in rows} == {org.id}

    async def test_no_ready_document_is_refused_without_a_model_call(
        self, usage: Usage, provider: Provider, chunks: _Chunks  # noqa: F811
    ) -> None:
        alice = await usage.user("alice")
        kb_id = await _kb_with_documents(usage, alice, ready=0, failed=1)

        response = await usage.call("POST", _path(kb_id, generate=True), by=alice, expect=400)

        assert response.json()["error_code"] == "kb_overview_no_documents"
        assert provider.calls == 0 and await _stored(kb_id) == []

    async def test_an_exhausted_quota_is_refused_before_any_model_call(
        self, usage: Usage, provider: Provider, chunks: _Chunks  # noqa: F811
    ) -> None:
        provider.text = _ANSWER
        alice = await usage.user("alice")
        kb_id = await _kb_with_documents(usage, alice)
        await usage.cap(2 * UNIT)
        await usage.call("POST", _path(kb_id, generate=True), by=alice)  # uses the whole quota
        before = (await usage.call("GET", _path(kb_id), by=alice)).json()["data"]["overview"]
        calls = provider.calls

        response = await usage.call("POST", _path(kb_id, generate=True), by=alice, expect=429)

        assert response.json()["error_code"] == "token_quota_exceeded"
        assert provider.calls == calls
        assert chunks.read.count((alice.id, before["documents"][0]["id"])) == 1
        # The overview made earlier is still there and can still be read.
        after = (await usage.call("GET", _path(kb_id), by=alice)).json()["data"]["overview"]
        assert after == before

    async def test_a_quota_that_runs_out_on_the_way_stops_the_generation(
        self, usage: Usage, provider: Provider, chunks: _Chunks  # noqa: F811
    ) -> None:
        provider.text = _ANSWER
        alice = await usage.user("alice")
        kb_id = await _kb_with_documents(usage, alice, ready=2)
        before = (await usage.call("POST", _path(kb_id, generate=True), by=alice)).json()["data"]
        spent = provider.calls  # 2
        # Now 50 documents: ten index calls and a summary, with room for three.
        await usage.add(
            *[
                KBDocument(
                    id=f"more-{i}", kb_id=kb_id, filename=f"more-{i}.md", file_path="/x",
                    file_type="md", status="ready",
                )
                for i in range(48)
            ]
        )  # fmt: skip
        await usage.cap((spent + 3) * UNIT)

        response = await usage.call("POST", _path(kb_id, generate=True), by=alice, expect=429)

        assert response.json()["error_code"] == "token_quota_exceeded"
        # Three calls run at once; the fourth was not started.
        assert provider.calls == spent + 3
        # What was spent is recorded, all of it.
        assert await usage.recorded() == provider.calls * UNIT
        assert await usage.quota_used(alice) == (spent + 3) * UNIT
        after = (await usage.call("GET", _path(kb_id), by=alice)).json()["data"]
        assert after["overview"] == before["overview"]
        assert len(await _stored(kb_id)) == 1

    async def test_a_quota_that_runs_out_before_the_summary_stores_nothing(
        self, usage: Usage, provider: Provider, chunks: _Chunks  # noqa: F811
    ) -> None:
        provider.text = _ANSWER
        alice = await usage.user("alice")
        kb_id = await _kb_with_documents(usage, alice, ready=2)  # one index call, one summary
        await usage.cap(UNIT)

        response = await usage.call("POST", _path(kb_id, generate=True), by=alice, expect=429)

        assert response.json()["error_code"] == "token_quota_exceeded"
        assert provider.calls == 1
        assert await usage.recorded() == UNIT
        assert await _stored(kb_id) == []

    async def test_a_model_failure_keeps_the_previous_overview(
        self, usage: Usage, provider: Provider, chunks: _Chunks  # noqa: F811
    ) -> None:
        provider.text = _ANSWER
        alice = await usage.user("alice")
        kb_id = await _kb_with_documents(usage, alice)
        before = (await usage.call("POST", _path(kb_id, generate=True), by=alice)).json()["data"]

        provider.fail_from = provider.calls + 1
        response = await usage.call("POST", _path(kb_id, generate=True), by=alice, expect=502)

        assert response.json()["error_code"] == "kb_overview_failed"
        assert "provider is down" not in response.text
        after = (await usage.call("GET", _path(kb_id), by=alice)).json()["data"]
        assert after["overview"] == before["overview"]

    @pytest.mark.timeout(60)
    async def test_a_second_generation_at_the_same_time_is_refused_without_a_model_call(
        self, usage: Usage, provider: Provider, chunks: _Chunks  # noqa: F811
    ) -> None:
        provider.text = _ANSWER
        provider.hang_at = 1  # the first generation's first model call does not answer
        alice = await usage.user("alice")
        kb_id = await _kb_with_documents(usage, alice)
        other_kb = await _kb_with_documents(usage, alice)
        assert (await usage.call("GET", _path(kb_id), by=alice)).json()["data"]["generating"] is False

        first = asyncio.create_task(
            usage.call("POST", _path(kb_id, generate=True), by=alice, expect=tuple(range(200, 600)))
        )
        await asyncio.wait_for(provider.hung.wait(), 20)
        calls, reads = provider.calls, len(chunks.read)

        second = await usage.call("POST", _path(kb_id, generate=True), by=alice, expect=409)

        assert second.json()["error_code"] == "kb_overview_in_progress"
        assert provider.calls == calls and len(chunks.read) == reads
        state = (await usage.call("GET", _path(kb_id), by=alice)).json()["data"]
        assert state["generating"] is True and state["overview"] is None
        # Another knowledge base is not held up.
        assert (await usage.call("GET", _path(other_kb), by=alice)).json()["data"]["generating"] is False

        # The client of the first request goes away: the knowledge base is free again.
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert (await usage.call("GET", _path(kb_id), by=alice)).json()["data"]["generating"] is False
        provider.hang_at = 0
        again = await usage.call("POST", _path(kb_id, generate=True), by=alice)
        assert again.json()["data"]["overview"]["documents_used"] == 2
        assert again.json()["data"]["generating"] is False
        assert len(await _stored(kb_id)) == 1

    @pytest.mark.timeout(60)
    async def test_a_generation_that_takes_too_long_is_stopped(
        self, usage: Usage, provider: Provider, chunks: _Chunks, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        provider.text = _ANSWER
        alice = await usage.user("alice")
        kb_id = await _kb_with_documents(usage, alice)
        before = (await usage.call("POST", _path(kb_id, generate=True), by=alice)).json()["data"]
        spent = provider.calls
        monkeypatch.setattr(overview_mod, "GENERATION_TIMEOUT_SECONDS", 0.5)
        provider.hang_at = spent + 2  # the index call answers, the summary call never does

        began = time.monotonic()
        response = await usage.call("POST", _path(kb_id, generate=True), by=alice, expect=502)
        took = time.monotonic() - began

        assert response.json()["error_code"] == "kb_overview_timed_out"
        assert 0.4 < took < 10
        # The calls that finished are recorded as billed. The one that was
        # cut off never reported: the model client records an estimate of
        # what was sent, marked as one.
        rows = await usage.rows()
        assert sum(r.total_tokens for r in rows if not r.estimated) == (spent + 1) * UNIT
        cut_off = [r for r in rows if r.estimated]
        assert len(cut_off) == 1 and cut_off[0].total_tokens > 0
        assert {r.entry for r in rows} == {"kb_overview"}
        after = (await usage.call("GET", _path(kb_id), by=alice)).json()["data"]
        assert after["overview"] == before["overview"] and after["generating"] is False
        assert len(await _stored(kb_id)) == 1
        provider.hang_at = 0
        await usage.call("POST", _path(kb_id, generate=True), by=alice)

    @pytest.mark.timeout(60)
    async def test_a_first_generation_that_times_out_leaves_no_row(
        self, usage: Usage, provider: Provider, chunks: _Chunks, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        provider.text = _ANSWER
        alice = await usage.user("alice")
        kb_id = await _kb_with_documents(usage, alice)
        monkeypatch.setattr(overview_mod, "GENERATION_TIMEOUT_SECONDS", 0.5)
        provider.hang_at = 1

        await usage.call("POST", _path(kb_id, generate=True), by=alice, expect=502)

        assert await _stored(kb_id) == []
        state = (await usage.call("GET", _path(kb_id), by=alice)).json()["data"]
        assert state["overview"] is None and state["generating"] is False

    def test_the_deadline_is_three_minutes(self) -> None:
        assert overview_mod.GENERATION_TIMEOUT_SECONDS == 180

    async def test_a_failed_generation_frees_the_knowledge_base(
        self, usage: Usage, provider: Provider, chunks: _Chunks  # noqa: F811
    ) -> None:
        provider.text = _ANSWER
        alice = await usage.user("alice")
        kb_id = await _kb_with_documents(usage, alice)
        provider.fail_from = 1
        await usage.call("POST", _path(kb_id, generate=True), by=alice, expect=502)
        assert (await usage.call("GET", _path(kb_id), by=alice)).json()["data"]["generating"] is False
        provider.fail_from = 0
        await usage.call("POST", _path(kb_id, generate=True), by=alice)

    @pytest.mark.parametrize("generate", [False, True])
    async def test_only_the_owner_reads_and_generates(
        self, usage: Usage, provider: Provider, chunks: _Chunks, generate: bool  # noqa: F811
    ) -> None:
        provider.text = _ANSWER
        alice, colleague, outsider = (
            await usage.user("alice"), await usage.user("colleague"), await usage.user("outsider"),
        )  # fmt: skip
        admin = await usage.user("root", is_admin=True)
        org = await usage.org("acme", alice, colleague)
        await usage.org("other", outsider)
        kb_id = await _kb_with_documents(usage, alice, org_id=org.id)
        await usage.call("POST", _path(kb_id, generate=True), by=alice)
        calls = provider.calls

        method = "POST" if generate else "GET"
        for someone in (colleague, outsider, admin):
            response = await usage.call(method, _path(kb_id, generate), by=someone, expect=404)
            assert "Leave rules" not in response.text
        await usage.call(method, _path(kb_id, generate), expect=401)
        await usage.call(method, _path(str(uuid.uuid4()), generate), by=alice, expect=404)
        assert provider.calls == calls


class TestRemoval:
    async def test_the_overview_goes_with_the_knowledge_base(
        self, usage: Usage, provider: Provider, chunks: _Chunks, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
        tmp_path: Path,
    ) -> None:
        from fim_one.web.api import knowledge_bases as api_mod

        provider.text = _ANSWER
        alice = await usage.user("alice")
        kb_id = await _kb_with_documents(usage, alice)
        kept = await _kb_with_documents(usage, alice)
        for each in (kb_id, kept):
            await usage.call("POST", _path(each, generate=True), by=alice)

        class _NoVectors:
            async def delete_kb(self, **_: Any) -> None:
                return None

        monkeypatch.setattr(api_mod, "get_kb_manager", lambda: _NoVectors())
        monkeypatch.setattr(api_mod, "_UPLOADS_DIR", tmp_path / "kb-uploads")
        await usage.call("DELETE", f"/api/knowledge-bases/{kb_id}", by=alice)

        assert await _stored(kb_id) == []
        assert len(await _stored(kept)) == 1

    async def test_the_overview_goes_with_the_account(
        self, usage: Usage, provider: Provider, chunks: _Chunks  # noqa: F811
    ) -> None:
        provider.text = _ANSWER
        alice, bob = await usage.user("alice"), await usage.user("bob")
        kb_id = await _kb_with_documents(usage, alice)
        kept = await _kb_with_documents(usage, bob)
        await usage.call("POST", _path(kb_id, generate=True), by=alice)
        await usage.call("POST", _path(kept, generate=True), by=bob)
        await usage.settle()

        async with create_session() as db:
            await purge_user_data(db, alice.id)
            await db.commit()

        assert await _stored(kb_id) == []
        assert len(await _stored(kept)) == 1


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
        schema = f"kb_overview_migration_{uuid.uuid4().hex[:12]}"
        with engine.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        engine.dispose()
        engine = sa.create_engine(
            url, future=True, connect_args={"options": f"-csearch_path={schema}"}
        )
    else:
        sa.event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE knowledge_bases (id VARCHAR(36) PRIMARY KEY)"))
        conn.execute(text("INSERT INTO knowledge_bases (id) VALUES ('kb-1')"))
    yield engine
    if schema is not None:
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    engine.dispose()


def _migrate(engine: sa.Engine, direction: str) -> None:
    module = importlib.import_module(_MIGRATION)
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
        "unique": sorted(tuple(u["column_names"]) for u in inspector.get_unique_constraints(_TABLE)),
    }


_INSERT = (
    "INSERT INTO kb_overviews"
    " (id, kb_id, summary, documents, links, documents_used, documents_total, generated_at)"
    " VALUES (:id, 'kb-1', 's', '[]', '[]', 0, 0, CURRENT_TIMESTAMP)"
)


class TestMigration:
    def test_upgrade_creates_the_table(self, legacy_db: sa.Engine) -> None:
        _migrate(legacy_db, "upgrade")
        shape = _shape(legacy_db)
        assert shape["columns"] == {
            "id", "kb_id", "summary", "documents", "links", "documents_used", "documents_total",
            "model", "generated_at", "created_at", "updated_at",
        }  # fmt: skip
        assert shape["nullable"] == {"model", "updated_at"}
        assert shape["foreign_keys"] == [(("kb_id",), "knowledge_bases", "CASCADE")]
        assert shape["unique"] == [("kb_id",)]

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
        _migrate(legacy_db, "upgrade")
        assert _shape(legacy_db) == upgraded

    def test_one_row_per_knowledge_base_and_it_goes_with_it(self, legacy_db: sa.Engine) -> None:
        _migrate(legacy_db, "upgrade")
        with legacy_db.begin() as conn:
            conn.execute(text(_INSERT), {"id": "o-1"})
        with pytest.raises(sa.exc.IntegrityError):
            with legacy_db.begin() as conn:
                conn.execute(text(_INSERT), {"id": "o-2"})
        with legacy_db.begin() as conn:
            conn.execute(text("DELETE FROM knowledge_bases WHERE id = 'kb-1'"))
        with legacy_db.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM kb_overviews")).scalar() == 0


def test_the_model_and_the_migration_agree() -> None:
    engine = sa.create_engine("sqlite://", future=True)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE knowledge_bases (id VARCHAR(36) PRIMARY KEY)"))
    _migrate(engine, "upgrade")
    migrated = _shape(engine)
    table = Base.metadata.tables[_TABLE]
    assert migrated["columns"] == {c.name for c in table.columns}
    assert migrated["nullable"] == {c.name for c in table.columns if c.nullable}
    (fk,) = table.c["kb_id"].foreign_keys
    assert fk.ondelete == "CASCADE"
    assert any(
        isinstance(c, sa.UniqueConstraint) and [col.name for col in c.columns] == ["kb_id"]
        for c in table.constraints
    )


def test_it_is_on_the_single_line_after_the_retrieval_events() -> None:
    script = ScriptDirectory(str(Path(fim_one.__file__).parent / "migrations"))
    (head,) = script.get_heads()
    assert "t04m2d1b2c3d" in {r.revision for r in script.iterate_revisions(head, "base")}
    revision = script.get_revision("t04m2d1b2c3d")
    assert revision is not None and revision.down_revision == "t04m2a1b2c3d"
