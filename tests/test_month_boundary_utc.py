"""The month a usage figure belongs to is the UTC month.

A server whose clock is ahead of UTC is in the previous UTC month for the
first hours of its own. The ledger's timestamps are UTC, so a window that
starts at the local month would leave those hours out.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

import pytest

from fim_one.web.services import quota_backend

# 02:00 on 1 December at UTC+8.
_NOW = datetime(2026, 11, 30, 18, 0, tzinfo=UTC)


class _Clock(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> "_Clock":
        return cls.fromtimestamp(_NOW.timestamp(), tz)


class _LocalDate(date):
    @classmethod
    def today(cls) -> "_LocalDate":
        return cls(2026, 12, 1)


class TestMonthBoundary:
    def test_the_quota_resets_at_the_next_utc_month(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(quota_backend, "datetime", _Clock)
        monkeypatch.setattr(quota_backend, "date", _LocalDate, raising=False)
        assert quota_backend.next_month_reset() == datetime(2026, 12, 1, tzinfo=UTC)
