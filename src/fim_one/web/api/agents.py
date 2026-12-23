"""Agent CRUD endpoints with publish/unpublish lifecycle."""

from __future__ import annotations

import copy
import math
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core.audit import actions
from fim_one.core.audit.resources import (
    AGENT_AUDITED_FIELDS,
    agent_state,
    completion_channel_id,
)
from fim_one.db import get_session
from fim_one.web.exceptions import AppError
from fim_one.web.audit_events import (
    record_resource,
    record_resource_change,
    record_unpublish_by_other,
    snapshot,
)
from fim_one.web.auth import get_current_user, get_user_org_ids
from fim_one.web.platform import MARKET_ORG_ID, is_market_org
from fim_one.db.models import Agent, User
from fim_one.db.models.connector import Connector
from fim_one.db.models.knowledge_base import KnowledgeBase
from fim_one.db.models.mcp_server import MCPServer
from fim_one.db.models.resource_subscription import ResourceSubscription
from fim_one.core.agent.tuning import TuningError, check_tuning, tuning_values
from fim_one.db.models.agent_version import AgentVersion
from fim_one.web.schemas.agent import (
    AgentCopyToOrgRequest,
    AgentCreate,
    AgentForkRequest,
    AgentResponse,
    AgentUpdate,
    AgentVersionDetail,
    AgentVersionDiff,
    AgentVersionSummary,
)
from fim_one.web.services import agent_versions
from fim_one.web.schemas.common import ApiResponse, PaginatedResponse, PublishRequest
from fim_one.web.visibility import build_visibility_filter

router = APIRouter(prefix="/api/agents", tags=["agents"])


def _agent_to_response(agent: Agent, *, is_owner: bool) -> AgentResponse:
    # Non-owners: strip internal content (instructions, model config are IP)
    if is_owner:
        instructions = agent.instructions
        compact_instructions = agent.compact_instructions
        model_config_json = agent.model_config_json
    else:
        instructions = None
        compact_instructions = None
        model_config_json = None
    return AgentResponse(
        id=agent.id,
        user_id=agent.user_id or "",
        name=agent.name,
        icon=agent.icon,
        description=agent.description,
        instructions=instructions,
        model_config_json=model_config_json,
        tool_categories=agent.tool_categories,
        suggested_prompts=agent.suggested_prompts,
        kb_ids=agent.kb_ids,
        connector_ids=agent.connector_ids,
        mcp_server_ids=agent.mcp_server_ids,
        grounding_config=agent.grounding_config,
        sandbox_config=agent.sandbox_config,
        execution_mode=agent.execution_mode,
        status=agent.status,
        published_at=(
            agent.published_at.isoformat() if agent.published_at else None
        ),
        is_active=agent.is_active,
        is_builder=agent.is_builder,
        compact_instructions=compact_instructions,
        visibility=getattr(agent, "visibility", "personal"),
        org_id=getattr(agent, "org_id", None),
        publish_status=getattr(agent, "publish_status", None),
        reviewed_by=getattr(agent, "reviewed_by", None),
        reviewed_at=(
            agent.reviewed_at.isoformat() if agent.reviewed_at else None
        ),
        review_note=getattr(agent, "review_note", None),
        forked_from=getattr(agent, "forked_from", None),
        confirmation_mode=getattr(agent, "confirmation_mode", "auto") or "auto",
        confirmation_approver_scope=getattr(
            agent, "confirmation_approver_scope", "initiator"
        ) or "initiator",
        require_confirmation_for_all=bool(
            getattr(agent, "require_confirmation_for_all", False)
        ),
        approval_channel_id=getattr(agent, "approval_channel_id", None),
        suggest_followups=bool(getattr(agent, "suggest_followups", False)),
        created_at=agent.created_at.isoformat() if agent.created_at else "",
        updated_at=agent.updated_at.isoformat() if agent.updated_at else None,
    )


async def _get_owned_agent(
    agent_id: str,
    user_id: str,
    db: AsyncSession,
) -> Agent:
    """Fetch an agent that the user owns."""
    result = await db.execute(
        select(Agent).where(Agent.id == agent_id, Agent.user_id == user_id)
    )
    agent = result.scalar_one_or_none()
    if agent is None:
        raise AppError("agent_not_found", status_code=404)
    return agent


async def _get_accessible_agent(
    agent_id: str,
    user_id: str,
    db: AsyncSession,
) -> Agent:
    """Fetch an agent the user owns, org-shared, or Market-installed."""
    from fim_one.web.visibility import resolve_visibility
    vis_filter, _, _ = await resolve_visibility(Agent, user_id, "agent", db)
    result = await db.execute(
        select(Agent).where(Agent.id == agent_id, vis_filter)
    )
    agent = result.scalar_one_or_none()
    if agent is None:
        raise AppError("agent_not_found", status_code=404)
    return agent


