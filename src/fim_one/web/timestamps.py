"""Times as the API writes them."""

from __future__ import annotations

from datetime import UTC, datetime


def utc_iso(moment: datetime) -> str:
    """*moment* in ISO 8601 with its offset.

    SQLite returns UTC times without one, which a browser would read as
    local time.
    """
    return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).isoformat()
