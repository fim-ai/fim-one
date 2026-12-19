#!/usr/bin/env python3
"""Ruff, held to a baseline: findings already there pass, new ones do not.

``ruff check src tests`` reports a few thousand findings that predate the
check being part of CI. Fixing them all at once is a change nobody can
review, so they are recorded in ``scripts/ruff-baseline.json`` as a count
per file and rule, and this script fails only when a file has **more**
findings of a rule than recorded. Counts, not line numbers: editing a
file moves its lines, and must not turn an old finding into a new one.

    uv run python scripts/ruff_baseline.py            # what CI runs
    uv run python scripts/ruff_baseline.py --update   # record the current state

Run ``--update`` after fixing findings, so the fixed ones cannot come
back (the check says when the baseline allows more than there is). Do not
run it to make a new finding pass: fix the finding.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
BASELINE = ROOT / "scripts" / "ruff-baseline.json"
PATHS = ("src", "tests")

Counts = dict[str, dict[str, int]]


def findings() -> list[dict[str, Any]]:
    """What ruff reports for :data:`PATHS`, by the project's configuration."""
    done = subprocess.run(
        [sys.executable, "-m", "ruff", "check", *PATHS, "--output-format", "json", "--exit-zero"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        sys.stderr.write(done.stderr)
        raise SystemExit(f"ruff could not be run (exit {done.returncode})")
    found: list[dict[str, Any]] = json.loads(done.stdout)
    return found


def _file(finding: dict[str, Any]) -> str:
    path = Path(finding["filename"])
    if path.is_absolute():
        path = path.relative_to(ROOT)
    return path.as_posix()


def _rule(finding: dict[str, Any]) -> str:
    # A file ruff cannot parse has no rule code.
    return str(finding.get("code") or "syntax-error")


def count(found: list[dict[str, Any]]) -> Counts:
    """Findings per file and rule, both sorted."""
    tally = Counter((_file(finding), _rule(finding)) for finding in found)
    counts: Counts = {}
    for (file, rule), number in sorted(tally.items()):
        counts.setdefault(file, {})[rule] = number
    return counts


def over(current: Counts, baseline: Counts) -> list[tuple[str, str, int, int]]:
    """``(file, rule, found, allowed)`` wherever there is more than recorded."""
    return [
        (file, rule, number, baseline.get(file, {}).get(rule, 0))
        for file, rules in current.items()
        for rule, number in rules.items()
        if number > baseline.get(file, {}).get(rule, 0)
    ]


def under(current: Counts, baseline: Counts) -> int:
    """How many findings the baseline allows that are no longer there."""
    return sum(
        allowed - current.get(file, {}).get(rule, 0)
        for file, rules in baseline.items()
        for rule, allowed in rules.items()
        if allowed > current.get(file, {}).get(rule, 0)
    )


def main(argv: list[str]) -> int:
    found = findings()
    current = count(found)
    if "--update" in argv:
        BASELINE.write_text(json.dumps(current, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        print(f"ruff baseline: recorded {len(found)} finding(s) in {len(current)} file(s)")
        return 0

    baseline: Counts = json.loads(BASELINE.read_text(encoding="utf-8"))
    new = over(current, baseline)
    if not new:
        fixed = under(current, baseline)
        if fixed:
            print(
                f"ruff baseline: no new findings; {fixed} recorded finding(s) are gone. "
                "Run `uv run python scripts/ruff_baseline.py --update` to keep them out."
            )
        else:
            print("ruff baseline: no new findings")
        return 0

    print("ruff baseline: new findings (found > recorded):\n")
    for file, rule, number, allowed in new:
        print(f"  {file}: {rule} x{number} (recorded: {allowed})")
        for finding in found:
            if _file(finding) == file and _rule(finding) == rule:
                row = finding["location"]["row"]
                print(f"      {file}:{row}: {finding['message']}")
    print(
        "\nThe lines listed are every finding of that rule in the file: "
        "the new ones are among them. Fix them (`uv run ruff check --fix <file>` "
        "fixes many), then run this again."
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