async def _validate_binding_ownership(
    user_id: str,
    db: AsyncSession,
    connector_ids: list[str] | None = None,
    kb_ids: list[str] | None = None,
    mcp_server_ids: list[str] | None = None,
    approval_channel_id: str | None = None,
    completion_channel_id: str | None = None,
    approval_channel_changed: bool = True,
    agent_org_id: str | None = None,
) -> None:
    """Verify the user can *access* every referenced connector / KB / MCP server.

    Access is what the agent could use at run time, judged for the user
    saving it (``use_clause_for``, the clause the use-time rule starts from):
    the user owns the resource, or holds a subscription to one that is still
    shared, so a subscribed connector can be bound rather than 403-ing as
    "not owned". A knowledge base cannot be shared, so it must be the user's
    own; one that is not would be dropped from the agent on every run.

    A channel is judged the way it is resolved when it is used
    (``resolve_org_channel``): once the agent has an organization
    (*agent_org_id*), the channel must belong to that one; being in another
    organization of the user is not enough. The approval channel must also
    be of a type that can carry approvals. *approval_channel_changed* is
    ``False`` when an update keeps the stored approval channel: the form
    sends it with every save, and a binding stored before these checks
    existed must not block saving something else (it is treated as unbound
    when used).

    Raises HTTP 403 if any referenced resource is not accessible to the user
    or a channel lies outside the agent's organization, HTTP 400 if the
    approval channel cannot carry approvals.
    """
    from fim_one.core.assembly.visibility import ResourceKind, use_clause_for

    async def _assert_usable(
        model: Any, kind: ResourceKind, ids: list[str] | None, err_code: str
    ) -> None:
        if not ids:
            return
        clause = await use_clause_for(db, kind, user_id)
        result = await db.execute(
            select(func.count())
            .select_from(model)
            .where(model.id.in_(ids), clause)
        )
        if result.scalar_one() != len(set(ids)):
            raise AppError(err_code, status_code=403)

    await _assert_usable(
        Connector, ResourceKind.CONNECTOR, connector_ids, "connector_ownership_denied"
    )
    await _assert_usable(
        KnowledgeBase, ResourceKind.KNOWLEDGE_BASE, kb_ids, "kb_ownership_denied"
    )
    await _assert_usable(
        MCPServer, ResourceKind.MCP_SERVER, mcp_server_ids, "mcp_server_ownership_denied"
    )

    # An approval channel posts tool arguments into its chat, and a completion
    # channel the user's message and the answer, so either may only come from
    # an organization the user belongs to, and from the agent's own once it
    # has one: that is the only place ``resolve_org_channel`` looks at run
    # time, so a channel from another of the user's organizations would be
    # saved and then never used.
    from fim_one.core.channels import ApprovalCarrier, get_channel_class
    from fim_one.db.models.channel import Channel

    async def _channel(channel_id: str, denied: str) -> Any:
        """The ``(org_id, type)`` of a channel in one of the user's organizations."""
        row = (
            await db.execute(
                select(Channel.org_id, Channel.type).where(Channel.id == channel_id)
            )
        ).one_or_none()
        if row is None or row.org_id not in await get_user_org_ids(user_id, db):
            raise AppError(denied, status_code=403)
        return row

    def _in_agent_org(row: Any, err_code: str) -> None:
        if agent_org_id and row.org_id != agent_org_id:
            raise AppError(err_code, status_code=403)

    if approval_channel_id:
        approval = await _channel(approval_channel_id, "approval_channel_denied")
        if approval_channel_changed:
            _in_agent_org(approval, "approval_channel_not_in_agent_org")
        channel_class = get_channel_class(approval.type)
        carries = channel_class is not None and issubclass(channel_class, ApprovalCarrier)
        if approval_channel_changed and not carries:
            # A webhook or an email list has no way back for a decision, so
            # at run time such a binding is treated as no channel at all.
            raise AppError("approval_channel_type_unsupported", status_code=400)
    if completion_channel_id:
        # Passed by an update only when it changes (see ``update_agent``).
        completion = await _channel(completion_channel_id, "completion_channel_denied")
        _in_agent_org(completion, "completion_channel_not_in_agent_org")


def _first_name_collision(
    rows: list[tuple[str, str, str]],
) -> tuple[tuple[str, str], tuple[str, str], str] | None:
    """The first two ``(id, name, key)`` rows that share a non-empty key.

    Returns ``((id, name), (id, name), key)`` for the earlier and the later
    row, or ``None`` when every key is distinct.
    """
    seen: dict[str, tuple[str, str]] = {}
    for rid, name, key in rows:
        if not key:
            continue
        earlier = seen.get(key)
        if earlier is not None:
            return earlier, (rid, name), key
        seen[key] = (rid, name)
    return None


