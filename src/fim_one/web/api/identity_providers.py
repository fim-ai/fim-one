"""Administration of configured identity providers (OIDC, CAS).

A provider belongs to one organization or, with no organization, serves the
whole instance. Administrators of the organization manage its providers;
instance-wide providers are for platform administrators.

Two switches decide what a provider's word is worth across the whole
instance, so only a platform administrator may turn them on:
``allow_signup`` (a first sign-in creates an account) and ``email_trusted``
(a verified address is matched to an existing account). When anyone else
changes where the provider points, both are switched off again.

The stored secret is never returned; a response says only whether one is set.
"""

from __future__ import annotations

import os
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core.audit import actions
from fim_one.core.audit import writer as audit
from fim_one.core.audit.redact import diff_changes
from fim_one.db import get_session
from fim_one.db.models.identity import (
    BUILTIN_PROVIDER_TYPES,
    ExternalIdentity,
    IdentityProvider,
)
from fim_one.db.models.organization import Organization
from fim_one.db.models.user import User
from fim_one.web.api.oauth import _require_session_user
from fim_one.web.auth import require_org_admin
from fim_one.web.exceptions import AppError
from fim_one.web.schemas.common import ApiResponse
from fim_one.web.sso import SSOError, cas_probe, check_provider_url, oidc_discover

router = APIRouter(prefix="/api/identity-providers", tags=["identity-providers"])

ProviderType = Literal["oidc", "cas"]

# Per type: the config keys accepted, and which of them are required.
_CONFIG_KEYS: dict[str, dict[str, bool]] = {
    "oidc": {
        "issuer": True,
        "client_id": True,
        "scopes": False,
        "username_claim": False,
        "email_claim": False,
        "name_claim": False,
    },
    "cas": {
        "server_url": True,
        "email_attr": False,
        "name_attr": False,
    },
}
# The config keys that hold an address the server will call.
_URL_KEYS = ("issuer", "server_url")
_MAX_CONFIG_VALUE = 500


class IdentityProviderCreate(BaseModel):
    org_id: str | None = None
    name: str = Field(..., min_length=1, max_length=100)
    provider_type: ProviderType
    config: dict[str, Any] = Field(default_factory=dict)
    secret: str | None = Field(None, max_length=2000)
    is_active: bool = True
    allow_signup: bool = False
    email_trusted: bool = False


class IdentityProviderUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=100)
    config: dict[str, Any] | None = None
    # ``None`` keeps the stored secret; an empty string removes it.
    secret: str | None = Field(None, max_length=2000)
    is_active: bool | None = None
    allow_signup: bool | None = None
    email_trusted: bool | None = None


def callback_url(provider_id: str) -> str:
    """The address the provider sends the browser back to."""
    base = os.environ.get("API_BASE_URL", "http://localhost:8000")
    return f"{base}/api/auth/sso/{provider_id}/callback"


def _clean_config(provider_type: str, config: dict[str, Any]) -> dict[str, str]:
    """Validate *config* for *provider_type*; return it with empty values dropped."""
    keys = _CONFIG_KEYS[provider_type]
    unknown = sorted(set(config) - set(keys))
    if unknown:
        raise AppError(
            "identity_provider_config_invalid",
            detail=f"Unknown setting: {unknown[0]}",
            detail_args={"field": unknown[0]},
        )
    cleaned: dict[str, str] = {}
    for key, required in keys.items():
        raw = config.get(key)
        value = raw.strip() if isinstance(raw, str) else ""
        if raw is not None and not isinstance(raw, str):
            raise AppError(
                "identity_provider_config_invalid",
                detail=f"{key} must be text",
                detail_args={"field": key},
            )
        if len(value) > _MAX_CONFIG_VALUE:
            raise AppError(
                "identity_provider_config_invalid",
                detail=f"{key} is too long",
                detail_args={"field": key},
            )
        if not value:
            if required:
                raise AppError(
                    "identity_provider_config_invalid",
                    detail=f"{key} is required",
                    detail_args={"field": key},
                )
            continue
        cleaned[key] = value
    for key in _URL_KEYS:
        if key not in cleaned:
            continue
        cleaned[key] = cleaned[key].rstrip("/")
        try:
            check_provider_url(cleaned[key])
        except ValueError as exc:
            raise AppError(
                "identity_provider_url_blocked",
                detail=str(exc),
                detail_args={"field": key},
            ) from exc
    if provider_type == "oidc" and "scopes" in cleaned:
        if "openid" not in cleaned["scopes"].split():
            raise AppError(
                "identity_provider_config_invalid",
                detail="scopes must include openid",
                detail_args={"field": "scopes"},
            )
    return cleaned


