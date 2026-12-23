"""The call record: one row per call a tool made to an outside resource.

:func:`call_recorder` returns the ``on_call_complete`` callback the tool
adapters invoke when a call finishes. Every entry point gets its recorder
here, so a call to a connector, a database or an MCP server is recorded the
same way whoever made it, and so is a request of a workflow's HTTP Request
step (kind ``http``, which names no connector or server): who, from where, through which agent or workflow
run (and which organization's), and with whose credential.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from .mcp_address import strip_path_secrets, strip_url_secrets

if TYPE_CHECKING:
    from .credentials import CredentialSource
    from .principal import CallContext

__all__ = ["CONNECT_ACTION_NAME", "RecordKind", "call_recorder"]

logger = logging.getLogger(__name__)

RecordKind = Literal["connector", "database", "mcp", "http"]

# The action a failed connection to an MCP server is recorded under
# (``toolset``). Such a record is not a call of a tool: it has its own alert
# (``mcp_unreachable``) and does not count in the ``call_failures`` streak.
CONNECT_ACTION_NAME = "(connect)"


def _where_it_went(url: Any) -> Any:
    """*url* as the record keeps it: where the call went, not what authenticated it.

    A connector's base URL or an action's path may carry a credential: in
    the user-info (``https://user:pass@host``), the query string or the
    fragment, which are cut, or in the path (``/bot123456789:AAH…/send``,
    ``;jsessionid=…``, ``a%3Fapi_key=…``), where a segment shaped like a
    token is written ``***`` (:func:`strip_url_secrets`). A UUID segment is
    one of those shapes: hosted webhooks and MCP servers keep their secret
    there, and a resource id that is a UUID cannot be told from one.
    Organization administrators read these records.

    An address without a scheme (``user:pass@host/a``) is read as one with
    it. The synthetic ``db://<connector>/<action>`` and
    ``mcp://<server>/<tool>`` addresses are built from names and kept as
    they are.
    """
    if not isinstance(url, str) or not url:
        return url
    if url.startswith(_SYNTHETIC):
        return url
    if "://" not in url and not any(char.isspace() for char in url):
        stripped = strip_url_secrets(f"{_ASSUMED}{url}") or ""
        return stripped.removeprefix(_ASSUMED)
    return strip_url_secrets(url)


_SYNTHETIC = ("db://", "mcp://")
_ASSUMED = "https://"


# How an action without a description is named: its method and path.
_METHOD_AND_PATH = re.compile(r"[A-Z]{3,10} /\S*")


def recorded_action_name(name: Any) -> str:
    """*name* as a call's record says it.

    An action without a description is named by its method and path, and the
    path may carry a credential like the address does (:func:`_where_it_went`).
    """
    text = str(name or "")
    if not _METHOD_AND_PATH.fullmatch(text):
        return text
    method, path = text.split(" ", 1)
    return f"{method} {strip_path_secrets(path)}"


def _fit(value: Any, limit: int) -> str:
    """*value* as text no longer than the column that stores it.

    PostgreSQL rejects an over-long value, and the record with it; a long
    action description must not cost the call its record.
    """
    return str(value or "")[:limit]


def call_recorder(
    ctx: CallContext,
    *,
    kind: RecordKind,
    credential_source: CredentialSource | Mapping[str, CredentialSource] | None = None,
) -> Callable[..., Awaitable[None]]:
    """The ``on_call_complete`` callback for tools assembled for *ctx*.

    Each call writes one ``connector_call_logs`` row in a session of its
    own. *credential_source* is whose credential the calls go out with; a
    tool that serves several resources passes a mapping keyed by resource id
    (connector id or MCP server id). A record that cannot be written is
    logged and dropped: it never fails the call it describes. A failed
    call passed with ``alert_on_failure=False`` (a server that could not be
    connected, which has an alert of its own) does not count towards
    ``call_failures``; neither does one its caller stopped.
    """
    user_id = ctx.principal.user_id or None
    org_id = ctx.binding.org_id if ctx.binding is not None else None

    def _source_of(resource_id: str | None) -> str | None:
        if credential_source is None:
            return None
        if isinstance(credential_source, Mapping):
            source = credential_source.get(resource_id) if resource_id else None
            return str(source) if source is not None else None
        return str(credential_source)

    async def _record(**call: Any) -> None:
        try:
            from fim_one.db import create_session
            from fim_one.db.models.connector_call_log import ConnectorCallLog

            connector_id = call.get("connector_id") or None
            mcp_server_id = call.get("mcp_server_id") or None
            async with create_session() as session:
                session.add(
                    ConnectorCallLog(
                        resource_kind=kind,
                        connector_id=connector_id,
                        mcp_server_id=mcp_server_id,
                        connector_name=_fit(call.get("connector_name"), 200),
                        action_id=call.get("action_id"),
                        action_name=_fit(recorded_action_name(call.get("action_name")), 200),
                        conversation_id=ctx.conversation_id,
                        user_id=user_id,
                        org_id=org_id,
                        agent_id=ctx.agent_id,
                        workflow_run_id=ctx.workflow_run_id,
                        entry=ctx.entry,
                        credential_source=_source_of(connector_id or mcp_server_id),
                        request_method=_fit(call.get("request_method"), 10),
                        request_url=_fit(_where_it_went(call.get("request_url")), 1000),
                        response_status=call.get("response_status"),
                        response_time_ms=call.get("response_time_ms"),
                        success=call.get("success", False),
                        error_message=strip_url_secrets(call.get("error_message")),
                        scope_rules_applied=call.get("scope_rules_applied"),
                        # Set here, to the microsecond: SQLite's server default
                        # has whole seconds, and the failure-streak check
                        # orders a resource's calls by this column.
                        created_at=datetime.now(UTC),
                    )
                )
                await session.commit()
                if not call.get("success", False) and call.get("alert_on_failure", True):
                    await _alert_on_repeated_failures(
                        session,
                        kind=kind,
                        connector_id=connector_id,
                        mcp_server_id=mcp_server_id,
                        name=_fit(call.get("connector_name"), 200),
                        status=call.get("response_status"),
                    )
        except Exception as exc:
            # WARNING, so that an audit write that fails every time is seen.
            # Only the error's type: its text can echo the row (the URL
            # called, the error message stored).
            logger.warning("Failed to record a %s call: %s", kind, type(exc).__name__)

    return _record


async def _alert_on_repeated_failures(
    session: Any,
    *,
    kind: RecordKind,
    connector_id: str | None,
    mcp_server_id: str | None,
    name: str,
    status: Any,
) -> None:
    """Raise ``call_failures`` when the resource's last N recorded calls all failed.

    N is :data:`fim_one.core.alerts.CONSECUTIVE_CALL_FAILURES`. The database
    is asked only when an alert would be raised: someone receives the
    category and this process has not alerted about the resource within
    the window (:func:`fim_one.core.alerts.wants_alert`, memory only). The
    query reads the newest N rows of the resource from the
    ``(connector_id | mcp_server_id, created_at)`` index. The alert names
    the resource, never the call's arguments or error text.
    """
    from sqlalchemy import func, select

    from fim_one.core.alerts import (
        CALL_FAILURES,
        CONSECUTIVE_CALL_FAILURES,
        emit_alert,
        wants_alert,
    )
    from fim_one.core.mcp.adapter import CANCELLED_MESSAGE
    from fim_one.db.models.connector_call_log import ConnectorCallLog

    resource_id = mcp_server_id if kind == "mcp" else connector_id
    if not resource_id or not wants_alert(CALL_FAILURES, resource_id):
        return
    column = (
        ConnectorCallLog.mcp_server_id if kind == "mcp" else ConnectorCallLog.connector_id
    )
    try:
        recent = (
            await session.scalars(
                select(ConnectorCallLog.success)
                .where(
                    column == resource_id,
                    ConnectorCallLog.action_name != CONNECT_ACTION_NAME,
                    func.coalesce(ConnectorCallLog.error_message, "") != CANCELLED_MESSAGE,
                )
                .order_by(ConnectorCallLog.created_at.desc())
                .limit(CONSECUTIVE_CALL_FAILURES)
            )
        ).all()
    except Exception as exc:
        logger.warning("Call failure alert check failed: %s", type(exc).__name__)
        return
    if len(recent) < CONSECUTIVE_CALL_FAILURES or any(recent):
        return
    emit_alert(
        CALL_FAILURES,
        subject_type="mcp_server" if kind == "mcp" else "connector",
        subject_id=resource_id,
        subject_name=name or None,
        details={
            "kind": kind,
            "consecutive_failures": CONSECUTIVE_CALL_FAILURES,
            "last_status": status if isinstance(status, int) else None,
        },
    )