async def _validate_distinct_tool_names(
    db: AsyncSession,
    connector_ids: list[str] | None = None,
    mcp_server_ids: list[str] | None = None,
) -> None:
    """Refuse a binding whose connectors, or MCP servers, would share tool names.

    A connector's tools are named after ``connector_tool_prefix(name)`` and an
    MCP server's after ``server_tool_prefix(name)``. Two bound resources with
    the same prefix collide at run time: the one bound first keeps the plain
    name and the other is renamed or loses the tools of that name, so which
    system a call reaches depends on binding order. API connectors and
    database connectors are offered through separate tools and are compared
    among themselves. A connector whose name has no ASCII letter or digit is
    named after its id and collides with nothing.

    Raises HTTP 400 naming the two resources. Pass only the lists that are
    being changed: an agent saved before this check existed must stay
    editable in every other respect.
    """
    from fim_one.core.mcp.adapter import server_tool_prefix
    from fim_one.core.tool.connector.adapter import connector_tool_prefix

    def _in_binding_order(ids: list[str], rows: Any) -> list[Any]:
        by_id = {row.id: row for row in rows}
        return [by_id[i] for i in dict.fromkeys(ids) if i in by_id]

    if connector_ids:
        connectors = _in_binding_order(
            connector_ids,
            (
                await db.execute(
                    select(Connector.id, Connector.name, Connector.type).where(
                        Connector.id.in_(connector_ids)
                    )
                )
            ).all(),
        )
        for is_database in (False, True):
            clash = _first_name_collision(
                [
                    (row.id, row.name, connector_tool_prefix(row.name))
                    for row in connectors
                    if (row.type == "database") is is_database
                ]
            )
            if clash is not None:
                (first_id, first), (second_id, second), tool_name = clash
                raise AppError(
                    "agent_connector_names_collide",
                    status_code=400,
                    detail=(
                        f'Connectors "{first}" and "{second}" would both be offered '
                        f'to the agent as "{tool_name}". Rename one of them or bind '
                        "only one."
                    ),
                    detail_args={
                        "first": first,
                        "second": second,
                        "tool_name": tool_name,
                        "first_id": first_id,
                        "second_id": second_id,
                    },
                )

    if mcp_server_ids:
        servers = _in_binding_order(
            mcp_server_ids,
            (
                await db.execute(
                    select(MCPServer.id, MCPServer.name).where(MCPServer.id.in_(mcp_server_ids))
                )
            ).all(),
        )
        clash = _first_name_collision(
            [(row.id, row.name, server_tool_prefix(row.name)) for row in servers]
        )
        if clash is not None:
            (first_id, first), (second_id, second), tool_name = clash
            raise AppError(
                "agent_mcp_server_names_collide",
                status_code=400,
                detail=(
                    f'MCP servers "{first}" and "{second}" would both offer their '
                    f'tools to the agent as "{tool_name}". Rename one of them or '
                    "bind only one."
                ),
                detail_args={
                    "first": first,
                    "second": second,
                    "tool_name": tool_name,
                    "first_id": first_id,
                    "second_id": second_id,
                },
            )


def _binding_changed(new: list[str] | None, stored: Any) -> bool:
    """Whether an update binds a different set of resources than is stored."""
    return set(new or []) != set(stored or [])


# The former name, still imported elsewhere.
_completion_channel_id = completion_channel_id


def _model_routing(model_config_json: Any) -> dict[str, Any]:
    """The keys of a model config that decide the endpoint and its key."""
    if not isinstance(model_config_json, dict):
        return {}
    return {
        key: model_config_json.get(key)
        for key in ("base_url", "api_key", "provider")
        if model_config_json.get(key)
    }


async def _refuse_shared_custom_endpoint(db: AsyncSession, model_config_json: Any) -> None:
    """Refuse to share an agent whose model settings name their own endpoint.

    Allowed when an administrator turns on
    ``agents.shared_custom_model_endpoints``.
    """
    from fim_one.core.assembly.model_endpoint import (
        names_custom_model_endpoint,
        shared_custom_endpoints_allowed,
    )

    if await names_custom_model_endpoint(
        db, model_config_json
    ) and not await shared_custom_endpoints_allowed(db):
        raise AppError(
            "agent_model_endpoint_not_shareable",
            status_code=400,
            detail=(
                "This agent's model settings name a custom endpoint (base_url, or "
                "a model configuration of the owner's with its own base_url). Only "
                "its owner can use such an agent, so it cannot be published. Select "
                "a model an administrator configured, or remove base_url."
            ),
        )


def _model_choice(model_config_json: Any) -> tuple[Any, ...]:
    """What in an agent's settings decides which model it uses."""
    if not isinstance(model_config_json, dict):
        return ()
    return tuple(
        model_config_json.get(key)
        for key in (
            "model_config_id",
            "fast_model_config_id",
            "model_name",
            "model",
            "provider",
            "base_url",
        )
    )


async def _refuse_limited_model(db: AsyncSession, model_config_json: Any, user_id: str) -> Any:
    """Refuse a model an organization of the user limits to other departments,
    and, in such an organization, an inline model name that does not match
    exactly one configuration the platform has; return the settings to store
    (an inline name replaced by the configuration's own, see
    :func:`fim_one.core.assembly.org_units.check_model_choice`)."""
    from fim_one.core.assembly.org_units import UNKNOWN_MODEL, check_model_choice
    from fim_one.web.deps import UNKNOWN_MODEL_MESSAGE

    choice = await check_model_choice(db, model_config_json, user_id)
    if choice.refused is not None:
        raise AppError(
            "model_not_available",
            status_code=403,
            detail=(
                UNKNOWN_MODEL_MESSAGE
                if choice.refused == UNKNOWN_MODEL
                else "This model is not available to your department"
            ),
        )
    return choice.settings


