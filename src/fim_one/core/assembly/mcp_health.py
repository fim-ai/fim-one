"""Whether MCP servers can be connected: a count of failures in a row, and an alert.

Every place that opens a server for a run (:mod:`.toolset`) and the owner's
connection test report the outcome here. ``mcp_servers.connect_failures``
counts the failed attempts since the last one that worked; when it reaches
:func:`failure_threshold` the platform alert ``mcp_unreachable`` is raised
(once an hour per server, :mod:`fim_one.web.alerts`). A success sets the
count back to 0, and costs no write when it already is 0.

A refusal (no credential, stdio not allowed) is not a connection failure and
is not reported. Nor is an answer that the request was not accepted (a 4xx,
401 and 403 included: a credential problem, not an unreachable server);
only network errors, timeouts and 5xx answers count (:func:`is_unreachable`). Nothing here raises: a count that cannot be written is
logged and the run goes on.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any

__all__ = [
    "THRESHOLD_ENV",
    "failure_threshold",
    "is_auth_refusal",
    "is_unreachable",
    "last_http_status",
    "record_connect_result",
]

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


_CLIENT_ERROR_TEXT = re.compile(r"Client error '(\d{3})")


def _status_codes(exc: BaseException) -> list[int]:
    """HTTP status codes found on *exc*, its causes and the errors grouped in it."""
    found: list[int] = []
    seen: set[int] = set()
    pending: list[BaseException] = [exc]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        response = getattr(current, "response", None)
        code = getattr(response, "status_code", None)
        if isinstance(code, int):
            found.append(code)
        for match in _CLIENT_ERROR_TEXT.finditer(str(current)):
            found.append(int(match.group(1)))
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)
        for linked in (current.__cause__, current.__context__):
            if linked is not None:
                pending.append(linked)
    return found


def last_http_status(client: Any, name: str) -> int | None:
    """The latest HTTP status *client* (an ``MCPClient``) got from server *name*."""
    reader = getattr(client, "last_http_status", None)
    if not callable(reader):
        return None
    try:
        status = reader(name)
    except Exception:
        return None
    return status if isinstance(status, int) else None


def is_unreachable(exc: BaseException | None, http_status: int | None = None) -> bool:
    """Whether *exc* means the server could not be reached (network, timeout, 5xx).

    An HTTP answer below 500 (a 401 or 403 for a missing or refused
    credential, a 404 for a wrong path) means the server answered: the
    status the connection last received (*http_status*, from the MCP
    client's response hook) or one found anywhere in the error.
    """
    if isinstance(http_status, int) and http_status < 500:
        return False
    if exc is None:
        return True
    codes = _status_codes(exc)
    return not any(code < 500 for code in codes)


def is_auth_refusal(exc: BaseException | None, http_status: int | None = None) -> bool:
    """Whether the server answered 401 or 403: the credential sent was refused.

    *http_status* is the status the connection last received; a status
    anywhere in *exc* counts too.
    """
    if http_status in (401, 403):
        return True
    return exc is not None and any(code in (401, 403) for code in _status_codes(exc))


async def record_connect_result(
    server: Any,
    *,
    ok: bool,
    exc: BaseException | None = None,
    http_status: int | None = None,
) -> None:
    """Count a connection attempt to *server* (an ``MCPServer`` row); never raises.

    *exc* is why it failed; one that is not :func:`is_unreachable` is not
    counted (and does not reset the count either).
    """
    server_id = getattr(server, "id", None)
    if not server_id:
        return
    if not ok and not is_unreachable(exc, http_status):
        return
    kind = type(exc).__name__ if exc is not None else None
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
