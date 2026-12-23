"""OAuth authentication endpoints."""

from __future__ import annotations

import json
import logging
import os
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from fim_one.core.audit import actions
from fim_one.core.audit import writer as audit
from fim_one.core.audit.events import Actor
from fim_one.db import get_session
from fim_one.db.models import User
from fim_one.web.api.admin import SETTING_REGISTRATION_ENABLED, SETTING_REGISTRATION_MODE
from fim_one.web.api.admin_utils import get_setting
from fim_one.web.audit_events import record_account
from fim_one.web.auth import (
    ACCESS_TOKEN_EXPIRE_MINUTES,
    get_current_user,
    start_session,
)
from fim_one.web.exceptions import AppError
from fim_one.web.oauth import (
    OAuthUserInfo,
    build_authorize_url,
    exchange_code,
    fetch_user_info,
    get_configured_providers,
    get_provider,
)
from fim_one.web.services.address_lock import lock_address
from fim_one.web.services.default_plan import get_default_plan_id
from fim_one.web.services.identity import (
    ensure_builtin_provider,
    find_identity,
    identity_of_user,
    link_identity,
    provider_holding,
)
from fim_one.web.services.user_deletion import is_reserved_username

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth/oauth", tags=["oauth"])


def _get_callback_url(provider_name: str) -> str:
    """Build the OAuth callback URL."""
    base = os.environ.get("API_BASE_URL", "http://localhost:8000")
    return f"{base}/api/auth/oauth/{provider_name}/callback"


def _get_frontend_url() -> str:
    return os.environ.get("FRONTEND_URL", "http://localhost:3000")


# Cookie that ties an OAuth flow to the browser that started it. ``authorize``
# sets a random nonce here and signs its digest into the state; ``callback``
# accepts the state only from a browser presenting the matching cookie. Without
# it, a state minted in one browser could be completed in another (login CSRF,
# or binding an attacker's provider identity to someone else's flow).
#
# Over HTTPS the cookie uses the ``__Host-`` prefix, which browsers accept only
# with Secure, Path=/ and no Domain. A sibling subdomain or a plain-HTTP page
# on the same host therefore cannot plant a nonce of its choosing. Plain-HTTP
# development cannot set Secure cookies, so it keeps the unprefixed name.
OAUTH_NONCE_COOKIE = "fim_oauth_nonce"
OAUTH_NONCE_COOKIE_HOST = "__Host-fim_oauth_nonce"
OAUTH_NONCE_COOKIE_PATH = "/api/auth/oauth"
OAUTH_STATE_TTL_SECONDS = 300


def _nonce_cookie_secure() -> bool:
    return os.environ.get("API_BASE_URL", "http://localhost:8000").startswith("https://")


def _nonce_cookie_name() -> str:
    return OAUTH_NONCE_COOKIE_HOST if _nonce_cookie_secure() else OAUTH_NONCE_COOKIE


def _nonce_cookie_path() -> str:
    return "/" if _nonce_cookie_secure() else OAUTH_NONCE_COOKIE_PATH


def _clear_nonce_cookie(resp: RedirectResponse) -> RedirectResponse:
    resp.delete_cookie(
        _nonce_cookie_name(),
        path=_nonce_cookie_path(),
        secure=_nonce_cookie_secure(),
        httponly=True,
        samesite="lax",
    )
    return resp


@router.get("/providers")
async def list_providers() -> dict[str, Any]:
    """Return which OAuth providers are configured."""
    return {"providers": get_configured_providers()}


async def _bind_user_from_access_token(
    request: Request, token: str, db: AsyncSession
) -> str | None:
    """Resolve the user behind a raw ``token`` on the bind path, or ``None``.

    Linking a sign-in provider is an account-level decision, so only a fully
    signed-in session may start it. The token goes through the same checks as
    any authenticated request (:func:`get_current_user`): it must be a genuine
    access token — not a refresh token, ticket, OAuth state or the token handed
    out between the password step and the second factor — for an active user,
    issued after the last force-logout. API keys are refused outright: a key is
    a delegated credential and must never become an interactive login.
    """
    if token.startswith("fim_"):
        return None
    try:
        user = await get_current_user(
            request,
            credentials=HTTPAuthorizationCredentials(scheme="Bearer", credentials=token),
            db=db,
        )
    except HTTPException:
        return None
    return str(user.id)


