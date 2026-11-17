"""Raising platform alerts from code that may not depend on the web layer.

The categories and :func:`emit_alert` live here; delivery (webhooks, the
database, HTTP) is :mod:`fim_one.web.alerts`, which registers itself as the
sink when it is imported. With no sink registered (a script, a test without
the web app) an alert is dropped.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

__all__ = [
    "BACKGROUND_TASK_EXITED",
    "CALL_FAILURES",
    "CONSECUTIVE_CALL_FAILURES",
    "LOGIN_LOCKED",
    "MCP_UNREACHABLE",
    "QUOTA_EXHAUSTED",
    "RETENTION_SWEEP",
    "emit_alert",
    "set_alert_sink",
    "wants_alert",
]

QUOTA_EXHAUSTED = "quota_exhausted"
CALL_FAILURES = "call_failures"
LOGIN_LOCKED = "login_locked"
RETENTION_SWEEP = "retention_sweep"
BACKGROUND_TASK_EXITED = "background_task_exited"
MCP_UNREACHABLE = "mcp_unreachable"

#: How many recorded calls in a row to one resource must fail for ``call_failures``.
CONSECUTIVE_CALL_FAILURES = 5

AlertSink = Callable[..., None]
WantsAlert = Callable[[str, str], bool]
_sink: AlertSink | None = None
_wants: WantsAlert | None = None


def set_alert_sink(sink: AlertSink | None, *, wants: WantsAlert | None = None) -> None:
    """Register what delivers alerts (``None`` unregisters it).

    *wants* answers :func:`wants_alert`; without one, nothing is wanted.
    """
    global _sink, _wants
    _sink = sink
    _wants = wants if sink is not None else None


def wants_alert(category: str, subject_id: str) -> bool:
    """Whether an alert about *subject_id* would be raised now (memory only).

    False when no sink is registered, nobody receives *category*, or the
    subject alerted within its window: a caller skips checking the
    condition (a database query) when this is False.
    """
    check = _wants
    if check is None:
        return False
    try:
        return bool(check(category, subject_id))
    except Exception:  # pragma: no cover - a broken check means no alert
        return False


def emit_alert(category: str, **fields: Any) -> None:
    """Hand an alert to the registered sink; returns at once, never raises."""
    sink = _sink
    if sink is None:
        return
    try:
        sink(category, **fields)
    except ValueError:
        raise
    except Exception:  # pragma: no cover - the sink logs its own failures
        pass
