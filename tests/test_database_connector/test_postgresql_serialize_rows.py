"""PostgreSQL row serialization for array columns and ``array_agg()``."""

from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

from fim_one.core.tool.connector.database.drivers.postgresql import _serialize_rows

_ID = UUID("7b0d7f0e-1c2f-4f6a-9f0e-0a1b2c3d4e5f")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ([_ID], [str(_ID)]),
        ([Decimal("1.5"), None], [1.5, None]),
        ([date(2026, 1, 2)], ["2026-01-02"]),
        ([datetime(2026, 1, 2, 3, 4, 5)], ["2026-01-02T03:04:05"]),
        ([time(3, 4, 5)], ["03:04:05"]),
        ([timedelta(seconds=5)], ["0:00:05"]),
        ([b"abc"], ["<binary 3 bytes>"]),
        ([[Decimal("1"), Decimal("2")]], [[1.0, 2.0]]),
        ([(1.0, 2.0)], [[1.0, 2.0]]),
        ([], []),
        ([1, "a", True, None], [1, "a", True, None]),
        ({"k": "v"}, {"k": "v"}),
        (None, None),
    ],
)
def test_serialize_rows_handles_arrays_for_json(value: object, expected: object) -> None:
    assert json.loads(json.dumps(_serialize_rows([[value]]))) == [[expected]]
