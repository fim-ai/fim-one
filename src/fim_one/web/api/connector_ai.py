"""AI-powered action generation and refinement for connectors."""

from __future__ import annotations

import json
import logging
from typing import Any, cast

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from fim_one.core.model.types import ChatMessage
from fim_one.core.utils import get_language_directive
from fim_one.core.audit import actions
from fim_one.db import get_session
from fim_one.web.audit_events import record_resource, record_resource_change, snapshot
from fim_one.web.auth import get_current_user
from fim_one.web.services.quota_enforcer import get_metered_user
from fim_one.core.model.structured import structured_llm_call
from fim_one.web.deps import get_effective_fast_llm
from fim_one.db.models.connector import Connector, ConnectorAction
from fim_one.db.models.user import User
from fim_one.web.schemas.common import ApiResponse
from fim_one.web.schemas.connector import (
    AIActionResult,
    AICreateConnectorRequest,
    AICreateConnectorResult,
    AIGenerateActionsRequest,
    AIRefineActionRequest,
    ActionResponse,
    ConnectorResponse,
    OpenAPIImportRequest,
)
from fim_one.core.audit.resources import (
    ACTION_AUDITED_FIELDS,
    CONNECTOR_AUDITED_FIELDS,
    connector_created_changes,
)
from fim_one.web.api.connectors import (
    _action_to_response,
    _connector_to_response,
    _get_owned_connector,
    _resolve_openapi_spec,
)
from fim_one.web.exceptions import AppError
from fim_one.core.tool.connector.openapi_parser import parse_openapi_spec

router = APIRouter(prefix="/api/connectors", tags=["connector-ai"])

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# LLM Helpers
# ---------------------------------------------------------------------------

_GENERATE_SYSTEM_PROMPT = """\
You are an API action designer. Given a connector description and a user instruction, \
generate a JSON array of API action definitions.

Each action object MUST have these fields:
- "name": string — unique action name (snake_case, e.g. "list_users")
- "description": string — what the action does
- "method": string — HTTP method (GET, POST, PUT, PATCH, DELETE)
- "path": string — relative API path (e.g. "/users/{user_id}")
- "parameters_schema": object|null — JSON Schema describing path/query parameters
- "requires_confirmation": boolean — true for destructive actions (DELETE, mutations)

Optional fields:
- "request_body_template": object|null — template for request body
- "response_extract": string|null — JMESPath expression to extract response data

Output ONLY a valid JSON object with an "actions" key. No markdown, no commentary:
{"actions": [<array of action objects>]}"""

_REFINE_SYSTEM_PROMPT = """\
You are an API connector and action editor. Given the current connector configuration, \
its existing actions, and a user instruction, output a JSON array of operations to apply.

Each operation object MUST have:
- "op": "create" | "update" | "delete" | "update_connector"

For "create" (create a new action):
- "data": object with action fields (name, description, method, path, parameters_schema, \
requires_confirmation, and optionally request_body_template, response_extract)

For "update" (update an existing action):
- "action_id": string — the ID of the action to update
- "data": object with fields to change (partial update)

For "delete" (delete an existing action):
- "action_id": string — the ID of the action to delete

For "update_connector" (update connector settings):
- "data": object with connector fields to change. Allowed fields: \
name, icon, description, base_url, auth_type, auth_config
- icon is a single emoji that represents this connector (e.g. "🐙", "📮", "🔍")
- auth_type must be one of: "none", "bearer", "api_key", "basic"
- auth_config is a JSON object whose shape depends on auth_type:
  - bearer: {"token": "..."}
  - api_key: {"key": "...", "header": "X-API-Key"} (header is optional, defaults to X-API-Key)
  - basic: {"username": "...", "password": "..."}
  - none: null or omit

Examples:
- User says "change the icon to 🚀" → [{"op": "update_connector", "data": {"icon": "🚀"}}]
- User says "rename to Weather API" → [{"op": "update_connector", "data": {"name": "Weather API"}}]
- User says "add a search endpoint" → [{"op": "create", "data": {"name": "search", ...}}]

SAFETY RULES (strict — the user's existing work must not be destroyed silently):
1. NEVER emit more than 2 "delete" operations in a single response UNLESS the user \
EXPLICITLY asked to wipe, reset, rebuild, start over, delete everything, or used \
phrases like "全部重建", "全部删除", "重新来过", "清空" etc. When in doubt, ask \
the user to confirm by refusing and returning an empty operations array with a \
short explanation — do NOT guess.
2. Prefer "update" over "delete+create" when the user's intent can be achieved \
by modifying an existing action (renaming, changing path/method, tweaking schema).
3. Even when bulk-delete is legitimately requested, list the specific actions to \
be removed — never delete actions that weren't mentioned by the user.
4. Only touch fields the user explicitly asked to change. For example, if the \
user says "rename X to Y", emit only {"op": "update", "action_id": "X-id", \
"data": {"name": "Y"}} — do NOT re-send the entire action payload (which would \
overwrite fields like requires_confirmation, response_jmespath, etc.).

IMPORTANT: To change connector-level properties (name, icon, description, base_url, auth), \
you MUST use "update_connector" — NOT "update" (which is for actions only).

Output ONLY a valid JSON object with an "operations" key. No markdown, no commentary:
{"operations": [<array of operation objects>]}"""

