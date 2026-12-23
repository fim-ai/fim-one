"""How the calls of one agent step are scheduled, timed and retried.

Rules (the ReAct loop applies them in ``_execute_native_tool_calls``):

- **Order.** The model's calls are cut into batches in the order it gave
  them: a run of consecutive read-only calls is one batch and runs side by
  side; every other call is a batch of its own. Batches run one after
  another. So a write never overlaps another call, writes keep their
  relative order, and a read the model placed after a write still sees
  what the write did. Results go back to the model in the model's order.
- **Read-only** is what a tool declares (``read_only``); a tool that does
  not say counts as a write. At most ``REACT_READ_ONLY_CONCURRENCY``
  (default 8) calls of one batch run at once.
- **Time limit.** Each call is bounded by its tool's ``timeout_seconds``
  or the deployment's backstop (``REACT_TOOL_TIMEOUT``).
- **Retry.** A read-only call that raised is run again, up to its tool's
  ``max_retries`` or ``REACT_TOOL_RETRIES``. A timeout is not retried (the
  model is told to narrow the call instead), a write is never retried:
  running it twice could repeat its effect, and no retry starts once the
  attempts so far have taken the tool's time limit.
- **Failure.** ``continue`` (default): the other calls of the step go on
  and the failure is an ordinary error result. ``cancel``: the first
  failed call (it raised, timed out, or its approval was refused; a call
  the loop refused itself, such as an unknown tool or a repeated call,
  does not count) stops the step; calls still running are cancelled and calls
  not started are not run, each answered with a notice. Set per agent
  (``model_config_json.tool_error_policy``) or for the deployment
  (``REACT_TOOL_ERROR_POLICY``).
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, TypeVar

from .tuning import TOOL_ERROR_POLICIES

logger = logging.getLogger(__name__)

__all__ = [
    "ERROR_POLICIES",
    "ERROR_POLICY_CANCEL",
    "ERROR_POLICY_CONTINUE",
    "MAX_TOOL_RETRIES",
    "CallStats",
    "ProgressThrottle",
    "default_error_policy",
    "is_read_only",
    "plan_batches",
    "read_only_concurrency",
    "resolve_error_policy",
    "retries_for",
    "run_with_retries",
]

ERROR_POLICY_CONTINUE = "continue"
ERROR_POLICY_CANCEL = "cancel"
ERROR_POLICIES = TOOL_ERROR_POLICIES

# Most retries a tool or the deployment may ask for.
MAX_TOOL_RETRIES = 5

# Pause before retry n is n times this many seconds.
RETRY_BACKOFF_SECONDS = 0.5

# Progress of one call: at most one event per this many seconds (the last
# one before the call ends may be dropped), at most this many per call, and
# a message cut to this many characters.
PROGRESS_MIN_INTERVAL_SECONDS = 1.0
PROGRESS_MAX_EVENTS = 100
PROGRESS_MAX_MESSAGE_CHARS = 200

T = TypeVar("T")


def read_only_concurrency() -> int:
    """Most read-only calls of one batch that run at once (``REACT_READ_ONLY_CONCURRENCY``)."""
    try:
        value = int(os.getenv("REACT_READ_ONLY_CONCURRENCY", "8"))
    except ValueError:
        return 8
    return max(1, value)


def _env_retries() -> int:
    try:
        value = int(os.getenv("REACT_TOOL_RETRIES", "1"))
    except ValueError:
        return 1
    return max(0, min(value, MAX_TOOL_RETRIES))


def default_error_policy() -> str:
    """The deployment's failure policy (``REACT_TOOL_ERROR_POLICY``)."""
    value = os.getenv("REACT_TOOL_ERROR_POLICY", ERROR_POLICY_CONTINUE).strip().lower()
    return value if value in ERROR_POLICIES else ERROR_POLICY_CONTINUE


def resolve_error_policy(value: Any) -> str:
    """*value* when it is a known policy, else the deployment's."""
    if isinstance(value, str) and value in ERROR_POLICIES:
        return value
    return default_error_policy()


