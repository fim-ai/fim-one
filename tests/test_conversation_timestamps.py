"""Conversation times carry their offset, whatever the database returns."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

from fim_one.web.api.conversations import _utc_iso


class TestUtcIso:
    def test_a_time_without_offset_is_utc(self) -> None:
        # SQLite hands back what was stored as UTC without an offset.
        assert _utc_iso(datetime(2026, 1, 2, 3, 4, 5)) == "2026-01-02T03:04:05+00:00"

    def test_an_offset_is_kept(self) -> None:
        assert _utc_iso(datetime(2026, 1, 2, tzinfo=UTC)) == "2026-01-02T00:00:00+00:00"
        ahead = timezone(timedelta(hours=8))
        assert _utc_iso(datetime(2026, 1, 2, tzinfo=ahead)) == "2026-01-02T00:00:00+08:00"

    def test_no_time_is_empty(self) -> None:
        assert _utc_iso(None) == ""