async def _require_session_user(
    request: Request,
    current_user: User = Depends(get_current_user),  # noqa: B008
) -> User:
    """Like :func:`get_current_user`, but refuse API-key authentication.

    Used where the caller is about to attach a new sign-in method to the
    account: a delegated API key must not be able to turn itself into a full
    interactive session that way.
    """
    auth_header = request.headers.get("authorization", "")
    scheme, _, credential = auth_header.partition(" ")
    if scheme.lower() == "bearer" and credential.strip().startswith("fim_"):
        raise AppError("session_required", status_code=403)
    return current_user


@router.get("/{provider_name}/authorize")
async def authorize(
    provider_name: str,
    request: Request,
    action: str | None = None,
    token: str | None = None,
    ticket: str | None = None,
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> RedirectResponse:
    """Redirect user to OAuth provider for authentication.

    Query params for bind flow:
    - action=bind — indicates this is an account-binding request
    - ticket — one-time bind ticket (preferred, from POST /api/auth/oauth/bind-ticket)
    - token — JWT access token (deprecated, still accepted for backward compat)
    """
    provider = get_provider(provider_name)
    if not provider:
        raise AppError(
            "oauth_provider_not_configured",
            status_code=400,
            detail=f"OAuth provider '{provider_name}' is not configured",
            detail_args={"provider": provider_name},
        )

    action_value = "login"
    user_id: str | None = None

    if action == "bind":
        # Prefer ticket over raw JWT token
        if ticket:
            from fim_one.web.auth import verify_bind_ticket
            user_id = verify_bind_ticket(ticket)
            if user_id is None:
                frontend_url = _get_frontend_url()
                return RedirectResponse(
                    url=f"{frontend_url}/settings?tab=account&bind_error=invalid_ticket",
                    status_code=302,
                )
        elif token:
            # Deprecated: raw JWT in query param
            logger.warning("OAuth bind using deprecated raw JWT token param — use ticket instead")
            user_id = await _bind_user_from_access_token(request, token, db)
            if user_id is None:
                frontend_url = _get_frontend_url()
                return RedirectResponse(
                    url=f"{frontend_url}/settings?tab=account&bind_error=invalid_token",
                    status_code=302,
                )
        else:
            raise AppError("oauth_bind_credentials_required", status_code=400)

        if not user_id:
            raise AppError("oauth_bind_credentials_required", status_code=400)
        action_value = "bind"

    from fim_one.web.auth import create_oauth_state
    nonce = secrets.token_urlsafe(32)
    state = create_oauth_state(
        action=action_value,
        user_id=user_id,
        nonce=nonce,
        ttl=OAUTH_STATE_TTL_SECONDS,
        provider=provider_name,
    )

    redirect_uri = _get_callback_url(provider_name)
    url = build_authorize_url(provider, state, redirect_uri)
    resp = RedirectResponse(url=url, status_code=302)
    # SameSite=Lax: the provider's redirect back to the callback is a top-level
    # GET navigation, so the cookie is sent; cross-site subrequests do not get it.
    resp.set_cookie(
        _nonce_cookie_name(),
        nonce,
        max_age=OAUTH_STATE_TTL_SECONDS,
        path=_nonce_cookie_path(),
        secure=_nonce_cookie_secure(),
        httponly=True,
        samesite="lax",
    )
    return resp


@router.get("/{provider_name}/callback")
async def callback(
    provider_name: str,
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> RedirectResponse:
    """Handle OAuth callback from provider."""
    resp = await _callback(provider_name, request, code, state, error, db)
    # The nonce is single-use whatever the outcome.
    return _clear_nonce_cookie(resp)


async def _callback(
    provider_name: str,
    request: Request,
    code: str | None,
    state: str | None,
    error: str | None,
    db: AsyncSession,
) -> RedirectResponse:
    frontend_url = _get_frontend_url()

    # Handle provider-side errors
    if error:
        logger.warning("OAuth error from %s: %s", provider_name, error)
        return RedirectResponse(url=f"{frontend_url}/auth/callback?error=oauth_failed")

    if not code or not state:
        return RedirectResponse(url=f"{frontend_url}/auth/callback?error=oauth_failed")

    # Validate CSRF state (JWT-signed) and that this browser started the flow.
    from fim_one.web.auth import verify_oauth_state
    nonce = request.cookies.get(_nonce_cookie_name())
    if not nonce:
        logger.warning("OAuth callback without the browser nonce cookie")
        return RedirectResponse(url=f"{frontend_url}/auth/callback?error=oauth_failed")
    state_entry = verify_oauth_state(state, nonce=nonce, provider=provider_name)
    if not state_entry:
        logger.warning("Invalid, expired, foreign-browser or other-provider OAuth state")
        return RedirectResponse(url=f"{frontend_url}/auth/callback?error=oauth_failed")

    # Helper: error redirect based on action (bind → settings, login → auth/callback)
    def _error_redirect(error_code: str = "oauth_failed") -> RedirectResponse:
        if state_entry["action"] == "bind":
            return RedirectResponse(
                url=f"{frontend_url}/settings?tab=account&bind_error={error_code}",
                status_code=302,
            )
        return RedirectResponse(url=f"{frontend_url}/auth/callback?error={error_code}")

    provider = get_provider(provider_name)
    if not provider:
        return _error_redirect()

    try:
        # Exchange code for token
        redirect_uri = _get_callback_url(provider_name)
        access_token = await exchange_code(provider, code, redirect_uri)

        # Fetch user info
        user_info = await fetch_user_info(provider, access_token)
    except httpx.TimeoutException:
        # Distinct code: the provider is slow, not misconfigured — the user
        # should simply retry rather than suspect their account.
        logger.warning("OAuth provider %s timed out during exchange/fetch", provider_name)
        return _error_redirect("oauth_timeout")
    except Exception:
        logger.exception("OAuth exchange/fetch failed for %s", provider_name)
        return _error_redirect()

    # ---- Branch on action ----
    if state_entry["action"] == "bind":
        return await _handle_bind(db, state_entry, user_info, provider_name, frontend_url)
    else:
        return await _handle_login(db, user_info, provider_name, frontend_url)


async def _handle_bind(
    db: AsyncSession,
    state_entry: dict[str, Any],
    user_info: OAuthUserInfo,
    provider_name: str,
    frontend_url: str,
) -> RedirectResponse:
    """Handle the OAuth bind flow: link a third-party account to the current user."""
    settings_url = f"{frontend_url}/settings?tab=account"

    # Load the current user by user_id stored in the state
    user_result = await db.execute(
        select(User).where(User.id == state_entry["sub"])
    )
    user = user_result.scalar_one_or_none()
    if user is None or not user.is_active:
        logger.warning("Bind flow: user_id %s not found or inactive", state_entry["sub"])
        return RedirectResponse(
            url=f"{settings_url}&bind_error=user_not_found", status_code=302
        )

    if await provider_holding(db, user) is not None:
        # A social sign-in is a way in the provider cannot close.
        return RedirectResponse(
            url=f"{settings_url}&bind_error=held_by_provider", status_code=302
        )

    # Email matching: only enforced when BOTH sides have an email.
    # Some providers (e.g. Feishu personal accounts) return an empty email even
    # when the user has a login email. Binding such an identity is safe only
    # because a bind state can be minted solely from a fully signed-in session
    # (a bind ticket from /bind-ticket, or a genuine access token on the
    # deprecated ``token`` path — see ``_bind_user_from_access_token``); the
    # session itself is the proof that the account holder asked for the link.
    oauth_email = user_info.email
    if oauth_email and user.email:
        if oauth_email.lower() != user.email.lower():
            logger.warning(
                "Bind email mismatch: oauth=%s user=%s", oauth_email, user.email
            )
            return RedirectResponse(
                url=f"{settings_url}&bind_error=email_mismatch", status_code=302
            )

    identity_provider = await ensure_builtin_provider(db, user_info.provider)

    # Check if a link already exists for this (provider, subject)
    if await find_identity(db, identity_provider.id, user_info.id) is not None:
        return RedirectResponse(
            url=f"{settings_url}&bind_error=already_bound", status_code=302
        )

    # Check if this user already has a link at this provider
    if await identity_of_user(db, user.id, identity_provider.id) is not None:
        return RedirectResponse(
            url=f"{settings_url}&bind_error=already_connected", status_code=302
        )

    # Create the link
    link_identity(
        db,
        user_id=user.id,
        provider=identity_provider,
        subject=user_info.id,
        source="bind",
        email=user_info.email,
        display_name=user_info.display_name,
        alt_subject=user_info.alt_id,
    )

    # Keep legacy columns in sync if user has no oauth_provider yet
    if not user.oauth_provider:
        user.oauth_provider = user_info.provider
        user.oauth_id = user_info.id

    await record_account(
        db, user, actions.AUTH_OAUTH_BIND, detail=f"provider={user_info.provider}"
    )
    await db.commit()

    return RedirectResponse(
        url=f"{settings_url}&bind_success={provider_name}", status_code=302
    )


async def _record_sign_in(
    db: AsyncSession, user: User, method: str, *, pending_second_factor: bool = False
) -> None:
    """Add a sign-in of *user* to the session; the caller commits.

    A provider sign-in that still owes the second factor is recorded as the
    password sign-in is: not yet a success, with ``2fa_pending`` as the reason.
    """
    await audit.record_login(
        user_id=user.id,
        username=user.username,
        email=user.email,
        success=not pending_second_factor,
        method=method,
        failure_reason=audit.PENDING_SECOND_FACTOR if pending_second_factor else None,
        db=db,
    )


async def _handle_login(
    db: AsyncSession,
    user_info: OAuthUserInfo,
    provider_name: str,
    frontend_url: str,
) -> RedirectResponse:
    """Handle the standard OAuth login flow.

    Every outcome that names an account leaves a sign-in record with the
    method ``oauth:<provider>``; the caller's address comes from the
    request being served.
    """
    method = f"oauth:{user_info.provider}"
    # --- Find or create user via the external identity ---
    # 1. Look up by (provider, subject)
    identity_provider = await ensure_builtin_provider(db, user_info.provider)
    binding = await find_identity(db, identity_provider.id, user_info.id)

    if binding is not None:
        # Existing binding -> login as that user
        user_result = await db.execute(select(User).where(User.id == binding.user_id))
        user = user_result.scalar_one()
        # Update binding info if changed
        if user_info.email and binding.email != user_info.email:
            binding.email = user_info.email
        if user_info.display_name and binding.display_name != user_info.display_name:
            binding.display_name = user_info.display_name[:100]
        if user_info.alt_id and binding.alt_subject != user_info.alt_id:
            binding.alt_subject = user_info.alt_id
        binding.last_login_at = datetime.now(UTC)
    else:
        # 2. No binding found -- check if a local account with this *verified*
        #    email exists. If found, auto-bind: log in as that existing user.
        #    Auto-binding requires a proven address at both ends:
        #    - the incoming login (``user_info.email_verified``): the provider
        #      must vouch for the address;
        #    - the stored account (``User.email_verified``): an account
        #      created from an unverified OAuth address (step 3 below) is
        #      unproven and never receives another provider's sign-in.
        user = None
        if user_info.email:
            # Until the commit, no other sign-up for the address gets past
            # its own check; whoever comes second finds the first's account.
            await lock_address(db, user_info.email)
        if user_info.email and user_info.email_verified:
            email_result = await db.execute(
                select(User)
                .where(
                    func.lower(User.email) == user_info.email.lower(),
                    User.email_verified.is_(True),
                )
                # An unproven account can hold the same address (it is never
                # a match); among proven ones the oldest is the account.
                .order_by(User.created_at.asc(), User.id.asc())
                .limit(1)
            )
            matched = email_result.scalars().first()
            if matched is not None and await provider_holding(db, matched) is not None:
                # The account signs in through its configured provider only;
                # a social sign-in is a way in that provider cannot close.
                refused = (matched.id, matched.username, matched.email)
                await audit.record_login(
                    user_id=refused[0],
                    username=refused[1],
                    email=refused[2],
                    success=False,
                    method=method,
                    failure_reason="account_held_by_provider",
                    db=db,
                )
                await db.commit()
                return RedirectResponse(
                    url=f"{frontend_url}/auth/callback?error=account_held_by_provider",
                    status_code=302,
                )
            if matched is not None:
                user = matched

        if user is None:
            # 3. No email match -- create new user, but check registration_mode first.
            # An instance with no account yet has no administrator; creating one
            # here would close /setup without ever granting that role.
            from fim_one.web.services.bootstrap import locked_user_count, user_count

            if await user_count(db) == 0 and await locked_user_count(db) == 0:
                await audit.record_login(
                    user_id=None,
                    username=None,
                    email=user_info.email,
                    success=False,
                    method=method,
                    failure_reason="system_not_initialized",
                    db=db,
                )
                await db.commit()
                return RedirectResponse(
                    url=f"{frontend_url}/auth/callback?error=system_not_initialized",
                    status_code=302,
                )
            reg_mode = await get_setting(db, SETTING_REGISTRATION_MODE, default="")
            if not reg_mode:
                # Backward compat: fall back to legacy boolean
                reg_value = await get_setting(db, SETTING_REGISTRATION_ENABLED, default="true")
                reg_mode = "open" if reg_value.lower() != "false" else "disabled"

            if reg_mode in ("disabled", "invite"):
                # "invite" mode blocks OAuth new-user creation — no way to supply an invite
                # code through the OAuth redirect flow, so the only safe option is to block.
                logger.warning(
                    "OAuth new-user creation blocked: registration_mode=%s (provider=%s email=%s)",
                    reg_mode,
                    provider_name,
                    user_info.email,
                )
                await audit.record_login(
                    user_id=None,
                    username=None,
                    email=user_info.email,
                    success=False,
                    method=method,
                    failure_reason="registration_disabled",
                    db=db,
                )
                await db.commit()
                return RedirectResponse(
                    url=f"{frontend_url}/auth/callback?error=registration_disabled",
                    status_code=302,
                )

            base_username = user_info.username or f"{provider_name}_user"
            if is_reserved_username(base_username):
                # A provider login that reads as a deleted user's label.
                base_username = f"{provider_name}_user"
            username = base_username
            suffix = 0
            while True:
                existing = await db.execute(select(User).where(User.username == username))
                if existing.scalar_one_or_none() is None:
                    break
                suffix += 1
                username = f"{base_username}_{suffix}"

            # Auto-bind to the default plan (Free, by convention) so
            # the quota resolver always finds a finite tier (matches
            # email-signup parity).
            default_plan_id = await get_default_plan_id(db)
            user = User(
                username=username,
                display_name=user_info.display_name,
                password_hash=None,
                oauth_provider=user_info.provider,
                oauth_id=user_info.id,
                email=user_info.email,
                # Carry the provider's verdict through: an address the
                # provider never confirmed must not become a match target
                # for a future login (see the auto-bind gate above).
                email_verified=user_info.email_verified,
                plan_id=default_plan_id,
            )
            db.add(user)
            await db.flush()
            # The account exists from this moment; the record is committed
            # with it.
            await audit.record(
                actions.AUTH_OAUTH_SIGNUP,
                actor=Actor(user_id=user.id, label=user.username or user.email, kind="user"),
                target_type="user",
                target_id=user.id,
                target_label=user.username or user.email,
                detail=f"provider={user_info.provider}",
                db=db,
            )

        # Link the identity to this user. An account matched by address may
        # already hold another subject of the same provider; it keeps that
        # one, and this subject is not signed in as it.
        if await identity_of_user(db, user.id, identity_provider.id) is not None:
            refused_email = user_info.email
            await db.rollback()
            await audit.record_login(
                user_id=None,
                username=None,
                email=refused_email,
                success=False,
                method=method,
                failure_reason="provider_already_linked",
                db=db,
            )
            await db.commit()
            return RedirectResponse(
                url=f"{frontend_url}/auth/callback?error=oauth_failed", status_code=302
            )
        new_binding = link_identity(
            db,
            user_id=user.id,
            provider=identity_provider,
            subject=user_info.id,
            source="login",
            email=user_info.email,
            display_name=user_info.display_name,
            alt_subject=user_info.alt_id,
        )
        new_binding.last_login_at = datetime.now(UTC)
        await db.flush()

    assert user is not None  # guaranteed by above branches
    return await _finish_sign_in(
        db, user, method, frontend_url, legacy=(user_info.provider, user_info.id)
    )


async def _finish_sign_in(
    db: AsyncSession,
    user: User,
    method: str,
    frontend_url: str,
    *,
    legacy: tuple[str, str] | None = None,
) -> RedirectResponse:
    """Finish a sign-in a provider vouched for: the same last steps for every provider.

    A disabled account is refused and nothing added to the session so far is
    kept; an account with a second factor gets the 2FA hand-off instead of a
    session; otherwise session tokens. Every outcome is written to the
    sign-in history under *method*. *legacy* is the (provider, id) pair a
    built-in OAuth provider still mirrors into the user's legacy columns.
    """
    if not user.is_active:
        # A disabled account does not sign in, whatever the provider says:
        # no tokens, and the stored refresh token is left alone. Nothing
        # added above (a binding made by email match) is kept.
        refused = (user.id, user.username, user.email)
        await db.rollback()
        await audit.record_login(
            user_id=refused[0],
            username=refused[1],
            email=refused[2],
            success=False,
            method=method,
            failure_reason="account_disabled",
            db=db,
        )
        await db.commit()
        return RedirectResponse(
            url=f"{frontend_url}/auth/callback?error=account_disabled", status_code=302
        )
    # Keep legacy columns in sync for backward compatibility
    if legacy is not None and not user.oauth_provider:
        user.oauth_provider, user.oauth_id = legacy
    # The stored email is never updated from the OAuth provider; it changes
    # only through the account's own email-change flow.

    # 2FA: the provider sign-in replaces the password, not the second factor.
    # Hand the browser a short-lived 2FA token instead of session tokens; the
    # login page finishes with /api/auth/login/verify-2fa.
    if user.totp_enabled:
        from fim_one.web.api.auth import _create_2fa_temp_token

        await _record_sign_in(db, user, method, pending_second_factor=True)
        await db.commit()
        return RedirectResponse(
            url=(
                f"{frontend_url}/auth/callback"
                "#requires_2fa=1&temp_token="
                + _create_2fa_temp_token(
                    user.id,
                    method=method,
                    session_generation=int(user.session_generation or 0),
                )
            ),
            status_code=302,
        )

    # Issue JWT tokens
    jwt_access, jwt_refresh = start_session(user, method=method)
    await _record_sign_in(db, user, method)
    await db.commit()

    # Reload with oauth_bindings for response serialization
    result = await db.execute(
        select(User).options(selectinload(User.oauth_bindings)).where(User.id == user.id)
    )
    user = result.scalar_one()

    # Build user info JSON for frontend (URL-encoded)
    bindings_data = [
        {
            "provider": b.provider,
            "email": b.email,
            "display_name": b.display_name,
            "bound_at": b.bound_at.isoformat() if b.bound_at else None,
        }
        for b in (user.oauth_bindings or [])
    ]
    user_data = json.dumps({
        "id": user.id,
        "username": user.username,
        "display_name": user.display_name,
        "is_admin": user.is_admin,
        "oauth_provider": user.oauth_provider,
        "email": user.email,
        "has_password": user.password_hash is not None,
        "oauth_bindings": bindings_data,
    })

    # Use URL fragment (#) instead of query params (?) so tokens never
    # appear in server logs, nginx access logs, or browser history.
    redirect_url = (
        f"{frontend_url}/auth/callback"
        f"#access_token={jwt_access}"
        f"&refresh_token={jwt_refresh}"
        f"&user={quote(user_data)}"
    )
    return RedirectResponse(url=redirect_url, status_code=302)


# ---------------------------------------------------------------------------
# Bind ticket endpoint — issue a short-lived one-time token for OAuth bind
# ---------------------------------------------------------------------------


@router.post("/bind-ticket")
async def issue_bind_ticket(
    current_user: User = Depends(_require_session_user),  # noqa: B008
) -> dict[str, str]:
    """Generate a short-lived JWT bind ticket.

    The ticket is valid for 60 seconds and should be passed as the ``ticket``
    query parameter to ``/{provider}/authorize?action=bind&ticket=...``.
    """
    from fim_one.web.auth import create_bind_ticket
    return {"ticket": create_bind_ticket(str(current_user.id))}
