"""Tests for scripts/ruff_baseline.py, the CI check that lets recorded
ruff findings pass and refuses new ones."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "ruff_baseline.py"
_spec = importlib.util.spec_from_file_location("ruff_baseline_script", _SCRIPT)
assert _spec is not None and _spec.loader is not None
ruff_baseline = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ruff_baseline)


def _finding(file: str, code: str | None, row: int = 1) -> dict[str, Any]:
    return {
        "filename": str(ruff_baseline.ROOT / file),
        "code": code,
        "message": f"a {code} finding",
        "location": {"row": row, "column": 1},
    }


class TestCounting:
    def test_findings_are_counted_per_file_and_rule(self) -> None:
        found = [
            _finding("src/a.py", "E501", 3),
            _finding("src/a.py", "E501", 9),
            _finding("src/a.py", "F401"),
            _finding("tests/b.py", "E501"),
        ]

        assert ruff_baseline.count(found) == {
            "src/a.py": {"E501": 2, "F401": 1},
            "tests/b.py": {"E501": 1},
        }

    def test_a_file_that_does_not_parse_is_counted_too(self) -> None:
        assert ruff_baseline.count([_finding("src/a.py", None)]) == {
            "src/a.py": {"syntax-error": 1}
        }


BASELINE = {"src/a.py": {"E501": 2, "F401": 1}}


class TestComparing:

    def test_the_recorded_findings_pass_wherever_their_lines_are(self) -> None:
        moved = [_finding("src/a.py", "E501", 40), _finding("src/a.py", "E501", 90)]

        assert ruff_baseline.over(ruff_baseline.count(moved), BASELINE) == []

    @pytest.mark.parametrize(
        ("found", "expected"),
        [
            # One more of a recorded rule, a rule new to the file, a new file.
            ([("src/a.py", "E501")] * 3, [("src/a.py", "E501", 3, 2)]),
            ([("src/a.py", "B006")], [("src/a.py", "B006", 1, 0)]),
            ([("src/new.py", "E501")], [("src/new.py", "E501", 1, 0)]),
        ],
    )
    def test_one_more_than_recorded_is_new(
        self, found: list[tuple[str, str]], expected: list[tuple[str, str, int, int]]
    ) -> None:
        current = ruff_baseline.count([_finding(file, code) for file, code in found])

        assert ruff_baseline.over(current, BASELINE) == expected

    def test_findings_that_are_gone_are_counted(self) -> None:
        current = ruff_baseline.count([_finding("src/a.py", "E501")])

        assert ruff_baseline.under(current, BASELINE) == 2  # one E501 and the F401


class TestTheBaselineFile:
    def test_it_is_what_the_script_writes(self) -> None:
        """Sorted counts per file and rule, for paths under src/ and tests/."""
        recorded = json.loads(ruff_baseline.BASELINE.read_text(encoding="utf-8"))

        assert list(recorded) == sorted(recorded)
        for file, rules in recorded.items():
            assert file.startswith(("src/", "tests/")) and "\\" not in file
            assert rules and all(isinstance(n, int) and n > 0 for n in rules.values())
