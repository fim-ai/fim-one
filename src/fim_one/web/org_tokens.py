"""Organization tokens: a calling system acting as an organization.

An organization's administrators create a token (``fimorg_…``) and choose
the organization's agents it may run; the secret is shown once. The calling
system sends it as a bearer token. It acts through the token's own account
(:class:`fim_one.db.models.org_token.OrgToken`), and its principal carries
a :class:`~fim_one.core.assembly.principal.HostGrant` naming the
organization and the agents, so:

- only those agents run, and only while they are shared in the organization
  and their department limits reach the token's department (the same
  visibility and use-time rules as any member);
- every model call is recorded with the organization's id in the usage
  ledger, and counts against the token account's quota;
- the token reaches only the routes in :data:`_ROUTES` (default deny): the
  chat turn, its conversations and the list of its agents. Nothing that
  manages anything.

Each request counts against the token's and the organization's requests
per minute and requests at once (:class:`RequestLimiter`); over either,
429 with ``Retry-After``. The limits are kept in this process's memory.

A token stops working the moment it is switched off, deleted or its
organization is switched off or deleted: every request reads the row.
"""

from __future__ import annotations

import contextvars
import hashlib
import hmac
import logging
import math
import os
import secrets
import time
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from fastapi import Request
from sqlalchemy import select
from sqlalchemy import update as sa_update
from starlette.types import ASGIApp, Receive, Scope, Send

from fim_one.core.assembly.principal import AuthMethod, HostGrant
from fim_one.core.audit.context import request_auth
from fim_one.db.models.org_token import ORG_TOKEN_PREFIX, OrgToken
from fim_one.db.models.organization import Organization
from fim_one.db.models.user import User
from fim_one.web.exceptions import AppError

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

__all__ = [
    "ORG_TOKEN_PREFIX",
    "ORG_TOKEN_SCOPES",
    "OrgTokenLimits",
    "OrgTokenSession",
    "OrgTokenSlotMiddleware",
    "RequestLimiter",
    "authenticate_org_token",
    "enforce_org_token_routes",
    "hash_org_token",
    "instance_limits",
    "is_org_token",
    "is_org_token_account",
    "refuse_org_token_account",
    "new_org_token_secret",
    "org_token_routes",
    "org_token_routes_allow",
]

#: The API key scopes an organization token's requests carry, for the
#: routes that check one (``require_scope``). The route list below is what
#: confines the token; these only keep those checks from reading "unrestricted".
ORG_TOKEN_SCOPES: frozenset[str] = frozenset({"chat", "agents"})

#: Most agents one token may name.
MAX_AGENTS = 50


# ---------------------------------------------------------------------------
# Secrets
# ---------------------------------------------------------------------------


def is_org_token(raw: str | None) -> bool:
    return bool(raw) and str(raw).startswith(ORG_TOKEN_PREFIX)


def hash_org_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def new_org_token_secret() -> tuple[str, str, str]:
    """``(secret, prefix shown in lists, SHA-256 stored)``."""
    secret = ORG_TOKEN_PREFIX + secrets.token_urlsafe(32)
    return secret, secret[: len(ORG_TOKEN_PREFIX) + 6], hash_org_token(secret)


# ---------------------------------------------------------------------------
# What an organization token may call
# ---------------------------------------------------------------------------

# (method, route template). Everything else refuses an organization token.
# Compared with the template FastAPI matched, so a route whose path a
# template would also fit (``DELETE /api/conversations/batch``) is not let in.
_ROUTES: tuple[tuple[str, str], ...] = (
    ("POST", "/api/react"),
    ("POST", "/api/chat/stop"),
    ("POST", "/api/chat/resume"),
    ("GET", "/api/agents"),
    ("GET", "/api/agents/{agent_id}"),
    ("GET", "/api/conversations"),
    ("POST", "/api/conversations"),
    ("GET", "/api/conversations/latest"),
    ("GET", "/api/conversations/{conversation_id}"),
    ("PATCH", "/api/conversations/{conversation_id}"),
    ("DELETE", "/api/conversations/{conversation_id}"),
    ("GET", "/api/conversations/{conversation_id}/events"),
    ("GET", "/api/conversations/{conversation_id}/active-turn"),
)

_ALLOWED = frozenset(_ROUTES)


def org_token_routes() -> tuple[tuple[str, str], ...]:
    """The routes an organization token may call, as ``(method, template)``."""
    return _ROUTES


