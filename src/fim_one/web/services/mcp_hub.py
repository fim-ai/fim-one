"""Every MCP server on one page: who owns it, where it is published, how it is doing.

Nothing is stored for this and nothing is probed. The numbers are the call
log's (calls, failures and duration in the period; the latest call), and the
state is read from what is already known:

- ``disabled``: the server is switched off;
- ``blocked``: a stdio server that is never started
  (:func:`fim_one.core.assembly.stdio.stdio_refusals`: stdio is off on this
  instance, or the owner is not an active administrator), with the reason;
- ``failing`` / ``healthy``: the latest recorded call failed / succeeded;
- ``unknown``: no call on record.

Two readers. ``platform`` (a platform administrator) is given every server
and every call. ``org`` (an administrator of one organization) is given the
servers published to that organization and the calls made through its
agents and workflows, and never the error text of a call, as in the
organization's audit records.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import and_, case, func, not_, select
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core.assembly.stdio import stdio_refusals
from fim_one.core.mcp.adapter import CANCELLED_MESSAGE, ERROR_PREFIX
from fim_one.db.models.connector_call_log import ConnectorCallLog
from fim_one.db.models.mcp_server import MCPServer
from fim_one.db.models.organization import Organization
from fim_one.db.models.user import User

__all__ = ["HEALTH_STATES", "McpHubPage", "McpHubRow", "list_mcp_hub"]

HEALTH_STATES: tuple[str, ...] = ("healthy", "failing", "unknown", "disabled", "blocked")

# How much of a failed call's error text a platform administrator is shown.
_ERROR_CHARS = 300


@dataclass
class McpHubRow:
    id: str
    name: str
    description: str | None
    transport: str
    owner_id: str | None
    owner_name: str | None
    visibility: str
    org_id: str | None
    org_name: str | None
    publish_status: str | None
    is_active: bool
    tool_count: int
    health: str
    # The error code of the refusal when ``health`` is ``blocked``.
    health_code: str | None
    calls: int
    failures: int
    # Percent of the period's calls that failed; ``None`` with no calls.
    failure_rate: float | None
    avg_response_time_ms: float | None
    last_call_at: datetime | None
    last_call_ok: bool | None
    # Platform scope only.
    last_error: str | None


@dataclass
class McpHubPage:
    items: list[McpHubRow]
    total: int


def _health(server: MCPServer, refusal_code: str | None, answered: bool | None) -> str:
    if not server.is_active:
        return "disabled"
    if refusal_code is not None:
        return "blocked"
    if answered is None:
        return "unknown"
    return "healthy" if answered else "failing"


async def list_mcp_hub(
    db: AsyncSession,
    *,
    since: datetime,
    org_id: str | None = None,
    search: str | None = None,
    offset: int = 0,
    limit: int = 20,
) -> McpHubPage:
    """MCP servers, most called first. With *org_id*, that organization's view."""
    conditions: list[Any] = []
    call_conditions: list[Any] = [ConnectorCallLog.mcp_server_id.is_not(None)]
    if org_id is not None:
        conditions.append(MCPServer.org_id == org_id)
        call_conditions.append(ConnectorCallLog.org_id == org_id)
    if search:
        escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        conditions.append(MCPServer.name.ilike(f"%{escaped}%", escape="\\"))

    total = (
        await db.execute(select(func.count()).select_from(MCPServer).where(*conditions))
    ).scalar_one()

    # A call its caller stopped says nothing about the server.
    given_up = func.coalesce(ConnectorCallLog.error_message, "") == CANCELLED_MESSAGE
    stats = (
        select(
            ConnectorCallLog.mcp_server_id.label("server_id"),
            func.count(ConnectorCallLog.id).label("calls"),
            func.sum(
                case((and_(ConnectorCallLog.success == False, not_(given_up)), 1), else_=0)  # noqa: E712
            ).label("failures"),
            func.avg(ConnectorCallLog.response_time_ms).label("avg_ms"),
        )
        .where(*call_conditions, ConnectorCallLog.created_at >= since)
        .group_by(ConnectorCallLog.mcp_server_id)
        .subquery()
    )
    calls = func.coalesce(stats.c.calls, 0)
    rows = (
        await db.execute(
            select(MCPServer, calls, func.coalesce(stats.c.failures, 0), stats.c.avg_ms)
            .outerjoin(stats, stats.c.server_id == MCPServer.id)
            .where(*conditions)
            .order_by(calls.desc(), MCPServer.name, MCPServer.id)
            .offset(offset)
            .limit(limit)
        )
    ).all()
    servers: list[MCPServer] = [row[0] for row in rows]
    if not servers:
        return McpHubPage(items=[], total=total)
    ids = [s.id for s in servers]

    # The latest call of each listed server, whenever it was: one row
    # looked up per server, not every call of the listed servers ranked.
    latest_id = (
        select(ConnectorCallLog.id)
        .where(*call_conditions, ConnectorCallLog.mcp_server_id == MCPServer.id, not_(given_up))
        .order_by(ConnectorCallLog.created_at.desc(), ConnectorCallLog.id.desc())
        .limit(1)
        .correlate(MCPServer)
        .scalar_subquery()
    )
    latest: dict[str, Any] = {
        row.server_id: row
        for row in (
            await db.execute(
                select(
                    MCPServer.id.label("server_id"),
                    ConnectorCallLog.created_at.label("created_at"),
                    ConnectorCallLog.success.label("success"),
                    ConnectorCallLog.error_message.label("error_message"),
                )
                .join(ConnectorCallLog, ConnectorCallLog.id == latest_id)
                .where(MCPServer.id.in_(ids))
            )
        ).all()
    }

    refusals = await stdio_refusals(db, servers)

    owner_ids = {s.user_id for s in servers if s.user_id}
    owners: dict[str, str] = {}
    if owner_ids:
        owners = {
            uid: username or email
            for uid, username, email in (
                await db.execute(
                    select(User.id, User.username, User.email).where(User.id.in_(owner_ids))
                )
            ).all()
        }
    org_ids = {s.org_id for s in servers if s.org_id}
    orgs: dict[str, str] = {}
    if org_ids:
        orgs = {
            oid: name
            for oid, name in (
                await db.execute(
                    select(Organization.id, Organization.name).where(Organization.id.in_(org_ids))
                )
            ).all()
        }

    items: list[McpHubRow] = []
    for server, call_count, failure_count, avg_ms in rows:
        last = latest.get(server.id)
        last_ok = bool(last.success) if last is not None else None
        # An error the server itself returned (a wrong argument, say) is an
        # answer: the call failed, the server did not.
        answered = last_ok or (
            last is not None and str(last.error_message or "").startswith(ERROR_PREFIX.strip())
        )
        refusal = refusals.get(server.id)
        code = refusal.error_code if refusal is not None else None
        error: str | None = None
        if org_id is None and last is not None and not last_ok and last.error_message:
            error = str(last.error_message)[:_ERROR_CHARS]
        count = int(call_count or 0)
        failed = int(failure_count or 0)
        items.append(
            McpHubRow(
                id=server.id,
                name=server.name,
                description=server.description,
                transport=server.transport,
                owner_id=server.user_id,
                owner_name=owners.get(server.user_id or ""),
                visibility=server.visibility,
                org_id=server.org_id,
                org_name=orgs.get(server.org_id or ""),
                publish_status=server.publish_status,
                is_active=bool(server.is_active),
                tool_count=int(server.tool_count or 0),
                health=_health(server, code, answered if last is not None else None),
                health_code=code,
                calls=count,
                failures=failed,
                failure_rate=round(failed / count * 100, 1) if count else None,
                avg_response_time_ms=round(float(avg_ms), 1) if avg_ms is not None else None,
                last_call_at=last.created_at if last is not None else None,
                last_call_ok=last_ok,
                last_error=error,
            )
        )
    return McpHubPage(items=items, total=total)
