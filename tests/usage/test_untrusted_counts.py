"""Counts a provider reports are not trusted to be sane numbers."""

from __future__ import annotations

import logging
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from fim_one.core.model.usage import MAX_CALL_TOKENS, UsageMeter, UsageTracker
from fim_one.core.usage import ledger
from fim_one.core.usage.ledger import UsageEntry, write_entries
from fim_one.db.models.usage_ledger import UsageLedger

from .db import factory  # noqa: F401

Factory = async_sessionmaker[AsyncSession]


def _entry(model: str, total: int, **fields: Any) -> UsageEntry:
    return UsageEntry(
        user_id="u1",
        org_id=None,
        source_type="conversation",
        source_id="c",
        entry="chat",
        model=model,
        total_tokens=total,
        **fields,
    )


async def _stored(factory: Factory) -> dict[str | None, UsageLedger]:  # noqa: F811
    async with factory() as db:
        return {row.model: row for row in (await db.execute(select(UsageLedger))).scalars()}


class TestMeter:
    def test_total_is_never_less_than_its_parts(self) -> None:
        meter = UsageMeter()
        meter.add("m", {"prompt_tokens": 50_000, "completion_tokens": 2_000, "total_tokens": 1})
        assert meter.total() == 52_000

    def test_a_larger_total_is_kept(self) -> None:
        meter = UsageMeter()
        meter.add("m", {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 40})
        assert meter.total() == 40

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), -5, "12", [3]])
    def test_a_bad_count_is_zero_and_the_rest_is_counted(
        self, bad: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        meter = UsageMeter()
        with caplog.at_level(logging.WARNING, logger="fim_one.core.model.usage"):
            meter.add("m", {"prompt_tokens": bad, "completion_tokens": 10})
        assert meter.total() == 10
        assert "prompt_tokens" in caplog.text

    def test_a_count_too_large_to_store_is_cut(self, caplog: pytest.LogCaptureFixture) -> None:
        meter = UsageMeter()
        with caplog.at_level(logging.WARNING, logger="fim_one.core.model.usage"):
            meter.add("m", {"prompt_tokens": 3_000_000_000, "completion_tokens": 5})
        (item,) = meter.drain()
        assert item.prompt_tokens == MAX_CALL_TOKENS
        assert item.total_tokens == MAX_CALL_TOKENS
        assert "larger than can be stored" in caplog.text

    def test_a_missing_count_says_nothing(self, caplog: pytest.LogCaptureFixture) -> None:
        meter = UsageMeter()
        with caplog.at_level(logging.WARNING, logger="fim_one.core.model.usage"):
            meter.add("m", {"prompt_tokens": 7, "completion_tokens": None})
        assert meter.total() == 7
        assert caplog.text == ""

    async def test_the_run_tracker_reads_counts_the_same_way(self) -> None:
        tracker = UsageTracker()
        await tracker.record(
            {"prompt_tokens": 50_000, "completion_tokens": float("nan"), "total_tokens": 1}
        )
        assert tracker.get_summary().total_tokens == 50_000


class TestLedger:
    async def test_counts_are_cut_to_their_columns(self, factory: Factory) -> None:  # noqa: F811
        """On PostgreSQL the uncut row fails the insert and takes the other with it."""
        stored = await write_entries(
            [
                _entry("big", 3_000_000_000, prompt_tokens=3_000_000_000, completion_tokens=5),
                _entry("fast", 700, prompt_tokens=600, completion_tokens=100),
            ]
        )
        assert stored is True
        rows = await _stored(factory)
        assert rows["fast"].total_tokens == 700
        assert rows["big"].total_tokens == 3_000_000_000
        assert rows["big"].prompt_tokens == 2**31 - 1

    async def test_a_refused_row_does_not_lose_the_others(
        self,
        factory: Factory,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        real = ledger._rows

        def rows(entries: Any) -> list[Any]:
            built = real(entries)
            for row in built:
                if row.model == "bad":
                    row.source_type = None  # NOT NULL: the database refuses the row
            return built

        monkeypatch.setattr(ledger, "_rows", rows)
        with caplog.at_level(logging.ERROR, logger="fim_one.core.usage.ledger"):
            stored = await write_entries(
                [_entry("good-1", 10), _entry("bad", 20), _entry("good-2", 30)]
            )
        assert stored is False
        assert sorted(m for m in await _stored(factory) if m) == ["good-1", "good-2"]
        assert caplog.text.count("Usage not recorded") == 1
        assert "model=bad" in caplog.text
