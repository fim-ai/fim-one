"""Administration of configured identity providers (OIDC, CAS, LDAP).

A provider belongs to one organization or, with no organization, serves the
whole instance. Administrators of the organization manage its providers;
instance-wide providers are for platform administrators.

Two switches decide what a provider's word is worth across the whole
instance, so only a platform administrator may turn them on:
``allow_signup`` (a first sign-in creates an account) and ``email_trusted``
(a verified address is matched to an existing account). When anyone else
changes where the provider points, both are switched off again, and the
accounts already linked to it cannot sign in through it until a platform
administrator approves the new address (``approve_source``) or the change is
undone.
``email_trusted`` exists for instance-wide providers only: an organization's
provider is never matched to an existing account by address.

The stored secret is never returned; a response says only whether one is set.
It goes only to the host it was saved for: moving the provider to another one
takes the secret again.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core.audit import actions
from fim_one.core.audit import writer as audit
from fim_one.core.audit.redact import diff_changes
from fim_one.core.security.encryption import get_credential_key
from fim_one.db import get_session
from fim_one.db.models.identity import (
    BUILTIN_PROVIDER_TYPES,
    EMBED_PROVIDER_TYPE,
    ExternalIdentity,
    IdentityProvider,
)

# Managed elsewhere: built-in ones through the environment, an embed key's
# through the key (``web/api/embed_keys.py``).
_NOT_HERE = (*BUILTIN_PROVIDER_TYPES, EMBED_PROVIDER_TYPE)
from fim_one.core import org_permissions as perms
from fim_one.db.models.organization import Organization
from fim_one.db.models.user import User
from fim_one.web import sso_ldap
from fim_one.web.api.oauth import _require_session_user
from fim_one.web.auth import require_org_permission
from fim_one.web.exceptions import AppError
from fim_one.web.schemas.common import ApiResponse
from fim_one.web.services.identity import (
    end_provider_access,
    source_approved,
    source_digest,
)
from fim_one.web.sso import (
    SSOError,
    cas_probe,
    check_provider_url,
    insecure_transport,
    oidc_discover,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/identity-providers", tags=["identity-providers"])

ProviderType = Literal["oidc", "cas", "ldap"]

# Per type: the config keys accepted, and which of them are required.
_CONFIG_KEYS: dict[str, dict[str, bool]] = {
    "oidc": {
        "issuer": True,
        "client_id": True,
        "scopes": False,
        "username_claim": False,
        "email_claim": False,
        "name_claim": False,
        # The claim that lists the person's groups; set, each sign-in lists
        # them in the organization's user groups of the same names that this
        # provider brought in.
        "groups_claim": False,
        # ``true``: a claimed name with no such group yet creates one.
        "groups_auto_create": False,
        # Only claimed names that start with this count.
        "groups_prefix": False,
    },
    "cas": {
        "server_url": True,
        "email_attr": False,
        "name_attr": False,
    },
    "ldap": {
        "server_url": True,
        "bind_dn": True,
        "user_base_dn": True,
        "user_filter": False,
        "active_filter": False,
        "start_tls": False,
        "subject_attr": False,
        "username_attr": False,
        "email_attr": False,
        "name_attr": False,
        # Directory sync (``/api/orgs/{org_id}/directory-sync``).
        "department_base_dn": False,
        "group_base_dn": False,
        "group_filter": False,
        "group_member_attr": False,
        "group_name_attr": False,
        "external_id_attr": False,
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
    # ``true``: a platform administrator lets the linked accounts sign in
    # through the provider as it points now.
    approve_source: bool | None = None
    # The ``config_fingerprint`` of the provider as the caller read it.
    # Required to switch ``allow_signup`` or ``email_trusted`` on and for
    # ``approve_source``.
    config_fingerprint: str | None = Field(None, max_length=128)


def internal_ok(provider: IdentityProvider) -> bool:
    """Whether *provider* may be reached on a host named in ``SSO_INTERNAL_HOSTS``.

    The list is the operator's word about the instance's own network. An
    organization's provider is configured by the organization's
    administrator, who is not the operator: it stays on public addresses.
    """
    return provider.org_id is None


def callback_url(provider_id: str) -> str:
    """The address the provider sends the browser back to."""
    base = os.environ.get("API_BASE_URL", "http://localhost:8000")
    return f"{base}/api/auth/sso/{provider_id}/callback"


def config_fingerprint(provider: IdentityProvider) -> str:
    """A digest of everything that decides whom the provider vouches for.

    The protocol, every configured address, the client id, the attribute
    mapping and the secret. Whoever switches trust on sends back the digest
    of the provider they looked at; a provider changed since then has
    another one. Keyed with the instance's own key, so the digest says
    nothing about the secret to someone who reads it.
    """
    material = json.dumps(
        {
            "id": provider.id,
            "type": provider.provider_type,
            "config": dict(provider.config or {}),
            "secret": provider.secret or None,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hmac.new(get_credential_key(), material.encode("utf-8"), hashlib.sha256).hexdigest()


# How long the address checks of one save may take in all. Each resolves a
# host name, in a worker thread, so a slow name server delays this request
# only.
_ADDRESS_CHECK_SECONDS = 10.0


async def _check_address(
    provider_type: str, url: str, *, start_tls: bool, instance_wide: bool
) -> None:
    """Raise :class:`ValueError` for an address the provider may not use."""
    if provider_type == "ldap":
        await asyncio.to_thread(
            sso_ldap.check_ldap_url, url, start_tls=start_tls, internal_ok=instance_wide
        )
    else:
        await asyncio.to_thread(check_provider_url, url, internal_ok=instance_wide)


async def _clean_config(
    provider_type: str, config: dict[str, Any], *, instance_wide: bool
) -> dict[str, str]:
    """Validate *config* for *provider_type*; return it with empty values dropped.

    *instance_wide*: the provider belongs to no organization, so its
    addresses may be hosts the operator named in ``SSO_INTERNAL_HOSTS``.
    """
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
            async with asyncio.timeout(_ADDRESS_CHECK_SECONDS):
                await _check_address(
                    provider_type,
                    cleaned[key],
                    start_tls=cleaned.get("start_tls") == "true",
                    instance_wide=instance_wide,
                )
        except TimeoutError as exc:
            raise AppError(
                "identity_provider_url_blocked",
                detail="The address could not be checked in time: its host name did not resolve.",
                detail_args={"field": key},
            ) from exc
        except ValueError as exc:
            raise AppError(
                "identity_provider_url_blocked",
                detail=str(exc),
                detail_args={"field": key},
            ) from exc
    if provider_type == "ldap":
        _check_ldap_config(cleaned)
    if cleaned.get("groups_auto_create", "false") not in ("true", "false"):
        raise AppError(
            "identity_provider_config_invalid",
            detail="groups_auto_create is true or false",
            detail_args={"field": "groups_auto_create"},
        )
    if provider_type == "oidc" and "scopes" in cleaned:
        if "openid" not in cleaned["scopes"].split():
            raise AppError(
                "identity_provider_config_invalid",
                detail="scopes must include openid",
                detail_args={"field": "scopes"},
            )
    return cleaned


def _check_ldap_config(cleaned: dict[str, str]) -> None:
    def refuse(field: str, why: str) -> AppError:
        return AppError(
            "identity_provider_config_invalid", detail=why, detail_args={"field": field}
        )

    if "user_filter" in cleaned:
        try:
            sso_ldap.check_filter_template(cleaned["user_filter"])
        except ValueError as exc:
            raise refuse("user_filter", str(exc)) from exc
    if "active_filter" in cleaned:
        try:
            sso_ldap.check_single_filter(cleaned["active_filter"])
        except ValueError as exc:
            raise refuse("active_filter", str(exc)) from exc
    if "group_filter" in cleaned:
        try:
            sso_ldap.check_single_filter(cleaned["group_filter"])
        except ValueError as exc:
            raise refuse("group_filter", str(exc)) from exc
    if cleaned.get("start_tls", "false") not in ("true", "false"):
        raise refuse("start_tls", "start_tls is true or false")


def _moves(provider: IdentityProvider, config: dict[str, str]) -> bool:
    """Whether *config* would take the stored secret to another host, or off TLS."""
    before = provider.config or {}

    def origins(settings: dict[str, Any]) -> list[tuple[str, str]]:
        parts = [urlsplit(str(settings.get(key) or "")) for key in _URL_KEYS]
        return [(part.scheme.lower(), part.netloc.lower()) for part in parts]

    return origins(before) != origins(config) or (
        before.get("start_tls") == "true" and config.get("start_tls") != "true"
    )


def _refuse_org_email_trust(org_id: str | None, email_trusted: bool | None) -> None:
    """An organization's provider cannot be trusted for addresses, by anyone."""
    if org_id is not None and email_trusted:
        raise AppError(
            "identity_provider_email_trust_instance_only",
            status_code=422,
            detail="Only an instance-wide provider can be trusted for email addresses",
            detail_args={"field": "email_trusted"},
        )


