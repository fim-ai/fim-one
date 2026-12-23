"""Sign-in through a configured identity provider (OIDC, CAS, LDAP).

The browser is sent to the provider and comes back to one fixed address per
provider; from there it is only ever redirected to the frontend's own
callback page, so no request parameter decides where a session lands.

What ties the return to the browser that left: a random ``state`` kept in an
encrypted, HTTP-only cookie next to the OIDC nonce and the PKCE verifier. A
return without the cookie, or with another state, signs nobody in.

Leaving for the provider is something the person does on the sign-in page:
a ``POST`` whose ``Origin`` (or ``Referer``) is the frontend's. A link from
elsewhere cannot start a sign-in, so nobody can be walked into an account
that someone else's provider chose for them.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import unicodedata
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from fim_one.core.audit import actions
from fim_one.core.audit import writer as audit
from fim_one.core.audit.events import Actor
from fim_one.core.security.encryption import get_credential_key
from fim_one.db import get_session
from fim_one.db.models import User
from fim_one.db.models.identity import (
    BUILTIN_PROVIDER_TYPES,
    EMBED_PROVIDER_TYPE,
    ExternalIdentity,
    IdentityProvider,
)
from fim_one.db.models.organization import Organization, OrgMembership
from fim_one.web import sso_ldap
from fim_one.web.api.identity_providers import callback_url, internal_ok, require_ldap_client
from fim_one.web.api.oauth import _finish_sign_in, _get_frontend_url, _require_session_user
from fim_one.web.audit_events import label_of, record_account
from fim_one.web.auth import (
    start_session,
)
from fim_one.web.exceptions import AppError
from fim_one.web.schemas.auth import TokenResponse
from fim_one.web.services.address_lock import lock_address
from fim_one.web.services.default_plan import get_default_plan_id
from fim_one.web.services.identity import (
    end_local_sessions,
    find_identity,
    identity_of_user,
    link_identity,
    source_approved,
)
from fim_one.web.services.user_deletion import is_reserved_username
from fim_one.web.services.verification_codes import claim_from_window, release_to_window
from fim_one.web.sso import (
    SSOError,
    SSOIdentity,
    cas_login_url,
    cas_logout_url,
    cas_validate,
    checked_identity,
    new_pkce_pair,
    oidc_authorize_url,
    oidc_discover,
    oidc_end_session_url,
    oidc_exchange,
    oidc_verify_logout_token,
    parse_cas_logout_request,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth/sso", tags=["sso"])

# Types whose sign-in is a redirect to the provider and back.
REDIRECT_PROVIDER_TYPES = ("oidc", "cas")

_FLOW_COOKIE = "fim_sso_flow"
_FLOW_TTL_SECONDS = 600
_COOKIE_PATH = "/api/auth/sso"
_USERNAME_UNSAFE = re.compile(r"[^A-Za-z0-9_.-]+")
# Names a provider may not give an account it creates: they read as the
# instance's own. Compared with case folded.
_RESERVED_USERNAMES = frozenset(
    {
        "admin",
        "administrator",
        "root",
        "system",
        "sysadmin",
        "superuser",
        "support",
        "security",
        "operator",
        "owner",
        "moderator",
        "staff",
        "official",
        "postmaster",
        "webmaster",
        "noreply",
        "no-reply",
        "fim",
        "fimone",
        "fim-one",
        "fim_one",
    }
)
# How many accounts one provider may create in an hour. Past it, a first
# sign-in through that provider is refused until the hour has moved on;
# people whose accounts are already linked sign in as before.
SIGNUPS_PER_PROVIDER_HOUR = 30
# The largest body an upstream logout notice may have.
_MAX_LOGOUT_BODY = 64 * 1024


class SignInRefused(Exception):
    """The provider vouched for someone this instance does not sign in."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def sign_in_method(provider: IdentityProvider) -> str:
    """How a sign-in through *provider* is named in the sign-in history."""
    return f"sso:{provider.provider_type}"


# ---------------------------------------------------------------------------
# The flow cookie
# ---------------------------------------------------------------------------


def _seal_flow(flow: dict[str, str]) -> str:
    return Fernet(get_credential_key()).encrypt(json.dumps(flow).encode("utf-8")).decode("ascii")


