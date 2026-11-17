"""OAuth 2 authorization of connectors and MCP servers, per user.

The flow (authorization code with PKCE):

1. ``POST /api/oauth2/{type}/{id}/authorize``, from the signed-in portal.
   For an MCP server whose client is not configured yet, the authorization
   server is discovered and, when it allows it, a client is registered
   (stored on the server for every user). Answers the address the browser
   is sent to.
2. The provider sends the browser back to the portal's ``/oauth2/callback``
   page (``FRONTEND_URL``), the one redirect URI there is. The page posts
   ``code`` and ``state`` to ``POST /api/oauth2/callback`` with the user's
   session, and the state is accepted only from the user who started it.
3. ``GET …/status``, ``POST …/refresh`` and ``DELETE …`` (revoke) act on the
   caller's own tokens; nobody can read, refresh or revoke another user's.

Tokens never leave the server: no response, audit record or log line holds
one. Authorizing and revoking are audit events (``oauth.authorize``,
``oauth.revoke``) naming the resource only.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core.audit import actions
from fim_one.core.oauth2 import OAuth2Error, OAuthClientConfig
from fim_one.core.oauth2.client import authorization_url, exchange_code
from fim_one.core.oauth2.config import origin_of, same_issuer
from fim_one.core.oauth2.discovery import canonical_resource, discover_mcp_client, register_client
from fim_one.core.oauth2.store import (
    FlowError,
    begin_flow,
    revoke,
    save_tokens,
    take_flow,
    token_status,
    valid_access_token,
)
from fim_one.db import get_session
from fim_one.db.models.user import User
from fim_one.web.audit_events import record_resource
from fim_one.web.auth import get_current_user
from fim_one.web.exceptions import AppError
from fim_one.web.schemas.common import ApiResponse

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/oauth2", tags=["oauth2"])

ResourceType = Literal["connector", "mcp_server"]


def redirect_uri() -> str:
    """The portal page every provider sends the browser back to."""
    base = os.environ.get("FRONTEND_URL", "http://localhost:3000").rstrip("/")
    return f"{base}/oauth2/callback"


async def _resource(db: AsyncSession, resource_type: str, resource_id: str, user: User) -> Any:
    """The connector or MCP server *user* can see, or 404."""
    if resource_type == "mcp_server":
        from fim_one.web.api.mcp_servers import _get_accessible_server

        return await _get_accessible_server(resource_id, user.id, db)
    if resource_type == "connector":
        from fim_one.web.api.connectors import _get_visible_connector

        return await _get_visible_connector(resource_id, user.id, db)
    raise AppError("oauth_resource_type_invalid", status_code=404)


def _require_oauth(resource: Any) -> OAuthClientConfig:
    if getattr(resource, "auth_type", None) != "oauth2":
        raise AppError(
            "oauth_not_enabled",
            status_code=400,
            detail="This resource does not use OAuth.",
        )
    return OAuthClientConfig.from_stored(getattr(resource, "oauth_config", None))


def _provider_error(exc: OAuth2Error) -> AppError:
    status = 400 if exc.code in ("oauth_invalid_grant", "oauth_not_configured") else 502
    return AppError(
        exc.code,
        status_code=status,
        # The message names the endpoint and the HTTP status, never a token.
        detail=str(exc),
        detail_args={"reason": exc.provider_error or ""},
    )


async def _ready_config(db: AsyncSession, resource_type: str, resource: Any) -> OAuthClientConfig:
    """The resource's client, discovered and registered first for an MCP server."""
    cfg = _require_oauth(resource)
    if resource_type == "mcp_server":
        if not cfg.resource and resource.url:
            cfg = cfg.with_updates(resource=canonical_resource(resource.url))
        if not cfg.ready:
            if not resource.url:
                raise AppError("oauth_not_configured", status_code=400)
            try:
                cfg, registration = await discover_mcp_client(resource.url, cfg)
                if not cfg.client_id:
                    if not registration:
                        raise AppError(
                            "oauth_client_required",
                            status_code=400,
                            detail=(
                                "The authorization server does not register clients "
                                "automatically. The owner must enter a client id."
                            ),
                        )
                    cfg = await register_client(
                        registration,
                        cfg,
                        redirect_uri=redirect_uri(),
                        client_name=f"FIM One - {resource.name}",
                    )
            except OAuth2Error as exc:
                raise _provider_error(exc) from exc
            # Shared by everybody who authorizes this server; a system write,
            # not the caller's edit.
            resource.oauth_config = cfg.to_stored()
    if not cfg.ready:
        raise AppError(
            "oauth_not_configured",
            status_code=400,
            detail="The OAuth client id and endpoints are not configured.",
        )
    return cfg


