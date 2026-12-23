"""MCP Server management API."""

from __future__ import annotations

import json
import logging
import math
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core.assembly.credentials import address_is_private, personal_credential_fits
from fim_one.core.assembly.errors import MCP_SERVER_ADDRESS_PRIVATE, AssemblyRefusal
from fim_one.core.assembly.mcp_address import address_secret_reasons, error_without_url_secrets
from fim_one.core.assembly.stdio import stdio_refusals
from fim_one.core.audit import actions
from fim_one.core.oauth2 import OAuthClientConfig
from fim_one.core.oauth2.config import public_view as oauth_public_view
from fim_one.core.oauth2.discovery import canonical_resource
from fim_one.core.security import is_stdio_allowed, validate_stdio_command, validate_url
from fim_one.core.security.mcp import (
    STDIO_ADMIN_ONLY_DETAIL,
    STDIO_MCP_ADMIN_ONLY,
    STDIO_MCP_DISABLED,
    STDIO_MCP_ENV_NOT_ALLOWED,
    stdio_env_violations,
)
from fim_one.db import get_session
from fim_one.db.models.mcp_server import MCPServer
from fim_one.db.models.resource_subscription import ResourceSubscription
from fim_one.db.models.user import User
from fim_one.web.audit_events import (
    record_resource,
    record_resource_change,
    record_unpublish_by_other,
    snapshot,
)
from fim_one.web.auth import get_current_user, get_user_org_ids
from fim_one.web.exceptions import AppError
from fim_one.web.platform import MARKET_ORG_ID, is_market_org
from fim_one.web.schemas.common import ApiResponse, PaginatedResponse, PublishRequest
from fim_one.web.schemas.mcp_server import (
    MCPMyCredentialStatus,
    MCPMyCredentialUpsert,
    MCPRegistryImportRequest,
    MCPServerCreate,
    MCPServerForkRequest,
    MCPServerResponse,
    MCPServerUpdate,
    MCPToolInfo,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/mcp-servers", tags=["mcp-servers"])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _mask_dict(d: dict[str, str] | None) -> dict[str, str] | None:
    if not d:
        return d
    return {k: "***" for k in d}


def _to_response(
    srv: MCPServer,
    *,
    is_owner: bool,
    my_has_credentials: bool = False,
    bound_to_shared: bool = False,
    stdio_blocked: str | None = None,
    my_oauth_authorized: bool = False,
) -> MCPServerResponse:
    # Non-owners: mask sensitive fields, strip internal content (command/args/url)
    if is_owner:
        env = srv.env
        headers = srv.headers
        command = srv.command
        args = srv.args
        url = srv.url
        working_dir = srv.working_dir
    else:
        env = _mask_dict(srv.env)
        headers = _mask_dict(srv.headers)
        command = None
        args = None
        url = None
        working_dir = None
    # Fallback off and the URL or the launch arguments look like they carry
    # a credential: only the owner can connect (core/assembly/credentials.py).
    # ``address_private`` says so to whoever is shown the server. The owner
    # is warned when that locks somebody out: the server is shared, or it
    # is personal and one of the owner's shared agents or workflows uses it
    # (*bound_to_shared*), whose runners are refused the same way.
    address_private = address_is_private(srv)
    shared = getattr(srv, "visibility", "personal") != "personal"
    warn = is_owner and address_private and (shared or bound_to_shared)
    return MCPServerResponse(
        id=srv.id,
        user_id=srv.user_id or "",
        name=srv.name,
        description=srv.description,
        transport=srv.transport,
        command=command,
        args=args,
        env=env,
        url=url,
        working_dir=working_dir,
        headers=headers,
        is_active=srv.is_active,
        tool_count=srv.tool_count,
        allow_fallback=getattr(srv, "allow_fallback", True),
        address_private=address_private,
        warning=MCP_SERVER_ADDRESS_PRIVATE if warn else None,
        warning_reasons=address_secret_reasons(srv) if warn else [],
        stdio_blocked=stdio_blocked,
        forked_from=getattr(srv, "forked_from", None),
        my_has_credentials=my_has_credentials,
        visibility=getattr(srv, "visibility", "personal"),
        org_id=getattr(srv, "org_id", None),
        publish_status=getattr(srv, "publish_status", None),
        reviewed_by=getattr(srv, "reviewed_by", None),
        reviewed_at=(
            srv.reviewed_at.isoformat() if srv.reviewed_at else None
        ),
        review_note=getattr(srv, "review_note", None),
        auth_type=getattr(srv, "auth_type", None) or "none",
        oauth_config=oauth_public_view(srv.oauth_config) if is_owner else None,
        my_oauth_authorized=my_oauth_authorized,
        disabled_tools=list(srv.disabled_tools or []) if is_owner else [],
        tool_timeout_seconds=srv.tool_timeout_seconds,
        connect_failures=(srv.connect_failures or 0) if is_owner else 0,
        created_at=srv.created_at.isoformat() if srv.created_at else "",
        updated_at=srv.updated_at.isoformat() if srv.updated_at else None,
    )


async def _oauth_authorized(db: AsyncSession, user_id: str, servers: list[MCPServer]) -> set[str]:
    """Which of the OAuth servers among *servers* *user_id* holds a token for."""
    from fim_one.core.oauth2.store import authorized_resource_ids

    ids = [s.id for s in servers if getattr(s, "auth_type", None) == "oauth2"]
    return await authorized_resource_ids(
        db, user_id=user_id, resource_type="mcp_server", resource_ids=ids
    )


def _oauth_config_from_input(
    value: dict[str, Any] | None,
    *,
    url: str | None,
    previous: Any = None,
    url_changed: bool = True,
) -> dict[str, Any]:
    """The ``oauth_config`` to store from what the owner submitted; 400 when a field is bad.

    The resource indicator follows the URL. One the server's metadata named
    for the same URL is kept (it may be spelled differently), so that saving
    the form unchanged does not count as another server.
    """
    before = OAuthClientConfig.from_stored(previous) if previous else None
    try:
        cfg = OAuthClientConfig.from_owner_input(value, previous=before)
    except ValueError as exc:
        raise AppError(
            "oauth_config_invalid",
            status_code=400,
            detail=str(exc),
            detail_args={"reason": str(exc)},
        ) from exc
    if url and (url_changed or not cfg.resource):
        cfg = cfg.with_updates(resource=canonical_resource(url))
    return cfg.to_stored()


def _without_registered(
    submitted: dict[str, Any] | None, previous: Any
) -> tuple[dict[str, Any] | None, Any]:
    """What the owner's form says for a new address, without the old server's own.

    The form sends back everything it was shown. When the client was
    registered automatically, the endpoints and the client id in it are the
    old server's: they are dropped, and the new address is discovered and
    registered with. Anything the owner typed over stays, and so does a
    client the owner supplied, with its endpoints.
    """
    before = OAuthClientConfig.from_stored(previous)
    if not before.registered:
        return submitted, previous
    kept = {
        key: value
        for key, value in (submitted or {}).items()
        if key == "scope" or value != getattr(before, key, None)
    }
    return kept, None


# What an audit record compares of an MCP server: whether it is on, how and
# where it is reached, and whether others may borrow the owner's credential.
# The launch arguments, the environment and the headers can hold the
# credential: each is recorded as changed, never by value.
MCP_SERVER_SECRET_FIELDS = ("args", "env", "headers", "oauth_config")
MCP_SERVER_AUDITED_FIELDS = (
    "is_active",
    "allow_fallback",
    "transport",
    "url",
    "command",
    "working_dir",
    "auth_type",
    "disabled_tools",
    "tool_timeout_seconds",
    *MCP_SERVER_SECRET_FIELDS,
)


async def _bound_to_shared(db: AsyncSession, owner_id: str, servers: list[MCPServer]) -> set[str]:
    """Which of *servers* are used by a shared agent or workflow of *owner_id*.

    Only the owner's own agents and workflows can use a personal server,
    and the answer is only needed for a personal server that would warrant
    the warning, so most calls return without a query.
    """
    candidates = {
        s.id
        for s in servers
        if s.user_id == owner_id
        and getattr(s, "visibility", "personal") == "personal"
        and address_is_private(s)
    }
    if not candidates:
        return set()

    from fim_one.db.models.agent import Agent
    from fim_one.db.models.workflow import Workflow

    used: set[str] = set()
    agent_rows = await db.execute(
        select(Agent.mcp_server_ids).where(
            Agent.user_id == owner_id, Agent.visibility != "personal"
        )
    )
    for (server_ids,) in agent_rows.all():
        if isinstance(server_ids, list):
            used.update(str(server_id) for server_id in server_ids)
    workflow_rows = await db.execute(
        select(Workflow.blueprint).where(
            Workflow.user_id == owner_id, Workflow.visibility != "personal"
        )
    )
    for (blueprint,) in workflow_rows.all():
        nodes = blueprint.get("nodes") if isinstance(blueprint, dict) else None
        for node in nodes if isinstance(nodes, list) else []:
            data = node.get("data") if isinstance(node, dict) else None
            if isinstance(data, dict) and data.get("server_id"):
                used.add(str(data["server_id"]))
    return candidates & used


def _credential_fits(transport: str | None, cred: Any) -> bool:
    """Whether a stored personal credential supplies what *transport* reads."""
    env: dict[str, str] = dict(cred.env_blob) if cred.env_blob else {}
    headers: dict[str, str] = dict(cred.headers_blob) if cred.headers_blob else {}
    return personal_credential_fits(transport, env, headers)


async def _get_owned_server(
    server_id: str, user_id: str, db: AsyncSession,
) -> MCPServer:
    result = await db.execute(
        select(MCPServer).where(MCPServer.id == server_id, MCPServer.user_id == user_id)
    )
    server = result.scalar_one_or_none()
    if server is None:
        raise AppError("mcp_server_not_found", status_code=404)
    return server


def _enforce_stdio_policy(transport: str, user: User) -> None:
    """Refuse a stdio server unless stdio is enabled and *user* is a system administrator.

    A stdio server is a command run inside the application container, so
    configuring one is an administrator's act: creating it, editing it,
    copying it and publishing it all go through here. Testing one starts
    it, and goes through the start-time rule instead (``test_mcp_server``). The
    command allow-list is not what protects the container (``python -c``,
    ``npx <package>``); this check is.
    """
    if transport != "stdio":
        return
    if not is_stdio_allowed():
        raise AppError(
            STDIO_MCP_DISABLED,
            status_code=403,
            detail="Stdio MCP servers are disabled by administrator",
        )
    if not user.is_admin:
        raise AppError(STDIO_MCP_ADMIN_ONLY, status_code=403, detail=STDIO_ADMIN_ONLY_DETAIL)


async def _stdio_blocked(
    db: AsyncSession, servers: list[MCPServer]
) -> dict[str, str]:
    """Why each stdio server among *servers* is not started, as an error code by id.

    The same decision the run time makes (``core.assembly.stdio``), shown to
    whoever is listed the server.
    """
    return {sid: refusal.error_code for sid, refusal in (await stdio_refusals(db, servers)).items()}


def _validate_mcp_url(transport: str, url: str | None) -> None:
    """SSRF-check the URL for SSE / Streamable-HTTP MCP servers."""
    if transport not in ("sse", "streamable_http") or not url:
        return
    try:
        validate_url(url)
    except ValueError as exc:
        raise AppError(
            "mcp_url_blocked",
            status_code=400,
            detail=str(exc),
        ) from exc


# ---------------------------------------------------------------------------
# Capabilities (must be before /{server_id} to avoid path conflict)
# ---------------------------------------------------------------------------


@router.get("/capabilities")
async def get_capabilities(
    current_user: User = Depends(get_current_user),  # noqa: B008
) -> dict[str, Any]:
    """What the caller may do with MCP servers.

    ``allow_stdio``: whether *this user* may create or edit a stdio server
    (stdio is enabled on the instance and the user is a system
    administrator). ``stdio_enabled`` is the instance switch alone, and
    ``stdio_reason`` says why ``allow_stdio`` is false: ``disabled`` or
    ``admin_only``.
    """
    enabled = is_stdio_allowed()
    allowed = enabled and bool(current_user.is_admin)
    reason = None if allowed else ("admin_only" if enabled else "disabled")
    return {"allow_stdio": allowed, "stdio_enabled": enabled, "stdio_reason": reason}


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------


@router.post("", response_model=ApiResponse)
async def create_mcp_server(
    body: MCPServerCreate,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    _enforce_stdio_policy(body.transport, current_user)
    _validate_mcp_url(body.transport, body.url)

    if body.transport == "stdio" and body.command:
        try:
            validate_stdio_command(body.command)
        except ValueError as exc:
            raise AppError(
                "stdio_command_not_allowed",
                status_code=400,
                detail=str(exc),
            ) from exc

    server = MCPServer(
        user_id=current_user.id,
        name=body.name,
        description=body.description,
        transport=body.transport,
        command=body.command,
        args=body.args,
        env=body.env,
        url=body.url,
        working_dir=body.working_dir,
        headers=body.headers,
        is_active=body.is_active,
        allow_fallback=body.allow_fallback,
        auth_type=body.auth_type,
        oauth_config=(
            _oauth_config_from_input(body.oauth_config, url=body.url)
            if body.auth_type == "oauth2"
            else None
        ),
        disabled_tools=body.disabled_tools or None,
        tool_timeout_seconds=body.tool_timeout_seconds,
    )
    db.add(server)
    await record_resource_change(
        db,
        current_user,
        actions.MCP_SERVER_CREATE,
        "mcp_server",
        server,
        dict.fromkeys(MCP_SERVER_AUDITED_FIELDS),
        secret_fields=MCP_SERVER_SECRET_FIELDS,
    )
    await db.commit()

    result = await db.execute(select(MCPServer).where(MCPServer.id == server.id))
    server = result.scalar_one()
    return ApiResponse(data=_to_response(server, is_owner=True).model_dump())


@router.post("/import", response_model=ApiResponse)
async def import_mcp_servers(
    body: MCPRegistryImportRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Create servers from an MCP server list (registry ``server.json``,
    a registry listing or an ``mcpServers`` file); nothing is fetched.

    Every server is created switched off, for the owner to review, fill in
    credentials and test first. A stdio entry is created only for a system
    administrator with stdio enabled; an entry whose address or command is
    refused is skipped, with the reason.
    """
    from fim_one.web.services.mcp_registry_import import parse_document

    try:
        entries, skipped = parse_document(body.document)
    except ValueError as exc:
        raise AppError(
            "mcp_import_too_large", status_code=400, detail=str(exc)
        ) from exc
    skipped_out = [{"name": s.name, "reason": s.reason} for s in skipped]
    created: list[MCPServer] = []
    needs: dict[str, list[str]] = {}
    for entry in entries:
        try:
            _enforce_stdio_policy(entry.transport, current_user)
            _validate_mcp_url(entry.transport, entry.url)
            if entry.transport == "stdio" and entry.command:
                validate_stdio_command(entry.command)
        except AppError as exc:
            skipped_out.append({"name": entry.name, "reason": exc.error_code})
            continue
        except ValueError:
            skipped_out.append({"name": entry.name, "reason": "stdio_command_not_allowed"})
            continue
        server = MCPServer(
            user_id=current_user.id,
            name=entry.name,
            description=entry.description,
            transport=entry.transport,
            command=entry.command,
            args=entry.args or None,
            env=entry.env or None,
            url=entry.url,
            headers=entry.headers or None,
            is_active=False,
            allow_fallback=False,
        )
        db.add(server)
        await db.flush()
        await record_resource_change(
            db,
            current_user,
            actions.MCP_SERVER_CREATE,
            "mcp_server",
            server,
            dict.fromkeys(MCP_SERVER_AUDITED_FIELDS),
            secret_fields=MCP_SERVER_SECRET_FIELDS,
            detail="imported from a server list",
        )
        created.append(server)
        if entry.needs:
            needs[server.id] = entry.needs
    await db.commit()
    if created:
        reloaded = await db.execute(
            select(MCPServer)
            .where(MCPServer.id.in_([s.id for s in created]))
            .execution_options(populate_existing=True)
        )
        by_id = {s.id: s for s in reloaded.scalars().all()}
        created = [by_id[s.id] for s in created if s.id in by_id]
    items = []
    for server in created:
        item = _to_response(server, is_owner=True).model_dump()
        item["needs"] = needs.get(server.id, [])
        items.append(item)
    return ApiResponse(data={"created": items, "skipped": skipped_out})


@router.get("", response_model=PaginatedResponse)
async def list_mcp_servers(
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=100),
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse:
    from fim_one.db.models.mcp_server_credential import MCPServerCredential
    from fim_one.web.visibility import build_visibility_filter
    user_org_ids = await get_user_org_ids(current_user.id, db)

    # Get subscribed MCP server IDs with org_id for source tagging
    sub_result = await db.execute(
        select(ResourceSubscription.resource_id, ResourceSubscription.org_id).where(
            ResourceSubscription.user_id == current_user.id,
            ResourceSubscription.resource_type == "mcp_server",
        )
    )
    sub_rows = sub_result.all()
    subscribed_mcp_ids = [r.resource_id for r in sub_rows]
    sub_org_map = {r.resource_id: r.org_id for r in sub_rows}

    base = select(MCPServer).where(
        build_visibility_filter(MCPServer, current_user.id, user_org_ids, subscribed_ids=subscribed_mcp_ids)
    )

    count_result = await db.execute(
        select(func.count()).select_from(base.subquery())
    )
    total = count_result.scalar_one()

    result = await db.execute(
        base.order_by(MCPServer.created_at.desc())
        .offset((page - 1) * size)
        .limit(size)
    )
    servers = result.scalars().all()

    # Bulk-fetch the current user's credentials. One counts only when it
    # supplies what the server's transport reads (see core/assembly/credentials.py).
    server_ids = [s.id for s in servers]
    cred_set: set[str] = set()
    if server_ids:
        cred_result = await db.execute(
            select(MCPServerCredential).where(
                MCPServerCredential.server_id.in_(server_ids),
                MCPServerCredential.user_id == current_user.id,
            )
        )
        _transport_by_id = {s.id: s.transport for s in servers}
        cred_set = {
            c.server_id
            for c in cred_result.scalars().all()
            if _credential_fits(_transport_by_id.get(c.server_id), c)
        }

    subscribed_mcp_ids_set = set(subscribed_mcp_ids)
    bound = await _bound_to_shared(db, current_user.id, list(servers))
    blocked = await _stdio_blocked(db, list(servers))
    authorized = await _oauth_authorized(db, current_user.id, list(servers))
    items = []
    for s in servers:
        _is_owner = s.user_id == current_user.id
        resp = _to_response(
            s,
            is_owner=_is_owner,
            my_has_credentials=s.id in cred_set,
            bound_to_shared=s.id in bound,
            stdio_blocked=blocked.get(s.id),
            my_oauth_authorized=s.id in authorized,
        )
        if _is_owner:
            resp.source = "own"
        elif s.id in subscribed_mcp_ids_set:
            sub_org_id = sub_org_map.get(s.id)
            resp.source = "market" if sub_org_id == MARKET_ORG_ID else "org"
        else:
            resp.source = "org"  # fallback, should not be reached
        items.append(resp.model_dump())

    return PaginatedResponse(
        items=items,
        total=total,
        page=page,
        size=size,
        pages=math.ceil(total / size) if total else 0,
    )


async def _get_accessible_server(
    server_id: str, user_id: str, db: AsyncSession,
) -> MCPServer:
    """Fetch an MCP server the user owns, org-shared, or Market-installed."""
    from fim_one.web.visibility import resolve_visibility
    vis_filter, _, _ = await resolve_visibility(MCPServer, user_id, "mcp_server", db)
    result = await db.execute(
        select(MCPServer).where(MCPServer.id == server_id, vis_filter)
    )
    server = result.scalar_one_or_none()
    if server is None:
        raise AppError("mcp_server_not_found", status_code=404)
    return server


@router.get("/{server_id}", response_model=ApiResponse)
async def get_mcp_server(
    server_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    from fim_one.db.models.mcp_server_credential import MCPServerCredential
    server = await _get_accessible_server(server_id, current_user.id, db)
    cred_result = await db.execute(
        select(MCPServerCredential).where(
            MCPServerCredential.server_id == server_id,
            MCPServerCredential.user_id == current_user.id,
        )
    )
    _cred = cred_result.scalar_one_or_none()
    my_has_credentials = _cred is not None and _credential_fits(server.transport, _cred)
    _is_owner = server.user_id == current_user.id
    bound = await _bound_to_shared(db, current_user.id, [server])
    blocked = await _stdio_blocked(db, [server])
    authorized = await _oauth_authorized(db, current_user.id, [server])
    return ApiResponse(
        data=_to_response(
            server,
            is_owner=_is_owner,
            my_has_credentials=my_has_credentials,
            bound_to_shared=server.id in bound,
            stdio_blocked=blocked.get(server.id),
            my_oauth_authorized=server.id in authorized,
        ).model_dump()
    )


@router.put("/{server_id}", response_model=ApiResponse)
async def update_mcp_server(
    server_id: str,
    body: MCPServerUpdate,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    server = await _get_owned_server(server_id, current_user.id, db)
    before = snapshot(server, MCP_SERVER_AUDITED_FIELDS)

    update_data = body.model_dump(exclude_unset=True)

    # A server that is, or would become, stdio is an administrator's to
    # change: its command, arguments, environment and working directory are
    # what the application container runs. Somebody who is not one may only
    # turn a stdio server of theirs into an HTTP one (which runs nothing) or
    # delete it; a null ``transport`` leaves it stdio and is refused too.
    new_transport = update_data.get("transport") or server.transport
    _enforce_stdio_policy(new_transport, current_user)

    new_url = update_data.get("url", server.url)
    _validate_mcp_url(new_transport, new_url)

    new_command = update_data.get("command", server.command)
    if new_transport == "stdio" and new_command:
        try:
            validate_stdio_command(new_command)
        except ValueError as exc:
            raise AppError(
                "stdio_command_not_allowed",
                status_code=400,
                detail=str(exc),
            ) from exc

    new_auth = update_data.get("auth_type") or getattr(server, "auth_type", None) or "none"
    if new_auth == "oauth2" and new_transport == "stdio":
        raise AppError(
            "oauth_transport_unsupported",
            status_code=400,
            detail="OAuth is available for SSE and Streamable HTTP servers only",
        )
    url_changed = "url" in update_data and update_data["url"] != server.url
    previous_oauth = server.oauth_config
    if new_auth != "oauth2":
        if "oauth_config" in update_data or server.oauth_config is not None:
            update_data["oauth_config"] = None
    elif "oauth_config" in update_data:
        submitted = update_data["oauth_config"]
        if url_changed:
            submitted, previous_oauth = _without_registered(submitted, previous_oauth)
        update_data["oauth_config"] = _oauth_config_from_input(
            submitted,
            url=new_url,
            previous=previous_oauth,
            url_changed=url_changed,
        )
    elif url_changed or server.auth_type != "oauth2":
        # Another server: what was discovered and registered for the old
        # address does not hold for the new one.
        kept = OAuthClientConfig.from_stored(previous_oauth)
        update_data["oauth_config"] = _oauth_config_from_input(
            {} if kept.registered else {
                "client_id": kept.client_id,
                "scope": kept.scope,
                "token_endpoint_auth_method": kept.token_endpoint_auth_method,
            },
            url=new_url,
            previous=None if kept.registered else previous_oauth,
        )
    if "disabled_tools" in update_data:
        update_data["disabled_tools"] = update_data["disabled_tools"] or None

    from fim_one.core.oauth2.store import forget_if_retargeted, oauth_target

    # Tokens are bound to the server and the client they were issued for.
    target_before = oauth_target("mcp_server", server)
    for field, value in update_data.items():
        setattr(server, field, value)
    await forget_if_retargeted(db, "mcp_server", server, target_before)

    content_changed = bool(update_data.keys() - {"is_active", "disabled_tools"})
    if content_changed:
        from fim_one.web.publish_review import check_edit_revert

        reverted = await check_edit_revert(server, db)
    else:
        reverted = False

    await record_resource_change(
        db,
        current_user,
        actions.MCP_SERVER_UPDATE,
        "mcp_server",
        server,
        before,
        secret_fields=MCP_SERVER_SECRET_FIELDS,
    )
    await db.commit()

    result = await db.execute(select(MCPServer).where(MCPServer.id == server.id))
    server = result.scalar_one()
    bound = await _bound_to_shared(db, current_user.id, [server])
    authorized = await _oauth_authorized(db, current_user.id, [server])
    data = _to_response(
        server,
        is_owner=True,
        bound_to_shared=server.id in bound,
        my_oauth_authorized=server.id in authorized,
    ).model_dump()
    if reverted:
        data["publish_status_reverted"] = True
    return ApiResponse(data=data)


@router.post("/{server_id}/test", response_model=ApiResponse)
async def test_mcp_server(
    server_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Test connectivity to an MCP server and update its tool_count."""
    server = await _get_owned_server(server_id, current_user.id, db)
    # Testing starts the server, so the rule is the one applied when a
    # server is started (``core.assembly.stdio``), and so is the answer:
    # ``stdio_mcp_disabled`` when stdio is off, ``stdio_mcp_owner_not_admin``
    # when the owner (the caller) is not an active administrator, as the
    # server list reports it. This endpoint starts nothing an agent turn
    # would not.
    not_started = (await stdio_refusals(db, [server])).get(server.id)
    if not_started is not None:
        raise AppError(
            not_started.error_code,
            status_code=not_started.status_code,
            detail=not_started.detail,
            detail_args=not_started.detail_args,
        )

    try:
        from fim_one.core.mcp import MCPClient
    except ImportError:
        return ApiResponse(data={"ok": False, "error": "mcp package not installed"})

    from fim_one.core.assembly.mcp_health import (
        is_auth_refusal,
        last_http_status,
        record_connect_result,
    )

    try:
        headers = await _owner_headers(db, server, current_user)
    except AssemblyRefusal as refusal:
        return ApiResponse(
            data={"ok": False, "error": refusal.detail, "error_code": refusal.error_code}
        )
    client = MCPClient()
    try:
        try:
            tools = await _open_as_owner(client, server, headers)
        except Exception as failure:
            await record_connect_result(
                server,
                ok=False,
                exc=failure,
                http_status=last_http_status(client, server.name),
            )
            raise
        await record_connect_result(server, ok=True)
        disabled = set(server.disabled_tools or [])
        count = len(tools)
        server.tool_count = count
        await db.commit()
        tool_names = [t.name for t in tools]
        enabled_count = sum(
            1 for t in tools if getattr(t, "original_name", t.name) not in disabled
        )
        return ApiResponse(
            data={
                "ok": True,
                "tool_count": count,
                "enabled_tool_count": enabled_count,
                "tools": tool_names,
            }
        )
    except Exception as exc:
        # The owner is shown the error without what the URL in it can
        # authenticate with, and without the OAuth token it was sent.
        logger.warning(
            "MCP test failed for server %r: %s", server.name, error_without_url_secrets(exc)
        )
        error = str(exc) if server.auth_type != "oauth2" else error_without_url_secrets(exc)
        answer: dict[str, Any] = {"ok": False, "error": error}
        if server.transport != "stdio" and is_auth_refusal(
            exc, last_http_status(client, server.name)
        ):
            # The transport's own words do not always say it was a 401 or 403.
            answer["error_code"] = "mcp_credential_refused"
        return ApiResponse(data=answer)
    finally:
        await client.disconnect_all()


async def _owner_headers(
    db: AsyncSession, server: MCPServer, user: User
) -> dict[str, str] | None:
    """The headers the owner's own connection goes with: stored, or their OAuth token."""
    if getattr(server, "auth_type", None) != "oauth2":
        stored: dict[str, str] | None = server.headers
        return stored
    from fim_one.core.assembly.credentials import resolve_credential
    from fim_one.core.assembly.principal import provisional_principal

    credential = await resolve_credential(db, provisional_principal(user.id), server)
    return credential.headers


async def _open_as_owner(client: Any, server: MCPServer, headers: dict[str, str] | None) -> list[Any]:
    if server.transport == "stdio":
        return list(
            await client.connect_stdio(
                name=server.name,
                command=server.command or "",
                args=server.args or [],
                env=server.env,
                working_dir=server.working_dir,
            )
        )
    if server.transport == "sse":
        return list(
            await client.connect_sse(name=server.name, url=server.url or "", headers=headers)
        )
    return list(
        await client.connect_streamable_http(
            name=server.name, url=server.url or "", headers=headers
        )
    )


@router.get("/{server_id}/tools", response_model=ApiResponse)
async def list_mcp_server_tools(
    server_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """The server's tools with whether each is offered (the owner's switches).

    Connects as the owner, like the connection test, and lists every tool,
    the switched-off ones included.
    """
    server = await _get_owned_server(server_id, current_user.id, db)
    not_started = (await stdio_refusals(db, [server])).get(server.id)
    if not_started is not None:
        raise AppError(
            not_started.error_code,
            status_code=not_started.status_code,
            detail=not_started.detail,
            detail_args=not_started.detail_args,
        )
    from fim_one.core.mcp import MCPClient

    headers = await _owner_headers(db, server, current_user)
    disabled = set(server.disabled_tools or [])
    client = MCPClient()
    try:
        tools = await _open_as_owner(client, server, headers)
    except Exception as exc:
        logger.warning(
            "Listing the tools of MCP server %r failed: %s",
            server.name,
            error_without_url_secrets(exc),
        )
        raise AppError(
            "mcp_tools_unavailable",
            status_code=502,
            detail=f"Could not list the tools of MCP server '{server.name}'",
            detail_args={"name": server.name, "reason": type(exc).__name__},
        ) from exc
    finally:
        await client.disconnect_all()
    listed = [
        MCPToolInfo(
            name=getattr(tool, "original_name", tool.name),
            description=(tool.description or "")[:1000],
            enabled=getattr(tool, "original_name", tool.name) not in disabled,
        ).model_dump()
        for tool in tools
    ]
    return ApiResponse(data={"tools": listed})


# ---------------------------------------------------------------------------
# Publish / Unpublish
# ---------------------------------------------------------------------------


@router.post("/{server_id}/publish", response_model=ApiResponse)
async def publish_mcp_server(
    server_id: str,
    body: PublishRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Publish MCP server to org or global scope."""
    server = await _get_owned_server(server_id, current_user.id, db)
    # Only an administrator's stdio server is ever started; one that is not
    # would be published to people who can do nothing with it.
    _enforce_stdio_policy(server.transport, current_user)

    if body.scope == "org":
        if not body.org_id:
            raise AppError("org_id_required", status_code=400)
        from fim_one.core import org_permissions as perms
        from fim_one.web.auth import require_org_permission
        if not is_market_org(body.org_id):
            await require_org_permission(body.org_id, current_user, db, perms.RESOURCES_PUBLISH)
        server.visibility = "org"
        server.org_id = body.org_id
        # allow_fallback is now managed via server settings (update endpoint), not at publish time
        from fim_one.web.publish_review import apply_publish_status
        await apply_publish_status(server, body.org_id, db, resource_type="mcp_server", publisher_id=current_user.id)
        from fim_one.web.api.org_structure import publish_scope
        await publish_scope(
            db, current_user, org_id=body.org_id, resource_type="mcp_server",
            resource=server, unit_ids=body.unit_ids,
        )

        from fim_one.web.api.reviews import log_review_event
        await log_review_event(
            db=db,
            org_id=body.org_id,
            resource_type="mcp_server",
            resource_id=server.id,
            resource_name=server.name,
            action="submitted",
            actor=current_user,
        )
    else:
        raise AppError("invalid_scope", status_code=400)

    await db.commit()
    await db.refresh(server)
    return ApiResponse(data=_to_response(server, is_owner=True).model_dump())


@router.post("/{server_id}/resubmit", response_model=ApiResponse)
async def resubmit_mcp_server(
    server_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Resubmit a rejected MCP server for review."""
    server = await _get_owned_server(server_id, current_user.id, db)
    _enforce_stdio_policy(server.transport, current_user)
    if server.publish_status != "rejected":
        raise AppError("not_rejected", status_code=400)
    from fim_one.web.publish_review import require_may_resubmit

    await require_may_resubmit(server, current_user, db)
    server.publish_status = "pending_review"
    server.reviewed_by = None
    server.reviewed_at = None
    server.review_note = None

    if server.org_id:
        from fim_one.web.api.reviews import log_review_event
        from fim_one.web.review_webhook import announce_after_commit

        announce_after_commit(db, server, "mcp_server")
        await log_review_event(
            db=db,
            org_id=server.org_id,
            resource_type="mcp_server",
            resource_id=server.id,
            resource_name=server.name,
            action="resubmitted",
            actor=current_user,
        )

    await db.commit()
    await db.refresh(server)
    return ApiResponse(data=_to_response(server, is_owner=True).model_dump())


@router.post("/{server_id}/unpublish", response_model=ApiResponse)
async def unpublish_mcp_server(
    server_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Revert MCP server to personal visibility."""
    result = await db.execute(select(MCPServer).where(MCPServer.id == server_id))
    server = result.scalar_one_or_none()
    if server is None:
        raise AppError("mcp_server_not_found", status_code=404)

    is_owner = server.user_id == current_user.id
    is_admin = current_user.is_admin
    is_org_admin = False

    if getattr(server, "visibility", "personal") == "org" and server.org_id and not is_owner:
        from fim_one.core import org_permissions as perms
        from fim_one.web.auth import user_has_org_permission

        is_org_admin = await user_has_org_permission(
            server.org_id, current_user, db, perms.RESOURCES_UNPUBLISH
        )

    if not (is_owner or is_admin or is_org_admin):
        raise AppError("unpublish_denied", status_code=403)

    # Log BEFORE clearing org_id
    await record_unpublish_by_other(
        db, current_user, actions.MCP_SERVER_UNPUBLISH_BY_ADMIN, "mcp_server", server
    )
    _org_id = getattr(server, "org_id", None)
    if _org_id:
        from fim_one.web.api.reviews import log_review_event
        await log_review_event(
            db=db,
            org_id=_org_id,
            resource_type="mcp_server",
            resource_id=server.id,
            resource_name=server.name,
            action="unpublished",
            actor=current_user,
        )

    from fim_one.web.api.org_structure import clear_scope

    await clear_scope(db, "mcp_server", server.id)
    server.visibility = "personal"
    server.org_id = None
    server.publish_status = None

    await db.commit()
    await db.refresh(server)
    is_owner = server.user_id == current_user.id
    bound = await _bound_to_shared(db, current_user.id, [server]) if is_owner else set()
    return ApiResponse(
        data=_to_response(
            server, is_owner=is_owner, bound_to_shared=server.id in bound
        ).model_dump()
    )



@router.delete("/{server_id}", response_model=ApiResponse)
async def delete_mcp_server(
    server_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    server = await _get_owned_server(server_id, current_user.id, db)
    from fim_one.web.api.market import purge_resource_subscriptions

    await purge_resource_subscriptions(
        db, resource_type="mcp_server", resource_id=server_id
    )
    from fim_one.core.oauth2.store import forget_resource

    await forget_resource(db, "mcp_server", server_id)
    await record_resource(db, current_user, actions.MCP_SERVER_DELETE, "mcp_server", server)
    await db.delete(server)
    await db.commit()
    return ApiResponse(data={"deleted": server_id})


# ---------------------------------------------------------------------------
# Fork (clone)
# ---------------------------------------------------------------------------


def _forked_oauth_config(stored: Any) -> dict[str, Any] | None:
    if stored is None:
        return None
    cfg = OAuthClientConfig.from_stored(stored)
    if cfg.registered:
        cfg = cfg.with_updates(
            client_id=None, client_secret=None, token_endpoint_auth_method=None, registered=False
        )
    return cfg.with_updates(client_secret=None).to_stored()


@router.post("/{server_id}/fork", response_model=ApiResponse)
async def fork_mcp_server(
    server_id: str,
    body: MCPServerForkRequest | None = None,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Clone an existing MCP server for the current user.

    Copies all configuration fields but NOT encrypted env/headers, org_id, or
    publish_status.  The forked server is set to personal/active ownership.
    Only the owner of the source server can fork it.
    """
    source = await _get_accessible_server(server_id, current_user.id, db)
    if source.user_id != current_user.id:
        raise AppError("fork_denied", status_code=403, detail="Only the owner can fork this resource")
    # A copy of a stdio server is another stdio server.
    _enforce_stdio_policy(source.transport, current_user)

    fork_name = (body.name if body and body.name else f"{source.name} (Copy)")[:200]

    forked = MCPServer(
        user_id=current_user.id,
        name=fork_name,
        description=source.description,
        transport=source.transport,
        command=source.command,
        args=source.args,
        env=None,  # encrypted credentials — do NOT copy
        url=source.url,
        working_dir=source.working_dir,
        headers=None,  # encrypted credentials — do NOT copy
        is_active=True,
        tool_count=source.tool_count,
        forked_from=source.id,
        visibility="personal",
        org_id=None,
        publish_status=None,
        allow_fallback=source.allow_fallback,
        auth_type=source.auth_type or "none",
        # The endpoints, not the client: a client secret is a credential, and
        # a registered client is registered again for the copy.
        oauth_config=_forked_oauth_config(source.oauth_config),
        disabled_tools=source.disabled_tools,
        tool_timeout_seconds=source.tool_timeout_seconds,
    )
    db.add(forked)
    await db.flush()
    await record_resource_change(
        db,
        current_user,
        actions.MCP_SERVER_CREATE,
        "mcp_server",
        forked,
        dict.fromkeys(MCP_SERVER_AUDITED_FIELDS),
        secret_fields=MCP_SERVER_SECRET_FIELDS,
        detail=f"fork of {source.id}",
    )
    await db.commit()

    result = await db.execute(
        select(MCPServer).where(MCPServer.id == forked.id)
    )
    forked = result.scalar_one()
    return ApiResponse(data=_to_response(forked, is_owner=True).model_dump())


# ---------------------------------------------------------------------------
# Per-user credential endpoints
# ---------------------------------------------------------------------------


@router.get("/{server_id}/my-credentials", response_model=ApiResponse)
async def get_my_mcp_credentials(
    server_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Return current user's personal credentials status for this MCP server."""
    from fim_one.db.models.mcp_server_credential import MCPServerCredential

    server = await _get_accessible_server(server_id, current_user.id, db)
    result = await db.execute(
        select(MCPServerCredential).where(
            MCPServerCredential.server_id == server_id,
            MCPServerCredential.user_id == current_user.id,
        )
    )
    row = result.scalar_one_or_none()
    if row is None:
        # Return the server's env / header key names as template for
        # pre-population (names only, never the owner's values).
        server_env_keys = list((server.env or {}).keys())
        server_header_keys = list((server.headers or {}).keys())
        return ApiResponse(
            data=MCPMyCredentialStatus(
                has_credentials=False,
                env_keys=server_env_keys,
                header_keys=server_header_keys,
            ).model_dump()
        )
    env: dict[str, str] = dict(row.env_blob) if row.env_blob else {}
    headers: dict[str, str] = dict(row.headers_blob) if row.headers_blob else {}
    return ApiResponse(
        data=MCPMyCredentialStatus(
            # A saved credential counts only when it supplies what the
            # transport reads; an env-only one on an HTTP server does not.
            has_credentials=personal_credential_fits(server.transport, env, headers),
            env_keys=list(env.keys()) or list((server.env or {}).keys()),
            env=env,
            header_keys=list(headers.keys()) or list((server.headers or {}).keys()),
            headers=headers,
        ).model_dump()
    )


@router.put("/{server_id}/my-credentials", response_model=ApiResponse)
async def upsert_my_mcp_credentials(
    server_id: str,
    body: MCPMyCredentialUpsert,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Create or replace the current user's personal credentials for this MCP server.

    The credential must supply what the server's transport reads: ``env`` for
    stdio, ``headers`` for SSE / streamable HTTP. One that does not would be
    saved and then never used.
    """
    from fim_one.db.models.mcp_server_credential import MCPServerCredential

    server = await _get_accessible_server(server_id, current_user.id, db)

    env_data: dict[str, str] = body.env or {}
    # A blank header is one the person left empty; it would be sent as such.
    headers_data = {name: value for name, value in (body.headers or {}).items() if value.strip()}
    if body.headers and not headers_data:
        headers_data = body.headers  # refused below, not read as "nothing given"

    # The environment of a stdio server decides what its command loads
    # (PATH, NODE_OPTIONS, PYTHONPATH, LD_PRELOAD, ...). Somebody who is
    # not an administrator fills in the variables the owner declared and
    # nothing else; the same rule is applied when the server is started.
    if server.transport == "stdio" and env_data and not current_user.is_admin:
        refused = stdio_env_violations(server.env or {}, env_data)
        if refused:
            raise AppError(
                STDIO_MCP_ENV_NOT_ALLOWED,
                status_code=400,
                detail=(
                    "These environment variables cannot be set on this MCP server: "
                    f"{', '.join(refused)}. Only the variables its administrator "
                    "declared can be filled in."
                ),
                detail_args={"variables": ", ".join(refused)},
            )

    if (env_data or headers_data) and not personal_credential_fits(
        server.transport, env_data, headers_data
    ):
        if server.transport == "stdio":
            raise AppError(
                "mcp_credential_needs_env",
                status_code=400,
                detail=(
                    "This MCP server runs as a local process and reads "
                    "environment variables; provide your credentials as env."
                ),
            )
        raise AppError(
            "mcp_credential_needs_headers",
            status_code=400,
            detail=(
                "This MCP server is reached over HTTP and reads request "
                "headers; provide your credentials as headers."
            ),
        )

    existing = await db.execute(
        select(MCPServerCredential).where(
            MCPServerCredential.server_id == server_id,
            MCPServerCredential.user_id == current_user.id,
        )
    )
    row = existing.scalar_one_or_none()

    # Empty env + empty headers = user cleared everything → delete the credential row
    if not env_data and not headers_data:
        if row:
            await db.delete(row)
            await record_resource(
                db, current_user, actions.MCP_SERVER_CREDENTIAL_DELETE, "mcp_server", server
            )
            await db.commit()
        return ApiResponse(data={"saved": True, "cleared": True})

    env_blob = env_data or None
    headers_blob = headers_data or None

    replaced = row is not None
    if row:
        setattr(row, "env_blob", env_blob)
        setattr(row, "headers_blob", headers_blob)
    else:
        row = MCPServerCredential(
            server_id=server_id,
            user_id=current_user.id,
            env_blob=env_blob,
            headers_blob=headers_blob,
        )
        db.add(row)

    # Which part was supplied and whether one was there before; no name or
    # value of a variable or header.
    supplied = "+".join(part for part, data in (("env", env_data), ("headers", headers_data)) if data)
    await record_resource(
        db,
        current_user,
        actions.MCP_SERVER_CREDENTIAL_SET,
        "mcp_server",
        server,
        detail=f"{supplied}; {'replaced' if replaced else 'new'}",
    )
    await db.commit()
    return ApiResponse(data={"saved": True})
