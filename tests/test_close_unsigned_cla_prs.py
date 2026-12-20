"""Tests for scripts/close_unsigned_cla_prs.py, the 7-day unsigned-CLA closer."""

from __future__ import annotations

import importlib.util
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "close_unsigned_cla_prs.py"
_spec = importlib.util.spec_from_file_location("close_unsigned_cla_prs", _SCRIPT)
assert _spec is not None and _spec.loader is not None
closer = importlib.util.module_from_spec(_spec)
sys.modules["close_unsigned_cla_prs"] = closer
_spec.loader.exec_module(closer)

NOW = datetime(2026, 12, 20, 6, 30, tzinfo=UTC)
BOT_ASK = (
    "Thank you for your submission. Like many open-source projects, we ask "
    "that you sign our Contributor License Agreement before we can accept "
    "your contribution."
)
NAMED_ASK = (
    "@youjiju @shinefuer — the CLA check is still waiting on a signature. "
    "Please read the Contributor License Agreement, then sign."
)


def _observation(
    *,
    latest_conclusion: str | None = "failure",
    latest_status: str | None = "completed",
    first_failure: datetime | None = None,
    first_ask: datetime | None = None,
    checks_observed: bool = True,
    asks_observed: bool = True,
) -> object:
    return closer.PullObservation(
        number=54,
        head_sha="abc",
        latest_cla_conclusion=latest_conclusion,
        latest_cla_status=latest_status,
        first_cla_failure_at=first_failure,
        first_sign_ask_at=first_ask,
        checks_observed=checks_observed,
        asks_observed=asks_observed,
    )


class TestSignAskDetection:
    def test_bot_comment_is_a_sign_ask(self) -> None:
        assert closer.is_sign_ask(BOT_ASK) is True

    def test_named_maintainer_comment_is_a_sign_ask(self) -> None:
        assert closer.is_sign_ask(NAMED_ASK) is True

    def test_the_signature_phrase_is_not_an_ask(self) -> None:
        assert closer.is_sign_ask(closer.SIGNATURE_PHRASE) is False

    def test_unrelated_comment_is_not_an_ask(self) -> None:
        assert closer.is_sign_ask("Please rebase onto master.") is False

    def test_ordinary_cla_remark_is_not_an_ask(self) -> None:
        assert (
            closer.is_sign_ask(
                "Please clarify the CLA design and sign off on the approach."
            )
            is False
        )

    def test_claim_wording_is_not_an_ask(self) -> None:
        assert closer.is_sign_ask("Please sign the claim form.") is False


def _run(
    *,
    run_id: int,
    status: str = "completed",
    conclusion: str | None = "failure",
    started_at: datetime | None = None,
    completed_at: datetime | None = None,
    pr_numbers: frozenset[int] | None = None,
    association_failed: bool = False,
    head_sha: str = "abc",
) -> Any:
    return closer.CheckRun(
        id=run_id,
        head_sha=head_sha,
        completed_at=completed_at,
        started_at=started_at,
        conclusion=conclusion,
        status=status,
        pr_numbers=pr_numbers,
        association_failed=association_failed,
    )


class TestLatestClaRun:
    def test_queued_rerun_without_started_at_wins_over_older_failure(self) -> None:
        older = _run(
            run_id=1,
            started_at=datetime(2026, 10, 30, 14, 49, 47, tzinfo=UTC),
            completed_at=datetime(2026, 10, 30, 14, 49, 50, tzinfo=UTC),
        )
        queued = _run(
            run_id=2,
            status="queued",
            conclusion=None,
            started_at=None,
            completed_at=None,
        )

        latest = closer.latest_cla_run([older, queued])

        assert latest is queued
        observation = closer.PullObservation(
            number=54,
            head_sha="abc",
            latest_cla_conclusion=latest.conclusion,
            latest_cla_status=latest.status,
            first_cla_failure_at=older.completed_at,
            first_sign_ask_at=older.started_at,
            checks_observed=True,
            asks_observed=True,
        )
        decision = closer.decide_close(observation, NOW)
        assert decision.close is False
        assert decision.reason == "cla check is not complete"