async def _lock_provider_org(db: AsyncSession, provider: IdentityProvider) -> None:
    """Take the provider's organization lock, so that a change of the
    provider and a directory sync or sign-in that writes groups for it
    happen one after the other.

    Taken after the provider's row (FOR NO KEY UPDATE, see :func:`_load`).
    A sign-in takes the organization's lock first and then KEY SHARE on the
    provider's row, by inserting the account's link (``external_identities``)
    and, for an embed key, nothing else that references the provider; KEY
    SHARE does not conflict with NO KEY UPDATE, so the two orders form no
    cycle. Group rows a sign-in or sync writes (``org_units``) name the
    provider without a foreign key and take no lock on it."""
    if provider.org_id is not None:
        from fim_one.web.api.org_structure import _lock_org

        await _lock_org(db, provider.org_id)


async def warn_on_insecure_provider_addresses(db: AsyncSession) -> list[str]:
    """Log the stored OIDC and CAS providers whose address sign-in refuses.

    A provider saved before addresses had to be https still loads, and
    every sign-in through it is refused (:func:`fim_one.web.sso.insecure_transport`).
    The accounts it holds have no other way in, so the operator is told
    which providers to change: one warning naming each provider's id, name
    and organization. Called once at app startup; logging only, never
    raises. Returns the ids it named.
    """
    try:
        rows = (
            await db.execute(
                select(IdentityProvider)
                .where(IdentityProvider.provider_type.in_(("oidc", "cas")))
                .order_by(IdentityProvider.created_at.asc(), IdentityProvider.id.asc())
            )
        ).scalars()
        refused: list[IdentityProvider] = []
        for provider in rows:
            config = provider.config or {}
            key = "issuer" if provider.provider_type == "oidc" else "server_url"
            if insecure_transport(str(config.get(key) or "")) is not None:
                refused.append(provider)
        if refused:
            logger.warning(
                "%d identity provider(s) are stored with an address that does not use "
                "https; sign-in through them is refused until the address is changed "
                "under Admin, Identity Providers: %s",
                len(refused),
                "; ".join(
                    f"id={p.id} name={p.name!r} type={p.provider_type} "
                    f"org={p.org_id or 'instance-wide'}"
                    + ("" if p.is_active else " (switched off)")
                    for p in refused
                ),
            )
        return [p.id for p in refused]
    except Exception:
        logger.exception("Identity provider address check failed (non-fatal)")
        return []