async def _validate_model_endpoint(model_config_json: Any) -> None:
    """Refuse inline model settings that break the custom-endpoint rules.

    A custom ``base_url`` needs its own ``api_key`` and must resolve to
    public addresses; see :func:`fim_one.web.deps.check_inline_model_config`.
    """
    import asyncio

    from fim_one.web.deps import InlineModelConfigError, check_inline_model_config

    if model_config_json is None:
        return
    try:
        # Resolves the host; keep it off the event loop.
        await asyncio.to_thread(check_inline_model_config, model_config_json, resolve=True)
    except InlineModelConfigError as exc:
        raise AppError(
            "agent_config_error",
            status_code=400,
            detail=str(exc),
            detail_args={"reason": str(exc).rstrip(".")},
        ) from exc


def _check_tuning(
    model_config_json: Any, grounding_config: Any, *, stored: Agent | None = None
) -> None:
    """Refuse model parameters out of bounds (400 ``agent_config_error``).

    For an update, only when the parameters change: an agent saved before
    the bounds existed stays editable.
    """
    if stored is not None and tuning_values(model_config_json, grounding_config) == tuning_values(
        stored.model_config_json, stored.grounding_config
    ):
        return
    try:
        check_tuning(model_config_json, grounding_config)
    except TuningError as exc:
        raise AppError(
            "agent_config_error",
            status_code=400,
            detail=str(exc),
            detail_args={"reason": str(exc).rstrip(".")},
        ) from exc


