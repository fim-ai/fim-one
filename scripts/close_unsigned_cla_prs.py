#!/usr/bin/env python3
"""Close open pull requests whose CLA is still unsigned after 7 days.

The clock starts at the first ``cla`` check failure on the pull request.
A later comment asking contributors to sign does not restart it. If the
first failure cannot be observed, the pull request is left open. Signing
before day 7 leaves the pull request open. The closer posts a short
comment, closes the pull request, and does not delete the branch. It
does not post a reminder before closing.

    GITHUB_TOKEN=... python3 scripts/close_unsigned_cla_prs.py
    python3 scripts/close_unsigned_cla_prs.py --dry-run
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

TIMEOUT = timedelta(days=7)
CLA_CHECK_NAME = "cla"
SIGNATURE_PHRASE = "I have read the CLA Document and I hereby sign the CLA"
_PR_NUMBER_IN_TEXT = re.compile(r"Pull Request number (\d+)", re.IGNORECASE)
_SIGN_ASK_PATTERNS = (
    re.compile(r"\bsign (?:the |our )?cla\b", re.IGNORECASE),
    re.compile(r"\bsign (?:the |our )?contributor license agreement\b", re.IGNORECASE),
    re.compile(r"\bcla assistant lite bot\b", re.IGNORECASE),
    re.compile(r"\bwaiting on a signature\b", re.IGNORECASE),
    re.compile(r"\bhave to sign the cla\b", re.IGNORECASE),
)
CLOSE_COMMENT = (
    "Closing this pull request because the Contributor License Agreement "
    "was not signed within 7 days. The branch was not deleted. After every "
    "contributor has signed, the pull request can be reopened."
)
API_ROOT = "https://api.github.com"
USER_AGENT = "fim-one-cla-timeout"


@dataclass(frozen=True)
class TimedText:
    """A comment or review body with the time it was posted."""

    created_at: datetime
    body: str


@dataclass(frozen=True)
class CheckRun:
    """One ``cla`` check run on a pull-request commit."""

    id: int
    head_sha: str
    completed_at: datetime | None
    started_at: datetime | None
    conclusion: str | None
    status: str
    pr_numbers: frozenset[int] | None
    association_failed: bool = False


@dataclass(frozen=True)
class PullObservation:
    """Facts the closer needs about one open pull request."""

    number: int
    head_sha: str
    latest_cla_conclusion: str | None
    latest_cla_status: str | None
    first_cla_failure_at: datetime | None
    first_sign_ask_at: datetime | None
    checks_observed: bool
    asks_observed: bool


@dataclass(frozen=True)
class CloseDecision:
    """Whether to close a pull request, and why."""

    close: bool
    reason: str
    clock_start: datetime | None


JsonGetter = Callable[[str], Any]


def parse_github_time(value: str | None) -> datetime | None:
    """Parse a GitHub timestamp into an aware UTC datetime."""
    if not value:
        return None
    text = value.replace("Z", "+00:00")
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def is_signature_comment(body: str) -> bool:
    """True when the body is the exact CLA signature phrase."""
    return body.strip() == SIGNATURE_PHRASE


def is_sign_ask(body: str) -> bool:
    """True when a comment or review asks contributors to sign the CLA."""
    if is_signature_comment(body):
        return False
    return any(pattern.search(body) for pattern in _SIGN_ASK_PATTERNS)


def first_sign_ask_at(items: Iterable[TimedText]) -> datetime | None:
    """Earliest comment or review that asks contributors to sign."""
    times = [item.created_at for item in items if is_sign_ask(item.body)]
    return min(times) if times else None


def first_cla_failure_at(runs: Iterable[CheckRun]) -> datetime | None:
    """Earliest completed ``cla`` check failure."""
    times: list[datetime] = []
    for run in runs:
        if run.conclusion != "failure":
            continue
        stamp = run.completed_at or run.started_at
        if stamp is not None:
            times.append(stamp)
    return min(times) if times else None


def _run_sort_key(run: CheckRun) -> tuple[datetime, int]:
    stamp = run.started_at or run.completed_at or datetime.min.replace(tzinfo=UTC)
    return (stamp, run.id)


def latest_cla_run(runs: Sequence[CheckRun]) -> CheckRun | None:
    """Current ``cla`` check on the head: an incomplete re-run wins over an older result."""
    if not runs:
        return None
    incomplete = [run for run in runs if run.status != "completed"]
    pool = incomplete or list(runs)
    return max(pool, key=_run_sort_key)


def check_run_belongs_to_pull(
    run: CheckRun, pull_number: int, *, unique_head: bool
) -> bool:
    """True when this CLA check is for ``pull_number``.

    ``pull_request_target`` runs often leave ``pull_requests`` empty. Those
    runs are kept only when annotations name this pull request, or when no
    other open pull request shares the head SHA.
    """
    if run.association_failed:
        return False
    if run.pr_numbers is not None:
        return pull_number in run.pr_numbers
    return unique_head


def clock_start(observation: PullObservation) -> datetime | None:
    """When the 7-day unsigned-CLA clock starts, or None if unknown.

    The clock starts at the first CLA failure on the pull request. A later
    sign ask does not restart it. If that failure cannot be observed, the
    clock does not start.
    """
    if not observation.checks_observed:
        return None
    return observation.first_cla_failure_at


def decide_close(observation: PullObservation, now: datetime) -> CloseDecision:
    """Decide whether an open pull request should be closed for unsigned CLA."""
    if observation.latest_cla_status != "completed":
        return CloseDecision(False, "cla check is not complete", None)
    if observation.latest_cla_conclusion == "success":
        return CloseDecision(False, "cla signed", None)
    if observation.latest_cla_conclusion != "failure":
        return CloseDecision(False, "cla check is not a failure", None)

    start = clock_start(observation)
    if start is None:
        return CloseDecision(False, "clock start could not be observed", None)
    if now < start + TIMEOUT:
        return CloseDecision(False, "still inside the 7-day window", start)
    return CloseDecision(True, "unsigned after 7 days", start)


def _request_json(url: str, token: str) -> Any:
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        payload = response.read().decode("utf-8")
        link = response.headers.get("Link", "")
    data = json.loads(payload) if payload else None
    return data, link


def _next_link(link_header: str) -> str | None:
    for part in link_header.split(","):
        section = part.strip()
        if 'rel="next"' not in section:
            continue
        start = section.find("<")
        end = section.find(">")
        if start != -1 and end != -1:
            return section[start + 1 : end]
    return None


def github_get_all(token: str, url: str) -> list[Any]:
    """GET a GitHub list endpoint, following ``rel=next`` pagination."""
    items: list[Any] = []
    next_url: str | None = url
    while next_url:
        data, link = _request_json(next_url, token)
        if isinstance(data, list):
            items.extend(data)
        elif data is not None:
            items.append(data)
        next_url = _next_link(link)
    return items


def github_get(token: str, url: str) -> Any:
    """GET a single GitHub resource."""
    data, _link = _request_json(url, token)
    return data


def github_send(token: str, url: str, method: str, body: Mapping[str, Any] | None = None) -> Any:
    """POST or PATCH a GitHub resource."""
    encoded = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=encoded,
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        payload = response.read().decode("utf-8")
    return json.loads(payload) if payload else None


def _repo_url(repo: str, path: str) -> str:
    return f"{API_ROOT}/repos/{repo}{path}"


def _pr_numbers_from_payload(item: Mapping[str, Any]) -> frozenset[int] | None:
    numbers: set[int] = set()
    for pull in item.get("pull_requests") or []:
        if isinstance(pull, dict) and "number" in pull:
            numbers.add(int(pull["number"]))
    return frozenset(numbers) if numbers else None


def _pr_numbers_from_annotations(annotations: Sequence[Any]) -> frozenset[int] | None:
    numbers: set[int] = set()
    for annotation in annotations:
        if not isinstance(annotation, dict):
            continue
        for match in _PR_NUMBER_IN_TEXT.finditer(str(annotation.get("message") or "")):
            numbers.add(int(match.group(1)))
    return frozenset(numbers) if numbers else None


def _resolve_pr_numbers(
    token: str, repo: str, item: Mapping[str, Any]
) -> tuple[frozenset[int] | None, bool]:
    """Return associated PR numbers, and whether the annotation lookup failed."""
    numbers = _pr_numbers_from_payload(item)
    if numbers is not None:
        return numbers, False
    run_id = item.get("id")
    if not isinstance(run_id, int):
        return None, True
    try:
        annotations = github_get_all(
            token, _repo_url(repo, f"/check-runs/{run_id}/annotations?per_page=100")
        )
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError):
        return None, True
    return _pr_numbers_from_annotations(annotations), False


def _check_runs_from_payload(
    token: str, repo: str, payload: Mapping[str, Any], head_sha: str
) -> list[CheckRun]:
    runs: list[CheckRun] = []
    for item in payload.get("check_runs", []):
        if not isinstance(item, dict):
            continue
        if item.get("name") != CLA_CHECK_NAME:
            continue
        run_id = item.get("id")
        if not isinstance(run_id, int):
            continue
        pr_numbers, association_failed = _resolve_pr_numbers(token, repo, item)
        runs.append(
            CheckRun(
                id=run_id,
                head_sha=head_sha,
                completed_at=parse_github_time(item.get("completed_at")),
                started_at=parse_github_time(item.get("started_at")),
                conclusion=item.get("conclusion"),
                status=str(item.get("status") or ""),
                pr_numbers=pr_numbers,
                association_failed=association_failed,
            )
        )
    return runs


def observe_pull(
    token: str,
    repo: str,
    pull: Mapping[str, Any],
    *,
    open_head_counts: Mapping[str, int] | None = None,
) -> PullObservation:
    """Collect CLA checks and sign asks for one open pull request."""
    number = int(pull["number"])
    head_sha = str(pull["head"]["sha"])
    checks_observed = True
    asks_observed = True
    all_runs: list[CheckRun] = []
    head_runs: list[CheckRun] = []
    head_all: list[CheckRun] = []
    head_counts = open_head_counts or {}
    unique_current_head = head_counts.get(head_sha, 1) == 1

    try:
        commits = github_get_all(
            token, _repo_url(repo, f"/pulls/{number}/commits?per_page=100")
        )
        shas = [str(commit["sha"]) for commit in commits if isinstance(commit, dict)]
        if head_sha not in shas:
            shas.append(head_sha)
        for sha in shas:
            page = 1
            while True:
                query = urllib.parse.urlencode(
                    {
                        "check_name": CLA_CHECK_NAME,
                        "filter": "all",
                        "per_page": 100,
                        "page": page,
                    }
                )
                payload = github_get(
                    token, _repo_url(repo, f"/commits/{sha}/check-runs?{query}")
                )
                if not isinstance(payload, dict):
                    checks_observed = False
                    break
                unique_head = sha == head_sha and unique_current_head
                parsed = _check_runs_from_payload(token, repo, payload, sha)
                if any(run.association_failed for run in parsed):
                    checks_observed = False
                runs = [
                    run
                    for run in parsed
                    if check_run_belongs_to_pull(
                        run,
                        number,
                        unique_head=unique_head,
                    )
                ]
                all_runs.extend(runs)
                if sha == head_sha:
                    head_all.extend(parsed)
                    head_runs.extend(runs)
                if len(payload.get("check_runs", [])) < 100:
                    break
                page += 1
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError):
        checks_observed = False

    asks: list[TimedText] = []
    try:
        comments = github_get_all(
            token, _repo_url(repo, f"/issues/{number}/comments?per_page=100")
        )
        reviews = github_get_all(
            token, _repo_url(repo, f"/pulls/{number}/reviews?per_page=100")
        )
        for comment in comments:
            if not isinstance(comment, dict):
                continue
            created = parse_github_time(comment.get("created_at"))
            if created is None:
                continue
            asks.append(TimedText(created, str(comment.get("body") or "")))
        for review in reviews:
            if not isinstance(review, dict):
                continue
            created = parse_github_time(
                review.get("submitted_at") or review.get("created_at")
            )
            if created is None:
                continue
            asks.append(TimedText(created, str(review.get("body") or "")))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError):
        asks_observed = False

    latest = latest_cla_run(head_runs)
    newest = latest_cla_run(head_all)
    if newest is not None and (
        newest.association_failed
        or (newest.pr_numbers is None and not unique_current_head)
    ):
        # The newest head result cannot be tied to this pull request.
        latest = None
    return PullObservation(
        number=number,
        head_sha=head_sha,
        latest_cla_conclusion=None if latest is None else latest.conclusion,
        latest_cla_status=None if latest is None else latest.status,
        first_cla_failure_at=first_cla_failure_at(all_runs),
        first_sign_ask_at=first_sign_ask_at(asks),
        checks_observed=checks_observed,
        asks_observed=asks_observed,
    )


def close_pull(token: str, repo: str, number: int) -> None:
    """Comment on the pull request and close it without deleting the branch."""
    github_send(
        token,
        _repo_url(repo, f"/issues/{number}/comments"),
        "POST",
        {"body": CLOSE_COMMENT},
    )
    github_send(
        token,
        _repo_url(repo, f"/pulls/{number}"),
        "PATCH",
        {"state": "closed"},
    )


def list_open_pulls(token: str, repo: str) -> list[dict[str, Any]]:
    """Return open pull requests for ``repo``."""
    pulls = github_get_all(token, _repo_url(repo, "/pulls?state=open&per_page=100"))
    return [pull for pull in pulls if isinstance(pull, dict)]


def run_closer(
    token: str,
    repo: str,
    *,
    now: datetime | None = None,
    dry_run: bool = False,
) -> list[tuple[int, CloseDecision]]:
    """Inspect open pull requests and close those past the unsigned-CLA timeout."""
    current = now or datetime.now(UTC)
    results: list[tuple[int, CloseDecision]] = []
    pulls = list_open_pulls(token, repo)
    open_head_counts: dict[str, int] = {}
    for pull in pulls:
        sha = str(pull.get("head", {}).get("sha") or "")
        if sha:
            open_head_counts[sha] = open_head_counts.get(sha, 0) + 1
    for pull in pulls:
        observation = observe_pull(
            token, repo, pull, open_head_counts=open_head_counts
        )
        decision = decide_close(observation, current)
        results.append((observation.number, decision))
        start = (
            decision.clock_start.isoformat() if decision.clock_start is not None else "-"
        )
        print(
            f"PR #{observation.number}: {decision.reason}; "
            f"clock_start={start}; close={decision.close}"
        )
        if decision.close and not dry_run:
            close_pull(token, repo, observation.number)
    return results


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY", ""),
        help="Repository as owner/name (default: GITHUB_REPOSITORY)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print decisions without commenting or closing",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    if not token:
        print("GITHUB_TOKEN or GH_TOKEN is required", file=sys.stderr)
        return 2
    if not args.repo or "/" not in args.repo:
        print("--repo owner/name is required", file=sys.stderr)
        return 2
    run_closer(token, args.repo, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