class TestCheckRunAssociation:
    def test_run_for_another_pull_request_is_ignored(self) -> None:
        run = _run(run_id=1, pr_numbers=frozenset({99}))

        assert (
            closer.check_run_belongs_to_pull(run, 54, unique_head=True) is False
        )

    def test_run_naming_this_pull_request_is_kept(self) -> None:
        run = _run(run_id=1, pr_numbers=frozenset({54}))

        assert closer.check_run_belongs_to_pull(run, 54, unique_head=False) is True

    def test_unassociated_run_is_kept_only_on_a_unique_head(self) -> None:
        run = _run(run_id=1, pr_numbers=None)

        assert closer.check_run_belongs_to_pull(run, 54, unique_head=True) is True
        assert closer.check_run_belongs_to_pull(run, 54, unique_head=False) is False

    def test_annotation_lookup_failure_is_not_kept_on_a_unique_head(self) -> None:
        run = _run(run_id=1, pr_numbers=None, association_failed=True)

        assert closer.check_run_belongs_to_pull(run, 54, unique_head=True) is False

    def test_shared_head_unassociated_success_hides_an_older_failure(self) -> None:
        older_failure = _run(
            run_id=1,
            conclusion="failure",
            started_at=datetime(2026, 10, 30, 14, 49, 47, tzinfo=UTC),
            completed_at=datetime(2026, 10, 30, 14, 49, 50, tzinfo=UTC),
            pr_numbers=frozenset({54}),
        )
        newer_success = _run(
            run_id=2,
            conclusion="success",
            started_at=datetime(2026, 12, 20, 4, 5, 10, tzinfo=UTC),
            completed_at=datetime(2026, 12, 20, 4, 5, 13, tzinfo=UTC),
            pr_numbers=None,
        )
        newest = closer.latest_cla_run([older_failure, newer_success])

        assert newest is newer_success
        assert closer.check_run_belongs_to_pull(newer_success, 54, unique_head=False) is False

    def test_annotation_text_names_the_pull_request(self) -> None:
        numbers = closer._pr_numbers_from_annotations(
            [{"message": "Committers of Pull Request number 54 have to sign the CLA"}]
        )

        assert numbers == frozenset({54})


class TestClockStart:
    def test_clock_starts_at_the_first_cla_failure(self) -> None:
        failure = datetime(2026, 10, 30, 14, 49, 47, tzinfo=UTC)
        ask = datetime(2026, 10, 30, 14, 49, 45, tzinfo=UTC)
        observation = _observation(first_failure=failure, first_ask=ask)

        assert closer.clock_start(observation) == failure

    def test_later_sign_ask_does_not_restart_the_clock(self) -> None:
        failure = datetime(2026, 10, 30, 14, 49, 47, tzinfo=UTC)
        later_ask = datetime(2026, 12, 19, 17, 30, 5, tzinfo=UTC)
        observation = _observation(first_failure=failure, first_ask=later_ask)

        assert closer.clock_start(observation) == failure

    def test_missing_failure_does_not_start_the_clock(self) -> None:
        observation = _observation(
            first_failure=None,
            first_ask=datetime(2026, 12, 19, 17, 30, tzinfo=UTC),
            checks_observed=True,
            asks_observed=True,
        )

        assert closer.clock_start(observation) is None

    def test_unreliable_checks_do_not_start_the_clock(self) -> None:
        observation = _observation(
            first_failure=datetime(2026, 10, 30, 14, 49, 47, tzinfo=UTC),
            first_ask=datetime(2026, 10, 30, 14, 49, 45, tzinfo=UTC),
            checks_observed=False,
        )

        assert closer.clock_start(observation) is None


class TestCloseDecision:
    def test_unsigned_pr_inside_seven_days_stays_open(self) -> None:
        start = NOW - timedelta(days=6, hours=23)
        decision = closer.decide_close(
            _observation(first_failure=start, first_ask=start),
            NOW,
        )

        assert decision.close is False
        assert decision.reason == "still inside the 7-day window"

    def test_unsigned_pr_after_seven_days_closes(self) -> None:
        start = NOW - timedelta(days=7)
        decision = closer.decide_close(
            _observation(first_failure=start, first_ask=start),
            NOW,
        )

        assert decision.close is True
        assert decision.reason == "unsigned after 7 days"

    def test_signed_pr_is_not_closed_even_after_seven_days(self) -> None:
        start = NOW - timedelta(days=30)
        decision = closer.decide_close(
            _observation(
                latest_conclusion="success",
                first_failure=start,
                first_ask=start,
            ),
            NOW,
        )

        assert decision.close is False
        assert decision.reason == "cla signed"

    def test_pending_cla_check_is_not_closed(self) -> None:
        start = NOW - timedelta(days=30)
        decision = closer.decide_close(
            _observation(
                latest_conclusion=None,
                latest_status="in_progress",
                first_failure=start,
                first_ask=start,
            ),
            NOW,
        )

        assert decision.close is False

    def test_pr_54_named_request_on_20_dec_does_not_restart_the_clock(self) -> None:
        first_failure = datetime(2026, 10, 30, 14, 49, 47, tzinfo=UTC)
        named_ask = datetime(2026, 12, 19, 17, 30, 5, tzinfo=UTC)
        decision = closer.decide_close(
            _observation(first_failure=first_failure, first_ask=named_ask),
            NOW,
        )

        assert decision.close is True
        assert decision.clock_start == first_failure

    def test_pr_54_first_cla_failure_on_30_oct_is_past_seven_days(self) -> None:
        first_failure = datetime(2026, 10, 30, 14, 49, 47, tzinfo=UTC)
        first_ask = datetime(2026, 10, 30, 14, 49, 45, tzinfo=UTC)
        decision = closer.decide_close(
            _observation(first_failure=first_failure, first_ask=first_ask),
            NOW,
        )

        assert decision.close is True
        assert decision.clock_start == first_failure


class TestCloseComment:
    def test_close_comment_is_short_and_says_the_branch_stays(self) -> None:
        assert "7 days" in closer.CLOSE_COMMENT
        assert "branch was not deleted" in closer.CLOSE_COMMENT
        assert "remind" not in closer.CLOSE_COMMENT.lower()
