"""Authentication endpoints: register, login, token refresh, and user info."""

from __future__ import annotations

import hmac
import logging
import os
import secrets
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from fim_one.core.audit import actions
from fim_one.core.audit import context as audit_context
from fim_one.core.audit import writer as audit
from fim_one.core.audit.events import RequestMeta
from fim_one.core.audit.redact import diff_changes
from fim_one.core.audit.refusals import admit_refusal
from fim_one.core.utils import spawn_background
from fim_one.db import get_session, release_session
from fim_one.db.models import LoginHistory, User
from fim_one.db.models.agent import Agent
from fim_one.db.models.api_key import ApiKey
from fim_one.db.models.connector import Connector
from fim_one.db.models.conversation import Conversation
from fim_one.db.models.email_verification import EmailVerification
from fim_one.db.models.eval import EvalCase, EvalDataset, EvalRun
from fim_one.db.models.identity import (
    CONFIGURED_PROVIDER_TYPES,
    ExternalIdentity,
    IdentityProvider,
    builtin_provider_id,
)
from fim_one.db.models.invite_code import InviteCode
from fim_one.db.models.knowledge_base import KnowledgeBase
from fim_one.db.models.model_config import ModelConfig
from fim_one.db.models.organization import OrgMembership
from fim_one.db.models.skill import Skill
from fim_one.db.models.workflow import Workflow
from fim_one.web.admin_notify import notify_admins
from fim_one.web.alerts import LOGIN_LOCKED, emit_alert
from fim_one.web.api.admin import (
    SETTING_ANNOUNCEMENT_ENABLED,
    SETTING_ANNOUNCEMENT_TEXT,
    SETTING_REGISTRATION_ENABLED,
)
from fim_one.web.api.admin_utils import get_setting
from fim_one.web.audit_events import record_account
from fim_one.web.auth import (
    ACCESS_TOKEN_EXPIRE_MINUTES,
    decode_token,
    dummy_password_hash,
    get_current_user,
    hash_password,
    hash_password_async,
    hash_refresh_token,
    held_by_provider,
    issue_session_tokens,
    refresh_lifetime,
    session_token_revoked,
    start_session,
    verify_password,
    verify_password_async,
)
from fim_one.web.avatars import (
    AVATAR_ALLOWED_EXTENSIONS,
    avatars_dir,
    public_avatar_value,
    remove_uploaded_avatars,
    uploaded_avatar_name,
    uploaded_avatar_path,
)
from fim_one.web.email import _smtp_configured, send_verification_email
from fim_one.web.exceptions import AppError
from fim_one.web.platform import ensure_market_org
from fim_one.web.schemas.auth import (
    ChangePasswordRequest,
    ForgotPasswordRequest,
    LoginRequest,
    LoginWithCodeRequest,
    OAuthBindingInfo,
    RefreshRequest,
    RegisterRequest,
    ResetPasswordRequest,
    SecurityNoticeRestoreRequest,
    SendForgotCodeRequest,
    SendLoginCodeRequest,
    SendResetCodeRequest,
    SendVerificationCodeRequest,
    SetPasswordRequest,
    SetupRequest,
    TokenResponse,
    UpdateProfileRequest,
    UserInfo,
    VerifyForgotCodeRequest,
    normalize_email,
)
from fim_one.web.schemas.common import ApiResponse
from fim_one.web.services.address_claim import notice_for_display, turned_back_on
from fim_one.web.services.bootstrap import (
    locked_user_count,
    setup_token_configured,
    setup_token_matches,
    user_count,
)
from fim_one.web.services.default_plan import get_default_plan_id
from fim_one.web.services.identity import end_local_sessions, provider_holding
from fim_one.web.services.user_deletion import is_reserved_username, purge_user_data
from fim_one.web.services.verification_codes import (
    check_emailed_code,
    claim_from_window,
    claim_password_attempt,
    claim_second_factor_attempt,
    clear_password_failures,
    record_password_failure,
    release_second_factor_attempt,
    release_to_window,
    take_after_cooldown,
    take_from_window,
    window_seconds_left,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth", tags=["auth"])


def _build_user_info(
    user: User,
    *,
    has_connector: bool = False,
    has_agent: bool = False,
    has_conversation: bool = False,
) -> UserInfo:
    """Build a UserInfo schema from a User ORM instance, including oauth_bindings."""
    bindings = [
        OAuthBindingInfo(
            provider=b.provider,
            name=b.provider_name,
            email=b.email,
            display_name=b.display_name,
            bound_at=b.bound_at,
        )
        for b in (user.oauth_bindings or [])
    ]
    return UserInfo(
        id=user.id,
        username=user.username,
        display_name=user.display_name,
        is_admin=user.is_admin,
        system_instructions=user.system_instructions,
        preferred_language=user.preferred_language,
        oauth_provider=user.oauth_provider,
        email=user.email,
        has_password=user.password_hash is not None,
        oauth_bindings=bindings,
        onboarding_completed=user.onboarding_completed,
        avatar=public_avatar_value(user.id, user.avatar),
        has_connector=has_connector,
        has_agent=has_agent,
        has_conversation=has_conversation,
        privacy_accepted_at=getattr(user, "privacy_accepted_at", None),
        timezone=user.timezone,
        default_agent_id=user.default_agent_id,
        default_exec_mode=user.default_exec_mode,
        default_reasoning=user.default_reasoning,
        totp_enabled=user.totp_enabled,
        security_notice=notice_for_display(user),
    )


def _build_token_response(user: User, access: str, refresh: str) -> TokenResponse:
    return TokenResponse(
        access_token=access,
        refresh_token=refresh,
        token_type="bearer",
        expires_in=ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        user=_build_user_info(user),
    )


def _end_other_sessions(user: User, *, method: str) -> dict[str, Any]:
    """The account's password was just set or changed: end its sessions.

    The refresh token and every access token issued so far stop working, so
    a session someone else holds does not outlive the old password. API
    keys are not touched. A caller signed in with a session stays signed
    in: a new session started by *method* is issued, and its tokens are
    returned for the response (``access_token``, ``refresh_token``,
    ``token_type``, ``expires_in``). A caller that authenticated any other
    way (an API key) gets no session out of the request; the result is
    empty. Not committed.
    """
    from fim_one.core.assembly.principal import AuthMethod
    from fim_one.core.audit.context import request_auth

    how = request_auth.get()
    if how is None or how[0] != AuthMethod.SESSION.value:
        end_local_sessions(user)
        return {}
    end_local_sessions(user, issues_session=True)
    access, refresh = start_session(user, method=method)
    return {
        "access_token": access,
        "refresh_token": refresh,
        "token_type": "bearer",
        "expires_in": ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    }


# Enough for the administrators' failed-sign-in panel, which looks for five
# or more failures from one address.
_UNKNOWN_ACCOUNT_ROWS_PER_WINDOW = 10


async def _record_login(
    db: AsyncSession,
    request: Request,
    user: User | None,
    *,
    success: bool,
    method: str,
    failure_reason: str | None = None,
    email: str | None = None,
) -> None:
    """Record a login attempt in login_history for security auditing.

    *method* is how it was attempted (``password``, ``email_code``,
    ``oauth:<provider>``); the 2FA step records the method of the sign-in
    it completes.

    A failed attempt for an account that does not exist needs no account to
    produce: at most :data:`_UNKNOWN_ACCOUNT_ROWS_PER_WINDOW` per address
    and ten minutes are written (and no more than the refusal budget
    overall); the rest are counted and reported in a summary audit record.
    """
    ip = request.client.host if request.client else None
    if user is None and not admit_refusal(
        actions.AUTH_LOGIN_UNKNOWN_ACCOUNT, ip, per_source=_UNKNOWN_ACCOUNT_ROWS_PER_WINDOW
    ):
        return
    await audit.record_login(
        user_id=user.id if user else None,
        username=user.username if user else None,
        email=user.email if user else email,
        success=success,
        method=method,
        failure_reason=failure_reason,
        request=RequestMeta(
            ip=request.client.host if request.client else None,
            user_agent=request.headers.get("User-Agent", "") or None,
            request_id=None,
        ),
        db=db,
    )
    await db.commit()


def _limit(name: str, default: int) -> int:
    """A rate setting from the environment; ``0`` switches the rule off."""
    try:
        return max(0, int(os.environ.get(name, "")))
    except ValueError:
        return default


def _rate_limited(wait: timedelta) -> AppError:
    """The 429 for a request over a limit, with the whole seconds to wait."""
    seconds = max(1, int(wait.total_seconds() + 0.999))
    return AppError(
        "verification_rate_limited",
        status_code=429,
        detail=f"Please wait {seconds} seconds before trying again.",
        detail_args={"seconds": seconds},
    )


def _seconds_until_next_code(last: EmailVerification) -> timedelta:
    """How long until another code may be sent after *last* (one a minute)."""
    sent = last.created_at if last.created_at.tzinfo else last.created_at.replace(tzinfo=UTC)
    return sent + timedelta(seconds=VERIFICATION_CODE_RATE_LIMIT_SECONDS) - datetime.now(UTC)


def _client_key(request: Request) -> str:
    """The client address a request is counted under."""
    return (request.client.host if request.client else "") or "unknown"


async def _admit_code_send(
    db: AsyncSession,
    request: Request,
    *,
    address: str,
    purpose: str,
    signed_in_user_id: str | None = None,
) -> None:
    """Count one request for an emailed code; refuse it over the limits.

    Counted before anything is looked up, so the answer does not depend on
    whether the address belongs to an account.

    * Per client address (anonymous requests): ``AUTH_CODE_SENDS_PER_IP_HOUR``.
    * Per address and purpose: one code a minute
      (``VERIFICATION_CODE_RATE_LIMIT_SECONDS``), and the first
      ``AUTH_CODE_SENDS_BEFORE_COOLDOWN`` codes of a day (UTC) are issued
      without a longer wait; after that each code waits
      for a cooldown that starts at one minute and doubles with every code,
      up to ``AUTH_CODE_SEND_COOLDOWN_MAX_MINUTES``.  The ceiling bounds the
      codes issued per address a day (about 30 with the defaults).  The
      wait is shared by everyone asking for the address, so requests by
      others can delay the owner's code.  Five tries per code (at most
      ``AUTH_CODE_TRIES_PER_CLIENT`` of them from one client) times the
      codes issued is the number of guesses an address is exposed to.

    Addresses are counted in the form :func:`normalize_email` gives them.
    Only a request that passes both waits is counted against the address,
    in one atomic step, so asking again too soon does not use up the day's
    codes.

    A signed-in request is counted under the account, not the address: what
    a stranger uses up for an address does not take the signed-in owner's
    own path away.
    """
    if signed_in_user_id is None:
        if not await take_from_window(
            db, scope="send-ip", key=_client_key(request),
            limit=_limit("AUTH_CODE_SENDS_PER_IP_HOUR", 30), window=timedelta(hours=1),
        ):
            raise _rate_limited(window_seconds_left(timedelta(hours=1)))
        key = f"{purpose}|{normalize_email(address)}"
    else:
        key = f"{purpose}|user:{signed_in_user_id}"
    wait = await take_after_cooldown(
        db,
        scope="send-address",
        key=key,
        free=_limit("AUTH_CODE_SENDS_BEFORE_COOLDOWN", 3),
        longest=timedelta(minutes=_limit("AUTH_CODE_SEND_COOLDOWN_MAX_MINUTES", 60)),
        min_interval=timedelta(seconds=VERIFICATION_CODE_RATE_LIMIT_SECONDS),
    )
    if wait is not None:
        raise _rate_limited(wait)


def _client_tries(request: Request) -> dict[str, Any]:
    """How many tries of one code an anonymous client may make.

    ``AUTH_CODE_TRIES_PER_CLIENT`` (default 3 of a code's 5): a client
    that guesses cannot use up a code sent to the address's owner.
    """
    return {
        "client": _client_key(request),
        "tries_per_client": _limit("AUTH_CODE_TRIES_PER_CLIENT", 3),
    }


async def _admit_code_check(db: AsyncSession, request: Request) -> None:
    """Count one anonymous attempt to use a code, per client address.

    ``AUTH_CODE_CHECKS_PER_IP_HOUR``.  The tries of one code are limited per
    code; this limits how many codes, of however many addresses, one client
    can try in an hour.
    """
    if not await take_from_window(
        db, scope="check-ip", key=_client_key(request),
        limit=_limit("AUTH_CODE_CHECKS_PER_IP_HOUR", 60), window=timedelta(hours=1),
    ):
        raise _rate_limited(window_seconds_left(timedelta(hours=1)))


def _account_password_rule() -> tuple[int, timedelta]:
    """``(failures, minutes)`` of the per-account rule; ``(0, …)`` when it is off."""
    limit = _limit("AUTH_LOGIN_FAILURES_PER_ACCOUNT", 5)
    minutes = _limit("AUTH_LOGIN_LOCK_MINUTES", 15)
    if not limit or not minutes:
        return 0, timedelta(0)
    return limit, timedelta(minutes=minutes)


async def _admit_password_attempt_from_client(db: AsyncSession, request: Request) -> str | None:
    """Take one of the client address's password attempts for this hour.

    ``AUTH_LOGIN_FAILURES_PER_IP_HOUR`` failed attempts per client address
    and clock hour; over it the address is answered 429 until the hour is
    over.  The attempt is taken before anything is looked up (so requests
    arriving together cannot share one count) and handed back when the
    password turns out right; the returned id is what to hand back.
    """
    limit = _limit("AUTH_LOGIN_FAILURES_PER_IP_HOUR", 20)
    if not limit:
        return None
    unit = await claim_from_window(
        db, scope="login-ip", key=_client_key(request), limit=limit, window=timedelta(hours=1)
    )
    if unit is None:
        logger.warning("Password sign-in refused for client %s: too many failed attempts", _client_key(request))
        raise AppError("too_many_login_attempts", status_code=429)
    return unit


async def _first_proof_of_address(
    db: AsyncSession, user: User, *, keep_password: bool, issues_session: bool
) -> None:
    """An emailed code was just accepted for an account whose address was unproven.

    Until now nothing showed that whoever set the account up owns the
    address; the person holding the code does. With email verification
    off, that person is usually the one who set the account up, so this
    step loses nothing: sign-in material is replaced, and whatever was set
    up to act or send data without the holder present is switched off by a
    flag the holder can turn back on.

    Closed (sign-in):

    * the password, unless this request is replacing it (*keep_password*);
      the holder sets a new one;
    * the refresh token and every access token issued so far;
    * the second factor and the linked provider sign-ins, which were
      enrolled by whoever held the account before; the holder enrolls and
      links them again. With the link to an organization's identity
      provider goes the membership of that organization the provider gave
      (subscriptions, credentials, workspace, group and department
      placements held through it; an owner stays);
    * API keys created so far are deactivated; the holder turns each back
      on in Settings.

    Switched off by a flag (rows created before now; see
    :mod:`fim_one.web.services.address_claim`):

    * workflow schedules; completion webhooks and trigger keys are
      suspended with their URL and key kept;
    * agents whose model settings name a custom endpoint, model
      configurations with their own ``base_url``, connectors, MCP servers
      and channels the account created (``is_active``);
    * completion notifications of the account's agents
      (``notifications.on_complete.enabled``);
    * the personal system instructions and the default agent, which are
      kept in the notice and restored from it;
    * the account's skills (``is_active``), and its workflows that agents
      could run inline, which are set back to draft (``status``);
    * agents, knowledge bases, skills and workflows shared with an
      organization or the Market, set back to personal; where each was
      shared is kept in the notice, and it can be shared there again from
      it.

    Ended: the account's workflow runs and confirmation requests still
    open are cancelled or closed.

    Deleted: the account's stored credentials and OAuth tokens on connectors
    and MCP servers of other users or of organizations (third-party tokens of the
    earlier holder), and its subscriptions to resources others published,
    which are offered to the model in a chat without an agent. The holder
    authorises those tools again; subscriptions are kept in the notice and
    can be taken out again from it.

    Unchanged: the account's content and its organization memberships and
    roles, which the notice lists.

    The holder sees a notice (``security_notice`` of ``/api/auth/me``)
    listing all of this until they dismiss it. Not committed here; the
    caller commits with the rest of its work.
    """
    from fim_one.db.models import ApiKey
    from fim_one.db.models.organization import Organization
    from fim_one.web.api.org_structure import _lock_org
    from fim_one.web.services.address_claim import (
        remove_subscriptions,
        switch_off_earlier_setup,
    )
    from fim_one.web.services.identity import drop_org_membership, remove_legacy_bindings

    now = datetime.now(UTC)
    linked = (
        await db.execute(
            select(
                ExternalIdentity.id,
                IdentityProvider.id,
                IdentityProvider.provider_type,
                IdentityProvider.name,
                IdentityProvider.org_id,
            )
            .join(IdentityProvider, IdentityProvider.id == ExternalIdentity.provider_id)
            .where(ExternalIdentity.user_id == user.id, ExternalIdentity.linked_at <= now)
        )
    ).all()
    # The locks of the organizations whose membership goes below, before
    # anything is written to the account's row and in a fixed order: whoever
    # holds an organization's lock and then writes this row (a directory
    # sync, a member's removal) would otherwise wait on this transaction
    # while it waits on theirs.
    leaving_orgs = sorted({row[4] for row in linked if row[4]})
    for org_id in leaving_orgs:
        await _lock_org(db, org_id)
    user.email_verified = True
    had_password = user.password_hash is not None
    if not keep_password:
        user.password_hash = None
    user.refresh_token = None
    user.refresh_token_expires_at = None
    user.session_generation = int(user.session_generation or 0) + 1
    # Tokens carry their issue time in whole seconds and one issued in the
    # second of the cut-off counts as older.  A request that goes on to
    # issue a session therefore cuts off one second earlier.  ``gen`` is the
    # precise cut; this timestamp remains for tokens that have no generation.
    user.tokens_invalidated_at = (
        now.replace(microsecond=0) - timedelta(seconds=1) if issues_session else now
    )
    had_second_factor = bool(user.totp_enabled)
    user.totp_enabled = False
    user.totp_secret = None
    user.totp_backup_codes = None
    user.oauth_provider = None
    user.oauth_id = None
    api_keys = (
        await db.execute(
            select(ApiKey.id, ApiKey.name).where(
                ApiKey.user_id == user.id,
                ApiKey.is_active.is_(True),
                ApiKey.created_at <= now,
            )
        )
    ).all()
    if api_keys:
        await db.execute(
            update(ApiKey)
            .where(ApiKey.id.in_([k.id for k in api_keys]))
            .values(is_active=False)
            .execution_options(synchronize_session=False)
        )
    # A built-in provider is named by its type, a configured one by its name.
    providers = [
        ptype if pid == builtin_provider_id(ptype) else name for _, pid, ptype, name, _ in linked
    ]
    # What an organization's provider gave the account goes with its link:
    # the address is the code holder's, the place in the organization was
    # the provider's to give. Leaving a provider this way is worth nothing.
    # Leaving deletes the subscriptions held through the organization, so
    # they are taken down for the notice first.
    subscriptions = await remove_subscriptions(db, user, now)
    left: list[dict[str, str]] = []
    for org_id in leaving_orgs:
        role = await drop_org_membership(db, org_id, user.id)
        if role is None:
            continue
        org = await db.get(Organization, org_id)
        left.append({"id": org_id, "name": org.name if org is not None else org_id})
        await audit.record(
            actions.ORG_MEMBER_REMOVE,
            actor=audit.actor_of(user),
            org_id=org_id,
            target_type="user",
            target_id=user.id,
            target_label=user.username or user.email,
            detail=f"role={role}; address proven by emailed code, identity provider link removed",
            db=db,
        )
    if linked:
        await db.execute(
            delete(ExternalIdentity)
            .where(ExternalIdentity.id.in_([row[0] for row in linked]))
            .execution_options(synchronize_session=False)
        )
    await remove_legacy_bindings(db, user.id)
    notice = await switch_off_earlier_setup(
        db,
        user,
        now,
        sign_in={
            "password_removed": had_password and not keep_password,
            "second_factor_removed": had_second_factor,
            "providers_unlinked": sorted(set(providers)),
            "organizations_left": left,
            "api_keys": [{"id": k.id, "name": k.name} for k in api_keys],
        },
        subscriptions=subscriptions,
    )
    switched = ", ".join(f"{i['kind']}={i['count']}" for i in notice["items"]) or "nothing"
    await record_account(
        db,
        user,
        actions.AUTH_SESSIONS_REVOKE,
        detail=(
            "address proven by emailed code; earlier sessions, second factor and "
            f"provider sign-ins removed, {len(api_keys)} API keys deactivated; "
            f"switched off or listed: {switched}"
        ),
        auth="email_code",
    )


async def _emailed_code_is_refused(db: AsyncSession, user: User) -> bool:
    """Whether an emailed code (sign-in or password reset) is refused for *user*.

    Refused for a held account (:func:`provider_holding`: no password, every
    link to a configured provider) when its address is proven, or when any
    of its links is to an instance-wide provider. Such an account signs in
    through its provider only and leaves when whoever manages the provider
    unlinks it.

    Accepted for a held account whose address is unproven and whose every
    link is to an organization's provider: an organization's provider can
    create an account under any address, so the first code accepted for it
    still hands the account to whoever holds the address
    (:func:`_first_proof_of_address`). That removes the link and the
    membership the provider gave, so the code is a way out for the address
    and not for the person the provider vouched for. An instance-wide
    provider gives no organization to take back; what it gives is the
    account itself, and an address taken through it is freed by an
    administrator.
    """
    if await provider_holding(db, user) is None:
        return False
    if user.email_verified:
        return True
    instance_wide = await db.scalar(
        select(ExternalIdentity.id)
        .join(IdentityProvider, IdentityProvider.id == ExternalIdentity.provider_id)
        .where(ExternalIdentity.user_id == user.id, IdentityProvider.org_id.is_(None))
        .limit(1)
    )
    return instance_wide is not None


async def _lock_address(db: AsyncSession, email: str) -> None:
    """Let one transaction at a time create an account for *email*.

    Held until this session commits or rolls back. PostgreSQL: an advisory
    lock on the address. SQLite: the database's write lock, taken by a
    statement that writes nothing.
    """
    connection = await db.connection()
    if connection.dialect.name == "postgresql":
        key = f"register:{email}"
        await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0))))
    else:
        await db.execute(text("UPDATE users SET email = email WHERE 1 = 0"))