def is_read_only(tool: Any) -> bool:
    """Whether *tool* declares that its calls only read (``read_only is True``)."""
    if tool is None:
        return False
    try:
        return getattr(tool, "read_only", False) is True
    except Exception:
        # A property that raises is a tool that did not say.
        return False


def retries_for(tool: Any) -> int:
    """How many times a failed call of *tool* is run again: 0 for a write."""
    if not is_read_only(tool):
        return 0
    try:
        own = getattr(tool, "max_retries", None)
    except Exception:
        own = None
    if isinstance(own, bool) or not isinstance(own, int):
        return _env_retries()
    return max(0, min(own, MAX_TOOL_RETRIES))


def plan_batches(parallel: Sequence[bool]) -> list[list[int]]:
    """Cut calls into batches: consecutive parallel-safe ones together, each other alone.

    *parallel* says, for each call in the model's order, whether it may run
    beside others. Returns lists of indexes into it, in order.
    """
    batches: list[list[int]] = []
    run: list[int] = []
    for index, safe in enumerate(parallel):
        if safe:
            run.append(index)
            continue
        if run:
            batches.append(run)
            run = []
        batches.append([index])
    if run:
        batches.append(run)
    return batches


@dataclass
class CallStats:
    """What happened to one call, for its ``tool.finished`` event."""

    started: float = 0.0
    elapsed: float | None = None
    retries: int = 0
    timed_out: bool = False

    def start(self) -> None:
        self.started = time.monotonic()

    def finish(self) -> None:
        self.elapsed = round(time.monotonic() - self.started, 3)


async def run_with_retries(
    attempt: Callable[[], Awaitable[T]],
    *,
    retries: int,
    stats: CallStats,
    tool_name: str = "",
    time_limit: float | None = None,
) -> T:
    """Await ``attempt()``; when it raises, run it again up to *retries* times.

    A :class:`TimeoutError` and a cancellation are not retried and
    propagate at once (``stats.timed_out`` marks the first), and so does
    an error whose ``timed_out`` is true. The last
    exception propagates when every attempt raised, or when the attempts
    so far have taken *time_limit* seconds (no retry then). ``stats.retries``
    counts the attempts after the first.
    """
    tries = 0
    began = time.monotonic()
    while True:
        try:
            return await attempt()
        except TimeoutError:
            stats.timed_out = True
            raise
        except Exception as exc:
            if getattr(exc, "timed_out", False):
                # The tool kept a time limit of its own (an MCP server's).
                stats.timed_out = True
                raise
            if tries >= retries:
                raise
            if time_limit and time_limit > 0 and time.monotonic() - began >= time_limit:
                raise
            tries += 1
            stats.retries = tries
            logger.info(
                "Tool '%s' raised %s; retry %d of %d",
                tool_name,
                type(exc).__name__,
                tries,
                retries,
            )
            await asyncio.sleep(RETRY_BACKOFF_SECONDS * tries)


class ProgressThrottle:
    """Thins one call's progress reports to what the event log keeps."""

    def __init__(self, emit: Callable[[str | None, float | None], None]) -> None:
        self._emit = emit
        self._last = 0.0
        self._closed = False
        self.sent = 0

    def close(self) -> None:
        """Take no more reports: the call has ended (a late one is dropped)."""
        self._closed = True

    def __call__(self, message: str | None, fraction: float | None) -> None:
        if self._closed or self.sent >= PROGRESS_MAX_EVENTS:
            return
        now = time.monotonic()
        if self.sent and now - self._last < PROGRESS_MIN_INTERVAL_SECONDS:
            return
        text = message[:PROGRESS_MAX_MESSAGE_CHARS] if isinstance(message, str) else None
        share: float | None = None
        if (
            isinstance(fraction, (int, float))
            and not isinstance(fraction, bool)
            and math.isfinite(fraction)
        ):
            share = max(0.0, min(1.0, float(fraction)))
        if text is None and share is None:
            return
        self._last = now
        self.sent += 1
        self._emit(text, share)
