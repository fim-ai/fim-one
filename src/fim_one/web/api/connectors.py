"""Connector management API."""

from __future__ import annotations

import asyncio
import json
import logging
import math
from typing import Any

import httpx
import yaml  # type: ignore[import-untyped]
from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from fim_one.core.oauth2 import OAuthClientConfig
from fim_one.core.oauth2.config import public_view as oauth_public_view
from fim_one.core.security import fetch_capped, get_safe_async_client, validate_url
from fim_one.core.tool.connector.circuit_breaker import get_circuit_breaker_registry
from fim_one.core.tool.connector.openapi_parser import (
    OPENAPI_SPEC_MAX_BYTES,
    parse_openapi_spec,
)
from fim_one.core.tool.connector.semantic_tags import get_all_semantic_tags
from fim_one.web.exceptions import AppError
from fim_one.core.assembly.credentials import saved_connector_credential
from fim_one.core.audit import actions
from fim_one.core.audit.resources import (
    ACTION_AUDITED_FIELDS,
    CONNECTOR_AUDITED_FIELDS,
    action_deleted_detail,
    connector_created_changes,
)
from fim_one.db import get_session
from fim_one.web.audit_events import (
    record_resource,
    record_resource_change,
    record_unpublish_by_other,
    snapshot,
)
from fim_one.web.auth import get_current_user, get_user_org_ids
from fim_one.web.platform import MARKET_ORG_ID, is_market_org
from fim_one.db.models.connector import Connector, ConnectorAction
from fim_one.db.models.connector_credential import ConnectorCredential
from fim_one.db.models.resource_subscription import ResourceSubscription
from fim_one.db.models.user import User
from fim_one.web.schemas.common import ApiResponse, PaginatedResponse, PublishRequest
from fim_one.web.schemas.connector import (
    ActionCreate,
    ActionExportData,
    ActionResponse,
    ActionUpdate,
    ConnectorBatchExportRequest,
    ConnectorBatchImportRequest,
    ConnectorCreate,
    ConnectorExportData,
    ConnectorExportMeta,
    ConnectorForkRequest,
    ConnectorFromConfigRequest,
    ConnectorImportRequest,
    ConnectorImportResult,
    ConnectorResponse,
    ConnectorUpdate,
    CredentialUpsertRequest,
    MyCredentialStatus,
    OpenAPIImportRequest,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/connectors", tags=["connectors"])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _action_to_response(action: ConnectorAction) -> ActionResponse:
    return ActionResponse(
        id=action.id,
        connector_id=action.connector_id,
        name=action.name,
        description=action.description,
        method=action.method,
        path=action.path,
        parameters_schema=action.parameters_schema,
        request_body_template=action.request_body_template,
        response_extract=action.response_extract,
        requires_confirmation=action.requires_confirmation,
        created_at=action.created_at.isoformat() if action.created_at else "",
        updated_at=action.updated_at.isoformat() if action.updated_at else None,
    )


async def _validate_db_target(config: dict[str, Any], *, check_network: bool = True) -> None:
    """Refuse a database connector config that may not be dialed.

    Shape (host syntax, control characters) is always checked; with
    *check_network* the host is also resolved and held to the address rules
    of :mod:`fim_one.core.security.db_target`.  The drivers repeat the
    network check on every connection; this is the early, readable refusal.
    """
    import asyncio

    from fim_one.core.security.db_target import (
        DatabaseTargetError,
        authorize_database_target,
        check_db_config_fields,
    )

    try:
        check_db_config_fields(config)
        if check_network:
            await asyncio.to_thread(authorize_database_target, config)
    except DatabaseTargetError as exc:
        raise AppError(
            "db_target_not_allowed",
            status_code=400,
            detail=str(exc),
            detail_args={"reason": str(exc)},
        ) from exc


def _mask_db_config(db_config: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return a copy of db_config with sensitive fields masked."""
    if not db_config:
        return db_config
    masked = dict(db_config)
    if "encrypted_password" in masked:
        masked.pop("encrypted_password")
        masked["password"] = "***"
    if "password" in masked and masked["password"] and masked["password"] != "***":
        masked["password"] = "***"
    return masked


_AUTH_SENSITIVE_FIELDS: dict[str, list[str]] = {
    "bearer": ["default_token"],
    "api_key": ["default_api_key"],
    "basic": ["default_username", "default_password"],
}


def _split_auth_config(
    auth_type: str, auth_config: dict[str, Any] | None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Split auth_config into (clean_config, cred_blob).

    clean_config: non-sensitive fields only (token_prefix, header_name, etc.)
    cred_blob: sensitive fields (default_token, default_api_key, etc.)
    """
    if not auth_config:
        return {}, {}
    sensitive = _AUTH_SENSITIVE_FIELDS.get(auth_type, [])
    clean = {k: v for k, v in auth_config.items() if k not in sensitive}
    cred_blob = {k: v for k, v in auth_config.items() if k in sensitive and v}
    return clean, cred_blob


def _strip_sensitive_auth_config(
    auth_type: str, auth_config: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Return auth_config with sensitive credential fields removed (for API responses)."""
    if not auth_config:
        return auth_config
    sensitive = _AUTH_SENSITIVE_FIELDS.get(auth_type, [])
    return {k: v for k, v in auth_config.items() if k not in sensitive}


def _oauth_config_from_input(
    value: dict[str, Any] | None, previous: Any = None
) -> dict[str, Any]:
    """The ``oauth_config`` to store from what the owner submitted; 400 when a field is bad."""
    before = OAuthClientConfig.from_stored(previous) if previous else None
    try:
        return OAuthClientConfig.from_owner_input(value, previous=before).to_stored()
    except ValueError as exc:
        raise AppError(
            "oauth_config_invalid",
            status_code=400,
            detail=str(exc),
            detail_args={"reason": str(exc)},
        ) from exc


def _portable_oauth_config(value: Any) -> dict[str, Any] | None:
    """What of an OAuth client travels in an export or an import: no secret, no registration."""
    if not value:
        return None
    cfg = OAuthClientConfig.from_stored(value)
    return cfg.with_updates(client_secret=None, registered=False).to_stored() or None


async def _upsert_default_credential(
    connector_id: str, cred_blob: dict[str, Any], db: AsyncSession
) -> None:
    """Create or update the connector-owner's default credential row (user_id=NULL)."""
    from fim_one.core.security.encryption import encrypt_credential

    encrypted = encrypt_credential(cred_blob)
    existing = await db.execute(
        select(ConnectorCredential).where(
            ConnectorCredential.connector_id == connector_id,
            ConnectorCredential.user_id.is_(None),
        )
    )
    row = existing.scalar_one_or_none()
    if row:
        row.credentials_blob = encrypted
    else:
        row = ConnectorCredential(
            connector_id=connector_id,
            user_id=None,
            credentials_blob=encrypted,
        )
        db.add(row)


async def _has_default_credential(connector_id: str, db: AsyncSession) -> bool:
    """Check whether a default (owner) credential row exists for this connector."""
    result = await db.execute(
        select(ConnectorCredential.id).where(
            ConnectorCredential.connector_id == connector_id,
            ConnectorCredential.user_id.is_(None),
        )
    )
    return result.scalar_one_or_none() is not None


def _connector_to_response(
    connector: Connector,
    has_default_credentials: bool = False,
    *,
    is_owner: bool,
) -> ConnectorResponse:
    # Non-owners: strip internal content (actions, auth_config, base_url, db_config)
    if is_owner:
        actions = [_action_to_response(a) for a in (connector.actions or [])]
        auth_config = _strip_sensitive_auth_config(connector.auth_type, connector.auth_config)
        base_url = connector.base_url
        db_config = _mask_db_config(connector.db_config)
        oauth_config = oauth_public_view(connector.oauth_config)
    else:
        actions = []
        auth_config = None
        base_url = None
        db_config = None
        oauth_config = None
    return ConnectorResponse(
        id=connector.id,
        user_id=connector.user_id,
        name=connector.name,
        description=connector.description,
        icon=connector.icon,
        type=connector.type,
        base_url=base_url,
        auth_type=connector.auth_type,
        auth_config=auth_config,
        db_config=db_config,
        oauth_config=oauth_config,
        is_official=connector.is_official,
        forked_from=connector.forked_from,
        version=connector.version,
        is_active=getattr(connector, "is_active", True),
        visibility=getattr(connector, "visibility", "personal"),
        org_id=getattr(connector, "org_id", None),
        allow_fallback=getattr(connector, "allow_fallback", True),
        has_default_credentials=has_default_credentials,
        publish_status=getattr(connector, "publish_status", None),
        reviewed_by=getattr(connector, "reviewed_by", None),
        reviewed_at=(
            rev_at.isoformat()
            if (rev_at := getattr(connector, "reviewed_at", None))
            else None
        ),
        review_note=getattr(connector, "review_note", None),
        actions=actions,
        created_at=connector.created_at.isoformat() if connector.created_at else "",
        updated_at=connector.updated_at.isoformat() if connector.updated_at else None,
    )


async def _get_owned_connector(
    connector_id: str, user_id: str, db: AsyncSession,
) -> Connector:
    result = await db.execute(
        select(Connector)
        .options(selectinload(Connector.actions))
        .where(Connector.id == connector_id, Connector.user_id == user_id)
    )
    connector = result.scalar_one_or_none()
    if connector is None:
        raise AppError("connector_not_found", status_code=404)
    return connector


async def _get_visible_connector(
    connector_id: str, user_id: str, db: AsyncSession
) -> Connector:
    """Fetch a connector visible to the given user (own + subscribed)."""
    from fim_one.web.visibility import resolve_visibility

    # Subscriptions are the only way a non-owner sees a shared connector, so
    # the filter must include them — without it a subscriber 404s on their
    # own credential endpoints.
    vis_filter, _, _ = await resolve_visibility(Connector, user_id, "connector", db)
    result = await db.execute(
        select(Connector)
        .options(selectinload(Connector.actions))
        .where(Connector.id == connector_id, vis_filter)
    )
    connector = result.scalar_one_or_none()
    if connector is None:
        raise AppError("connector_not_found", status_code=404)
    return connector


# ---------------------------------------------------------------------------
# Connector CRUD
# ---------------------------------------------------------------------------


@router.post("", response_model=ApiResponse)
async def create_connector(
    body: ConnectorCreate,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    # Handle database connector — encrypt password in db_config
    db_config = None
    if body.type == "database":
        if not body.db_config:
            raise AppError(
                "db_config_required",
                status_code=400,
                detail="db_config is required for database connectors",
            )
        from fim_one.core.security.encryption import encrypt_db_config

        await _validate_db_target(body.db_config)
        db_config = encrypt_db_config(body.db_config)
    elif not body.base_url:
        raise AppError(
            "base_url_required",
            status_code=400,
            detail="base_url is required for API connectors",
        )

    # Split sensitive fields out of auth_config before storing
    clean_auth_config, cred_blob = _split_auth_config(body.auth_type, body.auth_config)

    connector = Connector(
        user_id=current_user.id,
        name=body.name,
        description=body.description,
        icon=body.icon,
        type=body.type,
        base_url=body.base_url,
        auth_type=body.auth_type,
        auth_config=clean_auth_config or None,
        db_config=db_config,
        oauth_config=(
            _oauth_config_from_input(body.oauth_config) if body.auth_type == "oauth2" else None
        ),
        allow_fallback=body.allow_fallback,
        is_active=body.is_active,
        status="published",
    )
    db.add(connector)
    await db.flush()  # get connector.id

    if cred_blob:
        await _upsert_default_credential(connector.id, cred_blob, db)

    await record_resource(
        db,
        current_user,
        actions.CONNECTOR_CREATE,
        "connector",
        connector,
        changes=await connector_created_changes(db, connector),
    )
    await db.commit()

    # Reload with actions relationship for response serialization
    result = await db.execute(
        select(Connector)
        .options(selectinload(Connector.actions))
        .where(Connector.id == connector.id)
    )
    connector = result.scalar_one()
    has_creds = await _has_default_credential(connector.id, db)
    return ApiResponse(data=_connector_to_response(connector, has_default_credentials=has_creds, is_owner=True).model_dump())


@router.get("", response_model=PaginatedResponse)
async def list_connectors(
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=100),
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse:
    from fim_one.web.visibility import build_visibility_filter
    user_org_ids = await get_user_org_ids(current_user.id, db)

    # Get subscribed connector IDs with org_id for source tagging
    sub_result = await db.execute(
        select(ResourceSubscription.resource_id, ResourceSubscription.org_id).where(
            ResourceSubscription.user_id == current_user.id,
            ResourceSubscription.resource_type == "connector",
        )
    )
    sub_rows = sub_result.all()
    subscribed_connector_ids = [r.resource_id for r in sub_rows]
    sub_org_map = {r.resource_id: r.org_id for r in sub_rows}

    base = select(Connector).where(
        build_visibility_filter(Connector, current_user.id, user_org_ids, subscribed_ids=subscribed_connector_ids)
    )

    count_result = await db.execute(
        select(func.count()).select_from(base.subquery())
    )
    total = count_result.scalar_one()

    result = await db.execute(
        base.options(selectinload(Connector.actions))
        .order_by(Connector.created_at.desc())
        .offset((page - 1) * size)
        .limit(size)
    )
    connectors = result.scalars().all()

    subscribed_connector_ids_set = set(subscribed_connector_ids)
    items = []
    for c in connectors:
        _is_owner = c.user_id == current_user.id
        resp = _connector_to_response(c, is_owner=_is_owner)
        if _is_owner:
            resp.source = "own"
        elif c.id in subscribed_connector_ids_set:
            sub_org_id = sub_org_map.get(c.id)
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


# ---------------------------------------------------------------------------
# Semantic Tags
# ---------------------------------------------------------------------------


@router.get("/semantic-tags", response_model=ApiResponse)
async def list_semantic_tags(
    current_user: User = Depends(get_current_user),  # noqa: B008
) -> ApiResponse:
    """Return the list of available semantic tags with descriptions."""
    return ApiResponse(data=get_all_semantic_tags())


# Static GET paths must be registered before ``/{connector_id}``, which
# would otherwise capture them as a connector id and 404.


@router.get("/config-template", response_model=ApiResponse)
async def get_connector_config_template(
    format: str = Query("yaml", pattern=r"^(yaml|json)$"),
    current_user: User = Depends(get_current_user),  # noqa: B008
) -> ApiResponse:
    """Return a starter connector config template in YAML or JSON format."""
    from fim_one.core.tool.connector.config_loader import (
        get_config_template as _get_template,
    )

    template = _get_template(format=format)
    return ApiResponse(data={"template": template, "format": format})


@router.get("/circuit-breaker-status", response_model=ApiResponse)
async def get_circuit_breaker_status(
    current_user: User = Depends(get_current_user),  # noqa: B008
) -> ApiResponse:
    """Return the state of all per-connector circuit breakers.

    Useful for monitoring which external services are experiencing
    failures and when recovery probes are scheduled.
    """
    registry = await get_circuit_breaker_registry()
    return ApiResponse(data={"breakers": registry.get_status()})


@router.get("/{connector_id}", response_model=ApiResponse)
async def get_connector(
    connector_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    connector = await _get_visible_connector(connector_id, current_user.id, db)
    has_creds = await _has_default_credential(connector_id, db)
    _is_owner = connector.user_id == current_user.id
    return ApiResponse(data=_connector_to_response(connector, has_default_credentials=has_creds, is_owner=_is_owner).model_dump())


@router.put("/{connector_id}", response_model=ApiResponse)
async def update_connector(
    connector_id: str,
    body: ConnectorUpdate,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    connector = await _get_owned_connector(connector_id, current_user.id, db)
    before = snapshot(connector, CONNECTOR_AUDITED_FIELDS)
    db_config_before = dict(connector.db_config or {})
    # Secrets replaced by this update; recorded as changed, never by value.
    secrets_replaced: list[str] = []

    update_data = body.model_dump(exclude_unset=True)

    # Re-encrypt password if db_config is being updated
    if "db_config" in update_data and update_data["db_config"]:
        from fim_one.core.security.encryption import (
            encrypt_db_config,
            same_connection_target,
        )

        new_config = dict(update_data["db_config"])
        # The address rules are applied when the target changes: the form
        # sends the whole config with every save, and a connector whose
        # stored host no longer passes must stay editable otherwise (the
        # driver refuses it when it connects).
        _stored = connector.db_config or {}
        await _validate_db_target(
            new_config,
            check_network=(
                str(new_config.get("host", "")).strip().lower()
                != str(_stored.get("host", "")).strip().lower()
                or str(new_config.get("port", "")) != str(_stored.get("port", ""))
            ),
        )
        # A missing/empty password or the masked sentinel "***" means "keep
        # the stored password". It is only kept when the target and TLS
        # settings are unchanged, so a saved password is never redirected
        # to a different server.
        submitted_password = new_config.pop("password", None)
        existing_encrypted = (connector.db_config or {}).get("encrypted_password")
        if submitted_password in (None, "", "***"):
            if existing_encrypted:
                if not same_connection_target(new_config, connector.db_config):
                    raise AppError(
                        "db_password_required",
                        status_code=400,
                        detail="Connection target changed; re-enter the password",
                    )
                new_config["encrypted_password"] = existing_encrypted
            update_data["db_config"] = new_config
        else:
            new_config["password"] = submitted_password
            update_data["db_config"] = encrypt_db_config(new_config)
        # Close any existing driver pool for this connector
        from fim_one.core.tool.connector.database.pool import ConnectionPoolManager

        pool = ConnectionPoolManager.get_instance()
        await pool.close_driver(connector_id)

    # Handle auth_config credential split
    if "auth_config" in update_data:
        auth_type = update_data.get("auth_type") or connector.auth_type
        clean_config, cred_blob = _split_auth_config(auth_type, update_data["auth_config"])
        update_data["auth_config"] = clean_config or None
        # Only update credential if blob is non-empty; otherwise keep existing
        if cred_blob:
            await _upsert_default_credential(connector_id, cred_blob, db)
            secrets_replaced.append("default_credential")

    # The OAuth client (stored encrypted, the secret kept when left out).
    new_auth = update_data.get("auth_type") or connector.auth_type
    previous_oauth = connector.oauth_config
    if new_auth != "oauth2":
        if "oauth_config" in update_data or connector.oauth_config is not None:
            update_data["oauth_config"] = None
    elif "oauth_config" in update_data:
        update_data["oauth_config"] = _oauth_config_from_input(
            update_data["oauth_config"], previous_oauth
        )
    if "oauth_config" in update_data and update_data["oauth_config"] != previous_oauth:
        secrets_replaced.append("oauth_config")
    # Handle allow_fallback separately (it's a direct column, not JSON)
    allow_fallback = update_data.pop("allow_fallback", None)
    if allow_fallback is not None:
        connector.allow_fallback = allow_fallback

    from fim_one.core.oauth2.store import forget_if_retargeted, oauth_target

    # Tokens are bound to the service and the client they were issued for.
    target_before = oauth_target("connector", connector)
    for field, value in update_data.items():
        setattr(connector, field, value)
    await forget_if_retargeted(db, "connector", connector, target_before)

    # Explicitly mark JSON columns as modified so SQLAlchemy flushes them
    # even when the dict content changes without an object identity change.
    if "db_config" in update_data:
        from sqlalchemy.orm.attributes import flag_modified
        flag_modified(connector, "db_config")
        # Where the database is and how it is signed in to. The form sends
        # the whole configuration with every save: recorded only when
        # something in it is different (a re-entered password counts).
        if dict(connector.db_config or {}) != db_config_before:
            secrets_replaced.append("db_config")
    if "auth_config" in update_data:
        from sqlalchemy.orm.attributes import flag_modified
        flag_modified(connector, "auth_config")

    content_changed = bool(update_data.keys() - {"is_active"})
    if content_changed:
        from fim_one.web.publish_review import check_edit_revert

        reverted = await check_edit_revert(connector, db)
    else:
        reverted = False

    await record_resource_change(
        db,
        current_user,
        actions.CONNECTOR_UPDATE,
        "connector",
        connector,
        before,
        also_changed=secrets_replaced,
    )
    await db.commit()

    # Reload with actions relationship for response serialization
    result = await db.execute(
        select(Connector)
        .options(selectinload(Connector.actions))
        .where(Connector.id == connector.id)
    )
    connector = result.scalar_one()
    has_creds = await _has_default_credential(connector.id, db)
    data = _connector_to_response(connector, has_default_credentials=has_creds, is_owner=True).model_dump()
    if reverted:
        data["publish_status_reverted"] = True
    return ApiResponse(data=data)


@router.delete("/{connector_id}", response_model=ApiResponse)
async def delete_connector(
    connector_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    connector = await _get_owned_connector(connector_id, current_user.id, db)
    from fim_one.web.api.market import purge_resource_subscriptions

    await purge_resource_subscriptions(
        db, resource_type="connector", resource_id=connector_id
    )
    from fim_one.core.oauth2.store import forget_resource

    await forget_resource(db, "connector", connector_id)
    await record_resource(db, current_user, actions.CONNECTOR_DELETE, "connector", connector)
    await db.delete(connector)
    await db.commit()
    return ApiResponse(data={"deleted": connector_id})


# ---------------------------------------------------------------------------
# Fork (clone)
# ---------------------------------------------------------------------------


@router.post("/{connector_id}/fork", response_model=ApiResponse)
async def fork_connector(
    connector_id: str,
    body: ConnectorForkRequest | None = None,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Clone an existing connector for the current user.

    Copies all configuration fields but NOT credentials, org_id, or
    publish_status.  The forked connector is set to personal/draft ownership.
    Only the owner of the source connector can fork it.
    """
    source = await _get_visible_connector(connector_id, current_user.id, db)
    if source.user_id != current_user.id:
        raise AppError("fork_denied", status_code=403, detail="Only the owner can fork this resource")

    fork_name = (body.name if body and body.name else f"{source.name} (Copy)")[:200]

    forked = Connector(
        user_id=current_user.id,
        name=fork_name,
        description=source.description,
        icon=source.icon,
        type=source.type,
        base_url=source.base_url,
        auth_type=source.auth_type,
        auth_config=source.auth_config,
        oauth_config=_portable_oauth_config(source.oauth_config),
        db_config=None,  # credentials — do NOT copy
        status="draft",
        is_official=False,
        forked_from=source.id,
        version=1,
        visibility="personal",
        org_id=None,
        publish_status=None,
        allow_fallback=source.allow_fallback,
        is_active=True,
    )
    db.add(forked)
    await db.flush()  # get forked.id

    # Clone actions
    for action in source.actions or []:
        cloned_action = ConnectorAction(
            connector_id=forked.id,
            name=action.name,
            description=action.description,
            method=action.method,
            path=action.path,
            parameters_schema=action.parameters_schema,
            request_body_template=action.request_body_template,
            response_extract=action.response_extract,
            requires_confirmation=action.requires_confirmation,
        )
        db.add(cloned_action)

    await record_resource(
        db,
        current_user,
        actions.CONNECTOR_CREATE,
        "connector",
        forked,
        changes=await connector_created_changes(db, forked),
        detail=f"fork of {source.id}",
    )
    await db.commit()

    # Reload with actions for response
    result = await db.execute(
        select(Connector)
        .options(selectinload(Connector.actions))
        .where(Connector.id == forked.id)
    )
    forked = result.scalar_one()
    return ApiResponse(data=_connector_to_response(forked, is_owner=True).model_dump())


# ---------------------------------------------------------------------------
# Resubmit
# ---------------------------------------------------------------------------


@router.post("/{connector_id}/resubmit", response_model=ApiResponse)
async def resubmit_connector(
    connector_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Resubmit a rejected connector for review."""
    connector = await _get_owned_connector(connector_id, current_user.id, db)
    if connector.publish_status != "rejected":
        raise AppError("not_rejected", status_code=400)
    from fim_one.web.publish_review import require_may_resubmit

    await require_may_resubmit(connector, current_user, db)
    connector.publish_status = "pending_review"
    connector.reviewed_by = None
    connector.reviewed_at = None
    connector.review_note = None

    if connector.org_id:
        from fim_one.web.api.reviews import log_review_event
        from fim_one.web.review_webhook import announce_after_commit

        announce_after_commit(db, connector, "connector")
        await log_review_event(
            db=db,
            org_id=connector.org_id,
            resource_type="connector",
            resource_id=connector.id,
            resource_name=connector.name,
            action="resubmitted",
            actor=current_user,
        )

    await db.commit()
    await db.refresh(connector)

    result = await db.execute(
        select(Connector)
        .options(selectinload(Connector.actions))
        .where(Connector.id == connector.id)
    )
    connector = result.scalar_one()
    return ApiResponse(data=_connector_to_response(connector, is_owner=True).model_dump())


# ---------------------------------------------------------------------------
# Per-user credential endpoints
# ---------------------------------------------------------------------------


@router.get("/{connector_id}/my-credentials", response_model=ApiResponse)
async def get_my_credentials(
    connector_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Return whether the current user has personal credentials for this connector."""
    connector = await _get_visible_connector(connector_id, current_user.id, db)
    result = await db.execute(
        select(ConnectorCredential).where(
            ConnectorCredential.connector_id == connector_id,
            ConnectorCredential.user_id == current_user.id,
        )
    )
    row = result.scalar_one_or_none()
    return ApiResponse(
        data=MyCredentialStatus(
            has_credentials=row is not None
            and saved_connector_credential(connector.auth_type, row.credentials_blob) is not None,
            auth_type=connector.auth_type,
            allow_fallback=getattr(connector, "allow_fallback", True),
        ).model_dump()
    )


@router.put("/{connector_id}/my-credentials", response_model=ApiResponse)
async def upsert_my_credentials(
    connector_id: str,
    body: CredentialUpsertRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Create or replace the current user's personal credentials for this connector."""
    connector = await _get_visible_connector(connector_id, current_user.id, db)

    # Build credential blob from request based on connector auth_type
    cred_blob: dict[str, Any] = {}
    if connector.auth_type == "bearer" and body.token:
        cred_blob["default_token"] = body.token
    elif connector.auth_type == "api_key" and body.api_key:
        cred_blob["default_api_key"] = body.api_key
    elif connector.auth_type == "basic":
        if body.username:
            cred_blob["default_username"] = body.username
        if body.password:
            cred_blob["default_password"] = body.password

    if not cred_blob:
        raise AppError("no_credentials_provided", status_code=400)

    from fim_one.core.security.encryption import encrypt_credential

    existing = await db.execute(
        select(ConnectorCredential).where(
            ConnectorCredential.connector_id == connector_id,
            ConnectorCredential.user_id == current_user.id,
        )
    )
    row = existing.scalar_one_or_none()
    replaced = row is not None
    if row and connector.auth_type == "basic":
        # The half left empty keeps what was saved; the form cannot show it.
        saved = saved_connector_credential("basic", row.credentials_blob) or {}
        for name in ("default_username", "default_password"):
            if name not in cred_blob and saved.get(name):
                cred_blob[name] = saved[name]
    encrypted = encrypt_credential(cred_blob)
    if row:
        row.credentials_blob = encrypted
    else:
        row = ConnectorCredential(
            connector_id=connector_id,
            user_id=current_user.id,
            credentials_blob=encrypted,
        )
        db.add(row)

    # Which kind of credential and whether one was there before; no value.
    await record_resource(
        db,
        current_user,
        actions.CONNECTOR_CREDENTIAL_SET,
        "connector",
        connector,
        detail=f"auth_type={connector.auth_type}; {'replaced' if replaced else 'new'}",
    )
    await db.commit()
    return ApiResponse(data={"saved": True})


@router.delete("/{connector_id}/my-credentials", response_model=ApiResponse)
async def delete_my_credentials(
    connector_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Delete the current user's personal credentials for this connector."""
    connector = await _get_visible_connector(connector_id, current_user.id, db)
    result = await db.execute(
        select(ConnectorCredential).where(
            ConnectorCredential.connector_id == connector_id,
            ConnectorCredential.user_id == current_user.id,
        )
    )
    row = result.scalar_one_or_none()
    if row:
        await db.delete(row)
        await record_resource(
            db, current_user, actions.CONNECTOR_CREDENTIAL_DELETE, "connector", connector
        )
        await db.commit()
    return ApiResponse(data={"deleted": True})


# ---------------------------------------------------------------------------
# Publish / Unpublish
# ---------------------------------------------------------------------------


@router.post("/{connector_id}/publish", response_model=ApiResponse)
async def publish_connector(
    connector_id: str,
    body: PublishRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Publish connector to org or global scope."""
    connector = await _get_owned_connector(connector_id, current_user.id, db)

    # Database connectors are not shareable yet. Sharing one exposes raw SQL
    # on the owner's (typically high-privilege) DB account with no per-caller
    # scoping, and subscribers would get nothing safe to use until the
    # declarative-action layer (per-caller, default-deny) ships. Block at the
    # source; the tool-assembly layer also gates raw SQL to owner-only as
    # defense-in-depth. See dev/legacy-capability-layer/01-read-path-db.md.
    if connector.type == "database":
        raise AppError(
            "db_connector_not_shareable",
            status_code=400,
            detail=(
                "Database connectors cannot be shared yet — sharing would "
                "expose raw SQL on the owner's database account with no "
                "per-caller scoping. This will be enabled via the "
                "declarative-action layer."
            ),
        )

    if body.scope == "org":
        if not body.org_id:
            raise AppError("org_id_required", status_code=400)
        from fim_one.core import org_permissions as perms
        from fim_one.web.auth import require_org_permission
        if not is_market_org(body.org_id):
            await require_org_permission(body.org_id, current_user, db, perms.RESOURCES_PUBLISH)
        connector.visibility = "org"
        connector.org_id = body.org_id
        from fim_one.web.publish_review import apply_publish_status
        await apply_publish_status(connector, body.org_id, db, resource_type="connector", publisher_id=current_user.id)
        from fim_one.web.api.org_structure import publish_scope
        await publish_scope(
            db, current_user, org_id=body.org_id, resource_type="connector",
            resource=connector, unit_ids=body.unit_ids,
        )

        from fim_one.web.api.reviews import log_review_event
        await log_review_event(
            db=db,
            org_id=body.org_id,
            resource_type="connector",
            resource_id=connector.id,
            resource_name=connector.name,
            action="submitted",
            actor=current_user,
        )
    else:
        raise AppError("invalid_scope", status_code=400)

    await db.commit()
    await db.refresh(connector)

    # Reload with actions for response
    result = await db.execute(
        select(Connector)
        .options(selectinload(Connector.actions))
        .where(Connector.id == connector.id)
    )
    connector = result.scalar_one()
    return ApiResponse(data=_connector_to_response(connector, is_owner=True).model_dump())


@router.post("/{connector_id}/unpublish", response_model=ApiResponse)
async def unpublish_connector(
    connector_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Revert connector to personal visibility."""
    result = await db.execute(
        select(Connector)
        .options(selectinload(Connector.actions))
        .where(Connector.id == connector_id)
    )
    connector = result.scalar_one_or_none()
    if connector is None:
        raise AppError("connector_not_found", status_code=404)

    is_owner = connector.user_id == current_user.id
    is_admin = current_user.is_admin
    is_org_admin = False

    if getattr(connector, "visibility", "personal") == "org" and connector.org_id and not is_owner:
        from fim_one.core import org_permissions as perms
        from fim_one.web.auth import user_has_org_permission

        is_org_admin = await user_has_org_permission(
            connector.org_id, current_user, db, perms.RESOURCES_UNPUBLISH
        )

    if not (is_owner or is_admin or is_org_admin):
        raise AppError("unpublish_denied", status_code=403)

    # Log BEFORE clearing org_id
    await record_unpublish_by_other(
        db, current_user, actions.CONNECTOR_UNPUBLISH_BY_ADMIN, "connector", connector
    )
    if getattr(connector, "org_id", None):
        from fim_one.web.api.reviews import log_review_event
        await log_review_event(
            db=db,
            org_id=connector.org_id or "",
            resource_type="connector",
            resource_id=connector.id,
            resource_name=connector.name,
            action="unpublished",
            actor=current_user,
        )

    from fim_one.web.api.org_structure import clear_scope

    await clear_scope(db, "connector", connector.id)
    connector.visibility = "personal"
    connector.org_id = None
    connector.publish_status = None

    await db.commit()
    await db.refresh(connector)

    result = await db.execute(
        select(Connector)
        .options(selectinload(Connector.actions))
        .where(Connector.id == connector.id)
    )
    connector = result.scalar_one()
    return ApiResponse(data=_connector_to_response(connector, is_owner=connector.user_id == current_user.id).model_dump())


# ---------------------------------------------------------------------------
# OpenAPI Import
# ---------------------------------------------------------------------------


# A spec fetched from ``spec_url`` is read within this time (redirects and
# body included), up to ``OPENAPI_SPEC_MAX_BYTES``.
_SPEC_URL_DEADLINE_SECONDS = 60.0


async def _resolve_openapi_spec(body: OpenAPIImportRequest) -> dict[str, Any]:
    """Resolve OpenAPI spec from one of three input modes.

    Priority: ``spec`` (parsed dict) > ``spec_raw`` (string) > ``spec_url``.
    """
    if body.spec is not None:
        return body.spec

    raw: str | None = body.spec_raw

    if raw is None and body.spec_url:
        try:
            await asyncio.to_thread(validate_url, body.spec_url)
        except ValueError as exc:
            raise AppError(
                "spec_url_blocked",
                status_code=400,
                detail=str(exc),
            ) from exc
        try:
            async with get_safe_async_client(timeout=15) as client:
                resp = await fetch_capped(
                    client,
                    "GET",
                    body.spec_url,
                    max_bytes=OPENAPI_SPEC_MAX_BYTES,
                    deadline=_SPEC_URL_DEADLINE_SECONDS,
                )
            resp.raise_for_status()
            raw = resp.text
        except httpx.HTTPError as exc:
            raise AppError(
                "spec_fetch_failed",
                status_code=422,
                detail=f"Failed to fetch spec URL: {exc}",
                detail_args={"reason": str(exc)},
            ) from exc

    if raw is None:
        raise AppError("spec_input_required", status_code=400)

    # Try JSON first, then YAML
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except (json.JSONDecodeError, ValueError):
        pass
    try:
        parsed = yaml.safe_load(raw)
        if isinstance(parsed, dict):
            return parsed
    except yaml.YAMLError:
        pass

    raise AppError("spec_parse_failed", status_code=422)


@router.post("/import-openapi", response_model=ApiResponse)
async def import_openapi(
    body: OpenAPIImportRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """One-shot import: create a Connector + Actions from an OpenAPI spec."""
    spec = await _resolve_openapi_spec(body)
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
    await db.flush()  # get connector.id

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
        detail=f"from an OpenAPI document; {len(action_dicts)} action(s)",
    )
    await db.commit()

    # Reload with actions
    result = await db.execute(
        select(Connector)
        .options(selectinload(Connector.actions))
        .where(Connector.id == connector.id)
    )
    connector = result.scalar_one()
    return ApiResponse(data=_connector_to_response(connector, is_owner=True).model_dump())


@router.post("/{connector_id}/import-openapi", response_model=ApiResponse)
async def import_openapi_actions(
    connector_id: str,
    body: OpenAPIImportRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Add actions from an OpenAPI spec to an existing connector."""
    connector = await _get_owned_connector(connector_id, current_user.id, db)
    spec = await _resolve_openapi_spec(body)

    if body.replace_existing:
        for existing_action in list(connector.actions or []):
            await db.delete(existing_action)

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
        actions.CONNECTOR_ACTIONS_IMPORT,
        "connector",
        connector,
        detail=(
            f"{len(action_dicts)} action(s) from an OpenAPI document"
            + ("; replaced the existing ones" if body.replace_existing else "")
        ),
    )
    await db.commit()

    # Reload with updated actions
    result = await db.execute(
        select(Connector)
        .options(selectinload(Connector.actions))
        .where(Connector.id == connector.id)
    )
    connector = result.scalar_one()
    return ApiResponse(data=_connector_to_response(connector, is_owner=True).model_dump())


# ---------------------------------------------------------------------------
# Export / Import
# ---------------------------------------------------------------------------


def _export_data(connector: Connector) -> dict[str, Any]:
    """A connector as a portable JSON structure: no credential, owner or ids."""
    from datetime import UTC, datetime

    actions_data = [
        ActionExportData(
            name=a.name,
            description=a.description,
            method=a.method,
            path=a.path,
            parameters_schema=a.parameters_schema,
            request_body_template=a.request_body_template,
            response_extract=a.response_extract,
            requires_confirmation=a.requires_confirmation,
        )
        for a in (connector.actions or [])
    ]

    # Strip sensitive fields from auth_config for export
    clean_auth_config = _strip_sensitive_auth_config(connector.auth_type, connector.auth_config)

    export_data = ConnectorExportData.model_construct(
        name=connector.name,
        description=connector.description,
        icon=connector.icon,
        connector_type=connector.type,
        base_url=connector.base_url,
        auth_type=connector.auth_type,
        auth_config=clean_auth_config,
        oauth_config=_portable_oauth_config(connector.oauth_config),
        actions=actions_data,
        _meta=ConnectorExportMeta(
            exported_at=datetime.now(UTC).isoformat(),
        ),
    )
    return export_data.model_dump()


@router.get("/{connector_id}/export", response_model=ApiResponse)
async def export_connector(
    connector_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Export a connector configuration as a portable JSON structure.

    Sensitive data (credentials, user_id, org_id) is stripped. The exported
    JSON can be shared and re-imported into any FIM One instance.
    Only the owner of the connector can export it.
    """
    connector = await _get_visible_connector(connector_id, current_user.id, db)
    if connector.user_id != current_user.id:
        raise AppError("export_denied", status_code=403, detail="Only the owner can export this resource")
    return ApiResponse(data=_export_data(connector))


@router.post("/export-batch", response_model=ApiResponse)
async def export_connectors(
    body: ConnectorBatchExportRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Export several of the caller's own connectors in one file.

    ``connector_ids`` names them; left out, every connector the caller owns
    is exported (up to the batch limit). Naming one the caller does not own
    is refused with 403, naming one that does not exist with 404. Like the
    single export, no credential goes into the file.
    """
    from datetime import UTC, datetime

    from fim_one.web.schemas.connector import MAX_BATCH_CONNECTORS

    query = (
        select(Connector)
        .options(selectinload(Connector.actions))
        .order_by(Connector.created_at)
    )
    if body.connector_ids is not None:
        # An empty list exports nothing; leaving the field out exports all.
        wanted = list(dict.fromkeys(body.connector_ids))
        rows = (await db.execute(query.where(Connector.id.in_(wanted)))).scalars().all()
        found = {c.id: c for c in rows}
        missing = [cid for cid in wanted if cid not in found]
        if missing:
            raise AppError("connector_not_found", status_code=404)
        if any(c.user_id != current_user.id for c in rows):
            raise AppError(
                "export_denied", status_code=403, detail="Only the owner can export this resource"
            )
        connectors = [found[cid] for cid in wanted]
    else:
        connectors = list(
            (
                await db.execute(
                    query.where(Connector.user_id == current_user.id).limit(MAX_BATCH_CONNECTORS)
                )
            )
            .scalars()
            .all()
        )
    return ApiResponse(
        data={
            "connectors": [_export_data(c) for c in connectors],
            "_meta": ConnectorExportMeta(exported_at=datetime.now(UTC).isoformat()).model_dump(),
        }
    )


async def _import_one(
    db: AsyncSession, body: ConnectorImportRequest, current_user: User
) -> tuple[Connector, list[str]]:
    """Create one connector from its exported JSON (draft, no credentials); not committed."""
    # Imports never carry credentials: a hand-edited export could still hold
    # a token, and auth_config is stored in plaintext, so drop secret fields.
    clean_auth_config, _ = _split_auth_config(body.auth_type, body.auth_config)
    oauth_config = None
    if body.auth_type == "oauth2":
        oauth_config = _portable_oauth_config(_oauth_config_from_input(body.oauth_config))
    connector = Connector(
        user_id=current_user.id,
        name=body.name,
        description=body.description,
        icon=body.icon,
        type=body.connector_type,
        base_url=body.base_url,
        auth_type=body.auth_type,
        auth_config=clean_auth_config or None,
        oauth_config=oauth_config,
        status="draft",
    )
    db.add(connector)
    await db.flush()  # get connector.id

    # Create actions from the import payload
    for action_data in body.actions:
        action = ConnectorAction(
            connector_id=connector.id,
            name=action_data.name,
            description=action_data.description,
            method=action_data.method,
            path=action_data.path,
            parameters_schema=action_data.parameters_schema,
            request_body_template=action_data.request_body_template,
            response_extract=action_data.response_extract,
            requires_confirmation=action_data.requires_confirmation,
        )
        db.add(action)

    await record_resource(
        db,
        current_user,
        actions.CONNECTOR_CREATE,
        "connector",
        connector,
        changes=await connector_created_changes(db, connector),
        detail=f"imported; {len(body.actions)} action(s)",
    )

    # Build warnings for fields that need user attention
    warnings: list[str] = []
    if body.auth_type == "oauth2":
        warnings.append("oauth_client")
    elif body.auth_type and body.auth_type != "none":
        warnings.append("credentials")
    if body.connector_type == "api" and not body.base_url:
        warnings.append("base_url")
    if body.connector_type == "database":
        warnings.append("db_config")
    return connector, warnings


async def _reload_connectors(db: AsyncSession, ids: list[str]) -> list[Connector]:
    result = await db.execute(
        select(Connector)
        .options(selectinload(Connector.actions))
        .where(Connector.id.in_(ids))
        .execution_options(populate_existing=True)
    )
    found = {c.id: c for c in result.scalars().all()}
    return [found[i] for i in ids if i in found]


@router.post("/import", response_model=ApiResponse)
async def import_connector(
    body: ConnectorImportRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Import a connector from exported JSON.

    Creates a new connector assigned to the current user with ``status='draft'``
    and empty credentials. The ``warnings`` list in the response tells the user
    which fields need manual configuration (e.g. credentials, base_url).
    """
    connector, warnings = await _import_one(db, body, current_user)
    await db.commit()
    (connector,) = await _reload_connectors(db, [connector.id])
    import_result = ConnectorImportResult(
        connector=_connector_to_response(connector, is_owner=True),
        warnings=warnings,
    )
    return ApiResponse(data=import_result.model_dump())


@router.post("/import-batch", response_model=ApiResponse)
async def import_connectors(
    body: ConnectorBatchImportRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Import every connector of a batch export, all or none.

    Each is created as the single import creates it: a draft of the caller's,
    with no credential. One that cannot be created rolls the whole batch back.
    """
    created: list[tuple[str, list[str]]] = []
    for item in body.connectors:
        connector, warnings = await _import_one(db, item, current_user)
        created.append((connector.id, warnings))
    await db.commit()
    reloaded = await _reload_connectors(db, [cid for cid, _ in created])
    warnings_by_id = dict(created)
    return ApiResponse(
        data={
            "imported": [
                ConnectorImportResult(
                    connector=_connector_to_response(c, is_owner=True),
                    warnings=warnings_by_id.get(c.id, []),
                ).model_dump()
                for c in reloaded
            ]
        }
    )


# ---------------------------------------------------------------------------
# Action CRUD (nested under connector)
# ---------------------------------------------------------------------------


@router.post("/{connector_id}/actions", response_model=ApiResponse)
async def create_action(
    connector_id: str,
    body: ActionCreate,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    # Verify connector ownership
    connector = await _get_owned_connector(connector_id, current_user.id, db)

    action = ConnectorAction(
        connector_id=connector_id,
        name=body.name,
        description=body.description,
        method=body.method,
        path=body.path,
        parameters_schema=body.parameters_schema,
        request_body_template=body.request_body_template,
        response_extract=body.response_extract,
        requires_confirmation=body.requires_confirmation,
    )
    db.add(action)
    await db.flush()
    await record_resource_change(
        db,
        current_user,
        actions.CONNECTOR_ACTION_CREATE,
        "connector_action",
        action,
        dict.fromkeys(ACTION_AUDITED_FIELDS),
        org_id=connector.org_id,
        detail=f"connector={connector_id}",
    )
    await db.commit()
    result = await db.execute(
        select(ConnectorAction).where(ConnectorAction.id == action.id)
    )
    action = result.scalar_one()
    return ApiResponse(data=_action_to_response(action).model_dump())


@router.put("/{connector_id}/actions/{action_id}", response_model=ApiResponse)
async def update_action(
    connector_id: str,
    action_id: str,
    body: ActionUpdate,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    # Verify connector ownership
    connector = await _get_owned_connector(connector_id, current_user.id, db)

    result = await db.execute(
        select(ConnectorAction).where(
            ConnectorAction.id == action_id,
            ConnectorAction.connector_id == connector_id,
        )
    )
    action = result.scalar_one_or_none()
    if action is None:
        raise AppError("action_not_found", status_code=404)

    before = snapshot(action, ACTION_AUDITED_FIELDS)
    update_data = body.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        setattr(action, field, value)

    await record_resource_change(
        db,
        current_user,
        actions.CONNECTOR_ACTION_UPDATE,
        "connector_action",
        action,
        before,
        org_id=connector.org_id,
        detail=f"connector={connector_id}",
    )
    await db.commit()
    result = await db.execute(
        select(ConnectorAction).where(ConnectorAction.id == action.id)
    )
    action = result.scalar_one()
    return ApiResponse(data=_action_to_response(action).model_dump())


@router.delete("/{connector_id}/actions/{action_id}", response_model=ApiResponse)
async def delete_action(
    connector_id: str,
    action_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    # Verify connector ownership
    connector = await _get_owned_connector(connector_id, current_user.id, db)

    result = await db.execute(
        select(ConnectorAction).where(
            ConnectorAction.id == action_id,
            ConnectorAction.connector_id == connector_id,
        )
    )
    action = result.scalar_one_or_none()
    if action is None:
        raise AppError("action_not_found", status_code=404)

    await record_resource(
        db,
        current_user,
        actions.CONNECTOR_ACTION_DELETE,
        "connector_action",
        action,
        org_id=connector.org_id,
        detail=action_deleted_detail(connector_id, action),
    )
    await db.delete(action)
    await db.commit()
    return ApiResponse(data={"deleted": action_id})


@router.post("/{connector_id}/toggle", response_model=ApiResponse)
async def toggle_connector(
    connector_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Toggle connector status between published and suspended."""
    result = await db.execute(select(Connector).where(Connector.id == connector_id))
    connector = result.scalar_one_or_none()
    if connector is None:
        raise AppError("connector_not_found", status_code=404)
    if connector.user_id != current_user.id:
        raise AppError("permission_denied", status_code=403)

    before = snapshot(connector, CONNECTOR_AUDITED_FIELDS)
    connector.is_active = not connector.is_active
    await record_resource_change(
        db, current_user, actions.CONNECTOR_UPDATE, "connector", connector, before
    )
    await db.commit()
    return ApiResponse(data={"id": connector_id, "is_active": connector.is_active})


# ---------------------------------------------------------------------------
# Config Import (YAML / JSON declarative config)
# ---------------------------------------------------------------------------


@router.post("/from-config", response_model=ApiResponse)
async def create_connector_from_config(
    body: ConnectorFromConfigRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Create a connector + actions from a YAML or JSON config file."""
    from fim_one.core.tool.connector.config_loader import (
        ConfigValidationError,
        config_to_connector,
        parse_connector_config,
    )

    try:
        config = parse_connector_config(body.config, format=body.format)
    except ConfigValidationError as exc:
        raise AppError(
            "config_validation_failed",
            status_code=422,
            detail="; ".join(exc.errors),
            detail_args={"errors": exc.errors},
        ) from exc

    connector, actions_ = config_to_connector(config, user_id=current_user.id)
    db.add(connector)
    for action in actions_:
        db.add(action)

    await record_resource(
        db,
        current_user,
        actions.CONNECTOR_CREATE,
        "connector",
        connector,
        changes=await connector_created_changes(db, connector),
        detail=f"from a config document; {len(actions_)} action(s)",
    )
    await db.commit()

    # Reload with actions relationship for response serialization
    result = await db.execute(
        select(Connector)
        .options(selectinload(Connector.actions))
        .where(Connector.id == connector.id)
    )
    connector = result.scalar_one()
    return ApiResponse(data=_connector_to_response(connector, is_owner=True).model_dump())


# ---------------------------------------------------------------------------
# Circuit breaker reset
# ---------------------------------------------------------------------------


@router.post("/{connector_id}/circuit-breaker-reset", response_model=ApiResponse)
async def reset_circuit_breaker(
    connector_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Manually reset a circuit breaker for a connector to CLOSED state."""
    await _get_visible_connector(connector_id, current_user.id, db)
    registry = await get_circuit_breaker_registry()
    existed = await registry.reset(connector_id)
    return ApiResponse(
        data={"connector_id": connector_id, "reset": existed},
    )
