"""The tools a call gets for the resources it may use.

These functions are where connector and MCP tools are built for a user's
run: each resolves the acting user's credential (:mod:`.credentials`),
leaves out a resource the user may not call, and wires the call record
(:mod:`.calls`). The caller has already decided which resources are usable
(:func:`fim_one.core.assembly.visibility.authorize_use`).
:func:`kb_binding` answers which knowledge bases a call may read.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable, Collection, Sequence
from typing import TYPE_CHECKING, Any, Literal

from fim_one.core.security.mcp import STDIO_MCP_DISABLED

from .calls import call_recorder
from .credentials import CredentialSource, resolve_credential, resolve_credentials
from .errors import AssemblyRefusal
from .mcp_address import error_without_url_secrets, traceback_without_url_secrets
from .mcp_health import is_auth_refusal, last_http_status, record_connect_result
from .stdio import stdio_refusals
from .visibility import ResourceKind, authorize_use

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from fim_one.core.mcp import MCPClient
    from fim_one.core.tool.base import BaseTool
    from fim_one.core.tool.registry import ToolRegistry

    from .credentials import ResolvedCredential
    from .principal import CallContext

__all__ = [
    "CONNECT_ACTION_NAME",
    "CONNECT_FAILURE_RECORD_INTERVAL_SECONDS",
    "DATABASE_OPERATIONS",
    "ToolMode",
    "ToolsetError",
    "connector_tools",
    "database_tools",
    "kb_binding",
    "mcp_tools",
    "narrow_to_host_grant",
    "tool_switched_off",
]

logger = logging.getLogger(__name__)

# ``progressive``: one meta-tool for all resources of a kind, with
# discover / execute subcommands. ``legacy``: one tool per action.
ToolMode = Literal["progressive", "legacy"]

# The action a failed connection to an MCP server is recorded under.
CONNECT_ACTION_NAME = "(connect)"

# What a database connector offers: in ``legacy`` mode, one tool for each.
DATABASE_OPERATIONS = ("list_tables", "describe_table", "query")


async def connector_tools(
    db: AsyncSession,
    ctx: CallContext,
    connectors: Sequence[Any],
    *,
    mode: ToolMode,
    strict: bool = False,
    action_ids: Collection[str] | None = None,
) -> list[BaseTool]:
    """Tools for the API connectors in *connectors* (rows with ``actions`` loaded).

    A connector the acting user has no credential for, or whose tools cannot
    be built (a base URL the SSRF policy blocks), is left out on its own;
    with *strict* the refusal or error is raised instead, for a caller that
    needs this connector or nothing. *action_ids* limits ``legacy`` mode to
    those actions: a caller that runs one action builds one tool.
    """
    from fim_one.core.tool.connector import ConnectorToolAdapter, build_connector_meta_tool

    sources: dict[str, CredentialSource] = {}
    record = call_recorder(ctx, kind="connector", credential_source=sources)
    callable_connectors: list[tuple[Any, dict[str, Any]]] = []
    # One lookup for the whole set, however many connectors there are.
    answers = await resolve_credentials(db, ctx.principal, connectors)
    for conn, credential in zip(connectors, answers, strict=True):
        if isinstance(credential, AssemblyRefusal):
            if strict:
                raise credential
            logger.info("Skipping connector %r: %s", conn.name, credential.error_code)
            continue
        sources[conn.id] = credential.source
        callable_connectors.append((conn, credential.connector or {}))

    grant = ctx.principal.host_grant

    def _action_allowed(conn: Any, action: Any) -> bool:
        # An embedded session: only the actions its host system allows.
        return grant is None or grant.allows_action(conn.id, action.id, action.name)

    if mode == "progressive":
        if not callable_connectors:
            return []
        logger.info(
            "Loaded ConnectorMetaTool (progressive): %d connectors, "
            "%d actions consolidated into 1 tool",
            len(callable_connectors),
            sum(len(conn.actions or []) for conn, _ in callable_connectors),
        )
        return [
            build_connector_meta_tool(
                [conn for conn, _ in callable_connectors],
                resolved_credentials={conn.id: creds for conn, creds in callable_connectors},
                on_call_complete=record,
                action_allowed=_action_allowed if grant is not None else None,
            )
        ]

    tools: list[BaseTool] = []
    built_for = 0
    for conn, creds in callable_connectors:
        try:
            conn_tools = [
                ConnectorToolAdapter(
                    connector_name=conn.name,
                    connector_base_url=conn.base_url or "",
                    connector_auth_type=conn.auth_type or "none",
                    connector_auth_config=conn.auth_config,
                    auth_credentials=creds or None,
                    action_name=action.name,
                    action_description=action.description or "",
                    action_method=action.method or "GET",
                    action_path=action.path or "",
                    action_parameters_schema=action.parameters_schema,
                    action_request_body_template=action.request_body_template,
                    action_response_extract=action.response_extract,
                    action_requires_confirmation=action.requires_confirmation,
                    connector_id=conn.id,
                    action_id=action.id,
                    on_call_complete=record,
                )
                for action in conn.actions or []
                if (action_ids is None or action.id in action_ids) and _action_allowed(conn, action)
            ]
        except Exception as exc:
            if strict:
                raise
            # One connector that cannot be built does not cost the others.
            logger.warning("Skipping connector %r: %s", conn.name, exc)
            continue
        tools.extend(conn_tools)
        built_for += 1
    logger.info("Loaded %d API tools from %d connectors", len(tools), built_for)
    return tools


def _visible_schema(conn: Any) -> list[dict[str, Any]]:
    """The tables and columns of a database connector its owner left visible."""
    tables: list[dict[str, Any]] = []
    for table in conn.database_schemas or []:
        if not table.is_visible:
            continue
        columns = [
            {
                "column_name": col.column_name,
                "data_type": col.data_type,
                "is_nullable": col.is_nullable,
                "is_primary_key": col.is_primary_key,
                "display_name": col.display_name,
                "description": col.description,
                "is_pii": col.is_pii,
            }
            for col in table.columns or []
            if col.is_visible
        ]
        tables.append(
            {
                "table_name": table.table_name,
                "display_name": table.display_name,
                "description": table.description,
                "column_count": len(columns),
                "columns": columns,
            }
        )
    return tables


async def database_tools(
    db: AsyncSession,
    ctx: CallContext,
    connectors: Sequence[Any],
    *,
    mode: ToolMode,
    strict: bool = False,
    operations: Collection[str] | None = None,
) -> list[BaseTool]:
    """Tools for the database connectors in *connectors*.

    Rows need ``database_schemas`` and their ``columns`` loaded. Raw-SQL
    tools run on the owner's database account with no per-caller scoping,
    so a connector is left out for anyone but its owner, whatever its
    ``allow_fallback`` says (that switch shares an API credential). One
    with no connection config saved is left out too. With *strict* the
    refusal is raised instead, and a connector with no connection config
    is a :class:`ToolsetError`: for a caller that needs this connector or
    nothing. *operations* limits ``legacy`` mode to those of
    :data:`DATABASE_OPERATIONS`: a caller that runs one builds one tool.
    """
    from fim_one.core.tool.connector.database.adapter import DatabaseToolAdapter
    from fim_one.core.tool.connector.database.meta_tool import build_database_meta_tool

    # Only the owner gets this far, on the config stored with the connector.
    record = call_recorder(ctx, kind="database", credential_source=CredentialSource.OWNER)
    grant = ctx.principal.host_grant
    databases: list[tuple[Any, dict[str, Any], list[Any]]] = []
    # An embedded session whose host listed only some operations of a
    # database connector gets one tool per listed operation, whatever the mode.
    narrowed: dict[str, frozenset[str]] = {}
    for conn in connectors:
        try:
            # The refusal comes first: someone who may not use the connector
            # is not told whether it is configured.
            credential = await resolve_credential(db, ctx.principal, conn)
            if not conn.db_config:
                if strict:
                    raise ToolsetError(
                        f"Database connector '{conn.name}' has no connection configured"
                    )
                continue
            listed = grant.connector_actions(conn.id) if grant is not None else None
            if listed is not None:
                ops = frozenset(
                    op
                    for op in DATABASE_OPERATIONS
                    if op in listed or (op == "describe_table" and "discover" in listed)
                )
                if not ops:
                    continue
                narrowed[conn.id] = ops
            databases.append((conn, credential.db_config or {}, _visible_schema(conn)))
        except AssemblyRefusal as refusal:
            if strict:
                raise
            logger.info("Skipping database connector %r: %s", conn.name, refusal.error_code)
        except ToolsetError:
            raise
        except Exception:
            if strict:
                raise
            logger.warning("Failed to load DB connector tools: %s", conn.name, exc_info=True)

    tools: list[BaseTool] = []
    if mode == "progressive":
        whole = [d for d in databases if d[0].id not in narrowed]
        if whole:
            logger.info(
                "Loaded DatabaseMetaTool (progressive): %d databases, "
                "%d tables consolidated into 1 tool",
                len(whole),
                sum(len(tables) for _, _, tables in whole),
            )
            tools.append(build_database_meta_tool(whole, on_call_complete=record))
        databases = [d for d in databases if d[0].id in narrowed]
        if not databases:
            return tools

    for conn, config, tables in databases:
        allowed_ops = narrowed.get(conn.id)
        tools.extend(
            tool
            for operation, tool in zip(
                DATABASE_OPERATIONS,
                DatabaseToolAdapter.create_tools(
                    connector_name=conn.name,
                    connector_id=conn.id,
                    db_config=config,
                    schema_tables=tables,
                    on_call_complete=record,
                ),
                strict=True,
            )
            if (operations is None or operation in operations)
            and (allowed_ops is None or operation in allowed_ops)
        )
    logger.info("Loaded %d DB tools from %d connectors", len(tools), len(databases))
    return tools


class ToolsetError(Exception):
    """A resource could not be turned into tools, for a reason that is not a rule.

    Raised only to a caller that asked for failures (``strict``); ``detail``
    is the text to show whoever started the run.
    """

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


async def _connect_mcp_server(
    client: MCPClient, server: Any, credential: ResolvedCredential
) -> list[Any]:
    """Open *server* with *credential* and return its tools.

    Whether a stdio server may be started at all is decided by the caller
    (:func:`_open_mcp_servers`, with :func:`.stdio.stdio_refusals`), the
    only one there is: nothing else may call this for a stdio server.
    """
    if server.transport == "stdio":
        from fim_one.core.security import is_stdio_allowed

        if not is_stdio_allowed():
            raise ToolsetError(
                "STDIO MCP transport is disabled. Set ALLOW_STDIO_MCP=true to enable."
            )
    if server.transport == "stdio" and server.command:
        return list(
            await client.connect_stdio(
                name=server.name,
                command=server.command,
                args=server.args or [],
                env=credential.env,
                working_dir=server.working_dir,
            )
        )
    if server.transport == "sse" and server.url:
        return list(
            await client.connect_sse(name=server.name, url=server.url, headers=credential.headers)
        )
    if server.transport == "streamable_http" and server.url:
        return list(
            await client.connect_streamable_http(
                name=server.name, url=server.url, headers=credential.headers
            )
        )
    raise ToolsetError(
        f"MCP server '{server.name}' has unsupported or misconfigured transport: {server.transport}"
    )


# A server that cannot be connected is recorded as a failed call of it (the
# MCP hub reads a server's state from its latest call): at most once per
# server in this interval, until a connection to it works again, so a
# batch, a retried step or a busy chat facing a server that is down does
# not write a record for every attempt.
CONNECT_FAILURE_RECORD_INTERVAL_SECONDS = 60.0
# Server id -> when this process last recorded a failed connection to it.
_connect_failure_recorded: dict[str, float] = {}
# The most servers remembered; the oldest entry is dropped past it.
_CONNECT_FAILURE_MEMORY = 5000
# How much of the error a connection failure's record keeps.
_CONNECT_ERROR_MAX_CHARS = 500


async def _record_connect_failure(
    record: Callable[..., Awaitable[None]], server: Any, exc: BaseException, started: float
) -> None:
    """Record that *server* could not be connected, as a failed call; never raises."""
    server_id = getattr(server, "id", None)
    if not server_id:
        return
    now = time.monotonic()
    last = _connect_failure_recorded.get(server_id)
    if last is not None and now - last < CONNECT_FAILURE_RECORD_INTERVAL_SECONDS:
        return
    _connect_failure_recorded.pop(server_id, None)
    _connect_failure_recorded[server_id] = now
    while len(_connect_failure_recorded) > _CONNECT_FAILURE_MEMORY:
        del _connect_failure_recorded[next(iter(_connect_failure_recorded))]
    name = getattr(server, "name", "") or ""
    try:
        await record(
            mcp_server_id=server_id,
            connector_name=name,
            action_name=CONNECT_ACTION_NAME,
            request_method="MCP",
            # Built from the name, like a tool call's: the real URL can
            # carry a secret.
            request_url=f"mcp://{name}",
            response_time_ms=int((now - started) * 1000),
            success=False,
            error_message=error_without_url_secrets(exc)[:_CONNECT_ERROR_MAX_CHARS],
            # The outage raises ``mcp_unreachable`` (:mod:`.mcp_health`);
            # these records do not raise ``call_failures`` for it as well.
            alert_on_failure=False,
        )
    except Exception as failure:
        logger.warning(
            "Could not record the failed connection to MCP server %s: %s",
            server_id,
            type(failure).__name__,
        )


def _switched_off(server: Any) -> set[str]:
    """The names of the tools *server*'s owner switched off (``disabled_tools``)."""
    disabled = getattr(server, "disabled_tools", None)
    if not isinstance(disabled, list):
        return set()
    return {str(name) for name in disabled}


