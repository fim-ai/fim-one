"""Tells a tool call that ran out of time from one its caller gave up on.

``asyncio.timeout`` and ``asyncio.wait_for`` end a call by cancelling it,
as Stop does, so the call itself sees the same ``CancelledError`` for both.
Whoever sets a time limit wraps the call in :func:`time_limited`; the call
can then ask :func:`time_limit_passed` when it is cancelled.
"""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import Iterator
from contextlib import contextmanager

_deadline: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "tool_call_deadline", default=None
)
# The event loop may fire a timer this much early.
_CLOCK_SLACK_SECONDS = 0.05


@contextmanager
def time_limited(seconds: float | None) -> Iterator[None]:
    """The code inside is cancelled after *seconds* (``None`` or 0: it is not).

    Only notes the limit; the caller enforces it. An earlier limit around
    this one stays in force.
    """
    if not seconds or seconds <= 0:
        yield
        return
    deadline = asyncio.get_running_loop().time() + seconds
    outer = _deadline.get()
    token = _deadline.set(deadline if outer is None else min(outer, deadline))
    try:
        yield
    finally:
        _deadline.reset(token)


def time_limit_passed() -> bool:
    """Whether a limit set around the running code is over."""
    deadline = _deadline.get()
    return (
        deadline is not None
        and asyncio.get_running_loop().time() >= deadline - _CLOCK_SLACK_SECONDS
    )