def _open_flow(request: Request, provider_id: str, state: str | None) -> dict[str, str] | None:
    """The flow this browser started for *provider_id*, if *state* is its state."""
    sealed = request.cookies.get(_FLOW_COOKIE)
    if not sealed or not state:
        return None
    try:
        raw = Fernet(get_credential_key()).decrypt(sealed.encode("ascii"), ttl=_FLOW_TTL_SECONDS)
        flow = json.loads(raw)
    except (InvalidToken, ValueError):
        return None
    if not isinstance(flow, dict) or flow.get("provider") != provider_id:
        return None
    if not secrets.compare_digest(str(flow.get("state", "")), state):
        return None
    return {str(k): str(v) for k, v in flow.items()}


def _cookie_secure() -> bool:
    return os.environ.get("API_BASE_URL", "").lower().startswith("https://")


def _drop_flow_cookie(response: RedirectResponse) -> RedirectResponse:
    response.delete_cookie(_FLOW_COOKIE, path=_COOKIE_PATH)
    return response


def _failed(code: str = "sso_failed", *, status_code: int = 302) -> RedirectResponse:
    return _drop_flow_cookie(
        RedirectResponse(
            url=f"{_get_frontend_url()}/auth/callback?{urlencode({'error': code})}",
            status_code=status_code,
        )
    )


def _origin_of(url: str) -> str | None:
    """``scheme://host[:port]`` of *url*, lower case; ``None`` when it has none."""
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.netloc or "@" in parsed.netloc:
        return None
    return f"{parsed.scheme}://{parsed.netloc}".lower()


def _frontend_origins() -> frozenset[str]:
    """The origins the sign-in page is served from: ``FRONTEND_URL`` and ``CORS_ORIGINS``."""
    listed = [_get_frontend_url(), *os.environ.get("CORS_ORIGINS", "").split(",")]
    return frozenset(o for o in (_origin_of(item) for item in listed if item.strip()) if o)


def _started_on_the_sign_in_page(request: Request) -> bool:
    """Whether the request was sent by a page of this site's frontend.

    Judged by ``Origin`` when the browser sent one (``null`` included, which
    is nobody's), else by ``Referer``. A request that carries neither is
    not a browser submitting the sign-in page's form.
    """
    origin = request.headers.get("origin")
    source = origin if origin is not None else request.headers.get("referer")
    return bool(source) and _origin_of(str(source)) in _frontend_origins()


# ---------------------------------------------------------------------------
# Providers offered on the sign-in page
# ---------------------------------------------------------------------------


async def _sign_in_provider(db: AsyncSession, provider_id: str) -> IdentityProvider | None:
    """A configured provider that is switched on, with its organization switched on."""
    provider = await db.get(IdentityProvider, provider_id)
    if (
        provider is None
        or not provider.is_active
        or provider.provider_type in BUILTIN_PROVIDER_TYPES
        or provider.provider_type == EMBED_PROVIDER_TYPE
    ):
        return None
    if provider.org_id is not None:
        org = await db.get(Organization, provider.org_id)
        if org is None or not org.is_active:
            return None
    return provider