_CREATE_SYSTEM_PROMPT = """\
You are an API connector creation assistant. Analyze the user's instruction and determine the best approach:

1. If the user provides an OpenAPI/Swagger spec URL → output:
   {"mode": "openapi_import", "url": "<the URL>"}

2. Otherwise, generate the connector configuration from the description → output:
   {"mode": "generate", "connector": {"name": "...", "icon": "...", "description": "...", "base_url": "...", "auth_type": "none", "auth_config": null}, "actions": [<array of action objects>]}
   The connector "name" should be plain text without emoji (e.g. "GitHub", "Slack API", "Google Search").
   The connector "icon" is a single emoji that represents this connector (e.g. "🐙", "📮", "🔍").

For generated actions, each action object MUST have:
- "name": string (snake_case)
- "description": string
- "method": string (GET/POST/PUT/PATCH/DELETE)
- "path": string (relative path)
- "parameters_schema": object|null
- "requires_confirmation": boolean (true for destructive actions)

Optional action fields:
- "request_body_template": object|null
- "response_extract": string|null

auth_type must be one of: "none", "bearer", "api_key", "basic"
auth_config shape depends on auth_type:
  - bearer: {"token": "..."}
  - api_key: {"key": "...", "header": "X-API-Key"} (header is optional, defaults to X-API-Key)
  - basic: {"username": "...", "password": "..."}
  - none: null or omit

Choose the appropriate auth_type based on what the API typically uses. \
If the user mentions a token or API key, set the auth_type accordingly and leave \
placeholder values (e.g. "your-api-key-here") in auth_config for the user to fill in.

Output ONLY valid JSON. No markdown, no commentary."""

_CREATE_CONNECTOR_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "mode": {"type": "string", "enum": ["openapi_import", "generate"]},
        "url": {"type": "string"},
        "connector": {"type": "object"},
        "actions": {"type": "array"},
    },
    "required": ["mode"],
}

_GENERATE_ACTIONS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "actions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "method": {"type": "string"},
                    "path": {"type": "string"},
                    "parameters_schema": {"type": ["object", "null"]},
                    "request_body_template": {"type": ["object", "null"]},
                    "response_extract": {"type": ["string", "null"]},
                    "requires_confirmation": {"type": "boolean"},
                },
                "required": ["name", "method", "path"],
            },
        },
    },
    "required": ["actions"],
}

_REFINE_OPERATIONS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "operations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "op": {"type": "string", "enum": ["create", "update", "delete", "update_connector"]},
                    "action_id": {"type": "string"},
                    "data": {"type": "object"},
                },
                "required": ["op"],
            },
        },
    },
    "required": ["operations"],
}


def _build_connector_context(connector: Connector) -> str:
    """Build a context string describing the connector and its existing actions."""
    lines = [
        f"Connector: {connector.name}",
        f"Icon: {connector.icon or 'N/A'}",
        f"Description: {connector.description or 'N/A'}",
        f"Base URL: {connector.base_url}",
        f"Auth: {connector.auth_type}",
    ]
    if connector.auth_config:
        _sensitive = ("token", "key", "password", "secret")
        safe = {
            k: "***" if any(s in k.lower() for s in _sensitive) else v
            for k, v in connector.auth_config.items()
        }
        lines.append(f"Auth Config: {json.dumps(safe)}")
    if connector.actions:
        lines.append(f"\nExisting actions ({len(connector.actions)}):")
        for a in connector.actions:
            lines.append(
                f"  - [{a.id}] {a.name} ({a.method} {a.path}): "
                f"{a.description or 'no description'}"
            )
    else:
        lines.append("\nNo existing actions.")
    return "\n".join(lines)