def org_token_routes_allow(method: str, template: str) -> bool:
    """Whether *method* on the route *template* (as declared, not a concrete path) is allowed."""
    method = method.upper()
    if method == "HEAD":
        method = "GET"
    return (method, template) in _ALLOWED


def enforce_org_token_routes(request: Request) -> None:
    """Raise 403 unless an organization token may call the route this request matched."""
    route = request.scope.get("route")
    template = getattr(route, "path", None)
    method = str(request.scope.get("method", "") or "")
    if not isinstance(template, str) or not org_token_routes_allow(method, template):
        raise AppError(
            "org_token_route_denied",
            status_code=403,
            detail="An organization token can only call the chat and conversation routes",
        )


# ---------------------------------------------------------------------------
# Limits
# ---------------------------------------------------------------------------


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


@dataclass(frozen=True)
class OrgTokenLimits:
    """The instance's limits: a token's defaults and each organization's ceiling."""

    token_rpm: int
    token_concurrency: int
    org_rpm: int
    org_concurrency: int


def instance_limits() -> OrgTokenLimits:
    """Read from the environment on each call (no restart needed in tests)."""
    org_rpm = _env_int("ORG_TOKEN_ORG_RPM", 600)
    org_concurrency = _env_int("ORG_TOKEN_ORG_CONCURRENCY", 20)
    return OrgTokenLimits(
        token_rpm=min(_env_int("ORG_TOKEN_RPM", 60), org_rpm),
        token_concurrency=min(_env_int("ORG_TOKEN_CONCURRENCY", 5), org_concurrency),
        org_rpm=org_rpm,
        org_concurrency=org_concurrency,
    )


_WINDOW_SECONDS = 60.0


class RequestLimiter:
    """Requests per minute (sliding window) and requests at once, per key.

    One admission names several keys (the token and its organization) and
    is all or nothing: refused by any, it is counted by none. Admission and
    release are synchronous, so under one event loop they never interleave.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._active: dict[str, int] = defaultdict(int)

    def admit(self, limits: list[tuple[str, int, int]]) -> tuple[str, int] | None:
        """Admit a request against ``(key, per minute, at once)`` for each key.

        ``None`` when admitted (the caller must :meth:`release` the keys);
        otherwise ``(reason, seconds to wait)`` with reason ``rate`` or
        ``concurrency``.
        """
        now = self._clock()
        cutoff = now - _WINDOW_SECONDS
        for key, per_minute, at_once in limits:
            hits = self._hits[key]
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= per_minute:
                wait = hits[len(hits) - per_minute] + _WINDOW_SECONDS - now
                return "rate", max(1, math.ceil(wait))
            if self._active[key] >= at_once:
                return "concurrency", 1
        for key, _, _ in limits:
            self._hits[key].append(now)
            self._active[key] += 1
        return None

    def release(self, keys: list[str]) -> None:
        for key in keys:
            left = self._active.get(key, 0) - 1
            if left > 0:
                self._active[key] = left
            else:
                self._active.pop(key, None)
                if not self._hits.get(key):
                    self._hits.pop(key, None)

    def active(self, key: str) -> int:
        return self._active.get(key, 0)


_limiter = RequestLimiter()


def get_limiter() -> RequestLimiter:
    return _limiter


@dataclass
class _RequestSlots:
    """What this request took from the limiter, released when it ends."""

    admitted: set[str] = field(default_factory=set)
    keys: list[str] = field(default_factory=list)


_slots: contextvars.ContextVar[_RequestSlots | None] = contextvars.ContextVar(
    "fim_one_org_token_slots", default=None
)


class OrgTokenSlotMiddleware:
    """Release what an organization token's request took when it ends.

    A plain ASGI middleware, so a streamed response holds its slot until the
    last byte is sent or the client goes away.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        slots = _RequestSlots()
        token = _slots.set(slots)
        try:
            await self.app(scope, receive, send)
        finally:
            _slots.reset(token)
            if slots.keys:
                _limiter.release(slots.keys)


