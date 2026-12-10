"""JWT authentication, API key authentication, and bcrypt password utilities."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fim_one.db.models.organization import OrgMembership

import asyncio

import bcrypt
import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select, update as sa_update
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core.assembly.principal import AuthMethod
from fim_one.core.audit.context import request_auth
from fim_one.db import create_session, get_session

from fim_one.db.models.api_key import ApiKey
from fim_one.db.models.user import User
from fim_one.web.api_key_scopes import enforce_api_key_scopes, parse_scopes
from fim_one.db.engine import end_read
from fim_one.web.org_tokens import (
    ORG_TOKEN_SCOPES,
    authenticate_org_token,
    enforce_org_token_routes,
    is_org_token,
)

logger = logging.getLogger(__name__)

def _resolve_secret_key() -> str:
    """Return the JWT secret key, auto-generating and persisting one if needed."""
    env_val = os.environ.get("JWT_SECRET_KEY", "")
    if env_val:
        return env_val

    # Auto-generate a secure secret and persist it to .env
    generated = secrets.token_hex(32)

    # Locate project root .env
    # auth.py is at src/fim_one/web/auth.py, so:
    #   parents[0] = src/fim_one/web/
    #   parents[1] = src/fim_one/
    #   parents[2] = src/
    #   parents[3] = project root (fim-one/)
    project_root = Path(__file__).resolve().parents[3]
    env_file = project_root / ".env"

    try:
        if env_file.exists():
            content = env_file.read_text(encoding="utf-8")
        else:
            content = ""

        new_line = f"JWT_SECRET_KEY={generated}"
        new_content, n = re.subn(
            r'^#?\s*JWT_SECRET_KEY=.*$',
            new_line,
            content,
            flags=re.MULTILINE,
        )
        if n > 0:
            updated = new_content
        else:
            updated = content.rstrip("\n") + ("\n" if content else "") + new_line + "\n"

        is_new_file = not env_file.exists()
        env_file.write_text(updated, encoding="utf-8")
        if is_new_file:
            # Freshly created .env holds a secret — don't leave it world-readable
            # under the default umask. Pre-existing files keep operator-chosen perms.
            env_file.chmod(0o600)
        logger.info(
            "JWT_SECRET_KEY was not set — auto-generated a secure secret and persisted it to %s. "
            "Set JWT_SECRET_KEY explicitly in your .env for production deployments.",
            env_file,
        )
    except OSError as exc:
        logger.warning(
            "JWT_SECRET_KEY was not set and could not write to %s (%s). "
            "A temporary in-memory secret will be used — tokens will be invalidated on restart.",
            env_file,
            exc,
        )

    # Also inject into the current process so submodules reading os.environ get the same value
    os.environ["JWT_SECRET_KEY"] = generated
    return generated


SECRET_KEY = _resolve_secret_key()
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 120
REFRESH_TOKEN_EXPIRE_DAYS = 7

_bearer_scheme = HTTPBearer()
_bearer_scheme_optional = HTTPBearer(auto_error=False)


# ---------------------------------------------------------------------------
# Password hashing
# ---------------------------------------------------------------------------


# bcrypt work factor. Default 12 ≈ 200ms per hash on modern CPUs; operators can
# tune via FIM_BCRYPT_COST (clamped to bcrypt's valid 4–31 range).
_BCRYPT_COST = min(max(int(os.environ.get("FIM_BCRYPT_COST", "12")), 4), 31)


# bcrypt reads at most 72 bytes of a password.  Earlier bcrypt releases cut
# longer input silently; current ones refuse it.  The input is cut here, so
# long passwords (a few dozen CJK characters already exceed 72 bytes) hash
# and verify the way they always did.
_BCRYPT_MAX_BYTES = 72


def _bcrypt_input(password: str) -> bytes:
    return password.encode("utf-8", "surrogatepass")[:_BCRYPT_MAX_BYTES]


def hash_password(password: str) -> str:
    return bcrypt.hashpw(_bcrypt_input(password), bcrypt.gensalt(_BCRYPT_COST)).decode()


def verify_password(password: str, hashed: str | None) -> bool:
    """Whether *password* matches *hashed*; ``False`` for a missing or malformed hash."""
    if not isinstance(password, str) or not isinstance(hashed, str) or not hashed:
        return False
    try:
        return bcrypt.checkpw(_bcrypt_input(password), hashed.encode())
    except ValueError:
        return False


# A hash of a random value, compared against when there is no account or no
# password, so that such an attempt takes as long as a wrong password.
_DUMMY_HASH: str | None = None


def dummy_password_hash() -> str:
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        import secrets

        _DUMMY_HASH = hash_password(secrets.token_urlsafe(16))
    return _DUMMY_HASH


async def hash_password_async(password: str) -> str:
    """Async wrapper for bcrypt hash — avoids blocking the event loop (~200ms)."""
    return await asyncio.to_thread(hash_password, password)


async def verify_password_async(password: str, hashed: str | None) -> bool:
    """Async wrapper for bcrypt verify — avoids blocking the event loop (~200ms)."""
    return await asyncio.to_thread(verify_password, password, hashed)


def hash_refresh_token(token: str) -> str:
    """Return SHA-256 hex digest of a refresh token for safe DB storage."""
    return hashlib.sha256(token.encode()).hexdigest()


# ---------------------------------------------------------------------------
# Token creation
# ---------------------------------------------------------------------------


def create_access_token(user_id: str, email: str) -> str:
    now = datetime.now(UTC)
    expires = now + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    payload = {
        "sub": user_id,
        "email": email,
        "type": "access",
        "exp": expires,
        "iat": now,
    }
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


# How a sign-in through a provider an administrator configured (OIDC, CAS,
# LDAP) is named: ``sso:<provider type>``. See ``web/api/sso.py``.
PROVIDER_SIGN_IN_PREFIX = "sso:"


def held_by_provider(method: str | None) -> bool:
    """Whether a session started by *method* lasts only as long as one access token.

    The provider is the only one who knows whether the person may still sign
    in, and it is asked at sign-in only. Such a session is therefore not
    renewed here: when its access token runs out the browser goes back
    through the provider, which refuses a person it has deactivated. A
    session started with a local password, an emailed code or a built-in
    social sign-in is renewed as before.
    """
    return bool(method) and str(method).startswith(PROVIDER_SIGN_IN_PREFIX)


def _refresh_lifetime(method: str | None) -> timedelta:
    if held_by_provider(method):
        return timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    return timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS)


def create_refresh_token(user_id: str, email: str, *, method: str | None = None) -> str:
    """A refresh token of a session started by *method* (see :func:`start_session`)."""
    payload = {
        "sub": user_id,
        "email": email,
        "type": "refresh",
        "exp": datetime.now(UTC) + _refresh_lifetime(method),
        # jti 是必需的，不是装饰。exp 只精确到秒，同一秒内为同一用户签发的
        # refresh token 载荷完全一致，编码出来逐字节相同。于是 /refresh 的
        # 「轮转 + 旧 token 立即作废」静默失效：新旧 token 是同一个，
        # user.refresh_token 存的哈希也一样，本该作废的旧 token 照样能用，
        # 被偷走的 refresh token 因此可以无限续期。
        "jti": secrets.token_urlsafe(8),
        # How the session was started; a renewed token repeats it.
        **({"method": method} if method else {}),
    }
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


def start_session(user: User, *, method: str) -> tuple[str, str]:
    """Issue the (access, refresh) pair of a session of *user* started by *method*.

    Every place that signs someone in, or renews a session, issues its
    tokens here, so that the rule in :func:`held_by_provider` cannot be
    missed by a new one. The refresh token is stored on *user* by its
    digest; the caller commits.
    """
    access = create_access_token(user.id, user.email)
    refresh = create_refresh_token(user.id, user.email, method=method)
    user.refresh_token = hash_refresh_token(refresh)
    user.refresh_token_expires_at = datetime.now(UTC) + _refresh_lifetime(method)
    return access, refresh


# ---------------------------------------------------------------------------
# Stateless tickets (multi-worker safe)
# ---------------------------------------------------------------------------


def create_sse_ticket(user_id: str, ttl: int = 60) -> str:
    """Create a short-lived JWT ticket for SSE authentication."""
    now = datetime.now(UTC)
    payload = {"sub": user_id, "type": "sse_ticket",
               "exp": now + timedelta(seconds=ttl), "iat": now}
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


def verify_sse_ticket(token: str) -> str:
    """Verify an SSE ticket JWT. Returns user_id or raises."""
    payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    if payload.get("type") != "sse_ticket":
        raise jwt.InvalidTokenError("wrong token type")
    return str(payload["sub"])


def create_oauth_state(action: str, user_id: str | None, ttl: int = 300) -> str:
    """Create a JWT-signed OAuth CSRF state token."""
    now = datetime.now(UTC)
    payload: dict[str, object] = {"type": "oauth_state", "action": action,
                     "exp": now + timedelta(seconds=ttl), "iat": now}
    if user_id is not None:
        payload["sub"] = user_id
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


def verify_oauth_state(token: str) -> dict[str, Any] | None:
    """Verify an OAuth state JWT. Returns payload dict or None on failure."""
    try:
        p = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        return p if p.get("type") == "oauth_state" else None
    except (jwt.ExpiredSignatureError, jwt.InvalidTokenError):
        return None


def create_bind_ticket(user_id: str, ttl: int = 60) -> str:
    """Create a short-lived JWT ticket for OAuth bind flow."""
    now = datetime.now(UTC)
    payload = {"sub": user_id, "type": "bind_ticket",
               "exp": now + timedelta(seconds=ttl), "iat": now}
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


def verify_bind_ticket(token: str) -> str | None:
    """Verify a bind ticket JWT. Returns user_id or None on failure."""
    try:
        p = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        return p["sub"] if p.get("type") == "bind_ticket" else None
    except (jwt.ExpiredSignatureError, jwt.InvalidTokenError):
        return None


# ---------------------------------------------------------------------------
# Token decoding
# ---------------------------------------------------------------------------


def decode_token(token: str) -> dict[str, Any]:
    try:
        return jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except jwt.ExpiredSignatureError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has expired",
        ) from None
    except jwt.InvalidTokenError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token",
        ) from None


def _as_utc(value: datetime) -> datetime:
    """Coerce a stored timestamp to a tz-aware UTC datetime for safe comparison.

    SQLite stores datetimes naive (read back as naive UTC); PostgreSQL
    ``TIMESTAMP WITH TIME ZONE`` returns tz-aware UTC. We only *stamp* UTC onto
    naive values — never override the tzinfo of an already-aware datetime, which
    would silently corrupt a non-UTC offset instead of converting it. Aware
    values are normalised to UTC so the comparison is offset-correct regardless.
    """
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


# ---------------------------------------------------------------------------
# API key authentication
# ---------------------------------------------------------------------------


async def _authenticate_api_key(
    raw_key: str, db: AsyncSession
) -> tuple[User, set[str] | None]:
    """Authenticate a request using an API key (``fim_``-prefixed Bearer token).

    Validates the key, checks expiry and active status, updates usage stats,
    and returns ``(user, scopes)`` where ``scopes`` is the key's scope set or
    ``None`` for an unrestricted key. Scopes are returned separately instead of
    being attached to the ORM instance: SQLAlchemy's identity map (and any
    future user cache) can hand the same ``User`` object to a different auth
    context, where a stale transient attribute would silently widen access.

    Raises :class:`HTTPException` (401/403) on any failure.
    """
    key_hash = hashlib.sha256(raw_key.encode()).hexdigest()

    result = await db.execute(select(ApiKey).where(ApiKey.key_hash == key_hash))
    api_key = result.scalar_one_or_none()

    if api_key is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid API key",
        )

    if not api_key.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="API key is disabled",
        )

    if api_key.expires_at is not None:
        expires = api_key.expires_at
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        if expires <= datetime.now(UTC):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="API key has expired",
            )

    if api_key.user_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="System API keys cannot be used for user authentication",
        )

    # Fetch the associated user
    user_result = await db.execute(select(User).where(User.id == api_key.user_id))
    user = user_result.scalar_one_or_none()

    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found",
        )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account disabled",
        )

    # Update usage stats in an INDEPENDENT, self-committing session.
    #
    # The request session (``db``) is yielded by ``get_session`` under an
    # ``async with`` that only *closes* — i.e. rolls back uncommitted work — on
    # exit; there is no request-end auto-commit. Issuing the increment on ``db``
    # therefore only persists when the endpoint handler happens to commit for
    # its own reasons. Every read-only API-key endpoint (dashboard, files,
    # models, exports, …) never commits, so the counter was silently rolled
    # back on each call. Committing on a separate session also decouples usage
    # tracking from request success: a later failure in the handler must not
    # roll back the "this key was used" fact. Best-effort — a stats write
    # failure must never break authentication.
    stats_session = create_session()
    try:
        await stats_session.execute(
            sa_update(ApiKey)
            .where(ApiKey.id == api_key.id)
            .values(last_used_at=datetime.now(UTC), total_requests=ApiKey.total_requests + 1)
        )
        await stats_session.commit()
    except Exception:  # noqa: BLE001 — usage stats are non-critical
        await stats_session.rollback()
        logger.warning("Failed to record API key usage stats", exc_info=True)
    finally:
        await stats_session.close()

    # For the audit record of whatever this request goes on to do: the key
    # is named by its row id, never by its value.
    request_auth.set((AuthMethod.API_KEY.value, api_key.id))

    # None = unrestricted key
    return user, parse_scopes(api_key.scopes)


async def _authenticate_org_token_request(
    request: Request, token: str, db: AsyncSession
) -> User:
    """An organization token (``web/org_tokens.py``): its routes only.

    The route is checked before the token, so a request the token could
    never make does not count against its limits.
    """
    enforce_org_token_routes(request)
    user, session = await authenticate_org_token(token, db)
    request.state.api_key_scopes = set(ORG_TOKEN_SCOPES)
    request.state.org_token = session
    return user


# ---------------------------------------------------------------------------
# FastAPI dependencies
# ---------------------------------------------------------------------------


async def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials = Depends(_bearer_scheme),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> User:
    """Who is calling. The handler starts with no connection held.

    Authentication reads on the request's session; its connection is given
    back before the handler runs (:func:`fim_one.db.end_read`), so a handler
    that opens a session of its own does not wait for a second connection
    while holding this one.
    """
    user = await _authenticate_request(request, credentials, db)
    await end_read(db)
    return user


async def _authenticate_request(
    request: Request, credentials: HTTPAuthorizationCredentials, db: AsyncSession
) -> User:
    token = credentials.credentials

    if is_org_token(token):
        return await _authenticate_org_token_request(request, token, db)

    # API key authentication (fim_-prefixed tokens)
    if token.startswith("fim_"):
        api_user, scopes = await _authenticate_api_key(token, db)
        # Scope state lives on request.state — request-scoped by construction —
        # rather than as a transient attribute on the ORM User, which could leak
        # across auth contexts via the identity map or a future user cache.
        request.state.api_key_scopes = scopes
        # Central scope enforcement: a scoped key reaches only the routes its
        # scopes grant (default deny — see fim_one.web.api_key_scopes).
        enforce_api_key_scopes(request, scopes)
        return api_user

    # JWT authentication
    payload = decode_token(token)
    if payload.get("type") == "embed":
        return await _authenticate_embed_token(request, payload, db)
    # Token-type confinement: only genuine access tokens authenticate API
    # requests. Refresh tokens, SSE/bind tickets and the 2FA temp token are all
    # signed with the same key and carry a "sub", so without this check any of
    # them could be replayed as an access token — most critically the 2FA temp
    # token, which would bypass the second factor entirely. Mirrors the explicit
    # type assertion in the /refresh endpoint.
    if payload.get("type") != "access":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token type",
        )
    user_id: str | None = payload.get("sub")
    if user_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token payload",
        )
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found",
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account disabled",
        )
    # Check if this token was issued before a force-logout event
    if user.tokens_invalidated_at is not None:
        iat = payload.get("iat")
        if iat is None:
            # Token predates the iat claim — can't verify it post-dates invalidation, reject it
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Session invalidated",
            )
        token_issued = datetime.fromtimestamp(iat, tz=UTC) if isinstance(iat, (int, float)) else iat
        if token_issued <= _as_utc(user.tokens_invalidated_at):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Session invalidated",
            )
    # JWT users are unrestricted (no scope limitations)
    request.state.api_key_scopes = None
    request_auth.set((AuthMethod.SESSION.value, None))
    return user


async def _authenticate_embed_token(
    request: Request, payload: dict[str, Any], db: AsyncSession
) -> User:
    """An embed token: the routes of the embedded chat only (``web/embed.py``)."""
    from fim_one.web.embed import enforce_embed_routes, resolve_embed_token

    user, session = await resolve_embed_token(db, payload)
    enforce_embed_routes(request)
    request.state.embed_session = session
    # Not ``None`` (which reads as unrestricted): any scope check fails closed.
    request.state.api_key_scopes = {"embed"}
    request_auth.set((AuthMethod.EMBED.value, session.embed_key_id))
    return user


async def get_current_user_optional(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(  # noqa: B008
        _bearer_scheme_optional
    ),
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> User | None:
    """Who is calling, or ``None``; the connection is given back as in :func:`get_current_user`."""
    user = await _authenticate_request_optional(request, credentials, db)
    if user is not None:
        await end_read(db)
    return user


async def _authenticate_request_optional(
    request: Request, credentials: HTTPAuthorizationCredentials | None, db: AsyncSession
) -> User | None:
    if credentials is None:
        return None

    token = credentials.credentials

    if is_org_token(token):
        enforce_org_token_routes(request)
        try:
            return await _authenticate_org_token_request(request, token, db)
        except HTTPException as exc:
            # Over its limits is not anonymous: the caller is told to wait.
            if exc.status_code == status.HTTP_429_TOO_MANY_REQUESTS:
                raise
            return None

    # API key authentication (fim_-prefixed tokens)
    if token.startswith("fim_"):
        try:
            api_user, scopes = await _authenticate_api_key(token, db)
        except HTTPException:
            return None
        request.state.api_key_scopes = scopes
        enforce_api_key_scopes(request, scopes)
        return api_user

    # JWT authentication
    try:
        payload = decode_token(token)
    except HTTPException:
        return None
    # Token-type confinement (see get_current_user) — only access tokens may
    # authenticate; any other token type is treated as anonymous.
    if payload.get("type") != "access":
        return None
    user_id: str | None = payload.get("sub")
    if user_id is None:
        return None
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if user is not None and not user.is_active:
        return None
    # Check if this token was issued before a force-logout event
    if user is not None and user.tokens_invalidated_at is not None:
        iat = payload.get("iat")
        if iat is None:
            return None
        token_issued = datetime.fromtimestamp(iat, tz=UTC) if isinstance(iat, (int, float)) else iat
        if token_issued <= _as_utc(user.tokens_invalidated_at):
            return None
    if user is not None:
        request.state.api_key_scopes = None
    return user


async def get_current_admin(
    user: User = Depends(get_current_user),  # noqa: B008
) -> User:
    """Require the authenticated user to be an admin (is_admin=True).
    Raises 403 Forbidden if not admin."""
    if not user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required",
        )
    return user


# ---------------------------------------------------------------------------
# Organization authorization helpers
# ---------------------------------------------------------------------------


async def get_user_org_ids(user_id: str, db: AsyncSession) -> list[str]:
    """All org IDs the user belongs to."""
    from fim_one.db.models.organization import OrgMembership

    result = await db.execute(
        select(OrgMembership.org_id).where(OrgMembership.user_id == user_id)
    )
    return list(result.scalars().all())


async def require_org_member(
    org_id: str, user: User, db: AsyncSession
) -> "OrgMembership":
    """Return membership or raise 403."""
    from fim_one.db.models.organization import OrgMembership

    result = await db.execute(
        select(OrgMembership).where(
            OrgMembership.org_id == org_id,
            OrgMembership.user_id == user.id,
        )
    )
    membership = result.scalar_one_or_none()
    if membership is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not a member of this organization",
        )
    return membership


async def org_permissions_of(membership: "OrgMembership", db: AsyncSession) -> frozenset[str]:
    """The permission points *membership* holds (:mod:`fim_one.core.org_permissions`).

    The owner holds the owner's points whatever else the row says. A custom
    role replaces the built-in role, and only a role of the same
    organization counts.
    """
    from fim_one.core.org_permissions import BUILTIN_ROLES, builtin_permissions
    from fim_one.db.models.organization import OrgRole

    if membership.role == "owner":
        return BUILTIN_ROLES["owner"]
    if membership.role_id:
        role = await db.get(OrgRole, membership.role_id)
        if role is None or role.org_id != membership.org_id:
            return frozenset()
        return frozenset(p for p in (role.permissions or []) if isinstance(p, str))
    return builtin_permissions(membership.role)


async def require_org_permission(
    org_id: str, user: User, db: AsyncSession, permission: str
) -> "OrgMembership":
    """Require the member to hold *permission*. Returns membership or raises 403.

    The refusal reads as the organization-admin check that preceded
    permission points did.
    """
    membership = await require_org_member(org_id, user, db)
    if permission not in await org_permissions_of(membership, db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Organization admin access required",
        )
    return membership


async def user_has_org_permission(
    org_id: str, user: User, db: AsyncSession, permission: str
) -> bool:
    """Non-raising :func:`require_org_permission`."""
    try:
        await require_org_permission(org_id, user, db, permission)
        return True
    except HTTPException:
        return False


async def require_org_owner(
    org_id: str, user: User, db: AsyncSession
) -> "OrgMembership":
    """Require owner role. Returns membership or raises 403."""
    membership = await require_org_member(org_id, user, db)
    if membership.role != "owner":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Organization owner access required",
        )
    return membership


# ---------------------------------------------------------------------------
# Scope-based authorization for API keys
# ---------------------------------------------------------------------------


def require_scope(scope: str) -> Any:
    """Dependency factory: rejects API key requests missing the given scope."""

    async def _check(
        request: Request,
        user: User = Depends(get_current_user),  # noqa: B008
    ) -> User:
        scopes: set[str] | None = getattr(request.state, "api_key_scopes", None)
        if scopes is not None and scope not in scopes:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"API key missing required scope: {scope}",
            )
        return user

    return _check
