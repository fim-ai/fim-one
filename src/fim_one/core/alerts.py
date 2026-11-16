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
    "QUOTA_EXHAUSTED",
    "RETENTION_SWEEP",
    "emit_alert",
    "set_alert_sink",
]

QUOTA_EXHAUSTED = "quota_exhausted"
CALL_FAILURES = "call_failures"
LOGIN_LOCKED = "login_locked"
RETENTION_SWEEP = "retention_sweep"
BACKGROUND_TASK_EXITED = "background_task_exited"

#: How many recorded calls in a row to one resource must fail for ``call_failures``.
CONSECUTIVE_CALL_FAILURES = 5

AlertSink = Callable[..., None]
_sink: AlertSink | None = None


def set_alert_sink(sink: AlertSink | None) -> None:
    """Register what delivers alerts (``None`` unregisters it)."""
    global _sink
    _sink = sink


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