def _admit(session: OrgTokenSession) -> None:
    """Count this request against the token and its organization, or raise 429."""
    slots = _slots.get()
    if slots is not None and session.token_id in slots.admitted:
        return
    limits = instance_limits()
    token_rpm = min(session.rate_limit_per_minute or limits.token_rpm, limits.org_rpm)
    token_at_once = min(session.max_concurrent or limits.token_concurrency, limits.org_concurrency)
    wanted = [
        (f"token:{session.token_id}", token_rpm, token_at_once),
        (f"org:{session.org_id}", limits.org_rpm, limits.org_concurrency),
    ]
    refused = _limiter.admit(wanted)
    if refused is not None:
        reason, wait = refused
        code = "org_token_rate_limited" if reason == "rate" else "org_token_concurrency_limited"
        detail = (
            "Too many requests for this organization token; try again later"
            if reason == "rate"
            else "Too many requests at once for this organization token"
        )
        raise AppError(code, status_code=429, detail=detail, headers={"Retry-After": str(wait)})
    keys = [key for key, _, _ in wanted]
    if slots is None:
        # Outside a request the middleware wraps: nothing would release the
        # slots, so only the per-minute count is kept.
        _limiter.release(keys)
        return
    slots.admitted.add(session.token_id)
    slots.keys.extend(keys)


# ---------------------------------------------------------------------------
# The accounts tokens act through
# ---------------------------------------------------------------------------


async def is_org_token_account(db: AsyncSession, user_id: str) -> bool:
    """Whether *user_id* is the account an organization token acts through."""
    found = (
        await db.execute(select(OrgToken.id).where(OrgToken.service_user_id == user_id).limit(1))
    ).first()
    return found is not None


async def refuse_org_token_account(db: AsyncSession, user_id: str) -> None:
    """409 ``org_token_account_locked`` for a token's account.

    Its password, address, administrator status, role and department are
    the token's business: changed from elsewhere, the account would become
    a person who can sign in, or the token would reach more or less than
    its settings say.
    """
    if await is_org_token_account(db, user_id):
        raise AppError(
            "org_token_account_locked",
            status_code=409,
            detail="This account belongs to an organization token; change the token instead",
        )


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OrgTokenSession:
    """An authenticated organization token."""

    token_id: str
    org_id: str
    service_user_id: str
    agent_ids: frozenset[str]
    rate_limit_per_minute: int | None
    max_concurrent: int | None

    def host_grant(self) -> HostGrant:
        return HostGrant(embed_key_id=self.token_id, org_id=self.org_id, agent_ids=self.agent_ids)


_INVALID = "Invalid organization token"


async def authenticate_org_token(raw: str, db: AsyncSession) -> tuple[User, OrgTokenSession]:
    """The account an organization token acts through, and the token.

    Refuses (401) a token that is unknown, switched off or whose organization
    is switched off; (403) one whose account is switched off. Then counts the
    request against the limits (429). Never says why beyond that, and never
    echoes the secret.
    """
    digest = hash_org_token(raw)
    row = (
        await db.execute(
            select(OrgToken, Organization.is_active)
            .join(Organization, Organization.id == OrgToken.org_id)
            .where(OrgToken.key_hash == digest)
        )
    ).one_or_none()
    if row is None or not hmac.compare_digest(row[0].key_hash, digest):
        raise AppError("org_token_invalid", status_code=401, detail=_INVALID)
    token, org_active = row
    if not token.is_active or not org_active:
        raise AppError("org_token_invalid", status_code=401, detail=_INVALID)
    user = (
        await db.execute(select(User).where(User.id == token.service_user_id))
    ).scalar_one_or_none()
    if user is None or not user.is_active:
        raise AppError("account_disabled", status_code=403, detail="Account disabled")

    session = OrgTokenSession(
        token_id=token.id,
        org_id=token.org_id,
        service_user_id=user.id,
        agent_ids=frozenset(str(a) for a in token.agent_ids or []),
        rate_limit_per_minute=token.rate_limit_per_minute,
        max_concurrent=token.max_concurrent,
    )
    request_auth.set((AuthMethod.ORG_TOKEN.value, token.id))
    _admit(session)
    await _record_use(token.id)
    return user, session


async def _record_use(token_id: str) -> None:
    """Last-used time and request count, on a session of their own (see
    ``web/auth.py::_authenticate_api_key`` for why). Best effort."""
    from fim_one.db import create_session

    stats = create_session()
    try:
        await stats.execute(
            sa_update(OrgToken)
            .where(OrgToken.id == token_id)
            .values(last_used_at=datetime.now(UTC), total_requests=OrgToken.total_requests + 1)
        )
        await stats.commit()
    except Exception:  # noqa: BLE001 — usage stats are non-critical
        await stats.rollback()
        logger.warning("Failed to record organization token usage", exc_info=True)
    finally:
        await stats.close()