def tool_switched_off(server: Any, tool_name: str) -> bool:
    """Whether *server*'s owner switched off its tool *tool_name* (its name on the server)."""
    return tool_name in _switched_off(server)


def _enabled_tools(server: Any, adapters: list[Any]) -> list[Any]:
    """*adapters* without the tools the owner switched off (``disabled_tools``).

    The one place the switch is applied: every caller that opens a server
    for a run (chat, agents, sub-agents, workflow steps and the step
    editor's tool listing) gets its tools from :func:`mcp_tools`, in either
    tool mode.
    """
    off = _switched_off(server)
    if not off:
        return adapters
    return [adapter for adapter in adapters if getattr(adapter, "original_name", None) not in off]


async def mcp_tools(
    ctx: CallContext,
    servers: Sequence[Any],
    *,
    mode: ToolMode,
    strict: bool = False,
    taken: Collection[str] = (),
) -> tuple[list[BaseTool], MCPClient | None]:
    """Connect to *servers* and return their tools with the client that holds them.

    A server the acting user has no credential for, or that cannot be
    connected, is left out. With *strict* it raises instead (the refusal, a
    :class:`ToolsetError`, or the connection error): for a caller that needs
    this one server or nothing. Whenever it raises, cancellation included,
    it first closes what it had opened. The caller disconnects the returned
    client (``disconnect_all``) when the run ends.

    *taken* are the tool names the caller already has. A tool whose name is
    among them, or equals one from an earlier server, is left out with a
    warning (the first holder of a name keeps it), and so is a server whose
    name repeats an earlier one's: every tool returned can be registered.

    Must be awaited in the coroutine that will also disconnect: the stdio
    client enters an anyio cancel scope that has to be left by the task
    that entered it.
    """
    if not servers:
        return [], None

    from fim_one.core.mcp import MCPClient

    client = MCPClient()
    try:
        tools = await _open_mcp_servers(
            client, ctx, servers, mode=mode, strict=strict, taken=set(taken)
        )
        return tools, client
    except BaseException:
        # Nobody else holds the client yet, so nobody else can close it. That
        # includes cancellation: a workflow step that times out while a
        # server is connecting is cancelled, not failed.
        try:
            await client.disconnect_all()
        except Exception:
            logger.warning("Failed to close MCP connections after an error", exc_info=True)
        raise