@router.post("/{resource_type}/{resource_id}/authorize", response_model=ApiResponse)
async def start_authorization(
    resource_type: ResourceType,
    resource_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Begin an authorization for the caller; answers ``authorize_url``."""
    resource = await _resource(db, resource_type, resource_id, current_user)
    cfg = await _ready_config(db, resource_type, resource)
    state, challenge = await begin_flow(
        db, user_id=current_user.id, resource_type=resource_type, resource_id=resource.id
    )
    url = authorization_url(
        cfg, redirect_uri=redirect_uri(), state=state, code_challenge=challenge
    )
    await db.commit()
    return ApiResponse(data={"authorize_url": url})


class CallbackBody(BaseModel):
    state: str = Field(min_length=1, max_length=200)
    code: str | None = Field(default=None, max_length=4000)
    error: str | None = Field(default=None, max_length=200)
    # RFC 9207: the issuer the answer came from, when the provider says.
    iss: str | None = Field(default=None, max_length=2000)


@router.post("/callback", response_model=ApiResponse)
async def finish_authorization(
    body: CallbackBody,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Trade the code the provider sent back for the caller's tokens."""
    try:
        row, verifier = await take_flow(db, user_id=current_user.id, state=body.state)
    except FlowError as exc:
        await db.commit()
        raise AppError(exc.code, status_code=400) from exc
    row_id, resource_type, resource_id = row.id, row.resource_type, row.resource_id
    # The flow is used up whatever happens next.
    await db.commit()
    resource = await _resource(db, resource_type, resource_id, current_user)
    cfg = _require_oauth(resource)
    if body.error or not body.code:
        raise AppError(
            "oauth_denied",
            status_code=400,
            detail="The authorization was not granted.",
            detail_args={"reason": (body.error or "")[:100]},
        )
    # RFC 9207: the answer names the server that issued the code. A server
    # that says it always does, answering without, is refused; so is one
    # naming another server than the one this flow was started at.
    # An issuer nobody gave is the authorization endpoint's origin, and the
    # answer is held to that origin.
    if body.iss is None and cfg.iss_supported:
        raise AppError("oauth_issuer_mismatch", status_code=400)
    expected, origin_only = cfg.expected_issuer
    if body.iss is not None and expected is not None:
        matches = (
            origin_of(body.iss) == origin_of(expected)
            if origin_only
            else same_issuer(body.iss, expected)
        )
        if not matches:
            raise AppError("oauth_issuer_mismatch", status_code=400)
    try:
        tokens = await exchange_code(
            cfg, code=body.code, redirect_uri=redirect_uri(), code_verifier=verifier
        )
    except OAuth2Error as exc:
        raise _provider_error(exc) from exc
    from fim_one.db.models.oauth_token import OAuthToken

    stored = await db.get(OAuthToken, row_id)
    if stored is None:
        raise AppError("oauth_state_invalid", status_code=400)
    save_tokens(stored, tokens)
    await record_resource(
        db, current_user, actions.OAUTH_AUTHORIZE, resource_type, resource
    )
    await db.commit()
    return ApiResponse(
        data={
            "resource_type": resource_type,
            "resource_id": resource_id,
            "name": resource.name,
            "authorized": True,
        }
    )


@router.get("/{resource_type}/{resource_id}/status", response_model=ApiResponse)
async def authorization_status(
    resource_type: ResourceType,
    resource_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Whether the caller has authorized the resource; no token is shown."""
    resource = await _resource(db, resource_type, resource_id, current_user)
    cfg = _require_oauth(resource)
    status = await token_status(
        db, user_id=current_user.id, resource_type=resource_type, resource_id=resource.id
    )
    data = status.as_dict()
    data["configured"] = cfg.ready or resource_type == "mcp_server"
    return ApiResponse(data=data)


@router.post("/{resource_type}/{resource_id}/refresh", response_model=ApiResponse)
async def refresh_authorization(
    resource_type: ResourceType,
    resource_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Refresh the caller's access token now (it is otherwise refreshed when due)."""
    resource = await _resource(db, resource_type, resource_id, current_user)
    cfg = _require_oauth(resource)
    try:
        token = await valid_access_token(
            user_id=current_user.id,
            resource_type=resource_type,
            resource_id=resource.id,
            cfg=cfg,
            force_refresh=True,
        )
    except OAuth2Error as exc:
        raise _provider_error(exc) from exc
    if token is None:
        raise AppError("oauth_authorization_required", status_code=400)
    status = await token_status(
        db, user_id=current_user.id, resource_type=resource_type, resource_id=resource.id
    )
    return ApiResponse(data=status.as_dict())


@router.delete("/{resource_type}/{resource_id}", response_model=ApiResponse)
async def revoke_authorization(
    resource_type: ResourceType,
    resource_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Revoke the caller's tokens at the provider (when it can) and forget them."""
    resource = await _resource(db, resource_type, resource_id, current_user)
    cfg = _require_oauth(resource)
    had, revoked = await revoke(
        db,
        user_id=current_user.id,
        resource_type=resource_type,
        resource_id=resource.id,
        cfg=cfg,
    )
    if had:
        await record_resource(
            db,
            current_user,
            actions.OAUTH_REVOKE,
            resource_type,
            resource,
            detail="revoked at the provider" if revoked else "forgotten locally",
        )
    await db.commit()
    return ApiResponse(data={"revoked": had, "provider_revoked": revoked})
