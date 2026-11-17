"""Whether MCP servers can be connected: a count of failures in a row, and an alert.

Every place that opens a server for a run (:mod:`.toolset`) and the owner's
connection test report the outcome here. ``mcp_servers.connect_failures``
counts the failed attempts since the last one that worked; when it reaches
:func:`failure_threshold` the platform alert ``mcp_unreachable`` is raised
(once an hour per server, :mod:`fim_one.web.alerts`). A success sets the
count back to 0, and costs no write when it already is 0.

A refusal (no credential, stdio not allowed) is not a connection failure and
is not reported. Nothing here raises: a count that cannot be written is
logged and the run goes on.
"""

from __future__ import annotations

import logging
import os
from typing import Any

__all__ = ["THRESHOLD_ENV", "failure_threshold", "record_connect_result"]

logger = logging.getLogger(__name__)

THRESHOLD_ENV = "MCP_CONNECT_FAILURE_ALERT_THRESHOLD"
_DEFAULT_THRESHOLD = 3


def failure_threshold() -> int:
    """Failed connections in a row that raise ``mcp_unreachable`` (at least 1)."""
    raw = os.environ.get(THRESHOLD_ENV, "").strip()
    try:
        value = int(raw) if raw else _DEFAULT_THRESHOLD
    except ValueError:
        value = _DEFAULT_THRESHOLD
    return max(1, value)


async def record_connect_result(server: Any, *, ok: bool, kind: str | None = None) -> None:
    """Count a connection attempt to *server* (an ``MCPServer`` row); never raises.

    *kind* is the failure's kind (an exception class name), put in the alert.
    """
    server_id = getattr(server, "id", None)
    if not server_id:
        return
    failures = getattr(server, "connect_failures", 0)
    if ok and not (isinstance(failures, int) and failures > 0):
        return
    try:
        from sqlalchemy import select, update

        from fim_one.db import create_session
        from fim_one.db.models.mcp_server import MCPServer

        async with create_session() as db:
            if ok:
                await db.execute(
                    update(MCPServer).where(MCPServer.id == server_id).values(connect_failures=0)
                )
                await db.commit()
                return
            await db.execute(
                update(MCPServer)
                .where(MCPServer.id == server_id)
                .values(connect_failures=MCPServer.connect_failures + 1)
            )
            await db.commit()
            count = (
                await db.execute(
                    select(MCPServer.connect_failures).where(MCPServer.id == server_id)
                )
            ).scalar_one_or_none()
    except Exception as exc:
        # Not ``exc_info``: this runs while a connection error is being
        # handled, and its traceback (the URL it quotes) would come along.
        logger.warning(
            "Could not record the connection result of MCP server %s: %s",
            server_id,
            type(exc).__name__,
        )
        return
    if count is None or count < failure_threshold():
        return
    from fim_one.core.alerts import MCP_UNREACHABLE, emit_alert

    try:
        emit_alert(
            MCP_UNREACHABLE,
            subject_type="mcp_server",
            subject_id=str(server_id),
            subject_name=getattr(server, "name", None),
            details={
                "consecutive_failures": int(count),
                "transport": getattr(server, "transport", None),
                "owner_id": getattr(server, "user_id", None),
                "failure_kind": kind,
            },
        )
    except Exception as exc:
        logger.warning("mcp_unreachable alert not raised: %s", type(exc).__name__)