async def _authorize(org_id: str | None, user: User, db: AsyncSession) -> None:
    """*user* may manage the providers of *org_id* (``None``: the instance's)."""
    if user.is_admin:
        return
    if org_id is None:
        raise AppError("admin_required", status_code=403, detail="Admin access required")
    await require_org_admin(org_id, user, db)


async def _load(provider_id: str, user: User, db: AsyncSession) -> IdentityProvider:
    provider = await db.get(IdentityProvider, provider_id)
    # A built-in provider is configured through the environment, not here.
    if provider is None or provider.provider_type in BUILTIN_PROVIDER_TYPES:
        raise AppError("identity_provider_not_found", status_code=404)
    if not user.is_admin:
        # Someone with no say over the organization learns nothing about
        # which ids exist.
        if provider.org_id is None:
            raise AppError("identity_provider_not_found", status_code=404)
        try:
            await require_org_admin(provider.org_id, user, db)
        except HTTPException:
            raise AppError("identity_provider_not_found", status_code=404) from None
    return provider


def _out(
    provider: IdentityProvider, *, org_name: str | None = None, linked: int = 0
) -> dict[str, Any]:
    return {
        "id": provider.id,
        "org_id": provider.org_id,
        "org_name": org_name,
        "name": provider.name,
        "provider_type": provider.provider_type,
        "config": dict(provider.config or {}),
        "has_secret": bool(provider.secret),
        "is_active": provider.is_active,
        "allow_signup": provider.allow_signup,
        "email_trusted": provider.email_trusted,
        "callback_url": callback_url(provider.id),
        "linked_users": linked,
        "created_at": provider.created_at.isoformat() if provider.created_at else None,
    }


def _audited(provider: IdentityProvider) -> dict[str, Any]:
    """What an audit record compares; the secret only as set or not."""
    return {
        "name": provider.name,
        "is_active": provider.is_active,
        "allow_signup": provider.allow_signup,
        "email_trusted": provider.email_trusted,
        **{f"config.{k}": v for k, v in (provider.config or {}).items()},
    }


async def _record(
    db: AsyncSession,
    actor: User,
    action: str,
    provider: IdentityProvider,
    *,
    changes: dict[str, dict[str, Any]] | None = None,
    detail: str | None = None,
) -> None:
    await audit.record(
        action,
        actor=audit.actor_of(actor),
        org_id=provider.org_id,
        target_type="identity_provider",
        target_id=provider.id,
        target_label=provider.name,
        changes=changes,
        detail=detail,
        db=db,
    )