async def _open_mcp_servers(
    client: MCPClient,
    ctx: CallContext,
    servers: Sequence[Any],
    *,
    mode: ToolMode,
    strict: bool,
    taken: set[str],
) -> list[BaseTool]:
    from fim_one.core.mcp import build_mcp_meta_tool
    from fim_one.db import create_session

    sources: dict[str, CredentialSource] = {}
    record = call_recorder(ctx, kind="mcp", credential_source=sources)
    connected: dict[str, list[Any]] = {}
    # One lookup for the whole set, however many servers there are.
    async with create_session() as db:
        answers = await resolve_credentials(db, ctx.principal, servers)
        # Which stdio servers may be started at all: decided here, for every
        # caller, whoever wrote the row and whenever.
        not_started = await stdio_refusals(db, servers)
    for server, credential in zip(servers, answers, strict=True):
        if server.name in connected:
            # The client and the meta-tool key a server by name: a second one
            # would replace the first under it.
            logger.warning(
                "Skipping MCP server %r (%s): another server of that name is connected",
                server.name,
                server.id,
            )
            continue
        try:
            not_start = not_started.get(server.id)
            if not_start is not None and not_start.error_code != STDIO_MCP_DISABLED:
                # Said before anything about credentials: no credential
                # changes it. (Disabled on the instance is said by
                # ``_connect_mcp_server``, as it always was.)
                raise not_start
            if isinstance(credential, AssemblyRefusal):
                raise credential
            started = time.monotonic()
            try:
                adapters = await _connect_mcp_server(client, server, credential)
            except ToolsetError:
                raise
            except Exception as exc:
                status = last_http_status(client, server.name)
                await record_connect_result(server, ok=False, exc=exc, http_status=status)
                if not (
                    credential.source == CredentialSource.PERSONAL
                    and is_auth_refusal(exc, status)
                ):
                    # A caller's own credential refused says nothing about
                    # the server: it is not recorded against it (the hub
                    # would show the owner's server failing).
                    await _record_connect_failure(record, server, exc, started)
                raise
            _connect_failure_recorded.pop(server.id, None)
            await record_connect_result(server, ok=True)
            adapters = _enabled_tools(server, adapters)
            sources[server.id] = credential.source
            timeout = getattr(server, "tool_timeout_seconds", None)
            for adapter in adapters:
                adapter.record_calls(record, server_id=server.id)
                if timeout:
                    adapter.limit_call_time(timeout)
            connected[server.name] = adapters
        except Exception as exc:
            if strict:
                raise
            if isinstance(exc, AssemblyRefusal):
                logger.info("Skipping MCP server %r: %s", server.name, exc.error_code)
            elif isinstance(exc, ToolsetError):
                logger.warning("Skipping MCP server %r: %s", server.name, exc.detail)
            else:
                # Not ``exc_info``: a connection error quotes the URL it
                # failed for, which can carry a credential.
                logger.warning(
                    "Failed to connect user MCP server %r\n%s",
                    server.name,
                    traceback_without_url_secrets(exc),
                )

    if mode == "progressive":
        meta_tool = build_mcp_meta_tool(connected) if connected else None
        if meta_tool is not None and meta_tool.name in taken:
            logger.warning(
                "Skipping the %r tool for %d MCP server(s): a tool of that name is registered",
                meta_tool.name,
                len(connected),
            )
            meta_tool = None
        if meta_tool is None:
            for name in connected:
                await client.disconnect(name)
            return []
        logger.info(
            "Loaded MCPServerMetaTool (progressive): %d servers, %d tools consolidated into 1 tool",
            len(connected),
            sum(len(adapters) for adapters in connected.values()),
        )
        return [meta_tool]

    tools: list[BaseTool] = []
    for name, adapters in connected.items():
        usable = [adapter for adapter in adapters if adapter.name not in taken]
        if len(usable) < len(adapters):
            logger.warning(
                "Skipping %d tool(s) of MCP server %r whose names are already registered: %s",
                len(adapters) - len(usable),
                name,
                sorted(adapter.name for adapter in adapters if adapter.name in taken),
            )
        if not usable:
            await client.disconnect(name)
            continue
        taken.update(adapter.name for adapter in usable)
        tools.extend(usable)
    logger.info("Loaded %d tools from %d user MCP servers", len(tools), len(servers))
    return tools