@router.post("", response_model=ApiResponse)
async def create_agent(
    body: AgentCreate,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    await _validate_binding_ownership(
        current_user.id, db,
        connector_ids=body.connector_ids,
        kb_ids=body.kb_ids,
        mcp_server_ids=body.mcp_server_ids,
        approval_channel_id=body.approval_channel_id,
        completion_channel_id=completion_channel_id(body.model_config_json),
    )
    await _validate_distinct_tool_names(
        db, connector_ids=body.connector_ids, mcp_server_ids=body.mcp_server_ids
    )
    await _validate_model_endpoint(body.model_config_json)
    _check_tuning(body.model_config_json, body.grounding_config)
    body.model_config_json = await _refuse_limited_model(
        db, body.model_config_json, current_user.id
    )
    agent = Agent(
        user_id=current_user.id,
        name=body.name,
        icon=body.icon,
        description=body.description,
        instructions=body.instructions,
        model_config_json=body.model_config_json,
        tool_categories=body.tool_categories,
        suggested_prompts=body.suggested_prompts,
        kb_ids=body.kb_ids,
        connector_ids=body.connector_ids,
        mcp_server_ids=body.mcp_server_ids,
        grounding_config=body.grounding_config,
        sandbox_config=body.sandbox_config,
        execution_mode=body.execution_mode,
        compact_instructions=body.compact_instructions,
        confirmation_mode=body.confirmation_mode,
        confirmation_approver_scope=body.confirmation_approver_scope,
        require_confirmation_for_all=body.require_confirmation_for_all,
        approval_channel_id=body.approval_channel_id,
        suggest_followups=body.suggest_followups,
        is_active=body.is_active,
        status="draft",
    )
    db.add(agent)
    await record_resource(db, current_user, actions.AGENT_CREATE, "agent", agent)
    await db.flush()
    await agent_versions.record_version(db, agent, source=agent_versions.SOURCE_CREATE)
    await db.commit()
    result = await db.execute(select(Agent).where(Agent.id == agent.id))
    agent = result.scalar_one()
    return ApiResponse(data=_agent_to_response(agent, is_owner=True).model_dump())


@router.get("", response_model=PaginatedResponse)
async def list_agents(
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    agent_status: str | None = Query(None, alias="status"),
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse:
    user_org_ids = await get_user_org_ids(current_user.id, db)

    # Get subscribed agent IDs with org_id for source tagging
    sub_result = await db.execute(
        select(ResourceSubscription.resource_id, ResourceSubscription.org_id).where(
            ResourceSubscription.user_id == current_user.id,
            ResourceSubscription.resource_type == "agent",
        )
    )
    sub_rows = sub_result.all()
    subscribed_agent_ids = [r.resource_id for r in sub_rows]
    sub_org_map = {r.resource_id: r.org_id for r in sub_rows}

    base = select(Agent).where(
        Agent.is_builder == False,  # noqa: E712
        build_visibility_filter(Agent, current_user.id, user_org_ids, subscribed_ids=subscribed_agent_ids),
    )
    if agent_status is not None:
        base = base.where(Agent.status == agent_status)

    count_result = await db.execute(
        select(func.count()).select_from(base.subquery())
    )
    total = count_result.scalar_one()

    result = await db.execute(
        base.order_by(Agent.created_at.desc())
        .offset((page - 1) * size)
        .limit(size)
    )
    agents = result.scalars().all()

    subscribed_agent_ids_set = set(subscribed_agent_ids)
    items = []
    for a in agents:
        _is_owner = a.user_id == current_user.id
        resp = _agent_to_response(a, is_owner=_is_owner)
        if _is_owner:
            resp.source = "own"
        elif a.id in subscribed_agent_ids_set:
            sub_org_id = sub_org_map.get(a.id)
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


@router.get("/{agent_id}", response_model=ApiResponse)
async def get_agent(
    agent_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    agent = await _get_accessible_agent(agent_id, current_user.id, db)
    _is_owner = agent.user_id == current_user.id
    return ApiResponse(data=_agent_to_response(agent, is_owner=_is_owner).model_dump())


async def _apply_update(
    agent: Agent,
    update_data: dict[str, Any],
    current_user: User,
    db: AsyncSession,
    *,
    source: str = agent_versions.SOURCE_UPDATE,
    restored_from: int | None = None,
) -> bool:
    """Check and apply *update_data* to *agent*, record it, and keep a version.

    Returns whether the change sent a published agent back to review. The
    caller commits.
    """
    before = agent_state(agent)
    before_version = agent_versions.agent_snapshot(agent)

    # Checked when the endpoint settings change: the settings form sends the
    # whole model config with every save, and an agent whose stored endpoint
    # no longer passes must stay editable otherwise (it is refused at run time).
    if "model_config_json" in update_data and _model_routing(
        update_data["model_config_json"]
    ) != _model_routing(agent.model_config_json):
        await _validate_model_endpoint(update_data["model_config_json"])
        if agent.visibility != "personal" or agent.org_id:
            await _refuse_shared_custom_endpoint(db, update_data["model_config_json"])
    if "model_config_json" in update_data or "grounding_config" in update_data:
        _check_tuning(
            update_data.get("model_config_json", agent.model_config_json),
            update_data.get("grounding_config", agent.grounding_config),
            stored=agent,
        )
    if "model_config_json" in update_data and _model_choice(
        update_data["model_config_json"]
    ) != _model_choice(agent.model_config_json):
        update_data["model_config_json"] = await _refuse_limited_model(
            db, update_data["model_config_json"], current_user.id
        )
    # Checked when it changes: the settings form sends the whole model config
    # with every save, and a channel that was deleted since must not block
    # saving something else (it is skipped at send time).
    new_completion_channel = completion_channel_id(update_data.get("model_config_json"))
    if new_completion_channel == completion_channel_id(agent.model_config_json):
        new_completion_channel = None
    await _validate_binding_ownership(
        current_user.id, db,
        connector_ids=update_data.get("connector_ids"),
        kb_ids=update_data.get("kb_ids"),
        mcp_server_ids=update_data.get("mcp_server_ids"),
        approval_channel_id=update_data.get("approval_channel_id"),
        completion_channel_id=new_completion_channel,
        approval_channel_changed=(
            update_data.get("approval_channel_id") != agent.approval_channel_id
        ),
        agent_org_id=agent.org_id,
    )
    # Checked only for a list this update changes: the form sends both lists
    # with every save, and an agent bound to two same-named resources before
    # this check existed must stay editable otherwise.
    new_connector_ids = update_data.get("connector_ids")
    new_mcp_server_ids = update_data.get("mcp_server_ids")
    await _validate_distinct_tool_names(
        db,
        connector_ids=(
            new_connector_ids
            if _binding_changed(new_connector_ids, agent.connector_ids)
            else None
        ),
        mcp_server_ids=(
            new_mcp_server_ids
            if _binding_changed(new_mcp_server_ids, agent.mcp_server_ids)
            else None
        ),
    )
    for field, value in update_data.items():
        setattr(agent, field, value)

    content_changed = bool(update_data.keys() - {"is_active"})
    if content_changed:
        from fim_one.web.publish_review import check_edit_revert

        reverted = await check_edit_revert(agent, db)
        await agent_versions.record_version(
            db, agent, source=source, before=before_version, restored_from=restored_from
        )
    else:
        reverted = False

    await record_resource_change(
        db,
        current_user,
        actions.AGENT_UPDATE,
        "agent",
        agent,
        before,
        after=agent_state(agent),
        detail=f"restored version {restored_from}" if restored_from is not None else None,
    )
    return reverted


@router.put("/{agent_id}", response_model=ApiResponse)
async def update_agent(
    agent_id: str,
    body: AgentUpdate,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    agent = await _get_owned_agent(agent_id, current_user.id, db)
    reverted = await _apply_update(agent, body.model_dump(exclude_unset=True), current_user, db)
    await db.commit()
    result = await db.execute(select(Agent).where(Agent.id == agent.id))
    agent = result.scalar_one()
    data = _agent_to_response(agent, is_owner=True).model_dump()
    if reverted:
        data["publish_status_reverted"] = True
    return ApiResponse(data=data)


# ---------------------------------------------------------------------------
# Versions
# ---------------------------------------------------------------------------


def _version_summary(version: AgentVersion) -> AgentVersionSummary:
    return AgentVersionSummary(
        id=version.id,
        version_number=version.version_number,
        source=version.source,
        restored_from=version.restored_from,
        changed_fields=list(version.changed_fields or []),
        created_at=version.created_at.isoformat() if version.created_at else "",
    )


async def _get_version(db: AsyncSession, agent_id: str, version_id: str) -> AgentVersion:
    result = await db.execute(
        select(AgentVersion).where(
            AgentVersion.id == version_id, AgentVersion.agent_id == agent_id
        )
    )
    version = result.scalar_one_or_none()
    if version is None:
        raise AppError("agent_version_not_found", status_code=404)
    return version


@router.get("/{agent_id}/versions", response_model=ApiResponse)
async def list_agent_versions(
    agent_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """The kept versions of an agent of the caller's, newest first.

    ``current_version`` is the number of the version the agent's settings
    match now, or ``null`` when they were changed without one being kept
    (the next save keeps both).
    """
    agent = await _get_owned_agent(agent_id, current_user.id, db)
    result = await db.execute(
        select(AgentVersion)
        .where(AgentVersion.agent_id == agent.id)
        .order_by(AgentVersion.version_number.desc())
    )
    versions = list(result.scalars().all())
    now = agent_versions.agent_snapshot(agent)
    current = versions[0].version_number if versions and versions[0].snapshot == now else None
    return ApiResponse(
        data={
            "items": [_version_summary(v).model_dump() for v in versions],
            "current_version": current,
            "max_versions": agent_versions.MAX_VERSIONS,
        }
    )


@router.get("/{agent_id}/versions/{version_id}", response_model=ApiResponse)
async def get_agent_version(
    agent_id: str,
    version_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """One version's settings and, field by field, how they differ from the current ones."""
    agent = await _get_owned_agent(agent_id, current_user.id, db)
    version = await _get_version(db, agent.id, version_id)
    detail = AgentVersionDetail(
        **_version_summary(version).model_dump(),
        snapshot=version.snapshot,
        diff=[
            AgentVersionDiff(**entry)
            for entry in agent_versions.diff_against(version.snapshot, agent)
        ],
    )
    return ApiResponse(data=detail.model_dump())


@router.post("/{agent_id}/versions/{version_id}/restore", response_model=ApiResponse)
async def restore_agent_version(
    agent_id: str,
    version_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Put an agent's settings back to a version; the result is kept as a new version.

    Checked as a save is: a knowledge base, connector or channel that is
    gone or no longer the caller's refuses the restore. Publication and
    the on/off switch are left as they are; a published agent goes back to
    review as after any edit.
    """
    agent = await _get_owned_agent(agent_id, current_user.id, db)
    version = await _get_version(db, agent.id, version_id)
    values = agent_versions.restore_values(version.snapshot, agent)
    reverted = await _apply_update(
        agent,
        values,
        current_user,
        db,
        source=agent_versions.SOURCE_RESTORE,
        restored_from=version.version_number,
    )
    await db.commit()
    result = await db.execute(select(Agent).where(Agent.id == agent.id))
    agent = result.scalar_one()
    data = _agent_to_response(agent, is_owner=True).model_dump()
    data["restored_from"] = version.version_number
    if reverted:
        data["publish_status_reverted"] = True
    return ApiResponse(data=data)


@router.delete("/{agent_id}", response_model=ApiResponse)
async def delete_agent(
    agent_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    agent = await _get_owned_agent(agent_id, current_user.id, db)
    from fim_one.web.api.market import purge_resource_subscriptions

    await purge_resource_subscriptions(
        db, resource_type="agent", resource_id=agent_id
    )
    await record_resource(db, current_user, actions.AGENT_DELETE, "agent", agent)
    await db.delete(agent)
    await db.commit()
    return ApiResponse(data={"deleted": agent_id})


async def _publish_to_org(
    agent: Agent,
    org_id: str,
    current_user: User,
    db: AsyncSession,
    *,
    unit_ids: list[str] | None = None,
) -> list[str]:
    """Share *agent* with an organization (or the Market) as its owner.

    The caller has checked that the owner may publish there. *unit_ids*
    is the department scope (see ``org_structure.publish_scope``). Returns
    the warnings about private resources the agent uses. The caller commits.
    """
    agent.visibility = "org"
    agent.org_id = org_id
    from fim_one.web.api.org_structure import publish_scope
    from fim_one.web.publish_review import apply_publish_status

    await apply_publish_status(
        agent, org_id, db, resource_type="agent", publisher_id=current_user.id
    )
    await publish_scope(
        db, current_user, org_id=org_id, resource_type="agent",
        resource=agent, unit_ids=unit_ids,
    )
    agent.published_at = datetime.now(UTC)
    agent.status = "published"

    from fim_one.web.api.reviews import log_review_event

    await log_review_event(
        db=db,
        org_id=org_id,
        resource_type="agent",
        resource_id=agent.id,
        resource_name=agent.name,
        action="submitted",
        actor=current_user,
    )

    # Check referenced resources and warn about private dependencies
    warnings: list[str] = []
    if agent.kb_ids:
        for kb_id in agent.kb_ids:
            result = await db.execute(
                select(KnowledgeBase).where(KnowledgeBase.id == kb_id)
            )
            kb = result.scalar_one_or_none()
            if kb and getattr(kb, "visibility", "personal") == "personal":
                warnings.append(
                    f"KB '{kb.name}' is private — will be accessed via owner delegation"
                )

    if agent.connector_ids:
        for cid in agent.connector_ids:
            result = await db.execute(
                select(Connector).where(Connector.id == cid)
            )
            conn = result.scalar_one_or_none()
            if conn and getattr(conn, "visibility", "personal") == "personal":
                warnings.append(
                    f"Connector '{conn.name}' is private — will be accessed via owner delegation"
                )
    return warnings


@router.post("/{agent_id}/publish", response_model=ApiResponse)
async def publish_agent(
    agent_id: str,
    body: PublishRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Publish agent to personal, org, or global scope."""
    agent = await _get_owned_agent(agent_id, current_user.id, db)
    await _refuse_shared_custom_endpoint(db, agent.model_config_json)

    if body.scope != "org":
        raise AppError("invalid_scope", status_code=400)
    if not body.org_id:
        raise AppError("org_id_required", status_code=400)
    from fim_one.core import org_permissions as perms
    from fim_one.web.auth import require_org_permission

    if not is_market_org(body.org_id):
        await require_org_permission(body.org_id, current_user, db, perms.RESOURCES_PUBLISH)
    warnings = await _publish_to_org(
        agent, body.org_id, current_user, db, unit_ids=body.unit_ids
    )

    await db.commit()
    await db.refresh(agent)

    data = _agent_to_response(agent, is_owner=True).model_dump()
    data["warnings"] = warnings
    return ApiResponse(data=data)


@router.post("/{agent_id}/resubmit", response_model=ApiResponse)
async def resubmit_agent(
    agent_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Resubmit a rejected agent for review."""
    agent = await _get_owned_agent(agent_id, current_user.id, db)
    if agent.publish_status != "rejected":
        raise AppError("not_rejected", status_code=400)
    from fim_one.web.publish_review import require_may_resubmit

    await require_may_resubmit(agent, current_user, db)
    await _refuse_shared_custom_endpoint(db, agent.model_config_json)
    agent.publish_status = "pending_review"
    agent.reviewed_by = None
    agent.reviewed_at = None
    agent.review_note = None

    if agent.org_id:
        from fim_one.web.api.reviews import log_review_event
        from fim_one.web.review_webhook import announce_after_commit

        announce_after_commit(db, agent, "agent")
        await log_review_event(
            db=db,
            org_id=agent.org_id,
            resource_type="agent",
            resource_id=agent.id,
            resource_name=agent.name,
            action="resubmitted",
            actor=current_user,
        )

    await db.commit()
    await db.refresh(agent)
    return ApiResponse(data=_agent_to_response(agent, is_owner=True).model_dump())


@router.post("/{agent_id}/unpublish", response_model=ApiResponse)
async def unpublish_agent(
    agent_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Revert agent to personal visibility."""
    result = await db.execute(select(Agent).where(Agent.id == agent_id))
    agent = result.scalar_one_or_none()
    if agent is None:
        raise AppError("agent_not_found", status_code=404)

    is_owner = agent.user_id == current_user.id
    is_admin = current_user.is_admin
    is_org_admin = False

    if agent.visibility == "org" and agent.org_id and not is_owner:
        from fim_one.core import org_permissions as perms
        from fim_one.web.auth import user_has_org_permission

        is_org_admin = await user_has_org_permission(
            agent.org_id, current_user, db, perms.RESOURCES_UNPUBLISH
        )

    if not (is_owner or is_admin or is_org_admin):
        raise AppError("unpublish_denied", status_code=403)

    # Log BEFORE clearing org_id so we capture which org it was unpublished from
    await record_unpublish_by_other(
        db, current_user, actions.AGENT_UNPUBLISH_BY_ADMIN, "agent", agent
    )
    if agent.org_id:
        from fim_one.web.api.reviews import log_review_event
        await log_review_event(
            db=db,
            org_id=agent.org_id,
            resource_type="agent",
            resource_id=agent.id,
            resource_name=agent.name,
            action="unpublished",
            actor=current_user,
        )

    from fim_one.web.api.org_structure import clear_scope

    await clear_scope(db, "agent", agent.id)
    agent.visibility = "personal"
    agent.org_id = None
    agent.published_at = None
    agent.publish_status = None
    agent.status = "draft"

    await db.commit()
    await db.refresh(agent)
    return ApiResponse(data=_agent_to_response(agent, is_owner=agent.user_id == current_user.id).model_dump())


# ---------------------------------------------------------------------------
# Fork (clone)
# ---------------------------------------------------------------------------


async def _drop_foreign_channels(db: AsyncSession, agent: Agent, org_id: str) -> None:
    """Clear the approval and completion channels of *agent* that are not *org_id*'s."""
    from fim_one.db.models.channel import Channel

    ids = [
        cid
        for cid in (agent.approval_channel_id, completion_channel_id(agent.model_config_json))
        if cid
    ]
    if not ids:
        return
    rows = await db.execute(select(Channel.id).where(Channel.id.in_(ids), Channel.org_id == org_id))
    own = set(rows.scalars().all())
    if agent.approval_channel_id and agent.approval_channel_id not in own:
        agent.approval_channel_id = None
    on_complete_id = completion_channel_id(agent.model_config_json)
    if on_complete_id and on_complete_id not in own:
        cfg = copy.deepcopy(agent.model_config_json)
        cfg["notifications"]["on_complete"]["channel_id"] = None
        cfg["notifications"]["on_complete"]["enabled"] = False
        agent.model_config_json = cfg


def _copy_of(source: Agent, owner_id: str, name: str) -> Agent:
    """A new, personal, unpublished agent of *owner_id*'s with *source*'s settings."""
    return Agent(
        user_id=owner_id,
        name=name[:200],
        description=source.description,
        icon=source.icon,
        instructions=source.instructions,
        execution_mode=source.execution_mode,
        model_config_json=copy.deepcopy(source.model_config_json),
        tool_categories=copy.deepcopy(source.tool_categories),
        suggested_prompts=copy.deepcopy(source.suggested_prompts),
        connector_ids=copy.deepcopy(source.connector_ids),
        kb_ids=copy.deepcopy(source.kb_ids),
        mcp_server_ids=copy.deepcopy(source.mcp_server_ids),
        skill_ids=copy.deepcopy(source.skill_ids),
        compact_instructions=source.compact_instructions,
        grounding_config=copy.deepcopy(source.grounding_config),
        sandbox_config=copy.deepcopy(source.sandbox_config),
        confirmation_mode=source.confirmation_mode or "auto",
        confirmation_approver_scope=source.confirmation_approver_scope or "initiator",
        require_confirmation_for_all=bool(source.require_confirmation_for_all),
        approval_channel_id=source.approval_channel_id,
        suggest_followups=bool(source.suggest_followups),
        is_active=True,
        is_builder=False,
        forked_from=source.id,
        visibility="personal",
        org_id=None,
        publish_status=None,
        status="draft",
    )


@router.post("/{agent_id}/fork", response_model=ApiResponse)
async def fork_agent(
    agent_id: str,
    body: AgentForkRequest | None = None,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Clone an existing agent for the current user.

    Copies all configuration fields but NOT org_id, publish_status, or
    is_builder.  The forked agent is set to personal/active ownership.
    Only the owner of the source agent can fork it.
    """
    source = await _get_accessible_agent(agent_id, current_user.id, db)
    if source.user_id != current_user.id:
        raise AppError("fork_denied", status_code=403, detail="Only the owner can fork this resource")

    fork_name = body.name if body and body.name else f"{source.name} (Copy)"
    forked = _copy_of(source, current_user.id, fork_name)
    db.add(forked)
    await record_resource(
        db, current_user, actions.AGENT_CREATE, "agent", forked, detail=f"fork of {source.id}"
    )
    await db.flush()
    await agent_versions.record_version(db, forked, source=agent_versions.SOURCE_COPY)
    await db.commit()

    result = await db.execute(
        select(Agent).where(Agent.id == forked.id)
    )
    forked = result.scalar_one()
    return ApiResponse(data=_agent_to_response(forked, is_owner=True).model_dump())


@router.post("/{agent_id}/copy-to-org", response_model=ApiResponse)
async def copy_agent_to_org(
    agent_id: str,
    body: AgentCopyToOrgRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Copy an agent of the caller's and publish the copy to an organization.

    The caller must own the agent and hold ``resources.publish`` in the
    organization; the copy goes through the organization's review and takes
    the department scope *unit_ids* as a publish does. The original stays
    as it is, wherever it is published. The Market is not a target: publish
    there instead. The copy uses the same knowledge bases, connectors and
    MCP servers, which stay the caller's; approval and notification
    channels of another organization are not carried over.
    """
    source = await _get_owned_agent(agent_id, current_user.id, db)
    if is_market_org(body.org_id):
        raise AppError(
            "copy_target_is_market",
            status_code=400,
            detail="An agent is shared to the Market by publishing it, not by copying.",
        )
    from fim_one.core import org_permissions as perms
    from fim_one.web.auth import require_org_permission

    await require_org_permission(body.org_id, current_user, db, perms.RESOURCES_PUBLISH)
    if source.org_id == body.org_id:
        raise AppError(
            "copy_target_same_org",
            status_code=400,
            detail="The agent is already published to this organization.",
        )
    await _refuse_shared_custom_endpoint(db, source.model_config_json)
    copied_settings = await _refuse_limited_model(db, source.model_config_json, current_user.id)

    copied = _copy_of(source, current_user.id, body.name or source.name)
    copied.model_config_json = copied_settings
    await _drop_foreign_channels(db, copied, body.org_id)
    db.add(copied)
    await record_resource(
        db,
        current_user,
        actions.AGENT_CREATE,
        "agent",
        copied,
        detail=f"copy of {source.id} for organization {body.org_id}",
    )
    await db.flush()
    await agent_versions.record_version(db, copied, source=agent_versions.SOURCE_COPY)
    warnings = await _publish_to_org(
        copied, body.org_id, current_user, db, unit_ids=body.unit_ids
    )
    await db.commit()

    result = await db.execute(select(Agent).where(Agent.id == copied.id))
    copied = result.scalar_one()
    data = _agent_to_response(copied, is_owner=True).model_dump()
    data["warnings"] = warnings
    return ApiResponse(data=data)