def _build_messages(
    system: str,
    user: str,
    language_directive: str | None,
    history: list[dict[str, str]] | None = None,
) -> list[ChatMessage]:
    """Build messages list with optional conversation history."""
    if language_directive:
        system = (
            system
            + f"\n\n{language_directive} "
            "This applies to natural-language fields only. "
            "Keep JSON keys and technical fields in English."
        )
    msgs = [ChatMessage(role="system", content=system)]
    for turn in (history or []):
        msgs.append(ChatMessage(role=cast(Any, turn["role"]), content=turn["content"]))
    msgs.append(ChatMessage(role="user", content=user))
    return msgs


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.post("/ai/create", response_model=ApiResponse)
async def ai_create_connector(
    body: AICreateConnectorRequest,
    current_user: User = Depends(get_metered_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Create a new connector using AI from natural language or OpenAPI URL."""
    lang_directive = get_language_directive(current_user.preferred_language)
    llm = await get_effective_fast_llm(db)
    sc: Any = await structured_llm_call(
        llm,
        _build_messages(_CREATE_SYSTEM_PROMPT, body.instruction, lang_directive, history=body.history),
        schema=_CREATE_CONNECTOR_SCHEMA,
        function_name="create_connector",
        default_value=None,
    )
    if sc.value is None or not isinstance(sc.value, dict):
        raise AppError("llm_invalid_json", status_code=422, detail="LLM failed to return valid connector config")
    plan: dict[str, Any] = sc.value

    mode = plan.get("mode")

    if mode == "openapi_import":
        url = plan.get("url", "")
        if not url:
            raise AppError("openapi_url_missing", status_code=400)
        spec = await _resolve_openapi_spec(OpenAPIImportRequest(spec_url=url))
        info = spec.get("info", {})
        servers = spec.get("servers", [])
        base_url = servers[0]["url"] if servers else ""
        if not base_url:
            raise AppError("spec_no_server_url", status_code=422)

        connector = Connector(
            user_id=current_user.id,
            name=info.get("title", "Imported API")[:200],
            description=info.get("description"),
            type="api",
            base_url=base_url,
            auth_type="none",
            status="published",
        )
        db.add(connector)
        await db.flush()

        action_dicts = parse_openapi_spec(spec)
        for ad in action_dicts:
            action = ConnectorAction(
                connector_id=connector.id,
                name=ad["name"],
                description=ad.get("description"),
                method=ad.get("method", "GET"),
                path=ad.get("path", "/"),
                parameters_schema=ad.get("parameters_schema"),
                request_body_template=ad.get("request_body_template"),
                requires_confirmation=ad.get("requires_confirmation", False),
            )
            db.add(action)

        await record_resource(
            db,
            current_user,
            actions.CONNECTOR_CREATE,
            "connector",
            connector,
            changes=await connector_created_changes(db, connector),
            detail=f"from an OpenAPI document, by the AI builder; {len(action_dicts)} action(s)",
        )
        await db.commit()
        msg = f"Imported {len(action_dicts)} action(s) from OpenAPI spec."
        msg_key = "ai_connector_imported"
        msg_args: dict[str, int] = {"count": len(action_dicts)}

    elif mode == "generate":
        conn_data = plan.get("connector", {})
        conn_icon = conn_data.get("icon")
        if isinstance(conn_icon, str):
            conn_icon = conn_icon[:100]
        connector = Connector(
            user_id=current_user.id,
            name=str(conn_data.get("name", "New Connector"))[:200],
            icon=conn_icon,
            description=conn_data.get("description"),
            type="api",
            base_url=str(conn_data.get("base_url", "https://api.example.com")),
            auth_type=str(conn_data.get("auth_type", "none")),
            auth_config=conn_data.get("auth_config"),
            status="published",
        )
        db.add(connector)
        await db.flush()

        actions_data = plan.get("actions", [])
        created_count = 0
        for item in actions_data:
            try:
                action = ConnectorAction(
                    connector_id=connector.id,
                    name=str(item["name"]),
                    description=item.get("description"),
                    method=str(item.get("method", "GET")).upper(),
                    path=str(item["path"]),
                    parameters_schema=item.get("parameters_schema"),
                    request_body_template=item.get("request_body_template"),
                    response_extract=item.get("response_extract"),
                    requires_confirmation=bool(item.get("requires_confirmation", False)),
                )
                db.add(action)
                created_count += 1
            except Exception as exc:
                logger.warning("Failed to create action from AI output: %s", exc)

        await record_resource(
            db,
            current_user,
            actions.CONNECTOR_CREATE,
            "connector",
            connector,
            changes=await connector_created_changes(db, connector),
            detail=f"drafted by the AI builder; {created_count} action(s)",
        )
        await db.commit()
        msg = f"Created connector with {created_count} action(s)."
        msg_key = "ai_connector_created"
        msg_args = {"count": created_count}

    else:
        raise AppError(
            "llm_unexpected_format",
            status_code=422,
            detail=f"LLM returned unknown mode: {mode}",
        )

    # Reload with actions
    result = await db.execute(
        select(Connector)
        .options(selectinload(Connector.actions))
        .where(Connector.id == connector.id)
    )
    connector = result.scalar_one()

    return ApiResponse(
        data=AICreateConnectorResult(
            connector=_connector_to_response(connector, is_owner=True),
            message=msg,
            message_key=msg_key,
            message_args=msg_args,
        ).model_dump()
    )


@router.post("/{connector_id}/ai/generate-actions", response_model=ApiResponse)
async def ai_generate_actions(
    connector_id: str,
    body: AIGenerateActionsRequest,
    current_user: User = Depends(get_metered_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Generate new actions for a connector using AI."""
    connector = await _get_owned_connector(connector_id, current_user.id, db)
    lang_directive = get_language_directive(current_user.preferred_language)

    connector_ctx = _build_connector_context(connector)
    user_msg = f"{connector_ctx}\n\nUser instruction: {body.instruction}"
    if body.context:
        user_msg += f"\n\nAPI documentation context:\n{body.context}"

    llm = await get_effective_fast_llm(db)
    sc: Any = await structured_llm_call(
        llm,
        _build_messages(_GENERATE_SYSTEM_PROMPT, user_msg, lang_directive),
        schema=_GENERATE_ACTIONS_SCHEMA,
        function_name="generate_actions",
        parse_fn=lambda d: d.get("actions", []),
        default_value=[],
    )
    raw_actions: list[dict[str, Any]] = sc.value or []

    created: list[ActionResponse] = []
    failed: list[str] = []

    for i, item in enumerate(raw_actions):
        try:
            # Validate required fields
            name = str(item["name"])
            method = str(item.get("method", "GET")).upper()
            path = str(item["path"])

            action = ConnectorAction(
                connector_id=connector_id,
                name=name,
                description=item.get("description"),
                method=method,
                path=path,
                parameters_schema=item.get("parameters_schema"),
                request_body_template=item.get("request_body_template"),
                response_extract=item.get("response_extract"),
                requires_confirmation=bool(item.get("requires_confirmation", False)),
            )
            db.add(action)
            await db.flush()
            # Re-query to get server-generated defaults
            result = await db.execute(
                select(ConnectorAction).where(ConnectorAction.id == action.id)
            )
            action = result.scalar_one()
            created.append(_action_to_response(action))
        except Exception as exc:
            failed.append(f"Action #{i}: {exc}")
            logger.warning("Failed to create action #%d: %s", i, exc)

    if created:
        await record_resource(
            db,
            current_user,
            actions.CONNECTOR_ACTIONS_IMPORT,
            "connector",
            connector,
            detail=f"{len(created)} action(s) drafted by the AI builder",
        )
    await db.commit()

    parts = [f"Created {len(created)} action(s)."]
    if failed:
        parts.append(f"{len(failed)} action(s) failed validation.")

    action_result = AIActionResult(
        created=created,
        failed=failed,
        message=" ".join(parts),
        message_key="ai_actions_generated",
        message_args={"created": len(created), "failed": len(failed)},
    )
    return ApiResponse(data=action_result.model_dump())


@router.post("/{connector_id}/ai/refine-action", response_model=ApiResponse)
async def ai_refine_action(
    connector_id: str,
    body: AIRefineActionRequest,
    current_user: User = Depends(get_metered_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Refine connector actions using AI instructions."""
    connector = await _get_owned_connector(connector_id, current_user.id, db)
    connector_before = snapshot(connector, CONNECTOR_AUDITED_FIELDS)
    lang_directive = get_language_directive(current_user.preferred_language)

    connector_ctx = _build_connector_context(connector)
    user_msg = f"{connector_ctx}\n\nUser instruction: {body.instruction}"
    if body.action_id:
        # Find the target action for extra context
        target = next(
            (a for a in connector.actions if a.id == body.action_id), None
        )
        if target is None:
            raise AppError("action_not_found", status_code=404)
        user_msg += (
            f"\n\nTarget action: [{target.id}] {target.name} "
            f"({target.method} {target.path})"
        )

    llm = await get_effective_fast_llm(db)
    sc: Any = await structured_llm_call(
        llm,
        _build_messages(_REFINE_SYSTEM_PROMPT, user_msg, lang_directive, history=body.history),
        schema=_REFINE_OPERATIONS_SCHEMA,
        function_name="refine_operations",
        parse_fn=lambda d: d.get("operations", []),
        default_value=[],
    )
    operations: list[dict[str, Any]] = sc.value or []

    # ──────────────────────────────────────────────────────────────────────
    # Server-side safety rail for bulk deletes.
    # The prompt tells the LLM not to batch-delete, but models drift; this
    # is the hard stop. If the LLM emits more than 2 delete ops AND the
    # user's instruction doesn't contain an explicit destructive keyword,
    # strip the deletes and return a clear error instead of silently wiping
    # the user's actions.
    # ──────────────────────────────────────────────────────────────────────
    delete_ops = [o for o in operations if str(o.get("op", "")).lower() == "delete"]
    if len(delete_ops) > 2:
        instr_lower = body.instruction.lower()
        destructive_keywords = (
            "rebuild", "delete all", "remove all", "wipe", "reset", "start over",
            "clear all", "drop all",
            "全部重建", "全部删除", "全部清空", "重新构建", "重新来过", "清空所有",
            "全部移除", "推倒重来",
        )
        if not any(kw in instr_lower for kw in destructive_keywords):
            logger.warning(
                "Blocked LLM bulk-delete (%d ops) for connector=%s; instruction=%r",
                len(delete_ops), connector_id, body.instruction[:200],
            )
            raise AppError(
                "bulk_delete_requires_explicit_confirmation",
                status_code=409,
                detail=(
                    f"Safety check: the AI planned to delete {len(delete_ops)} actions "
                    "but your instruction did not explicitly ask for a full rebuild. "
                    "If this was intentional, retry with wording like "
                    "\"rebuild all actions\" or \"全部重建\"."
                ),
            )

    created: list[ActionResponse] = []
    updated: list[ActionResponse] = []
    deleted: list[str] = []
    failed: list[str] = []
    connector_changed = False
    auth_config_replaced = False

    for i, op_item in enumerate(operations):
        try:
            op = str(op_item.get("op", "")).lower()

            if op == "create":
                data = op_item["data"]
                action = ConnectorAction(
                    connector_id=connector_id,
                    name=str(data["name"]),
                    description=data.get("description"),
                    method=str(data.get("method", "GET")).upper(),
                    path=str(data["path"]),
                    parameters_schema=data.get("parameters_schema"),
                    request_body_template=data.get("request_body_template"),
                    response_extract=data.get("response_extract"),
                    requires_confirmation=bool(data.get("requires_confirmation", False)),
                )
                db.add(action)
                await db.flush()
                # Re-query to get server-generated defaults
                result = await db.execute(
                    select(ConnectorAction).where(ConnectorAction.id == action.id)
                )
                action = result.scalar_one()
                created.append(_action_to_response(action))

            elif op == "update":
                action_id = str(op_item["action_id"])
                update_result = await db.execute(
                    select(ConnectorAction).where(
                        ConnectorAction.id == action_id,
                        ConnectorAction.connector_id == connector_id,
                    )
                )
                update_action = update_result.scalar_one_or_none()
                if update_action is None:
                    failed.append(f"Op #{i}: action {action_id} not found for update")
                    continue

                data = op_item.get("data", {})
                updatable = {
                    "name", "description", "method", "path",
                    "parameters_schema", "request_body_template",
                    "response_extract", "requires_confirmation",
                }
                action_before = snapshot(update_action, ACTION_AUDITED_FIELDS)
                for field, value in data.items():
                    if field in updatable:
                        if field == "method":
                            value = str(value).upper()
                        setattr(update_action, field, value)
                # What an action calls and whether a human is asked first,
                # before and after, as a manual edit of the action records it.
                await record_resource_change(
                    db,
                    current_user,
                    actions.CONNECTOR_ACTION_UPDATE,
                    "connector_action",
                    update_action,
                    action_before,
                    org_id=connector.org_id,
                    detail=f"connector={connector_id}; by the AI builder",
                )

                await db.flush()
                # Re-query to get updated values
                upd_result = await db.execute(
                    select(ConnectorAction).where(ConnectorAction.id == update_action.id)
                )
                refreshed_action = upd_result.scalar_one()
                updated.append(_action_to_response(refreshed_action))

            elif op == "delete":
                action_id = str(op_item["action_id"])
                del_result = await db.execute(
                    select(ConnectorAction).where(
                        ConnectorAction.id == action_id,
                        ConnectorAction.connector_id == connector_id,
                    )
                )
                del_action = del_result.scalar_one_or_none()
                if del_action is None:
                    failed.append(f"Op #{i}: action {action_id} not found for delete")
                    continue
                await db.delete(del_action)
                deleted.append(action_id)

            elif op == "update_connector":
                from fim_one.core.oauth2.store import forget_if_retargeted, oauth_target

                data = op_item.get("data", {})
                connector_updatable = {
                    "name", "icon", "description", "base_url",
                    "auth_type", "auth_config",
                }
                target_before = oauth_target("connector", connector)
                for field, value in data.items():
                    if field in connector_updatable:
                        setattr(connector, field, value)
                        if field == "auth_config":
                            auth_config_replaced = True
                if (connector.auth_type or "none") != "oauth2":
                    connector.oauth_config = None
                # Users' OAuth tokens are not sent to another address or client.
                await forget_if_retargeted(db, "connector", connector, target_before)
                await db.flush()
                connector_changed = True

            else:
                failed.append(f"Op #{i}: unknown operation '{op}'")
        except Exception as exc:
            failed.append(f"Op #{i}: {exc}")
            logger.warning("Failed to execute operation #%d: %s", i, exc)

    # What the AI builder did to the connector's actions, as one record, and
    # what it changed of the connector itself (address, sign-in) as another.
    if created or updated or deleted:
        await record_resource(
            db,
            current_user,
            actions.CONNECTOR_ACTIONS_IMPORT,
            "connector",
            connector,
            detail=(
                f"by the AI builder: {len(created)} created, {len(updated)} updated, "
                f"{len(deleted)} deleted"
            ),
        )
    await record_resource_change(
        db,
        current_user,
        actions.CONNECTOR_UPDATE,
        "connector",
        connector,
        connector_before,
        also_changed=["auth_config"] if auth_config_replaced else (),
        detail="by the AI builder",
    )
    await db.commit()

    # Build connector_updated response if connector settings were changed
    connector_updated_resp = None
    if connector_changed:
        refreshed_conn_result = await db.execute(
            select(Connector)
            .options(selectinload(Connector.actions))
            .where(Connector.id == connector.id)
        )
        refreshed_conn = refreshed_conn_result.scalar_one()
        connector_updated_resp = _connector_to_response(refreshed_conn, is_owner=True)

    parts: list[str] = []
    if connector_changed:
        parts.append("Updated connector settings.")
    if created:
        parts.append(f"Created {len(created)} action(s).")
    if updated:
        parts.append(f"Updated {len(updated)} action(s).")
    if deleted:
        parts.append(f"Deleted {len(deleted)} action(s).")
    if failed:
        parts.append(f"{len(failed)} operation(s) failed.")
    if not parts:
        parts.append("No operations were performed.")

    ai_result = AIActionResult(
        created=created,
        updated=updated,
        deleted=deleted,
        failed=failed,
        connector_updated=connector_updated_resp,
        message=" ".join(parts),
        message_key="ai_connector_refined",
        message_args={
            "created": len(created),
            "updated": len(updated),
            "deleted": len(deleted),
            "failed": len(failed),
            "connector_changed": connector_changed,
        },
    )
    return ApiResponse(data=ai_result.model_dump())