@router.get("/providers")
async def list_sign_in_providers(
    org: str | None = None,
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> dict[str, Any]:
    """The providers the sign-in page offers.

    Instance-wide providers always; an organization's providers when the
    page was opened for that organization (``?org=<slug>``).
    """
    stmt = (
        select(IdentityProvider)
        .where(
            IdentityProvider.is_active.is_(True),
            IdentityProvider.provider_type.notin_(BUILTIN_PROVIDER_TYPES),
            # An embed key's users come only through their host system.
            IdentityProvider.provider_type != EMBED_PROVIDER_TYPE,
        )
        # Instance-wide providers first, then by name: the same order on every load.
        .order_by(
            IdentityProvider.org_id.isnot(None),
            IdentityProvider.name.asc(),
            IdentityProvider.id.asc(),
        )
    )
    org_id: str | None = None
    if org:
        org_id = (
            await db.execute(
                select(Organization.id).where(
                    Organization.slug == org, Organization.is_active.is_(True)
                )
            )
        ).scalar_one_or_none()
    if org_id is not None:
        stmt = stmt.where(
            IdentityProvider.org_id.is_(None) | (IdentityProvider.org_id == org_id)
        )
    else:
        stmt = stmt.where(IdentityProvider.org_id.is_(None))
    providers = (await db.execute(stmt)).scalars().all()
    # A directory cannot be asked without the client library: not offered.
    ldap_available = sso_ldap.available()
    return {
        "providers": [
            {"id": p.id, "name": p.name, "type": p.provider_type}
            for p in providers
            if p.provider_type != "ldap" or ldap_available
        ]
    }


# ---------------------------------------------------------------------------
# Leaving for the provider
# ---------------------------------------------------------------------------


@router.post("/{provider_id}/authorize")
async def authorize(
    provider_id: str,
    request: Request,
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> RedirectResponse:
    """Start a sign-in: the sign-in page's form posts here and is sent on (303).

    ``GET`` is not served (405), and a ``POST`` from another site is turned
    back before anything is looked up or any cookie is set.
    """
    if not _started_on_the_sign_in_page(request):
        logger.warning(
            "SSO authorize for provider %s refused: Origin %r, Referer %r are not the frontend "
            "(FRONTEND_URL, CORS_ORIGINS)",
            provider_id,
            request.headers.get("origin"),
            (request.headers.get("referer") or "")[:200],
        )
        return _failed("sso_origin_refused", status_code=303)
    provider = await _sign_in_provider(db, provider_id)
    if provider is None or provider.provider_type not in REDIRECT_PROVIDER_TYPES:
        return _failed("sso_provider_unavailable", status_code=303)
    if not source_approved(provider):
        # Nobody is sent to an address no platform administrator approved.
        return _failed("sso_provider_unapproved", status_code=303)
    config = dict(provider.config or {})
    state = secrets.token_urlsafe(32)
    flow = {"provider": provider.id, "state": state}

    try:
        if provider.provider_type == "oidc":
            meta = await oidc_discover(
                str(config.get("issuer", "")), internal_ok=internal_ok(provider)
            )
            verifier, challenge = new_pkce_pair()
            nonce = secrets.token_urlsafe(32)
            flow.update(nonce=nonce, verifier=verifier)
            url = oidc_authorize_url(
                meta,
                config,
                redirect_uri=callback_url(provider.id),
                state=state,
                nonce=nonce,
                code_challenge=challenge,
            )
        else:
            url = cas_login_url(str(config.get("server_url", "")), _cas_service(provider, state))
    except SSOError as exc:
        logger.warning("SSO authorize failed for provider %s: %s", provider.id, exc.detail)
        return _failed(exc.code, status_code=303)

    response = RedirectResponse(url=url, status_code=303)
    response.set_cookie(
        _FLOW_COOKIE,
        _seal_flow(flow),
        max_age=_FLOW_TTL_SECONDS,
        path=_COOKIE_PATH,
        httponly=True,
        secure=_cookie_secure(),
        samesite="lax",
    )
    return response


def _cas_service(provider: IdentityProvider, state: str) -> str:
    """The service address of one CAS sign-in: the callback, carrying its state.

    CAS has no state parameter of its own; the ticket is issued for this
    exact address and validated against it again.
    """
    return f"{callback_url(provider.id)}?{urlencode({'state': state})}"


# ---------------------------------------------------------------------------
# Coming back
# ---------------------------------------------------------------------------


@router.get("/{provider_id}/callback")
async def callback(
    provider_id: str,
    request: Request,
    code: str | None = None,
    state: str | None = None,
    ticket: str | None = None,
    error: str | None = None,
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> RedirectResponse:
    flow = _open_flow(request, provider_id, state)
    if flow is None:
        logger.warning("SSO callback for provider %s without a matching flow", provider_id)
        return _failed()
    provider = await _sign_in_provider(db, provider_id)
    if provider is None or provider.provider_type not in REDIRECT_PROVIDER_TYPES:
        return _failed("sso_provider_unavailable")
    if not source_approved(provider):
        return _failed("sso_provider_unapproved")
    if error:
        logger.warning("SSO provider %s answered with an error: %s", provider.id, error[:200])
        return _failed()
    config = dict(provider.config or {})

    try:
        if provider.provider_type == "oidc":
            if not code:
                return _failed()
            meta = await oidc_discover(
                str(config.get("issuer", "")), internal_ok=internal_ok(provider)
            )
            identity = await oidc_exchange(
                meta,
                config,
                provider.secret,
                code=code,
                redirect_uri=callback_url(provider.id),
                code_verifier=flow.get("verifier", ""),
                nonce=flow.get("nonce", ""),
                internal_ok=internal_ok(provider),
            )
        else:
            if not ticket:
                return _failed()
            identity = await cas_validate(
                config,
                service=_cas_service(provider, flow["state"]),
                ticket=ticket,
                internal_ok=internal_ok(provider),
            )
    except SSOError as exc:
        logger.warning("SSO sign-in failed at provider %s: %s", provider.id, exc.detail)
        return _failed(exc.code)

    return _drop_flow_cookie(await sign_in_with_identity(db, provider, identity))


# ---------------------------------------------------------------------------
# Who the identity is here
# ---------------------------------------------------------------------------


async def _free_username(db: AsyncSession, wanted: str | None, provider: IdentityProvider) -> str:
    base = _USERNAME_UNSAFE.sub("_", wanted or "").strip("_.-")[:40]
    if len(base) < 2 or is_reserved_username(base) or base.casefold() in _RESERVED_USERNAMES:
        base = f"{provider.provider_type}_user"
    username, suffix = base, 0
    while (
        await db.execute(select(User.id).where(User.username == username))
    ).scalar_one_or_none() is not None:
        suffix += 1
        username = f"{base}_{suffix}"
    return username


async def _join_org(db: AsyncSession, provider: IdentityProvider, user: User) -> None:
    """Make *user* a member of the provider's organization, if it has one."""
    if provider.org_id is None:
        return
    existing = (
        await db.execute(
            select(OrgMembership.id).where(
                OrgMembership.org_id == provider.org_id, OrgMembership.user_id == user.id
            )
        )
    ).scalar_one_or_none()
    if existing is None:
        db.add(OrgMembership(org_id=provider.org_id, user_id=user.id, role="member"))


async def resolve_user(
    db: AsyncSession, provider: IdentityProvider, identity: SSOIdentity, *, source: str = "login"
) -> User:
    """The local user *identity* is, linking or creating one where allowed.

    In order: the existing (provider, subject) link; then, for an
    instance-wide provider only, an existing account with the same address,
    when the provider says the address is verified and a platform
    administrator marked the provider as trusted for that; a new account,
    only when the provider is allowed to create accounts.

    An organization's provider is never matched to an existing account by
    address: what it says about an address is the word of the organization's
    administrator, and anyone can be one. It signs in the accounts it
    created and nothing else; an address another account already holds is
    refused, not merged and not given a second account.
    Nobody is signed in while a change of where the provider points waits for
    a platform administrator (:func:`fim_one.web.services.identity.source_approved`).
    Otherwise :class:`SignInRefused`. Nothing is committed here.
    """
    try:
        # Each protocol client checks what it returns; this is for an
        # identity that reached here another way.
        identity = checked_identity(identity)
    except SSOError as exc:
        raise SignInRefused(exc.code) from exc
    if not source_approved(provider):
        raise SignInRefused("sso_provider_unapproved")
    now = datetime.now(UTC)
    link = await find_identity(db, provider.id, identity.subject)
    if link is not None:
        user = (await db.execute(select(User).where(User.id == link.user_id))).scalar_one()
        if identity.email:
            link.email = identity.email
        if identity.display_name:
            link.display_name = identity.display_name[:100]
        _stamp(link, identity, now, source)
        return user

    if provider.allow_signup and identity.email:
        # A registration or another first sign-in for the address may be
        # under way; whoever comes second finds the first one's account.
        await lock_address(db, identity.email)

    address_counts = (
        provider.org_id is None
        and bool(identity.email)
        and identity.email_verified
        and provider.email_trusted
    )
    user_or_none: User | None = None
    if address_counts and identity.email:
        user_or_none = (
            await db.execute(
                select(User)
                .where(
                    func.lower(User.email) == identity.email.lower(),
                    User.email_verified.is_(True),
                )
                .order_by(User.created_at.asc(), User.id.asc())
                .limit(1)
            )
        ).scalars().first()
        if user_or_none is not None and (
            await identity_of_user(db, user_or_none.id, provider.id) is not None
        ):
            # The account is already another subject of this provider.
            raise SignInRefused("sso_account_conflict")

    if user_or_none is None:
        if not provider.allow_signup:
            raise SignInRefused("sso_account_not_found")
        if not identity.email:
            raise SignInRefused("sso_email_required")
        if provider.org_id is not None and (
            await db.execute(
                select(User.id).where(func.lower(User.email) == identity.email.lower()).limit(1)
            )
        ).scalar_one_or_none() is not None:
            # Proven or not, the address is another account's.
            raise SignInRefused("sso_email_taken")
        if await _signups_in_the_last_hour(db, provider, now) >= SIGNUPS_PER_PROVIDER_HOUR:
            raise SignInRefused("sso_signup_limited")
        user_or_none = User(
            username=await _free_username(db, identity.username, provider),
            display_name=(identity.display_name or None) and str(identity.display_name)[:50],
            password_hash=None,
            email=identity.email,
            # An address counts as proven only on the same terms on which it
            # would have been matched to an existing account.
            email_verified=address_counts,
            plan_id=await get_default_plan_id(db),
        )
        db.add(user_or_none)
        await db.flush()
        await audit.record(
            actions.AUTH_SSO_SIGNUP,
            actor=Actor(
                user_id=user_or_none.id,
                label=user_or_none.username or user_or_none.email,
                kind="user",
            ),
            org_id=provider.org_id,
            target_type="user",
            target_id=user_or_none.id,
            target_label=user_or_none.username or user_or_none.email,
            detail=f"provider={provider.name} ({provider.provider_type})",
            db=db,
        )

    user = user_or_none
    link = link_identity(
        db,
        user_id=user.id,
        provider=provider,
        subject=identity.subject,
        source=source,
        email=identity.email,
        display_name=identity.display_name,
    )
    _stamp(link, identity, now, source)
    await _join_org(db, provider, user)
    await db.flush()
    return user


async def _signups_in_the_last_hour(
    db: AsyncSession, provider: IdentityProvider, now: datetime
) -> int:
    """Accounts created in the last hour that are linked to *provider*.

    Counted, not reserved: sign-ins that arrive together may each see the
    same count, so the limit can be passed by as many as arrive at once.
    """
    return int(
        await db.scalar(
            select(func.count())
            .select_from(ExternalIdentity)
            .join(User, User.id == ExternalIdentity.user_id)
            .where(
                ExternalIdentity.provider_id == provider.id,
                User.created_at >= now - timedelta(hours=1),
            )
        )
        or 0
    )


async def record_refusal(
    db: AsyncSession, code: str, *, provider_id: str, provider_name: str, org_id: str | None
) -> None:
    """What a refused sign-in leaves in the audit log, beyond the sign-in history.

    Only a provider over its hourly number of new accounts is recorded:
    that is for the administrators to see. Called after the rollback, with
    what was read of the provider before it. Committed here.
    """
    if code != "sso_signup_limited":
        return
    await audit.record(
        actions.AUTH_SSO_SIGNUP_LIMITED,
        actor=audit.system_actor("identity-provider"),
        org_id=org_id,
        target_type="identity_provider",
        target_id=provider_id,
        target_label=provider_name,
        detail=f"more than {SIGNUPS_PER_PROVIDER_HOUR} accounts in an hour; first sign-in refused",
        db=db,
    )
    await db.commit()


def _stamp(link: Any, identity: SSOIdentity, now: datetime, source: str) -> None:
    if source == "sync":
        link.last_synced_at = now
        return
    link.last_login_at = now
    link.session_ref = identity.session_ref
    link.id_token_hint = identity.id_token


async def sign_in_with_identity(
    db: AsyncSession, provider: IdentityProvider, identity: SSOIdentity
) -> RedirectResponse:
    """Sign the browser in as whoever *identity* is here, or say why not."""
    method = sign_in_method(provider)
    # Read now: after a rollback the provider's attributes are expired.
    provider_id, provider_name, org_id = provider.id, provider.name, provider.org_id
    if _claims_groups(provider) and org_id is not None:
        # Before any row of the sign-in is written: deleting the provider
        # takes this lock and then the links (through their cascade), and
        # the groups below take it after the link is stamped. Taken here,
        # both go organization first, links second.
        from fim_one.web.api.org_structure import _lock_org

        await _lock_org(db, org_id)
    try:
        user = await resolve_user(db, provider, identity)
    except SignInRefused as refused:
        email = identity.email
        await db.rollback()
        await audit.record_login(
            user_id=None,
            username=None,
            email=email,
            success=False,
            method=method,
            failure_reason=refused.code,
            db=db,
        )
        await db.commit()
        await record_refusal(
            db, refused.code, provider_id=provider_id, provider_name=provider_name, org_id=org_id
        )
        return _failed(refused.code)
    await _list_in_claimed_groups(db, provider, user, identity)
    return await _finish_sign_in(db, user, method, _get_frontend_url())


def _claims_groups(provider: IdentityProvider) -> bool:
    """An organization's OIDC provider with a groups claim configured."""
    return (
        provider.provider_type == "oidc"
        and provider.org_id is not None
        and bool(str((provider.config or {}).get("groups_claim") or "").strip())
    )


async def _list_in_claimed_groups(
    db: AsyncSession, provider: IdentityProvider, user: User, identity: SSOIdentity
) -> None:
    """An OIDC provider of an organization with a groups claim: list the
    person in the groups of those names that this provider brought in
    (creating missing ones only with ``groups_auto_create``), and in no
    other group this provider listed them in. Nothing for anyone else."""
    if not _claims_groups(provider) or provider.org_id is None:
        return
    claim = str((provider.config or {}).get("groups_claim") or "").strip()
    from fim_one.web.api.org_structure import _lock_org
    from fim_one.web.services import directory_sync

    config = provider.config or {}
    names = directory_sync.claimed_groups(
        identity.attributes or {}, claim, str(config.get("groups_prefix") or "")
    )
    await _lock_org(db, provider.org_id)
    counts = await directory_sync.apply_oidc_groups(
        db,
        provider.org_id,
        provider.id,
        user.id,
        names,
        create=str(config.get("groups_auto_create") or "") == "true",
    )
    if counts.changed():
        await audit.record(
            actions.ORG_DIRECTORY_SYNC,
            actor=Actor(user_id=user.id, label=user.username or user.email, kind="user"),
            org_id=provider.org_id,
            target_type="identity_provider",
            target_id=provider.id,
            target_label=provider.name,
            detail=counts.detail("oidc sign-in"),
            db=db,
        )


# ---------------------------------------------------------------------------
# Signing out
# ---------------------------------------------------------------------------


@router.post("/logout")
async def logout(
    current_user: User = Depends(_require_session_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> dict[str, Any]:
    """Sign out here and say where the provider's own session ends.

    The account's sessions here are ended. If the account signed in through
    a provider that has a logout address (an OIDC ``end_session_endpoint``,
    a CAS ``/logout``), ``logout_url`` is where the browser goes next; the
    provider sends it back to the sign-in page.
    """
    user = (await db.execute(select(User).where(User.id == current_user.id))).scalar_one()
    rows = (
        await db.execute(
            select(ExternalIdentity, IdentityProvider)
            .join(IdentityProvider, IdentityProvider.id == ExternalIdentity.provider_id)
            .where(
                ExternalIdentity.user_id == user.id,
                IdentityProvider.provider_type.notin_(BUILTIN_PROVIDER_TYPES),
                ExternalIdentity.session_ref.isnot(None)
                | ExternalIdentity.id_token_hint.isnot(None),
            )
            .order_by(ExternalIdentity.last_login_at.desc())
        )
    ).all()

    back_to = f"{_get_frontend_url()}/login"
    logout_url: str | None = None
    signed_out_of: list[str] = []
    for link, provider in rows:
        if logout_url is None:
            config = dict(provider.config or {})
            try:
                if provider.provider_type == "oidc":
                    meta = await oidc_discover(
                        str(config.get("issuer", "")), internal_ok=internal_ok(provider)
                    )
                    logout_url = oidc_end_session_url(
                        meta,
                        config,
                        id_token_hint=link.id_token_hint,
                        post_logout_redirect_uri=back_to,
                    )
                elif provider.provider_type == "cas":
                    logout_url = cas_logout_url(str(config.get("server_url", "")), back_to)
            except SSOError as exc:
                # The provider cannot be asked; signing out here still happens.
                logger.warning("SSO logout: provider %s unavailable: %s", provider.id, exc.detail)
        link.session_ref = None
        link.id_token_hint = None
        signed_out_of.append(provider.name)

    end_local_sessions(user)
    await record_account(
        db,
        user,
        actions.AUTH_SESSIONS_REVOKE,
        detail="signed out" + (f"; provider={', '.join(signed_out_of)}" if signed_out_of else ""),
    )
    await db.commit()
    return {"logout_url": logout_url}


async def _upstream_logout(
    db: AsyncSession, provider: IdentityProvider, links: list[ExternalIdentity], how: str
) -> int:
    """End the sessions of the accounts behind *links*; return how many accounts.

    A sign-out, as the account's own: the provider says a session ended,
    which it also says when the person signed out here or of another
    application. API keys stay as they are.
    """
    ended = 0
    for link in links:
        user = await db.get(User, link.user_id)
        link.session_ref = None
        link.id_token_hint = None
        if user is None:
            continue
        end_local_sessions(user)
        ended += 1
        await audit.record(
            actions.AUTH_SSO_LOGOUT,
            actor=audit.system_actor("identity-provider"),
            org_id=provider.org_id,
            target_type="user",
            target_id=user.id,
            target_label=label_of(user),
            detail=f"{how}; provider={provider.name} ({provider.provider_type})",
            db=db,
        )
    await db.commit()
    return ended


async def _form_field(request: Request, name: str) -> str | None:
    """One field of a small ``application/x-www-form-urlencoded`` body."""
    body = await request.body()
    if len(body) > _MAX_LOGOUT_BODY:
        return None
    try:
        values = parse_qs(body.decode("utf-8")).get(name)
    except UnicodeDecodeError:
        return None
    return values[0] if values else None


@router.post("/{provider_id}/backchannel-logout")
async def backchannel_logout(
    provider_id: str,
    request: Request,
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> JSONResponse:
    """OpenID Connect Back-Channel Logout: the provider says a session ended.

    The caller is not signed in; what it says counts because the logout
    token is signed by the provider's keys for this client.
    """
    no_store = {"Cache-Control": "no-store"}
    refused = JSONResponse({"error": "invalid_request"}, status_code=400, headers=no_store)
    provider = await db.get(IdentityProvider, provider_id)
    logout_token = await _form_field(request, "logout_token")
    if provider is None or provider.provider_type != "oidc" or not logout_token:
        return refused
    config = dict(provider.config or {})
    try:
        meta = await oidc_discover(
            str(config.get("issuer", "")), internal_ok=internal_ok(provider)
        )
        subject, session = await oidc_verify_logout_token(
            meta, config, logout_token, internal_ok=internal_ok(provider)
        )
    except SSOError as exc:
        logger.warning("Back-channel logout refused for provider %s: %s", provider.id, exc.detail)
        return refused

    links: list[ExternalIdentity] = []
    if subject:
        link = await find_identity(db, provider.id, subject)
        if link is not None:
            links.append(link)
    elif session:
        links = list(
            (
                await db.execute(
                    select(ExternalIdentity).where(
                        ExternalIdentity.provider_id == provider.id,
                        ExternalIdentity.session_ref == session,
                    )
                )
            )
            .scalars()
            .all()
        )
    else:
        return refused
    await _upstream_logout(db, provider, links, "back-channel logout")
    return JSONResponse({}, headers=no_store)


@router.post("/{provider_id}/callback")
async def cas_single_logout(
    provider_id: str,
    request: Request,
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> JSONResponse:
    """CAS single logout: the server posts the service ticket whose session ended.

    The ticket is the proof: it was issued to one browser for one sign-in
    here and is known only to the CAS server and this instance.
    """
    provider = await db.get(IdentityProvider, provider_id)
    document = await _form_field(request, "logoutRequest")
    ticket = parse_cas_logout_request(document) if document else None
    if provider is None or provider.provider_type != "cas" or not ticket:
        return JSONResponse({})
    links = list(
        (
            await db.execute(
                select(ExternalIdentity).where(
                    ExternalIdentity.provider_id == provider.id,
                    ExternalIdentity.session_ref == ticket[:255],
                )
            )
        )
        .scalars()
        .all()
    )
    await _upstream_logout(db, provider, links, "CAS single logout")
    return JSONResponse({})


# ---------------------------------------------------------------------------
# LDAP: a username and a password, checked by the directory
# ---------------------------------------------------------------------------


def _folded(text: str) -> str:
    """*text* as an attempt counter keys it: compatibility forms and case folded."""
    return unicodedata.normalize("NFKC", text).casefold().strip()


class LdapSignInRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=255)
    password: str = Field(..., min_length=1, max_length=1000)


@router.post("/{provider_id}/ldap", response_model=None)
async def ldap_sign_in(
    provider_id: str,
    body: LdapSignInRequest,
    request: Request,
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> TokenResponse | JSONResponse:
    """Sign in with a directory username and password.

    Answers like the password sign-in: tokens, or the 2FA hand-off for an
    account with a second factor. Failed attempts are limited per client
    address (shared with the password sign-in), per username at this
    provider and per directory entry; over a limit the answer is the one
    for a wrong password. So is every other attempt that does not sign in,
    whether the name is unknown, the password wrong, or the bind failed for
    another reason. Only a directory that cannot be asked at all answers
    differently (502), and that says nothing about the name.
    """
    from fim_one.web.api.auth import (
        _account_password_rule,
        _admit_password_attempt_from_client,
        _build_token_response,
        _create_2fa_temp_token,
        _record_login,
    )

    ip_unit = await _admit_password_attempt_from_client(db, request)
    provider = await _sign_in_provider(db, provider_id)
    if provider is None or provider.provider_type != "ldap":
        raise AppError("sso_provider_unavailable", status_code=404)
    if not sso_ldap.available():
        # Not an attempt: the directory cannot be asked from this deployment.
        if ip_unit is not None:
            await release_to_window(db, ip_unit)
            await db.commit()
        require_ldap_client()
    if not source_approved(provider):
        # Before the directory is asked: whoever runs the new one would be
        # handed the password. Not an attempt either.
        if ip_unit is not None:
            await release_to_window(db, ip_unit)
            await db.commit()
        raise AppError("sso_provider_unapproved", status_code=403)
    method = sign_in_method(provider)
    username = body.username.strip()
    config = dict(provider.config or {})

    async def _refuse(reason: str) -> AppError:
        """One answer for every attempt that does not sign in."""
        await _record_login(
            db, request, None, success=False, method=method, failure_reason=reason, email=username
        )
        return AppError("invalid_credentials", status_code=401)

    limit, window = _account_password_rule()
    units: list[str | None] = [ip_unit]
    if limit:
        # Before the directory is asked: per name as typed, with the forms
        # the directory treats as the same name folded together.
        name_unit = await claim_from_window(
            db,
            scope="sso-ldap",
            key=f"{provider.id}:{_folded(username)}",
            limit=limit,
            window=window,
        )
        await db.commit()
        if name_unit is None:
            raise await _refuse("account_locked")
        units.append(name_unit)

    async def _hand_back() -> None:
        """The attempt did not fail: it does not count against any limit."""
        for unit in units:
            if unit is not None:
                await release_to_window(db, unit)

    try:
        located = await asyncio.to_thread(
            sso_ldap.locate, config, provider.secret, username, internal_ok=internal_ok(provider)
        )
    except SSOError as exc:
        # The directory could not be asked at all; nothing was learned about
        # the name, and the answer is the same for every name.
        logger.warning("LDAP sign-in: provider %s unavailable: %s", provider.id, exc.detail)
        await _hand_back()
        await db.commit()
        raise AppError("sso_provider_error", status_code=502) from exc
    if limit:
        # Per entry: the limit that holds however the name was spelled, and
        # whichever attribute of the entry the filter matched it by. A name
        # that finds nobody gets a count of its own in the same place, so
        # that it costs the same work as one that finds somebody.
        counted = located.dn if located is not None else f"nobody:{_folded(username)}"
        entry_unit = await claim_from_window(
            db,
            scope="sso-ldap-entry",
            key=f"{provider.id}:{hashlib.sha256(_folded(counted).encode('utf-8')).hexdigest()}",
            limit=limit,
            window=window,
        )
        await db.commit()
        if entry_unit is None:
            # Not told apart from an unknown name by how long it takes.
            await asyncio.to_thread(
                sso_ldap.decoy_bind,
                config,
                body.password,
                server=located.server if located is not None else None,
                internal_ok=internal_ok(provider),
            )
            raise await _refuse("account_locked")
        units.append(entry_unit)

    if located is None:
        # As long as a known name with a wrong password takes.
        await asyncio.to_thread(
            sso_ldap.decoy_bind, config, body.password, internal_ok=internal_ok(provider)
        )
        raise await _refuse("wrong_password")

    if not await asyncio.to_thread(sso_ldap.verify, config, located, body.password):
        raise await _refuse("wrong_password")
    identity = located.identity

    await _hand_back()
    # Read now: after a rollback the provider's attributes are expired.
    provider_id, provider_name, org_id = provider.id, provider.name, provider.org_id
    try:
        user = await resolve_user(db, provider, identity)
    except SignInRefused as refused:
        await db.rollback()
        await _record_login(
            db,
            request,
            None,
            success=False,
            method=method,
            failure_reason=refused.code,
            email=identity.email or username,
        )
        await record_refusal(
            db, refused.code, provider_id=provider_id, provider_name=provider_name, org_id=org_id
        )
        raise AppError(refused.code, status_code=403) from refused

    if not user.is_active:
        # Nothing added above (a link made by address) is kept.
        refused_id = user.id
        await db.rollback()
        refused_user = await db.get(User, refused_id)
        await _record_login(
            db, request, refused_user, success=False, method=method, failure_reason="account_disabled"
        )
        raise AppError("account_disabled", status_code=403)

    if user.totp_enabled:
        await db.commit()
        await _record_login(
            db,
            request,
            user,
            success=False,
            method=method,
            failure_reason=audit.PENDING_SECOND_FACTOR,
        )
        return JSONResponse(
            content={
                "requires_2fa": True,
                "temp_token": _create_2fa_temp_token(
                    user.id,
                    method=method,
                    session_generation=int(user.session_generation or 0),
                ),
            }
        )

    access, refresh = start_session(user, method=method)
    await db.commit()
    await _record_login(db, request, user, success=True, method=method)
    user = (
        await db.execute(
            select(User).options(selectinload(User.oauth_bindings)).where(User.id == user.id)
        )
    ).scalar_one()
    return _build_token_response(user, access, refresh)