def require_ldap_client() -> None:
    """Refuse an LDAP operation on a deployment without the client library.

    503, with a code of its own: the sign-in method is not available here,
    which is the operator's to fix, not a fault of the request.
    """
    if not sso_ldap.available():
        raise AppError(
            "sso_ldap_unavailable",
            status_code=503,
            detail="LDAP sign-in is not available on this deployment (ldap3 is not installed)",
        )


async def _authorize(org_id: str | None, user: User, db: AsyncSession) -> None:
    """*user* may manage the providers of *org_id* (``None``: the instance's)."""
    if user.is_admin:
        return
    if org_id is None:
        raise AppError("admin_required", status_code=403, detail="Admin access required")
    await require_org_permission(org_id, user, db, perms.IDENTITY_PROVIDERS_MANAGE)


async def _load(
    provider_id: str, user: User, db: AsyncSession, *, for_update: bool = False
) -> IdentityProvider:
    """The provider *user* may manage; with *for_update*, its row locked
    until the transaction ends (PostgreSQL; SQLite takes no row locks).

    The lock is FOR NO KEY UPDATE: a sign-in linking an account inserts an
    ``external_identities`` row, whose foreign key takes KEY SHARE on the
    provider's row. A plain FOR UPDATE would wait for that sign-in, which
    holds the organization's lock this change takes next, and the two would
    deadlock."""
    provider = await db.get(
        IdentityProvider,
        provider_id,
        with_for_update={"key_share": True} if for_update else None,
        populate_existing=for_update,
    )
    # A built-in provider is configured through the environment, not here.
    if provider is None or provider.provider_type in _NOT_HERE:
        raise AppError("identity_provider_not_found", status_code=404)
    if not user.is_admin:
        # Someone with no say over the organization learns nothing about
        # which ids exist.
        if provider.org_id is None:
            raise AppError("identity_provider_not_found", status_code=404)
        try:
            await require_org_permission(provider.org_id, user, db, perms.IDENTITY_PROVIDERS_MANAGE)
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
        "source_approved": source_approved(provider),
        "config_fingerprint": config_fingerprint(provider),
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
        "source_approved": source_approved(provider),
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
        .where(IdentityProvider.provider_type.notin_(_NOT_HERE))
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
    _refuse_org_email_trust(body.org_id, body.email_trusted)

    config = await _clean_config(body.provider_type, body.config, instance_wide=body.org_id is None)
    if body.provider_type == "ldap" and not body.secret:
        # The service account's password: without it nobody can be looked up.
        raise AppError(
            "identity_provider_config_invalid",
            detail="The bind password is required",
            detail_args={"field": "secret"},
        )
    provider = IdentityProvider(
        org_id=body.org_id,
        name=body.name.strip(),
        provider_type=body.provider_type,
        config=config,
        secret=body.secret or None,
        is_active=body.is_active,
        allow_signup=body.allow_signup,
        email_trusted=body.email_trusted,
        approved_source=source_digest(body.provider_type, config),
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
    # Locked while the request decides: an approval and a change of where
    # the provider points cannot interleave (PostgreSQL). SQLite takes no
    # row lock; there the approval is checked again after it is written.
    provider = await _load(provider_id, current_user, db, for_update=True)
    await _lock_provider_org(db, provider)
    before = _audited(provider)
    had_groups_claim = bool((provider.config or {}).get("groups_claim"))
    is_admin = bool(current_user.is_admin)
    switching_on = False
    if is_admin:
        _refuse_org_email_trust(provider.org_id, body.email_trusted)
        switching_on = any(
            getattr(body, flag) and not getattr(provider, flag)
            for flag in ("allow_signup", "email_trusted")
        ) or bool(body.approve_source)
        # Trust is given to the provider the administrator looked at. If
        # someone changed where it points since, the request says so and
        # nothing is switched on.
        if switching_on and not hmac.compare_digest(
            body.config_fingerprint or "", config_fingerprint(provider)
        ):
            raise AppError(
                "identity_provider_config_changed",
                status_code=409,
                detail=(
                    "The provider's configuration is not the one this request was made for. "
                    "Read it again before switching this on."
                ),
            )

    elif body.approve_source:
        raise AppError("identity_provider_flag_requires_admin", status_code=403)

    repointed = False
    # Written whatever this request read of it, like the switches below.
    approved_source: str | None = None
    if body.config is not None:
        cleaned = await _clean_config(
            provider.provider_type, body.config, instance_wide=internal_ok(provider)
        )
        if cleaned != (provider.config or {}):
            if provider.secret and body.secret is None and _moves(provider, cleaned):
                raise AppError(
                    "identity_provider_secret_required",
                    detail=(
                        "The stored secret is kept for the address it was saved with. "
                        "Enter the secret again to use another one."
                    ),
                    detail_args={"field": "secret"},
                )
            standing = source_digest(provider.provider_type, provider.config)
            moved = source_digest(provider.provider_type, cleaned)
            if moved != standing:
                approved_source = moved if is_admin else (provider.approved_source or standing)
            provider.config = cleaned
            repointed = True
    secret_changed = False
    if body.secret == "" and provider.provider_type == "ldap":
        # Without the service account's password the directory would be
        # searched anonymously, if it answered at all.
        raise AppError(
            "identity_provider_config_invalid",
            detail="The bind password is required",
            detail_args={"field": "secret"},
        )
    if body.secret is not None and (body.secret or None) != provider.secret:
        provider.secret = body.secret or None
        secret_changed = True
        repointed = True
    if body.name is not None:
        provider.name = body.name.strip()
    if body.is_active is not None:
        provider.is_active = body.is_active

    if switching_on:
        approved_source = source_digest(provider.provider_type, provider.config)
    written: dict[str, Any] = {}
    if approved_source is not None:
        provider.approved_source = approved_source
        written["approved_source"] = approved_source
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
            written[flag] = False
    if written:
        # Written whatever this request read: an approval that was committed
        # after the row was read does not survive the change.
        await db.flush()
        await db.execute(
            update(IdentityProvider)
            .where(IdentityProvider.id == provider.id)
            .values(**written)
            .execution_options(synchronize_session=False)
        )
    if switching_on:
        # The approval is written; read the row again inside this
        # transaction. A change of where it points that was committed since
        # the row was first read shows here, and nothing is switched on.
        approved = config_fingerprint(provider)
        await db.flush()
        await db.refresh(provider)
        if not hmac.compare_digest(config_fingerprint(provider), approved):
            await db.rollback()
            raise AppError(
                "identity_provider_config_changed",
                status_code=409,
                detail=(
                    "The provider's configuration is not the one this request was made for. "
                    "Read it again before switching this on."
                ),
            )

    changes = diff_changes(before, _audited(provider)) or {}
    if secret_changed:
        changes["secret"] = {"changed": True}
    detail = None
    if had_groups_claim and not (provider.config or {}).get("groups_claim"):
        # The claim no longer decides groups: what it put people in goes.
        from fim_one.web.services.directory_sync import drop_provider_listings

        detail = f"group listings removed: {await drop_provider_listings(db, provider.id)}"
    await _record(
        db,
        current_user,
        actions.IDENTITY_PROVIDER_UPDATE,
        provider,
        changes=changes or None,
        detail=detail,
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

    Accounts stay; their sessions are ended and their API keys deactivated
    (:func:`fim_one.web.services.identity.end_provider_access`): neither a
    session started through the provider nor a key made in one outlives it.
    One that could only sign in through
    this provider gets back in with a code sent to its address, or with a
    password an administrator sets.
    """
    provider = await _load(provider_id, current_user, db)
    await _lock_provider_org(db, provider)
    from fim_one.web.services.directory_sync import drop_provider_listings

    # Group and workspace listings it made go with it; the groups stay.
    listings = await drop_provider_listings(db, provider.id)
    linked_users = select(ExternalIdentity.user_id).where(
        ExternalIdentity.provider_id == provider.id
    )
    links = await db.scalar(select(func.count()).select_from(linked_users.subquery()))
    # Before the links go: afterwards nothing says whose sessions and keys
    # these were.
    keys = await end_provider_access(db, linked_users)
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
        detail=(
            f"type={provider.provider_type}; links removed: {links or 0}; "
            f"accounts signed out: {links or 0}; "
            f"API keys deactivated: {keys}; "
            f"group listings removed: {listings}"
        ),
    )
    await db.delete(provider)
    await db.commit()
    return ApiResponse(data={"deleted": provider_id})


@router.delete("/{provider_id}/links/{user_id}", response_model=ApiResponse)
async def remove_identity_link(
    provider_id: str,
    user_id: str,
    current_user: User = Depends(_require_session_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Remove the link between an account and this provider.

    For whoever manages the provider: a platform administrator, or for an
    organization's provider someone holding its identity-provider point. An
    account the provider holds (see
    :func:`fim_one.web.services.identity.provider_holding`) cannot remove
    the link itself, here or anywhere else (403 ``account_held_by_provider``).

    What goes with the link:

    * the account's sessions end and its API keys are deactivated
      (:func:`fim_one.web.services.identity.end_provider_access`);
    * for an organization's provider, the account's membership of that
      organization, with the subscriptions, credentials, workspace, group
      and department placements held through it. The organization's owner
      stays a member.

    What is left is an account with no link to this provider. If it has a
    password or another sign-in, those work as before. If it has neither,
    the only way in is a code emailed to its address: unlinking hands the
    account, with its content, to whoever reads that mailbox.

    * With a verified address that is what this route is for: the person
      keeps the account, with its memberships and roles, after leaving the
      provider.
    * With an unverified address nothing shows that the mailbox is the
      person's the provider vouched for, so what administrators gave that
      person goes here, at the unlink: platform administrator status, and
      for an instance-wide provider every organization membership the
      account does not own (an organization's provider takes its own
      organization's, as above). The first code accepted for the address
      then closes the rest as for any unproven address
      (``_first_proof_of_address`` in ``web/api/auth.py``).

    To cut a person off instead, disable the account under Admin, Users.

    Refused with 409 ``cannot_unlink_last_admin`` when the account is the
    only active platform administrator and would be left with neither a
    password nor another link.
    """
    from fim_one.db.models.organization import OrgMembership
    from fim_one.web.api.org_structure import _lock_org
    from fim_one.web.services.identity import (
        drop_org_membership,
        identity_of_user,
        provider_holding,
        remove_legacy_bindings,
    )

    provider = await _load(provider_id, current_user, db)
    # The organization's lock before the account's row is written, the order
    # in which the first proof of an address takes them (``web/api/auth.py``).
    await _lock_provider_org(db, provider)
    link = await identity_of_user(db, user_id, provider.id)
    user = await db.get(User, user_id) if link is not None else None
    if link is None or user is None:
        raise AppError("identity_link_not_found", status_code=404)
    if user.id == current_user.id and await provider_holding(db, user) is not None:
        raise AppError(
            "account_held_by_provider",
            status_code=403,
            detail="An account its identity provider holds does not remove its own link",
        )
    other_link = await db.scalar(
        select(ExternalIdentity.id)
        .where(ExternalIdentity.user_id == user.id, ExternalIdentity.id != link.id)
        .limit(1)
    )
    # Left with no password and no other link: a code emailed to the
    # account's address is then the only way in.
    bare = user.password_hash is None and other_link is None
    # Nothing shows that the person the provider vouched for reads the
    # address. What administrators gave that person is not handed on with
    # the mailbox: see the docstring.
    unvouched = bare and not user.email_verified
    leaving: list[str] = [provider.org_id] if provider.org_id is not None else []
    if unvouched and provider.org_id is None:
        leaving = sorted(
            (
                await db.scalars(
                    select(OrgMembership.org_id).where(
                        OrgMembership.user_id == user.id, OrgMembership.role != "owner"
                    )
                )
            ).all()
        )
        # Every organization's lock before any account's row is locked or
        # written, in a fixed order.
        for org_id in leaving:
            await _lock_org(db, org_id)
    if bare and user.is_admin and user.is_active:
        # The rows of the active administrators, locked in the order of
        # their ids until the transaction ends. Two removals that would
        # each leave the other's account as the last administrator run one
        # after the other, and the second counts what the first left. FOR
        # NO KEY UPDATE: rows that reference an administrator can still be
        # added. SQLite has no row locks; a no-op ``UPDATE`` takes the
        # database's write lock instead (as ``_lock_org`` does).
        is_active_admin = (User.is_admin.is_(True), User.is_active.is_(True))
        if db.bind.dialect.name == "sqlite":
            await db.execute(
                update(User)
                .where(*is_active_admin)
                .values(id=User.id)
                .execution_options(synchronize_session=False)
            )
        admins = (
            await db.scalars(
                select(User.id)
                .where(*is_active_admin)
                .order_by(User.id.asc())
                .with_for_update(key_share=True)
            )
        ).all()
        if not any(admin_id != user.id for admin_id in admins):
            raise AppError(
                "cannot_unlink_last_admin",
                status_code=409,
                detail=(
                    "This is the only active platform administrator and the link is its "
                    "only sign-in. Set a password for it or make another administrator first."
                ),
            )
    await db.delete(link)
    await remove_legacy_bindings(db, user.id, provider.provider_type)
    keys = await end_provider_access(db, [user.id])
    notes = ""
    if unvouched and user.is_admin:
        user.is_admin = False
        notes += "; administrator status removed (address unverified, no other sign-in)"
        await audit.record(
            "user.revoke_admin",
            actor=audit.actor_of(current_user),
            org_id=provider.org_id,
            target_type="user",
            target_id=user.id,
            target_label=user.username or user.email,
            detail=(
                "identity provider link removed by an administrator; "
                "address unverified, no other sign-in"
            ),
            db=db,
        )
    left = 0
    for org_id in leaving:
        # The place in the organization was given to the person the
        # provider vouched for.
        role = await drop_org_membership(db, org_id, user.id)
        if role is None:
            continue
        left += 1
        await audit.record(
            actions.ORG_MEMBER_REMOVE,
            actor=audit.actor_of(current_user),
            org_id=org_id,
            target_type="user",
            target_id=user.id,
            target_label=user.username or user.email,
            detail=f"role={role}; identity provider link removed by an administrator",
            db=db,
        )
    if left:
        notes += f"; organization memberships removed: {left}"
    await audit.record(
        actions.AUTH_OAUTH_UNBIND,
        actor=audit.actor_of(current_user),
        org_id=provider.org_id,
        target_type="user",
        target_id=user.id,
        target_label=user.username or user.email,
        detail=(
            f"provider={provider.name} ({provider.provider_type}), removed by an administrator; "
            f"API keys deactivated: {keys}{notes}"
        ),
        db=db,
    )
    await db.commit()
    return ApiResponse(data={"removed": True})


@router.post("/{provider_id}/test", response_model=ApiResponse)
async def test_identity_provider(
    provider_id: str,
    current_user: User = Depends(_require_session_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Reach the provider with the stored configuration; nobody is signed in."""
    provider = await _load(provider_id, current_user, db)
    config = dict(provider.config or {})
    if provider.provider_type == "ldap":
        require_ldap_client()
    try:
        if provider.provider_type == "oidc":
            meta = await oidc_discover(
                str(config.get("issuer", "")), fresh=True, internal_ok=internal_ok(provider)
            )
            result: dict[str, Any] = {
                "ok": True,
                "issuer": meta.get("issuer"),
                "single_logout": bool(meta.get("end_session_endpoint")),
            }
        elif provider.provider_type == "ldap":
            entries = await asyncio.to_thread(
                sso_ldap.probe, config, provider.secret, internal_ok=internal_ok(provider)
            )
            result = {"ok": True, "entries": entries}
        else:
            await cas_probe(config, internal_ok=internal_ok(provider))
            result = {"ok": True}
    except SSOError as exc:
        result = {"ok": False, "error": exc.code, "detail": exc.detail[:300]}
    return ApiResponse(data=result)


@router.post("/{provider_id}/sync", response_model=ApiResponse)
async def sync_identity_provider(
    provider_id: str,
    current_user: User = Depends(_require_session_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Check every linked account against the directory (LDAP).

    An account whose entry is gone, moved out of the base or no longer
    passes the active filter is disabled here, its sessions are ended and
    its API keys deactivated (they stay off if the account is enabled again);
    the others get their link's address and name refreshed. Platform
    administrators are never disabled this way. Nothing is created: a new
    person in the directory gets an account at their first sign-in.

    Disabling an account reaches beyond the provider's organization, so
    this is for platform administrators only. If the directory cannot be
    asked, or returns no user entry at all, nothing is changed.
    """
    if not current_user.is_admin:
        raise AppError("admin_required", status_code=403, detail="Admin access required")
    provider = await _load(provider_id, current_user, db)
    if provider.provider_type != "ldap":
        raise AppError("identity_provider_sync_unsupported")
    require_ldap_client()

    links = list(
        (
            await db.execute(
                select(ExternalIdentity).where(ExternalIdentity.provider_id == provider.id)
            )
        )
        .scalars()
        .all()
    )
    try:
        found = await asyncio.to_thread(
            sso_ldap.lookup_subjects,
            dict(provider.config or {}),
            provider.secret,
            [link.subject for link in links],
            internal_ok=internal_ok(provider),
        )
    except SSOError as exc:
        raise AppError(
            "identity_provider_unreachable", status_code=502, detail=exc.detail[:300]
        ) from exc

    now = datetime.now(UTC)
    disabled: list[str] = []
    missing = 0
    for link in links:
        entry = found.get(link.subject)
        link.last_synced_at = now
        if entry is not None:
            if entry.email:
                link.email = entry.email
            if entry.display_name:
                link.display_name = entry.display_name[:100]
            continue
        missing += 1
        user = await db.get(User, link.user_id)
        if user is None or not user.is_active or user.is_admin:
            continue
        user.is_active = False
        keys = await end_provider_access(db, [user.id], now=now)
        disabled.append(user.id)
        await audit.record(
            "user.disable",
            actor=audit.actor_of(current_user),
            org_id=provider.org_id,
            target_type="user",
            target_id=user.id,
            target_label=user.username or user.email,
            detail=(
                f"identity provider sync: no longer in {provider.name}; "
                f"API keys deactivated: {keys}"
            ),
            db=db,
        )
    await _record(
        db,
        current_user,
        actions.IDENTITY_PROVIDER_SYNC,
        provider,
        detail=f"checked {len(links)}, missing {missing}, disabled {len(disabled)}",
    )
    await db.commit()
    return ApiResponse(
        data={"checked": len(links), "missing": missing, "disabled": len(disabled)}
    )