async def kb_binding(db: AsyncSession, ctx: CallContext, kb_ids: Sequence[str]) -> dict[str, str]:
    """The knowledge bases in *kb_ids* this call may read, as ``kb_id → owner_id``.

    A knowledge base is not shareable: it is readable while the subject of
    the call (the binding's owner, else the acting user) owns it and it is
    switched on. Its content lives under the owner's namespace, which is
    what retrieval needs the owner id for. Anything else is absent from the
    result.
    """
    decision = await authorize_use(db, ctx, ResourceKind.KNOWLEDGE_BASE, kb_ids)
    return {kb.id: kb.user_id for kb in decision.usable}


def _is_connector_tool(tool: Any) -> bool:
    """A tool built from a connector here: narrowed when it was built."""
    return type(tool).__module__.startswith("fim_one.core.tool.connector")


def narrow_to_host_grant(tools: ToolRegistry, ctx: CallContext) -> ToolRegistry:
    """*tools* without the built-in tools an embedded session's host did not list.

    Connector, database and MCP tools were narrowed when they were built
    (:func:`connector_tools` and ``authorize_use``); a built-in tool stays
    only when the host's declaration names it. Without a declaration, or
    outside an embedded session, *tools* is returned as it is.
    """
    grant = ctx.principal.host_grant
    if grant is None or grant.tools is None:
        return tools
    refused = [
        tool.name
        for tool in tools.list_tools()
        if not _is_connector_tool(tool) and not grant.allows_builtin(tool.name)
    ]
    if not refused:
        return tools
    logger.info("Leaving out %d tool(s) the host system did not allow", len(refused))
    narrowed = tools.exclude_by_name(*refused)
    # The MCP servers still to be connected travel on the registry.
    for attr in ("_pending_mcp_servers", "_mcp_call_context"):
        if hasattr(tools, attr):
            setattr(narrowed, attr, getattr(tools, attr))
    return narrowed