def _by_email(email: str) -> Any:
    """Accounts holding *email*, the one whose address is proven first.

    Two accounts can hold one address: an account whose address was never
    confirmed is not merged with a later sign-in that proves the address
    (see ``web/api/oauth.py``), so that sign-in gets an account of its own.
    Every lookup by address therefore names its order: a proven address
    outranks an unproven one, then the older account.
    """
    return (
        select(User)
        .where(User.email == email)
        .order_by(User.email_verified.desc(), User.created_at.asc(), User.id.asc())
    )


@router.get("/registration-status")
async def registration_status(
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> dict[str, Any]:
    """Public endpoint: returns registration mode and legacy enabled flag."""
    reg_mode = await get_setting(db, "registration_mode", "")
    if not reg_mode:
        value = await get_setting(db, SETTING_REGISTRATION_ENABLED, default="true")
        reg_mode = "open" if value.lower() != "false" else "disabled"
    email_verif = await get_setting(db, "email_verification_enabled", default="false")
    smtp_ok = _smtp_configured()
    return {
        "registration_enabled": reg_mode != "disabled",
        "registration_mode": reg_mode,
        "email_verification_enabled": email_verif.lower() == "true" and smtp_ok,
        "smtp_configured": smtp_ok,
    }


VERIFICATION_CODE_EXPIRY_MINUTES = 5
VERIFICATION_CODE_RATE_LIMIT_SECONDS = 60


@router.post("/send-verification-code")
async def send_verification_code(
    body: SendVerificationCodeRequest,
    request: Request,
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> dict[str, Any]:
    """Send a 6-digit verification code to the given email address."""
    if not _smtp_configured():
        raise AppError("smtp_not_configured", status_code=503)
    await _admit_code_send(db, request, address=body.email, purpose="register")

    # Check email not already registered
    existing = await db.execute(_by_email(body.email).limit(1))
    if existing.scalars().first() is not None:
        raise AppError("email_already_registered", status_code=409)


    code = f"{secrets.randbelow(1000000):06d}"
    verification = EmailVerification(
        email=body.email,
        code=code,
        purpose="register",
        expires_at=datetime.now(UTC) + timedelta(minutes=VERIFICATION_CODE_EXPIRY_MINUTES),
    )
    db.add(verification)
    await db.commit()

    await send_verification_email(body.email, code, locale=body.locale or "en")

    return {
        "message": "Verification code sent",
        "expires_in": VERIFICATION_CODE_EXPIRY_MINUTES * 60,
    }


@router.post("/register", response_model=TokenResponse)
async def register(
    body: RegisterRequest,
    request: Request,
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> TokenResponse:
    # The first administrator is created only by /setup. The lock is the
    # same one /setup takes, so a registration cannot slip in as that account.
    # Once any account exists, the unlocked count is enough and registration
    # does not hold the instance lock through the rest of the request.
    if await user_count(db) == 0 and await locked_user_count(db) == 0:
        raise AppError(
            "system_not_initialized",
            status_code=403,
            detail="Create the first administrator from the setup page.",
        )
    # Try new registration_mode first, fall back to legacy registration_enabled
    reg_mode = await get_setting(db, "registration_mode", "")
    if not reg_mode:
        reg_enabled = await get_setting(db, SETTING_REGISTRATION_ENABLED, default="true")
        reg_mode = "open" if reg_enabled.lower() != "false" else "disabled"

    if reg_mode == "disabled":
        raise AppError("registration_disabled", status_code=403)
    if reg_mode == "invite" and not body.invite_code:
        raise AppError("invite_code_required")

    # Check email uniqueness
    email_result = await db.execute(_by_email(body.email).limit(1))
    if email_result.scalars().first() is not None:
        raise AppError("email_already_registered", status_code=409)

    # Whether this request proved that the address belongs to its sender.
    address_proven = False

    # Validate email verification code if email verification is enabled AND SMTP is available
    email_verif_enabled = await get_setting(db, "email_verification_enabled", default="false")
    if email_verif_enabled.lower() == "true" and _smtp_configured():
        if not body.verification_code:
            raise AppError("email_verification_required")
        await _admit_code_check(db, request)
        # Find the latest unexpired, unverified code for this email
        verif_result = await db.execute(
            select(EmailVerification)
            .where(
                EmailVerification.email == body.email,
                EmailVerification.purpose == "register",
                EmailVerification.verified_at == None,  # noqa: E711
                EmailVerification.expires_at > datetime.now(UTC),
            )
            .order_by(EmailVerification.created_at.desc())
            .limit(1)
        )
        verif = verif_result.scalar_one_or_none()
        if verif is None:
            raise AppError("verification_code_expired")
        # Spends an attempt atomically, then compares; marks the code used.
        await check_emailed_code(db, verif, body.verification_code, **_client_tries(request))
        address_proven = True

    # The invite is consumed last, after the address has passed its own
    # check, so that a wrong verification code does not use up an invite.
    if reg_mode == "invite":
        # Atomic increment: the UPDATE only succeeds when the code exists,
        # is active, has not expired, and still has remaining uses.
        # This prevents the non-atomic read-modify-write race condition where
        # two concurrent requests both pass the use_count check before either
        # commits.
        now_utc = datetime.now(UTC)
        invite_result = await db.execute(
            update(InviteCode)
            .where(
                InviteCode.code == body.invite_code,
                InviteCode.is_active == True,  # noqa: E712
                InviteCode.use_count < InviteCode.max_uses,
                (InviteCode.expires_at == None)  # noqa: E711
                | (InviteCode.expires_at > now_utc),
            )
            .values(use_count=InviteCode.use_count + 1)
            .returning(InviteCode)
        )
        invite = invite_result.scalar_one_or_none()
        if invite is None:
            # Distinguish the failure reason with a second read (read-only,
            # no TOCTOU risk here — we are only producing a helpful error
            # message after the atomic operation already rejected the request).
            diag_result = await db.execute(
                select(InviteCode).where(InviteCode.code == body.invite_code)
            )
            diag = diag_result.scalar_one_or_none()
            if diag is None or not diag.is_active:
                raise AppError("invite_code_invalid")
            elif diag.expires_at and diag.expires_at.replace(tzinfo=UTC) < now_utc:
                raise AppError("invite_code_expired")
            else:
                raise AppError("invite_code_exhausted")
        await db.flush()

    # Auto-bind to the default plan (Free, by convention) so the quota
    # resolver always finds a finite tier; the helper returns ``None``
    # on a missing seed row, in which case the backfill migration (or
    # admin activation) will catch it later.
    default_plan_id = await get_default_plan_id(db)
    # Hashed before the lock below, which on SQLite is the only writer's.
    password_hash = await hash_password_async(body.password)
    # Two registrations of one address at the same moment both pass the check
    # above. From here to the commit they go one after the other, and the
    # second finds the first's account.
    await _lock_address(db, body.email)
    if (await db.execute(_by_email(body.email).limit(1))).scalars().first() is not None:
        raise AppError("email_already_registered", status_code=409)
    user = User(
        password_hash=password_hash,
        email=body.email,
        # Proven only by the emailed code checked above.  A deployment that
        # registers without one accepts the address at face value for
        # signing in, but an unproven address is never a match target for a
        # provider sign-in (see the auto-bind gate in ``web/api/oauth.py``),
        # so a provider sign-in for the address never lands in this account.
        email_verified=address_proven,
        is_admin=False,
        privacy_accepted_at=datetime.now(UTC) if body.privacy_accepted else None,
        plan_id=default_plan_id,
    )
    db.add(user)
    await db.flush()

    access, refresh = start_session(user, method="register")
    await record_account(
        db,
        user,
        actions.AUTH_REGISTER,
        detail=None,
    )
    await db.commit()

    # Notify admins of new registration (fire-and-forget).
    spawn_background(
        notify_admins(
            "new_user_registration",
            "New User Registered",
            [
                f"Email: {body.email}",
            ],
            event_time=datetime.now(UTC),
        )
    )

    # Reload with oauth_bindings for response serialization
    result = await db.execute(
        select(User).options(selectinload(User.oauth_bindings)).where(User.id == user.id)
    )
    user = result.scalar_one()

    return _build_token_response(user, access, refresh)


async def _count_wrong_passwords(
    db: AsyncSession,
    request: Request,
    accounts: list[User],
    limit: int,
    lock: timedelta,
) -> None:
    """Record a wrong password at each of *accounts*; lock those at the limit."""
    for account in accounts:
        await _record_login(db, request, account, method="password", success=False, failure_reason="wrong_password")
        if not limit:
            continue
        until = await record_password_failure(db, user_id=account.id, limit=limit, lock=lock)
        if until is not None:
            logger.warning(
                "Password sign-in locked for account %s until %s after %d failed attempts",
                account.id, until.isoformat(), limit,
            )
            await _record_login(db, request, account, method="password", success=False, failure_reason="account_locked_now")
            emit_alert(
                LOGIN_LOCKED,
                subject_type="user",
                subject_id=account.id,
                subject_name=account.username,
                details={"locked_until": until.isoformat(), "failed_attempts": limit},
            )


@router.post("/login", response_model=None)
async def login(
    body: LoginRequest,
    request: Request,
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> TokenResponse | JSONResponse:
    # Failed password attempts are limited per client address and per
    # account.  Every refusal below runs a password hash comparison, and a
    # locked account is answered exactly like a wrong password, so neither
    # the answer nor its timing tells whether an address has an account.
    ip_unit = await _admit_password_attempt_from_client(db, request)

    candidates = (
        await db.scalars(
            _by_email(body.email).options(selectinload(User.oauth_bindings)).limit(5)
        )
    ).all()
    if not candidates:
        await verify_password_async(body.password, dummy_password_hash())
        await _record_login(db, request, None, method="password", success=False, failure_reason="user_not_found", email=body.email)
        raise AppError("invalid_credentials", status_code=401)

    # Where two accounts hold the address, a password signs in to the
    # account it was set on, and to no other.  Each account with a password
    # spends one of its attempts before its password is compared; a locked
    # account is skipped as if its password were wrong.  A comparison that
    # failed counts at that account even when another account matched, and
    # the client address keeps the attempt: otherwise whoever holds one of
    # the accounts could sign in to it with each guess at the other's
    # password and never be counted.
    account_limit, account_window = _account_password_rule()
    matched: User | None = None
    tried: list[User] = []
    locked: list[User] = []
    for candidate in candidates:
        if candidate.password_hash is None:
            continue
        if account_limit and not await claim_password_attempt(
            db, user_id=candidate.id, email=candidate.email or body.email,
            limit=account_limit, window=account_window,
        ):
            await verify_password_async(body.password, dummy_password_hash())
            locked.append(candidate)
            continue
        tried.append(candidate)
        if await verify_password_async(body.password, candidate.password_hash):
            matched = candidate
            break

    if matched is None:
        if not tried and not locked:
            # No account here has a password: compare anyway.
            await verify_password_async(body.password, dummy_password_hash())
            await _record_login(db, request, candidates[0], method="password", success=False, failure_reason="wrong_password")
        for candidate in locked:
            await _record_login(db, request, candidate, method="password", success=False, failure_reason="account_locked")
        await _count_wrong_passwords(db, request, tried, account_limit, account_window)
        raise AppError("invalid_credentials", status_code=401)

    user = matched
    failed = [candidate for candidate in tried if candidate is not user]
    await _count_wrong_passwords(db, request, failed, account_limit, account_window)
    # The password is right and no other password was compared: this
    # attempt is not a failure.
    if ip_unit is not None and not failed:
        await release_to_window(db, ip_unit)
    await clear_password_failures(db, user_id=user.id)
    await db.commit()

    if not user.is_active:
        await _record_login(db, request, user, method="password", success=False, failure_reason="account_disabled")
        raise AppError("account_disabled", status_code=403)

    # 2FA check: if TOTP is enabled, return a temp token instead of full auth
    if user.totp_enabled:
        temp_token = _create_2fa_temp_token(
            user.id,
            method="password",
            session_generation=int(user.session_generation or 0),
        )
        await _record_login(db, request, user, method="password", success=False, failure_reason=audit.PENDING_SECOND_FACTOR)
        return JSONResponse(content={"requires_2fa": True, "temp_token": temp_token})

    access, refresh = start_session(user, method="password")
    await db.commit()

    await _record_login(db, request, user, method="password", success=True)

    # Reload with oauth_bindings (commit expires loaded attributes)
    result = await db.execute(
        select(User).options(selectinload(User.oauth_bindings)).where(User.id == user.id)
    )
    user = result.scalar_one()

    return _build_token_response(user, access, refresh)


@router.post("/send-login-code")
async def send_login_code(
    body: SendLoginCodeRequest,
    request: Request,
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> dict[str, Any]:
    """Send a 6-digit OTP code for passwordless login."""
    if not _smtp_configured():
        raise AppError("smtp_not_configured", status_code=503)
    await _admit_code_send(db, request, address=body.email, purpose="login")

    # Answered the same whether or not the address has an account: a code
    # is issued either way (keeping the resend interval below identical) and
    # mailed only to an active account's address.
    user = await db.scalar(_by_email(body.email).limit(1))
    deliver = user is not None and user.is_active


    code = f"{secrets.randbelow(1000000):06d}"
    verification = EmailVerification(
        email=body.email,
        code=code,
        purpose="login",
        expires_at=datetime.now(UTC) + timedelta(minutes=VERIFICATION_CODE_EXPIRY_MINUTES),
    )
    db.add(verification)
    await db.commit()

    if deliver:
        await send_verification_email(body.email, code, purpose="login", locale=body.locale or "en")

    return {
        "message": "Login code sent",
        "expires_in": VERIFICATION_CODE_EXPIRY_MINUTES * 60,
    }


@router.post("/login-with-code", response_model=TokenResponse)
async def login_with_code(
    body: LoginWithCodeRequest,
    request: Request,
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> TokenResponse | JSONResponse:
    """Passwordless login using an email OTP code."""
    await _admit_code_check(db, request)
    # A code proves the address, so it signs in to the account whose address
    # is proven, when two accounts hold it.
    user = await db.scalar(
        _by_email(body.email).options(selectinload(User.oauth_bindings)).limit(1)
    )

    # The code is checked before anything is said about the account: an
    # address without an account (or a disabled one) is issued codes that
    # are never mailed, so its answers are those of a wrong code.
    # Find the latest unexpired, unverified code for this email+purpose
    verif_result = await db.execute(
        select(EmailVerification)
        .where(
            EmailVerification.email == body.email,
            EmailVerification.purpose == "login",
            EmailVerification.verified_at == None,  # noqa: E711
        )
        .order_by(EmailVerification.created_at.desc())
        .limit(1)
    )
    verif = verif_result.scalar_one_or_none()

    if verif is None:
        await _record_login(db, request, user, method="email_code", success=False, failure_reason="verification_code_expired", email=body.email)
        raise AppError("verification_code_expired")

    if verif.expires_at.replace(tzinfo=UTC) < datetime.now(UTC):
        await _record_login(db, request, user, method="email_code", success=False, failure_reason="verification_code_expired", email=body.email)
        raise AppError("verification_code_expired")

    # Spends an attempt atomically, then compares; marks the code used.
    try:
        await check_emailed_code(db, verif, body.code, **_client_tries(request))
    except AppError as exc:
        await _record_login(db, request, user, method="email_code", success=False, failure_reason=exc.error_code, email=body.email)
        raise

    if user is None:
        await db.rollback()
        await _record_login(db, request, None, method="email_code", success=False, failure_reason="email_not_registered", email=body.email)
        raise AppError("verification_code_invalid")
    if not user.is_active:
        await _record_login(db, request, user, method="email_code", success=False, failure_reason="account_disabled")
        raise AppError("account_disabled", status_code=403)
    if await _emailed_code_is_refused(db, user):
        # Said only to whoever holds a code mailed to the account's address.
        await _record_login(db, request, user, method="email_code", success=False, failure_reason="account_held_by_provider")
        raise AppError("account_held_by_provider", status_code=403)

    # The address is proven: earlier failed password attempts are forgotten.
    await clear_password_failures(db, user_id=user.id)

    if not user.email_verified:
        await _first_proof_of_address(db, user, keep_password=False, issues_session=True)
        db.expire(user, ["oauth_bindings"])

    # 2FA check, same as /login: the email code replaces the password, not
    # the second factor.
    if user.totp_enabled:
        await db.commit()
        temp_token = _create_2fa_temp_token(
            user.id,
            method="email_code",
            session_generation=int(user.session_generation or 0),
        )
        await _record_login(db, request, user, method="email_code", success=False, failure_reason=audit.PENDING_SECOND_FACTOR)
        return JSONResponse(content={"requires_2fa": True, "temp_token": temp_token})

    # Issue tokens (same pattern as /login)
    access, refresh = start_session(user, method="email_code")
    await db.commit()

    await _record_login(db, request, user, method="email_code", success=True)

    # Reload with oauth_bindings (commit expires loaded attributes)
    result = await db.execute(
        select(User).options(selectinload(User.oauth_bindings)).where(User.id == user.id)
    )
    user = result.scalar_one()

    return _build_token_response(user, access, refresh)


@router.post("/refresh", response_model=TokenResponse)
async def refresh_token(
    body: RefreshRequest,
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> TokenResponse:
    payload = decode_token(body.refresh_token)
    if payload.get("type") != "refresh":
        raise AppError("invalid_token_type", status_code=401)

    user_id = payload.get("sub")
    if not user_id:
        raise AppError("invalid_token_payload", status_code=401)

    result = await db.execute(
        select(User).options(selectinload(User.oauth_bindings)).where(User.id == user_id)
    )
    user = result.scalar_one_or_none()
    if user is None:
        raise AppError("user_not_found", status_code=401)

    if not user.is_active:
        raise AppError("account_disabled", status_code=403)

    presented = hash_refresh_token(body.refresh_token)
    if user.refresh_token != presented:
        raise AppError("refresh_token_mismatch", status_code=401)

    if session_token_revoked(user, payload):
        raise AppError("session_invalidated", status_code=401)

    if (
        user.refresh_token_expires_at is not None
        and user.refresh_token_expires_at.replace(tzinfo=UTC) < datetime.now(UTC)
    ):
        raise AppError("refresh_token_expired", status_code=401)

    renewed = str(payload.get("method") or "unknown")
    # Only the provider knows whether this person may still sign in. A token
    # that does not say so (issued before tokens named how their session
    # started) is still not renewed for an account whose only way in is a
    # provider: no session of such an account started anywhere else.
    if held_by_provider(renewed) or await provider_holding(db, user) is not None:
        raise AppError("sso_session_ended", status_code=401)

    # Token rotation: issue new pair. The stored hash is replaced only when
    # it is still the one just checked, so a revocation that committed in
    # between is not overwritten by this rotation.
    generation = int(user.session_generation or 0)
    access, refresh = issue_session_tokens(user, method=renewed)
    rotated = await db.execute(
        update(User)
        .where(
            User.id == user.id,
            User.refresh_token == presented,
            User.session_generation == generation,
        )
        .values(
            refresh_token=hash_refresh_token(refresh),
            refresh_token_expires_at=datetime.now(UTC) + refresh_lifetime(renewed),
        )
    )
    if not isinstance(rotated, CursorResult) or rotated.rowcount != 1:
        await db.rollback()
        raise AppError("refresh_token_mismatch", status_code=401)
    await db.commit()

    # Reload with oauth_bindings (commit expires loaded attributes)
    result = await db.execute(
        select(User).options(selectinload(User.oauth_bindings)).where(User.id == user.id)
    )
    user = result.scalar_one()

    return _build_token_response(user, access, refresh)


@router.get("/me", response_model=ApiResponse)
async def me(
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    # Reload user with oauth_bindings for response serialization
    result = await db.execute(
        select(User).options(selectinload(User.oauth_bindings)).where(User.id == current_user.id)
    )
    user = result.scalar_one()

    # Check getting-started steps via lightweight EXISTS queries
    uid = current_user.id
    has_connector_row = await db.execute(select(Connector.id).where(Connector.user_id == uid).limit(1))
    has_agent_row = await db.execute(select(Agent.id).where(Agent.user_id == uid).limit(1))
    has_conversation_row = await db.execute(select(Conversation.id).where(Conversation.user_id == uid).limit(1))

    info = _build_user_info(
        user,
        has_connector=has_connector_row.first() is not None,
        has_agent=has_agent_row.first() is not None,
        has_conversation=has_conversation_row.first() is not None,
    )
    if info.security_notice is not None:
        # Which of the notice's items are on again, read from the rows: the
        # notice keeps offering only what is still off after a reload.
        info.security_notice["turned_back_on"] = await turned_back_on(db, user)
    return ApiResponse(data=info.model_dump())


@router.post("/me/security-notice/dismiss", response_model=ApiResponse)
async def dismiss_security_notice(
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Hide the notice; what it keeps for restoring stays restorable."""
    user = await db.get(User, current_user.id)
    assert user is not None
    notice = user.security_notice
    if isinstance(notice, dict) and not notice.get("dismissed_at"):
        user.security_notice = {**notice, "dismissed_at": datetime.now(UTC).isoformat()}
        await db.commit()
    return ApiResponse(data={"dismissed": True})


@router.post("/me/security-notice/restore", response_model=ApiResponse)
async def restore_from_security_notice(
    body: SecurityNoticeRestoreRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Put back what the notice kept.

    ``system_instructions`` and ``default_agent``; ``shared`` (share one item
    again where it was shared) and ``subscription`` (subscribe again), each
    named by ``resource_type`` and ``resource_id``.

    The default agent is put back only while the agent exists, is visible to
    the user and is switched on. Sharing and subscribing again take the
    ordinary publish and subscribe steps with the checks they make now.
    When one of these is refused nothing changes, the answer names the
    reason under ``skipped`` and the item stays restorable.
    """
    from fim_one.core.assembly.errors import AssemblyRefusal
    from fim_one.core.assembly.principal import AuthMethod, resolve_principal
    from fim_one.core.assembly.visibility import ResourceKind, authorize_entry
    from fim_one.web.services.address_claim import put_back, saved_key

    async def _locked() -> tuple[User, dict[str, Any], dict[str, Any]]:
        # The notice as it is now, its row locked until the commit (no-op on
        # SQLite): restores running together each change what the other
        # left instead of writing back an older copy.
        row = (
            await db.execute(
                select(User)
                .where(User.id == current_user.id)
                .with_for_update(of=User)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        current = row.security_notice if isinstance(row.security_notice, dict) else {}
        return row, current, dict(current.get("saved") or {})

    if body.item in ("shared", "subscription"):
        group = "shared" if body.item == "shared" else "subscriptions"
        key = saved_key(body.resource_type or "", body.resource_id or "")
        user = await db.get(User, current_user.id)
        assert user is not None
        notice = user.security_notice if isinstance(user.security_notice, dict) else {}
        entry = dict((notice.get("saved") or {}).get(group) or {}).get(key)
        if not entry:
            raise AppError("security_notice_nothing_to_restore", status_code=404)
        # Publishing and subscribing commit; the notice is read again after.
        reason = await put_back(db, user, body.item, entry)
        if reason is not None:
            return ApiResponse(
                data={
                    "restored": None,
                    "skipped": [{"item": body.item, "id": key, "reason": reason}],
                }
            )
        user, notice, saved = await _locked()
        kept = dict(saved.get(group) or {})
        kept.pop(key, None)
        saved[group] = kept
        user.security_notice = {**notice, "saved": saved}
        await db.commit()
        return ApiResponse(data={"restored": body.item, "skipped": []})
    user, notice, saved = await _locked()
    value = saved.get(body.item)
    if not value:
        await db.rollback()
        raise AppError("security_notice_nothing_to_restore", status_code=404)
    if body.item == "system_instructions":
        user.system_instructions = value
    else:
        try:
            principal = await resolve_principal(
                db, user_id=user.id, auth=AuthMethod.SESSION, user=user
            )
            await authorize_entry(db, principal, ResourceKind.AGENT, value)
        except AssemblyRefusal as refusal:
            await db.rollback()
            return ApiResponse(
                data={
                    "restored": None,
                    "skipped": [{"item": body.item, "id": value, "reason": refusal.error_code}],
                }
            )
        user.default_agent_id = value
    saved.pop(body.item, None)
    user.security_notice = {**notice, "saved": saved}
    await db.commit()
    return ApiResponse(data={"restored": body.item, "skipped": []})


def _dt(v: datetime | None) -> str | None:
    """Serialize a datetime to ISO 8601 string or None."""
    return v.isoformat() if v else None


@router.get("/me/export")
async def export_my_data(
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> JSONResponse:
    """Export all user data as JSON (GDPR Article 15 & 20 — right of access & portability)."""
    uid = current_user.id

    # --- Profile ---
    result = await db.execute(
        select(User).options(selectinload(User.oauth_bindings)).where(User.id == uid)
    )
    user = result.scalar_one()
    profile = {
        "id": user.id,
        "username": user.username,
        "display_name": user.display_name,
        "email": user.email,
        "is_admin": user.is_admin,
        "preferred_language": user.preferred_language,
        "onboarding_completed": user.onboarding_completed,
        "avatar": public_avatar_value(user.id, user.avatar),
        "oauth_provider": user.oauth_provider,
        "system_instructions": user.system_instructions,
        "privacy_accepted_at": _dt(getattr(user, "privacy_accepted_at", None)),
        "created_at": _dt(user.created_at),
        "updated_at": _dt(user.updated_at),
        "oauth_bindings": [
            {
                "provider": b.provider,
                "email": b.email,
                "display_name": b.display_name,
                "bound_at": _dt(b.bound_at),
            }
            for b in (user.oauth_bindings or [])
        ],
    }

    # --- Conversations + Messages ---
    conv_result = await db.execute(
        select(Conversation)
        .options(selectinload(Conversation.messages))
        .where(Conversation.user_id == uid)
    )
    conversations = []
    for conv in conv_result.scalars().all():
        conversations.append({
            "id": conv.id,
            "title": conv.title,
            "mode": conv.mode,
            "agent_id": conv.agent_id,
            "status": conv.status,
            "starred": conv.starred,
            "model_name": conv.model_name,
            "total_tokens": conv.total_tokens,
            "business_ref": conv.business_ref,
            "created_at": _dt(conv.created_at),
            "updated_at": _dt(conv.updated_at),
            "messages": [
                {
                    "id": m.id,
                    "role": m.role,
                    "content": m.content,
                    "message_type": m.message_type,
                    "created_at": _dt(m.created_at),
                }
                for m in (conv.messages or [])
            ],
        })

    # --- Agents ---
    agent_result = await db.execute(select(Agent).where(Agent.user_id == uid))
    agents = [
        {
            "id": a.id,
            "name": a.name,
            "description": a.description,
            "instructions": a.instructions,
            "execution_mode": a.execution_mode,
            "status": a.status,
            "icon": a.icon,
            "created_at": _dt(a.created_at),
            "updated_at": _dt(a.updated_at),
        }
        for a in agent_result.scalars().all()
    ]

    # --- Knowledge Bases ---
    kb_result = await db.execute(select(KnowledgeBase).where(KnowledgeBase.user_id == uid))
    knowledge_bases = [
        {
            "id": kb.id,
            "name": kb.name,
            "description": kb.description,
            "chunk_strategy": kb.chunk_strategy,
            "chunk_size": kb.chunk_size,
            "document_count": kb.document_count,
            "status": kb.status,
            "created_at": _dt(kb.created_at),
            "updated_at": _dt(kb.updated_at),
        }
        for kb in kb_result.scalars().all()
    ]

    # --- Connectors (exclude credentials) ---
    conn_result = await db.execute(select(Connector).where(Connector.user_id == uid))
    connectors = [
        {
            "id": c.id,
            "name": c.name,
            "description": c.description,
            "type": c.type,
            "base_url": c.base_url,
            "auth_type": c.auth_type,
            "status": c.status,
            "created_at": _dt(c.created_at),
            "updated_at": _dt(c.updated_at),
        }
        for c in conn_result.scalars().all()
    ]

    # --- Model Configs (exclude api_key) ---
    mc_result = await db.execute(select(ModelConfig).where(ModelConfig.user_id == uid))
    model_configs = [
        {
            "id": mc.id,
            "name": mc.name,
            "provider": mc.provider,
            "model_name": mc.model_name,
            "base_url": mc.base_url,
            "category": mc.category,
            "role": mc.role,
            "is_default": mc.is_default,
            "created_at": _dt(mc.created_at),
            "updated_at": _dt(mc.updated_at),
        }
        for mc in mc_result.scalars().all()
    ]

    # --- Workflows + Runs ---
    wf_result = await db.execute(
        select(Workflow).options(selectinload(Workflow.runs)).where(Workflow.user_id == uid)
    )
    workflows = []
    for wf in wf_result.scalars().all():
        workflows.append({
            "id": wf.id,
            "name": wf.name,
            "description": wf.description,
            "status": wf.status,
            "created_at": _dt(wf.created_at),
            "updated_at": _dt(wf.updated_at),
            "runs": [
                {
                    "id": r.id,
                    "status": r.status,
                    "started_at": _dt(r.started_at),
                    "completed_at": _dt(r.completed_at),
                    "duration_ms": r.duration_ms,
                    "error": r.error,
                    "created_at": _dt(r.created_at),
                }
                for r in (wf.runs or [])
            ],
        })

    # --- Skills ---
    skill_result = await db.execute(select(Skill).where(Skill.user_id == uid))
    skills = [
        {
            "id": s.id,
            "name": s.name,
            "description": s.description,
            "content": s.content,
            "status": s.status,
            "created_at": _dt(s.created_at),
            "updated_at": _dt(s.updated_at),
        }
        for s in skill_result.scalars().all()
    ]

    # --- API Keys (metadata only — exclude key_hash) ---
    ak_result = await db.execute(select(ApiKey).where(ApiKey.user_id == uid))
    api_keys = [
        {
            "id": ak.id,
            "name": ak.name,
            "key_prefix": ak.key_prefix,
            "scopes": ak.scopes,
            "is_active": ak.is_active,
            "expires_at": _dt(ak.expires_at),
            "last_used_at": _dt(ak.last_used_at),
            "total_requests": ak.total_requests,
            "created_at": _dt(ak.created_at),
        }
        for ak in ak_result.scalars().all()
    ]

    # --- Login History ---
    lh_result = await db.execute(select(LoginHistory).where(LoginHistory.user_id == uid))
    login_history = [
        {
            "id": lh.id,
            "ip_address": lh.ip_address,
            "user_agent": lh.user_agent,
            "success": lh.success,
            "failure_reason": lh.failure_reason,
            "created_at": _dt(lh.created_at),
        }
        for lh in lh_result.scalars().all()
    ]

    # --- Org Memberships ---
    om_result = await db.execute(select(OrgMembership).where(OrgMembership.user_id == uid))
    org_memberships = [
        {
            "id": om.id,
            "org_id": om.org_id,
            "role": om.role,
            "created_at": _dt(om.created_at),
        }
        for om in om_result.scalars().all()
    ]

    # --- Eval Data ---
    ed_result = await db.execute(select(EvalDataset).where(EvalDataset.user_id == uid))
    eval_datasets = [
        {
            "id": ed.id,
            "name": ed.name,
            "description": ed.description,
            "created_at": _dt(ed.created_at),
        }
        for ed in ed_result.scalars().all()
    ]

    ec_result = await db.execute(select(EvalCase).where(EvalCase.user_id == uid))
    eval_cases = [
        {
            "id": ec.id,
            "dataset_id": ec.dataset_id,
            "prompt": ec.prompt,
            "expected_behavior": ec.expected_behavior,
            "created_at": _dt(ec.created_at),
        }
        for ec in ec_result.scalars().all()
    ]

    er_result = await db.execute(select(EvalRun).where(EvalRun.user_id == uid))
    eval_runs = [
        {
            "id": er.id,
            "agent_id": er.agent_id,
            "dataset_id": er.dataset_id,
            "status": er.status,
            "total_cases": er.total_cases,
            "passed_cases": er.passed_cases,
            "failed_cases": er.failed_cases,
            "completed_at": _dt(er.completed_at),
            "created_at": _dt(er.created_at),
        }
        for er in er_result.scalars().all()
    ]

    # --- Assemble export ---
    export_data = {
        "export_date": datetime.now(UTC).isoformat(),
        "profile": profile,
        "conversations": conversations,
        "agents": agents,
        "knowledge_bases": knowledge_bases,
        "connectors": connectors,
        "model_configs": model_configs,
        "workflows": workflows,
        "skills": skills,
        "api_keys": api_keys,
        "login_history": login_history,
        "org_memberships": org_memberships,
        "eval_datasets": eval_datasets,
        "eval_cases": eval_cases,
        "eval_runs": eval_runs,
    }

    # The record is written on a session of its own: this one gives its
    # connection back first, so the request never waits for a second
    # connection while holding one.
    await release_session(db)
    # Written on its own: the export changed nothing, and its record must
    # not be able to fail it.
    await audit.record(
        actions.EXPORT_OWN_DATA,
        actor=audit.actor_of(current_user),
        target_type="user",
        target_id=current_user.id,
        target_label=current_user.username or current_user.email,
    )

    today = datetime.now(UTC).strftime("%Y-%m-%d")
    return JSONResponse(
        content=export_data,
        headers={
            "Content-Disposition": f'attachment; filename="fim-one-data-export-{today}.json"',
        },
    )


@router.patch("/profile", response_model=ApiResponse)
async def update_profile(
    body: UpdateProfileRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    result = await db.execute(select(User).where(User.id == current_user.id))
    user = result.scalar_one()
    if body.display_name is not None:
        user.display_name = body.display_name or None
    if body.system_instructions is not None:
        user.system_instructions = body.system_instructions or None
    if body.preferred_language is not None:
        user.preferred_language = body.preferred_language
    if body.onboarding_completed is not None:
        user.onboarding_completed = body.onboarding_completed
    if body.avatar is not None:
        # The schema only lets a built-in token (or "" to clear) through;
        # an uploaded image is set by POST /avatar alone.
        user.avatar = body.avatar or None
        remove_uploaded_avatars(user.id)
    if body.timezone is not None:
        user.timezone = body.timezone or None
    if body.default_agent_id is not None:
        user.default_agent_id = body.default_agent_id or None
    if body.default_exec_mode is not None:
        user.default_exec_mode = body.default_exec_mode or None
    if body.default_reasoning is not None:
        user.default_reasoning = body.default_reasoning
    if body.username is not None:
        if not body.username or not body.username.strip():
            raise AppError("username_empty")
        new_username = body.username.strip()
        if is_reserved_username(new_username) and new_username != user.username:
            raise AppError("username_reserved")
        # Only apply cooldown & uniqueness check if username is actually changing
        if new_username != user.username:
            # First-time username setup (NULL) skips cooldown
            if user.username is not None and user.username_changed_at is not None:
                cooldown_days = 7
                cooldown_end = user.username_changed_at + timedelta(days=cooldown_days)
                now = datetime.now(UTC)
                # username_changed_at may be naive (UTC assumed) — compare accordingly
                naive_now = now.replace(tzinfo=None)
                if naive_now < cooldown_end:
                    remaining = (cooldown_end - naive_now).days + 1
                    raise AppError(
                        "username_cooldown",
                        detail=f"Username can only be changed once every {cooldown_days} days. "
                               f"Please wait {remaining} more day(s).",
                        detail_args={"days": remaining},
                    )
            # Check uniqueness (exclude current user)
            username_result = await db.execute(
                select(User).where(User.username == new_username, User.id != user.id)
            )
            if username_result.scalar_one_or_none() is not None:
                raise AppError("username_taken", status_code=409)
            previous_username = user.username
            user.username = new_username
            user.username_changed_at = datetime.now(UTC).replace(tzinfo=None)
            # The username is what later records call this person: the
            # change is recorded, under the old name, with both.
            await audit.record(
                actions.AUTH_USERNAME_CHANGE,
                actor=replace(audit.actor_of(user), label=previous_username or user.email),
                target_type="user",
                target_id=user.id,
                target_label=new_username,
                changes=diff_changes({"username": previous_username}, {"username": new_username}),
                db=db,
            )
    await db.commit()

    # Reload with oauth_bindings for response serialization
    result = await db.execute(
        select(User).options(selectinload(User.oauth_bindings)).where(User.id == user.id)
    )
    user = result.scalar_one()
    return ApiResponse(data=_build_user_info(user).model_dump())


AVATAR_MAX_SIZE = 5 * 1024 * 1024  # 5MB


@router.post("/avatar", response_model=ApiResponse)
async def upload_avatar(
    file: UploadFile = File(...),  # noqa: B008
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Upload a custom avatar image."""
    # Validate file extension
    ext = Path(file.filename or "").suffix.lower()
    if ext not in AVATAR_ALLOWED_EXTENSIONS:
        raise AppError("avatar_invalid_format", status_code=400)

    # Read and validate size
    content = await file.read()
    if len(content) > AVATAR_MAX_SIZE:
        raise AppError("avatar_too_large", status_code=400)

    # Save to uploads/avatars/{user_id}_{ts}{ext}.  The name is built from
    # the server-side user id and a validated extension only.
    avatar_dir = avatars_dir()
    avatar_dir.mkdir(parents=True, exist_ok=True)

    # Remove this user's previous avatar files (any extension / timestamp).
    remove_uploaded_avatars(current_user.id)

    ts = int(datetime.now(UTC).timestamp())
    avatar_filename = f"{current_user.id}_{ts}{ext}"
    stored_value = f"avatars/{avatar_filename}"
    if uploaded_avatar_name(current_user.id, stored_value) is None:
        raise AppError("avatar_invalid_format", status_code=400)
    (avatar_dir / avatar_filename).write_bytes(content)

    # Update user record
    result = await db.execute(select(User).where(User.id == current_user.id))
    user = result.scalar_one()
    user.avatar = stored_value
    await db.commit()

    # Reload with oauth_bindings for response serialization
    result = await db.execute(
        select(User).options(selectinload(User.oauth_bindings)).where(User.id == user.id)
    )
    user = result.scalar_one()
    return ApiResponse(data=_build_user_info(user).model_dump())


@router.delete("/avatar", response_model=ApiResponse)
async def delete_avatar(
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Remove the current user's avatar."""
    result = await db.execute(select(User).where(User.id == current_user.id))
    user = result.scalar_one()

    # Only files this application wrote for this user are ever removed; the
    # stored value is never used as a path.
    remove_uploaded_avatars(user.id)

    user.avatar = None
    await db.commit()

    # Reload with oauth_bindings for response serialization
    result = await db.execute(
        select(User).options(selectinload(User.oauth_bindings)).where(User.id == user.id)
    )
    user = result.scalar_one()
    return ApiResponse(data=_build_user_info(user).model_dump())


@router.get("/avatar/{user_id}")
async def get_avatar(
    user_id: str,
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> FileResponse:
    """Serve a user's uploaded avatar image (public, no auth required)."""
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if user is None:
        raise AppError("avatar_not_found", status_code=404)

    # A stored value that is not this user's own uploaded image (including
    # values written before the field was validated) is treated as unset.
    avatar_path = uploaded_avatar_path(user.id, user.avatar)
    if avatar_path is None:
        raise AppError("avatar_not_found", status_code=404)

    return FileResponse(avatar_path, headers={"X-Content-Type-Options": "nosniff"})


@router.post("/change-password", response_model=ApiResponse)
async def change_password(
    body: ChangePasswordRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    result = await db.execute(select(User).where(User.id == current_user.id))
    user = result.scalar_one()
    if user.password_hash is None:
        raise AppError("oauth_password_change")
    if not await verify_password_async(body.current_password, user.password_hash):
        raise AppError("current_password_incorrect")
    user.password_hash = await hash_password_async(body.new_password)
    # Whoever else holds a session of the account loses it; the caller
    # gets a new one.
    session = _end_other_sessions(user, method="password")
    await record_account(db, user, actions.AUTH_PASSWORD_CHANGE)
    await db.commit()
    return ApiResponse(data={"message": "Password changed successfully", **session})


@router.post("/set-password", response_model=ApiResponse)
async def set_password(
    body: SetPasswordRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Allow OAuth-only users to set an initial password."""
    result = await db.execute(select(User).where(User.id == current_user.id))
    user = result.scalar_one()
    if user.password_hash is not None:
        raise AppError("password_already_set")
    if await provider_holding(db, user) is not None:
        # A password is a way in the provider cannot close.
        raise AppError("account_held_by_provider", status_code=403)
    user.password_hash = await hash_password_async(body.new_password)
    session = _end_other_sessions(user, method="password")
    await record_account(db, user, actions.AUTH_PASSWORD_SET)
    await db.commit()

    # Reload with oauth_bindings for response serialization
    result = await db.execute(
        select(User).options(selectinload(User.oauth_bindings)).where(User.id == user.id)
    )
    user = result.scalar_one()
    return ApiResponse(data={**_build_user_info(user).model_dump(), **session})


@router.post("/send-reset-code")
async def send_reset_code(
    body: SendResetCodeRequest,
    request: Request,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> dict[str, Any]:
    """Send a 6-digit OTP code for password reset (authenticated users only)."""
    if not _smtp_configured():
        raise AppError("smtp_not_configured", status_code=503)

    if not current_user.email:
        raise AppError("email_not_set", status_code=400)
    if await _emailed_code_is_refused(db, current_user):
        raise AppError("account_held_by_provider", status_code=403)
    await _admit_code_send(
        db, request, address=current_user.email, purpose="reset_password",
        signed_in_user_id=current_user.id,
    )


    code = f"{secrets.randbelow(1000000):06d}"
    verification = EmailVerification(
        email=current_user.email,
        code=code,
        purpose="reset_password",
        expires_at=datetime.now(UTC) + timedelta(minutes=VERIFICATION_CODE_EXPIRY_MINUTES),
    )
    db.add(verification)
    await db.commit()

    await send_verification_email(current_user.email, code, purpose="reset_password", locale=body.locale or "en")

    return {
        "message": "Reset code sent",
        "expires_in": VERIFICATION_CODE_EXPIRY_MINUTES * 60,
    }


@router.post("/reset-password", response_model=ApiResponse)
async def reset_password(
    body: ResetPasswordRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Reset password using OTP verification (authenticated users who forgot their password)."""
    if not current_user.email:
        raise AppError("email_not_set", status_code=400)
    if await _emailed_code_is_refused(db, current_user):
        raise AppError("account_held_by_provider", status_code=403)

    # Find the latest unexpired, unverified code for this email+purpose
    verif_result = await db.execute(
        select(EmailVerification)
        .where(
            EmailVerification.email == current_user.email,
            EmailVerification.purpose == "reset_password",
            EmailVerification.verified_at == None,  # noqa: E711
        )
        .order_by(EmailVerification.created_at.desc())
        .limit(1)
    )
    verif = verif_result.scalar_one_or_none()

    if verif is None:
        raise AppError("verification_code_expired")

    if verif.expires_at.replace(tzinfo=UTC) < datetime.now(UTC):
        raise AppError("verification_code_expired")

    # Spends an attempt atomically, then compares; marks the code used.
    await check_emailed_code(db, verif, body.code)

    # Set new password
    result = await db.execute(select(User).where(User.id == current_user.id))
    user = result.scalar_one()
    if not user.email_verified:
        await _first_proof_of_address(db, user, keep_password=True, issues_session=False)
    user.password_hash = await hash_password_async(body.new_password)
    await clear_password_failures(db, user_id=user.id)
    session = _end_other_sessions(user, method="email_code")
    await record_account(db, user, actions.AUTH_PASSWORD_RESET, detail="emailed code, signed in")
    await db.commit()

    return ApiResponse(data={"message": "Password reset successfully", **session})


@router.post("/send-forgot-code")
async def send_forgot_code(
    body: SendForgotCodeRequest,
    request: Request,
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> dict[str, Any]:
    """Send a 6-digit OTP for password reset (unauthenticated — login page)."""
    if not _smtp_configured():
        raise AppError("smtp_not_configured", status_code=503)
    await _admit_code_send(db, request, address=body.email, purpose="reset_password")

    # Answered the same whether or not the address has an account (see
    # ``send_login_code``).
    user = await db.scalar(_by_email(body.email).limit(1))
    deliver = user is not None and user.is_active


    code = f"{secrets.randbelow(1000000):06d}"
    verification = EmailVerification(
        email=body.email,
        code=code,
        purpose="reset_password",
        expires_at=datetime.now(UTC) + timedelta(minutes=VERIFICATION_CODE_EXPIRY_MINUTES),
    )
    db.add(verification)
    await db.commit()

    if deliver:
        await send_verification_email(body.email, code, purpose="reset_password", locale=body.locale or "en")

    return {
        "message": "Reset code sent",
        "expires_in": VERIFICATION_CODE_EXPIRY_MINUTES * 60,
    }


@router.post("/verify-forgot-code", response_model=ApiResponse)
async def verify_forgot_code(
    body: VerifyForgotCodeRequest,
    request: Request,
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Verify OTP code for forgot-password flow. Returns a reset_token for the next step."""
    await _admit_code_check(db, request)
    # The account is looked at after the code (see ``login_with_code``).
    user = await db.scalar(_by_email(body.email).limit(1))

    # Find the latest unverified code for this email+purpose
    verif_result = await db.execute(
        select(EmailVerification)
        .where(
            EmailVerification.email == body.email,
            EmailVerification.purpose == "reset_password",
            EmailVerification.verified_at == None,  # noqa: E711
        )
        .order_by(EmailVerification.created_at.desc())
        .limit(1)
    )
    verif = verif_result.scalar_one_or_none()

    if verif is None:
        raise AppError("verification_code_expired")

    if verif.expires_at.replace(tzinfo=UTC) < datetime.now(UTC):
        raise AppError("verification_code_expired")

    # Decided before the code is checked and said only after it: for an
    # account that takes no emailed code, no reset token is ever written to
    # the row, so there is nothing to clear afterwards.
    refused = (
        user is not None and user.is_active and await _emailed_code_is_refused(db, user)
    )
    # Spends an attempt atomically, then compares; marks the code used and
    # stores the reset token with it.
    reset_token = str(uuid.uuid4())
    await check_emailed_code(
        db,
        verif,
        body.code,
        reset_token=None if refused else reset_token,
        **_client_tries(request),
    )
    if user is None:
        await db.rollback()
        raise AppError("verification_code_invalid")
    if not user.is_active:
        await db.rollback()
        raise AppError("account_disabled", status_code=403)
    if refused:
        # Said only to whoever holds a code mailed to the account's address.
        # The code is spent: it did not become a reset token.
        await db.commit()
        raise AppError("account_held_by_provider", status_code=403)
    await db.commit()

    return ApiResponse(data={"reset_token": reset_token})


@router.post("/forgot-password", response_model=ApiResponse)
async def forgot_password(
    body: ForgotPasswordRequest,
    request: Request,
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Reset password using a verified reset token (from verify-forgot-code)."""
    await _admit_code_check(db, request)
    # The account is looked at after the code (see ``login_with_code``).
    user = await db.scalar(_by_email(body.email).limit(1))

    # Find the verified record with matching reset_token
    verif_result = await db.execute(
        select(EmailVerification)
        .where(
            EmailVerification.email == body.email,
            EmailVerification.purpose == "reset_password",
            EmailVerification.verified_at != None,  # noqa: E711
            EmailVerification.reset_token == body.reset_token,
        )
        .order_by(EmailVerification.created_at.desc())
        .limit(1)
    )
    verif = verif_result.scalar_one_or_none()

    if verif is None:
        raise AppError("verification_code_expired")

    # Check the verification is still recent (within 10 minutes of verification)
    if verif.verified_at is None or verif.verified_at.replace(tzinfo=UTC) < datetime.now(UTC) - timedelta(minutes=10):
        raise AppError("verification_code_expired")

    if user is None:
        raise AppError("verification_code_expired")
    if not user.is_active:
        raise AppError("account_disabled", status_code=403)
    if await _emailed_code_is_refused(db, user):
        raise AppError("account_held_by_provider", status_code=403)

    if not user.email_verified:
        await _first_proof_of_address(db, user, keep_password=True, issues_session=False)

    # Set new password
    user.password_hash = await hash_password_async(body.new_password)
    await clear_password_failures(db, user_id=user.id)
    # Nobody is signed in here, and nobody who was stays signed in.
    end_local_sessions(user)
    # Clear the reset token so it can't be reused
    verif.reset_token = None
    # Nobody is signed in here: the emailed code is what proved the account.
    await record_account(
        db, user, actions.AUTH_PASSWORD_RESET, detail="emailed code", auth="email_code"
    )
    await db.commit()

    return ApiResponse(data={"message": "Password reset successfully"})


@router.delete("/oauth-bindings/{provider}", response_model=ApiResponse)
async def unbind_oauth(
    provider: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Unbind an OAuth provider from the current user."""
    # Find the binding for this user + provider
    result = await db.execute(
        select(ExternalIdentity).where(ExternalIdentity.user_id == current_user.id)
    )
    binding = next((b for b in result.scalars().all() if b.provider == provider), None)
    if binding is None:
        raise AppError(
            "oauth_binding_not_found",
            status_code=404,
            detail=f"No OAuth binding found for provider '{provider}'",
            detail_args={"provider": provider},
        )

    # Safety check: prevent unbinding if it's the user's only login method
    user_result = await db.execute(select(User).where(User.id == current_user.id))
    user = user_result.scalar_one()

    binding_count_result = await db.execute(
        select(func.count())
        .select_from(ExternalIdentity)
        .where(ExternalIdentity.user_id == user.id)
    )
    binding_count = binding_count_result.scalar_one()

    from fim_one.web.services.identity import remove_legacy_bindings

    if binding.provider_type in CONFIGURED_PROVIDER_TYPES:
        # The link is how the provider's deactivation reaches the account,
        # with or without a password; whoever manages the provider removes
        # it (``DELETE /api/identity-providers/{id}/links/{user_id}``).
        raise AppError("identity_link_managed", status_code=403)
    has_password = user.password_hash is not None
    if not has_password and binding_count <= 1:
        raise AppError("cannot_unbind_only_login")

    # Delete the binding

    await db.delete(binding)
    await remove_legacy_bindings(db, user.id, binding.provider_type)

    # Clear legacy columns if the unbound provider matches
    if user.oauth_provider == provider:
        user.oauth_provider = None
        user.oauth_id = None

    await record_account(db, user, actions.AUTH_OAUTH_UNBIND, detail=f"provider={provider}")
    await db.commit()

    # Reload with oauth_bindings for response serialization
    reload_result = await db.execute(
        select(User).options(selectinload(User.oauth_bindings)).where(User.id == user.id)
    )
    user = reload_result.scalar_one()
    return ApiResponse(data=_build_user_info(user).model_dump())


@router.get("/setup-status")
async def setup_status(
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> dict[str, Any]:
    """Check whether the system has been initialized (any users exist)."""
    result = await db.execute(select(func.count(User.id)))
    count = result.scalar_one()
    return {"initialized": count > 0}


@router.post("/setup", response_model=TokenResponse)
async def setup(
    body: SetupRequest,
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> TokenResponse:
    """First-time admin setup. Only works when no users exist yet.

    Requires ``FIM_SETUP_TOKEN``. The user count is taken under the instance
    lock, so two concurrent calls cannot both create an administrator.
    Once any account exists, the unlocked count is enough and a later setup
    request does not take that lock.
    """
    if await user_count(db) > 0 or await locked_user_count(db) > 0:
        raise AppError("system_already_initialized", status_code=403)
    if not setup_token_configured():
        raise AppError(
            "setup_token_not_configured",
            status_code=503,
            detail="Set FIM_SETUP_TOKEN before creating the first administrator.",
        )
    if not setup_token_matches(body.setup_token):
        raise AppError("setup_token_invalid", status_code=403)

    default_plan_id = await get_default_plan_id(db)
    user = User(
        password_hash=await hash_password_async(body.password),
        email=body.email,
        # Bootstrap admin: the address is supplied by whoever installs the
        # system, so there is no third party to distrust.
        email_verified=True,
        is_admin=True,
        plan_id=default_plan_id,
    )
    db.add(user)
    await db.flush()
    await ensure_market_org(db, owner_id=user.id)

    access, refresh = start_session(user, method="setup")
    await record_account(db, user, actions.AUTH_SETUP_ADMIN)
    await db.commit()

    # Reload with oauth_bindings for response serialization
    user_reload = await db.execute(
        select(User).options(selectinload(User.oauth_bindings)).where(User.id == user.id)
    )
    user = user_reload.scalar_one()

    return _build_token_response(user, access, refresh)


@router.get("/announcement")
async def get_announcement(
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> dict[str, Any]:
    """Public endpoint: returns the current system announcement if enabled."""
    enabled = await get_setting(db, SETTING_ANNOUNCEMENT_ENABLED, default="false")
    text = await get_setting(db, SETTING_ANNOUNCEMENT_TEXT, default="")
    if enabled.lower() == "true" and text.strip():
        return {"enabled": True, "text": text}
    return {"enabled": False, "text": ""}


# ---------------------------------------------------------------------------
# Self account deletion
# ---------------------------------------------------------------------------


@router.delete("/account")
async def delete_own_account(
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> dict[str, Any]:
    """Permanently delete the current user's own account and all associated data."""
    user_id = current_user.id
    # Built before the account is removed: who, and how they were signed in.
    actor = audit.actor_of(current_user)

    # --- Audit trail (must happen before DB delete since user is the actor) ---
    summary = await purge_user_data(db, user_id)
    # The record of the deletion is one of the records that outlive the
    # account: like them it names the user by the deleted-user label and
    # carries no address or device.
    meta = audit_context.current_request_meta()
    await audit.record(
        "account.self_delete",
        actor=replace(actor, label=summary.label),
        request=RequestMeta(
            ip=None, user_agent=None, request_id=meta.request_id if meta else None
        ),
        target_type="user",
        target_id=user_id,
        target_label=summary.label,
        detail=(
            f"user self-deleted; cleaned {summary['conversations']} conversations, "
            f"{summary['knowledge_bases']} knowledge bases, sandbox & upload dirs"
        ),
        db=db,
    )
    await db.commit()
    # The files go once the deletion is committed, never before.
    summary.remove_files()

    return {"deleted": True}


# ---------------------------------------------------------------------------
# Two-Factor Authentication (TOTP)
# ---------------------------------------------------------------------------

import hashlib
import json

import jwt as _jwt
import pyotp

from fim_one.web.schemas.user_settings import (
    ChangeEmailConfirmBody,
    ChangeEmailRequestBody,
    TwoFactorBackupCodesRequest,
    TwoFactorBackupCodesResponse,
    TwoFactorDisableRequest,
    TwoFactorEnableRequest,
    TwoFactorEnableResponse,
    TwoFactorSetupResponse,
    TwoFactorVerifyRequest,
)

_2FA_TEMP_TOKEN_EXPIRE_MINUTES = 5
_2FA_MAX_FAILURES = 5
_2FA_FAILURE_WINDOW_MINUTES = 15


def _create_2fa_temp_token(
    user_id: str, *, method: str | None = None, session_generation: int = 0
) -> str:
    """Create a short-lived JWT for 2FA verification step.

    *method* is how the first step was passed (``password``, ``email_code``,
    ``oauth:<provider>``); the sign-in record of the second step repeats it.
    ``gen`` ties the challenge to the session generation, so a password
    change or sign-out after the first factor cannot be finished with it.
    """
    from fim_one.web.auth import ALGORITHM, SECRET_KEY

    now = datetime.now(UTC)
    payload = {
        "sub": user_id,
        "purpose": "2fa_verify",
        **({"method": method} if method else {}),
        "exp": now + timedelta(minutes=_2FA_TEMP_TOKEN_EXPIRE_MINUTES),
        "iat": now,
        "gen": session_generation,
    }
    return _jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


def _decode_2fa_temp_payload(token: str) -> dict[str, Any]:
    """Decode a 2FA temp token. Returns the claims or raises."""
    from fim_one.web.auth import ALGORITHM, SECRET_KEY

    try:
        payload = _jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except _jwt.ExpiredSignatureError:
        raise AppError("2fa_token_expired", status_code=401) from None
    except _jwt.InvalidTokenError:
        raise AppError("2fa_token_invalid", status_code=401) from None

    if payload.get("purpose") != "2fa_verify":
        raise AppError("2fa_token_invalid", status_code=401)
    user_id = payload.get("sub")
    if not user_id:
        raise AppError("2fa_token_invalid", status_code=401)
    return payload


def _decode_2fa_temp_token(token: str) -> str:
    """Decode a 2FA temp token. Returns user_id or raises."""
    return str(_decode_2fa_temp_payload(token)["sub"])


def _2fa_token_method(token: str) -> str:
    """How the sign-in a (verified) 2FA temp token belongs to was started.

    A token issued before the claim existed says nothing; such a sign-in is
    recorded as ``unknown``.
    """
    claims = _jwt.decode(token, options={"verify_signature": False})
    return str(claims.get("method") or "unknown")


def _generate_backup_codes(count: int = 10) -> list[str]:
    """Generate random 8-character alphanumeric backup codes."""
    return [secrets.token_hex(4) for _ in range(count)]


def _hash_backup_code(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


@router.post("/2fa/setup", response_model=TwoFactorSetupResponse)
async def setup_2fa(
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> TwoFactorSetupResponse:
    """Generate a TOTP secret for 2FA setup. Does NOT enable 2FA yet."""
    result = await db.execute(select(User).where(User.id == current_user.id))
    user = result.scalar_one()

    if user.totp_enabled:
        raise AppError("2fa_already_enabled")

    secret = pyotp.random_base32()
    user.totp_secret = secret
    await db.commit()

    totp = pyotp.TOTP(secret)
    otpauth_uri = totp.provisioning_uri(
        name=user.email,
        issuer_name="FIM One",
    )

    return TwoFactorSetupResponse(secret=secret, otpauth_uri=otpauth_uri)


@router.post("/2fa/enable", response_model=TwoFactorEnableResponse)
async def enable_2fa(
    body: TwoFactorEnableRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> TwoFactorEnableResponse:
    """Verify TOTP code and enable 2FA. Returns backup codes."""
    result = await db.execute(select(User).where(User.id == current_user.id))
    user = result.scalar_one()

    if user.totp_enabled:
        raise AppError("2fa_already_enabled")

    if not user.totp_secret:
        raise AppError("2fa_not_setup", detail="Call POST /api/auth/2fa/setup first")

    totp = pyotp.TOTP(user.totp_secret)
    if not totp.verify(body.code):
        raise AppError("2fa_code_invalid")

    # Generate backup codes
    plain_codes = _generate_backup_codes(10)
    hashed_codes = [_hash_backup_code(c) for c in plain_codes]

    user.totp_enabled = True
    user.totp_backup_codes = json.dumps(hashed_codes)
    await record_account(db, user, actions.AUTH_TWO_FACTOR_ENABLE)
    await db.commit()

    return TwoFactorEnableResponse(backup_codes=plain_codes)


@router.post("/2fa/disable", response_model=ApiResponse)
async def disable_2fa(
    body: TwoFactorDisableRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Disable 2FA. Requires password verification."""
    result = await db.execute(select(User).where(User.id == current_user.id))
    user = result.scalar_one()

    if not user.totp_enabled:
        raise AppError("2fa_not_enabled")

    if user.password_hash is None or not await verify_password_async(body.password, user.password_hash):
        raise AppError("current_password_incorrect")

    user.totp_secret = None
    user.totp_enabled = False
    user.totp_backup_codes = None
    await record_account(db, user, actions.AUTH_TWO_FACTOR_DISABLE)
    await db.commit()

    return ApiResponse(data={"message": "2FA disabled successfully"})


@router.post("/2fa/backup-codes", response_model=TwoFactorBackupCodesResponse)
async def regenerate_backup_codes(
    body: TwoFactorBackupCodesRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> TwoFactorBackupCodesResponse:
    """Regenerate backup codes. Requires password verification."""
    result = await db.execute(select(User).where(User.id == current_user.id))
    user = result.scalar_one()

    if not user.totp_enabled:
        raise AppError("2fa_not_enabled")

    if user.password_hash is None or not await verify_password_async(body.password, user.password_hash):
        raise AppError("current_password_incorrect")

    plain_codes = _generate_backup_codes(10)
    hashed_codes = [_hash_backup_code(c) for c in plain_codes]
    user.totp_backup_codes = json.dumps(hashed_codes)
    await record_account(db, user, actions.AUTH_BACKUP_CODES_REGENERATE)
    await db.commit()

    return TwoFactorBackupCodesResponse(backup_codes=plain_codes)


@router.post("/login/verify-2fa", response_model=TokenResponse)
async def verify_2fa_login(
    body: TwoFactorVerifyRequest,
    request: Request,
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> TokenResponse:
    """Complete login with 2FA verification using TOTP code or backup code."""
    payload = _decode_2fa_temp_payload(body.temp_token)
    user_id = str(payload["sub"])
    # The record of this step names the sign-in it completes.
    method = _2fa_token_method(body.temp_token)

    result = await db.execute(
        select(User).options(selectinload(User.oauth_bindings)).where(User.id == user_id)
    )
    user = result.scalar_one_or_none()
    if user is None:
        raise AppError("user_not_found", status_code=401)

    if not user.is_active:
        raise AppError("account_disabled", status_code=403)

    # A password change or sign-out after the first factor ends this challenge.
    if session_token_revoked(user, payload):
        raise AppError("session_invalidated", status_code=401)

    if not user.totp_enabled or not user.totp_secret:
        raise AppError("2fa_not_enabled")

    # Failed codes are counted per user, not per temp token: password, email
    # code and OAuth sign-in can each mint a fresh token, so a per-token count
    # would reset on every new sign-in.
    window = timedelta(minutes=_2FA_FAILURE_WINDOW_MINUTES)
    recent_failures = (
        await db.scalars(
            select(LoginHistory.created_at).where(
                LoginHistory.user_id == user.id,
                LoginHistory.failure_reason == "2fa_code_invalid",
                LoginHistory.created_at >= datetime.now(UTC) - window,
            )
        )
    ).all()
    if len(recent_failures) >= _2FA_MAX_FAILURES:
        raise AppError("2fa_too_many_attempts", status_code=429)
    # The count above is read before this attempt's own failure is written, so
    # requests arriving together would all read the same number.  The attempt
    # is therefore taken atomically from the account's counter before the code
    # is looked at; a request that gets none is refused unseen.
    if not await claim_second_factor_attempt(
        db,
        user_id=user.id,
        email=user.email,
        limit=_2FA_MAX_FAILURES,
        window=window,
        recent_failures=recent_failures,
    ):
        raise AppError("2fa_too_many_attempts", status_code=429)

    # Try TOTP code first
    totp = pyotp.TOTP(user.totp_secret)
    code_valid = totp.verify(body.code)

    # If TOTP didn't match, try backup codes
    if not code_valid and user.totp_backup_codes:
        code_hash = _hash_backup_code(body.code)
        stored_raw = user.totp_backup_codes
        try:
            stored_codes: list[str] = json.loads(stored_raw)
        except (json.JSONDecodeError, TypeError):
            stored_codes = []

        if any(hmac.compare_digest(code_hash, stored) for stored in stored_codes if isinstance(stored, str)):
            # Remove the used backup code, on the condition that the stored
            # list is still the one that was read: of two simultaneous uses
            # of one backup code, one wins.
            stored_codes.remove(code_hash)
            claimed = await db.execute(
                update(User)
                .where(User.id == user.id, User.totp_backup_codes == stored_raw)
                .values(totp_backup_codes=json.dumps(stored_codes))
                .execution_options(synchronize_session=False)
            )
            if getattr(claimed, "rowcount", 0) == 1:
                code_valid = True
                user.totp_backup_codes = json.dumps(stored_codes)

    if not code_valid:
        await _record_login(db, request, user, method=method, success=False, failure_reason="2fa_code_invalid")
        raise AppError("2fa_code_invalid", status_code=401)

    # A right code is not a failure: its attempt goes back.
    await release_second_factor_attempt(db, user_id=user.id)

    # Issue tokens (same as normal login)
    access, refresh = start_session(user, method=method)
    await db.commit()

    await _record_login(db, request, user, method=method, success=True)

    # Reload with oauth_bindings (commit expires loaded attributes)
    result = await db.execute(
        select(User).options(selectinload(User.oauth_bindings)).where(User.id == user_id)
    )
    user = result.scalar_one()

    return _build_token_response(user, access, refresh)


# ---------------------------------------------------------------------------
# Email Change
# ---------------------------------------------------------------------------


@router.post("/change-email/request", response_model=ApiResponse, deprecated=True)
async def request_email_change(
    body: ChangeEmailRequestBody,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Request an email change. Sends OTP to the new email address.

    Temporarily disabled due to OAuth binding safety concerns — changing email
    breaks the email-match constraint for re-binding OAuth providers.
    """
    raise AppError("feature_disabled", status_code=501)

    # Verify password
    result = await db.execute(select(User).where(User.id == current_user.id))
    user = result.scalar_one()

    if user.password_hash is None or not await verify_password_async(body.password, user.password_hash):
        raise AppError("current_password_incorrect")

    # Check new_email not already taken
    existing = await db.execute(select(User).where(User.email == body.new_email).limit(1))
    if existing.scalars().first() is not None:
        raise AppError("email_already_registered", status_code=409)

    # Rate limit
    recent = await db.execute(
        select(EmailVerification)
        .where(
            EmailVerification.email == body.new_email,
            EmailVerification.purpose == "change_email",
            EmailVerification.created_at > datetime.now(UTC) - timedelta(seconds=VERIFICATION_CODE_RATE_LIMIT_SECONDS),
        )
        .order_by(EmailVerification.created_at.desc())
        .limit(1)
    )
    if (last := recent.scalar_one_or_none()) is not None:
        raise _rate_limited(_seconds_until_next_code(last))

    code = f"{secrets.randbelow(1000000):06d}"
    verification = EmailVerification(
        email=body.new_email,
        code=code,
        purpose="change_email",
        expires_at=datetime.now(UTC) + timedelta(minutes=VERIFICATION_CODE_EXPIRY_MINUTES),
    )
    db.add(verification)
    await db.commit()

    await send_verification_email(body.new_email, code, purpose="change_email")

    return ApiResponse(data={
        "message": "Verification code sent to new email",
        "expires_in": VERIFICATION_CODE_EXPIRY_MINUTES * 60,
    })


@router.post("/change-email/confirm", response_model=ApiResponse, deprecated=True)
async def confirm_email_change(
    body: ChangeEmailConfirmBody,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Confirm email change with the OTP code sent to the new email.

    Temporarily disabled — see request_email_change.
    """
    raise AppError("feature_disabled", status_code=501)
    # Find the latest unexpired, unverified code for the new email
    verif_result = await db.execute(
        select(EmailVerification)
        .where(
            EmailVerification.email == body.new_email,
            EmailVerification.purpose == "change_email",
            EmailVerification.verified_at == None,  # noqa: E711
        )
        .order_by(EmailVerification.created_at.desc())
        .limit(1)
    )
    verif = verif_result.scalar_one_or_none()

    if verif is None:
        raise AppError("verification_code_expired")

    if verif.expires_at.replace(tzinfo=UTC) < datetime.now(UTC):
        raise AppError("verification_code_expired")

    # Spends an attempt atomically, then compares; marks the code used.
    await check_emailed_code(db, verif, body.code)

    # Check the new email is still available (race condition guard)
    existing = await db.execute(
        select(User).where(User.email == body.new_email, User.id != current_user.id).limit(1)
    )
    if existing.scalars().first() is not None:
        await db.commit()
        raise AppError("email_already_registered", status_code=409)

    # Update the user's email
    result = await db.execute(select(User).where(User.id == current_user.id))
    user = result.scalar_one()
    previous_email = user.email
    user.email = body.new_email
    # Reached only past the OTP check above, so the new address is proven.
    user.email_verified = True
    await record_account(
        db,
        user,
        actions.AUTH_EMAIL_CHANGE,
        changes=diff_changes({"email": previous_email}, {"email": user.email}),
    )
    await db.commit()

    return ApiResponse(data={"message": "Email changed successfully"})