@router.get("", response_model=ApiResponse)
async def list_identity_providers(
    org_id: str | None = Query(None),
    current_user: User = Depends(_require_session_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """The providers of one organization, or (platform administrators) all of them."""
    await _authorize(org_id, current_user, db)
    stmt = (
        select(IdentityProvider, Organization.name)
        .outerjoin(Organization, Organization.id == IdentityProvider.org_id)
        .where(IdentityProvider.provider_type.notin_(BUILTIN_PROVIDER_TYPES))
        .order_by(IdentityProvider.created_at.asc(), IdentityProvider.id.asc())
    )
    if org_id is not None:
        stmt = stmt.where(IdentityProvider.org_id == org_id)
    rows = (await db.execute(stmt)).all()
    counts: dict[str, int] = {}
    if rows:
        counted = await db.execute(
            select(ExternalIdentity.provider_id, func.count())
            .where(ExternalIdentity.provider_id.in_([p.id for p, _ in rows]))
            .group_by(ExternalIdentity.provider_id)
        )
        counts = {pid: int(n) for pid, n in counted.all()}
    return ApiResponse(
        data=[_out(p, org_name=name, linked=counts.get(p.id, 0)) for p, name in rows]
    )


@router.post("", response_model=ApiResponse)
async def create_identity_provider(
    body: IdentityProviderCreate,
    current_user: User = Depends(_require_session_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    await _authorize(body.org_id, current_user, db)
    if body.org_id is not None and await db.get(Organization, body.org_id) is None:
        raise AppError("org_not_found", status_code=404)
    if (body.allow_signup or body.email_trusted) and not current_user.is_admin:
        raise AppError("identity_provider_flag_requires_admin", status_code=403)

    provider = IdentityProvider(
        org_id=body.org_id,
        name=body.name.strip(),
        provider_type=body.provider_type,
        config=_clean_config(body.provider_type, body.config),
        secret=body.secret or None,
        is_active=body.is_active,
        allow_signup=body.allow_signup,
        email_trusted=body.email_trusted,
        created_by=current_user.id,
    )
    db.add(provider)
    await db.flush()
    await _record(
        db,
        current_user,
        actions.IDENTITY_PROVIDER_CREATE,
        provider,
        changes=diff_changes(None, _audited(provider)),
        detail=f"type={provider.provider_type}",
    )
    await db.commit()
    await db.refresh(provider)
    return ApiResponse(data=_out(provider))


@router.patch("/{provider_id}", response_model=ApiResponse)
async def update_identity_provider(
    provider_id: str,
    body: IdentityProviderUpdate,
    current_user: User = Depends(_require_session_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    provider = await _load(provider_id, current_user, db)
    before = _audited(provider)
    is_admin = bool(current_user.is_admin)

    repointed = False
    if body.config is not None:
        cleaned = _clean_config(provider.provider_type, body.config)
        if cleaned != (provider.config or {}):
            provider.config = cleaned
            repointed = True
    secret_changed = False
    if body.secret is not None and (body.secret or None) != provider.secret:
        provider.secret = body.secret or None
        secret_changed = True
        repointed = True
    if body.name is not None:
        provider.name = body.name.strip()
    if body.is_active is not None:
        provider.is_active = body.is_active

    for flag in ("allow_signup", "email_trusted"):
        wanted = getattr(body, flag)
        if is_admin:
            if wanted is not None:
                setattr(provider, flag, wanted)
            continue
        if wanted and not getattr(provider, flag):
            raise AppError("identity_provider_flag_requires_admin", status_code=403)
        if wanted is False or repointed:
            # Anyone may switch these off; and what a platform administrator
            # approved was the provider as it pointed then.
            setattr(provider, flag, False)

    changes = diff_changes(before, _audited(provider)) or {}
    if secret_changed:
        changes["secret"] = {"changed": True}
    await _record(
        db, current_user, actions.IDENTITY_PROVIDER_UPDATE, provider, changes=changes or None
    )
    await db.commit()
    await db.refresh(provider)
    return ApiResponse(data=_out(provider))


@router.delete("/{provider_id}", response_model=ApiResponse)
async def delete_identity_provider(
    provider_id: str,
    current_user: User = Depends(_require_session_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Delete a provider and every link made through it.

    Accounts stay. One that could only sign in through this provider needs
    a password reset by emailed code to get back in.
    """
    provider = await _load(provider_id, current_user, db)
    links = await db.scalar(
        select(func.count())
        .select_from(ExternalIdentity)
        .where(ExternalIdentity.provider_id == provider.id)
    )
    await db.execute(
        delete(ExternalIdentity)
        .where(ExternalIdentity.provider_id == provider.id)
        .execution_options(synchronize_session=False)
    )
    await _record(
        db,
        current_user,
        actions.IDENTITY_PROVIDER_DELETE,
        provider,
        detail=f"type={provider.provider_type}; links removed: {links or 0}",
    )
    await db.delete(provider)
    await db.commit()
    return ApiResponse(data={"deleted": provider_id})


@router.post("/{provider_id}/test", response_model=ApiResponse)
async def test_identity_provider(
    provider_id: str,
    current_user: User = Depends(_require_session_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Reach the provider with the stored configuration; nobody is signed in."""
    provider = await _load(provider_id, current_user, db)
    config = dict(provider.config or {})
    try:
        if provider.provider_type == "oidc":
            meta = await oidc_discover(str(config.get("issuer", "")), fresh=True)
            result: dict[str, Any] = {
                "ok": True,
                "issuer": meta.get("issuer"),
                "single_logout": bool(meta.get("end_session_endpoint")),
            }
        else:
            await cas_probe(config)
            result = {"ok": True}
    except SSOError as exc:
        result = {"ok": False, "error": exc.code, "detail": exc.detail[:300]}
    return ApiResponse(data=result)
