"""Embed keys and embed tokens: a FIM One chat inside a host system's pages.

The flow:

1. An administrator of an organization creates an embed key: the agents the
   embedded chat may use and the origins allowed to frame it. The secret
   (``femb_…``) is shown once and kept by the host's backend.
2. The host's backend, for a user signed in there, posts the secret and the
   user's stable id to ``POST /api/embed/token`` (server to server) and gets
   an embed token, valid for :data:`EMBED_TOKEN_TTL_SECONDS`. It may declare
   which tools the user may use; the declaration is stored with the token's
   grant (``embed_grants``) and can only narrow what the agents offer.
3. The host's page passes the token to the embedded page by ``postMessage``.
   The page sends it as a bearer token; no cookie is involved.

An embed token is not a sign-in: it reaches only the routes in
:data:`_EMBED_ROUTES` (default deny) and ``POST /api/react`` for the key's
agents. It stops working when its key is switched off or deleted, when the
account is disabled or its sessions are ended, and when it expires.
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import jwt
from fastapi import Request
from sqlalchemy import select

from fim_one.core.assembly.principal import HostGrant
from fim_one.db.models.embed import EMBED_KEY_PREFIX, EmbedGrant, EmbedKey
from fim_one.db.models.organization import Organization
from fim_one.db.models.user import User
from fim_one.web.exceptions import AppError

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

__all__ = [
    "EMBED_TOKEN_TTL_SECONDS",
    "EMBED_TOKEN_TYPE",
    "MAX_AGENTS",
    "MAX_ALLOWED_ORIGINS",
    "MAX_DECLARED_TOOLS",
    "EmbedSession",
    "create_embed_token",
    "embed_routes_allow",
    "enforce_embed_routes",
    "hash_embed_secret",
    "new_embed_secret",
    "normalize_origin",
    "resolve_embed_token",
]

EMBED_TOKEN_TYPE = "embed"
# How long one embed token lasts. The host's backend issues a new one to
# continue; the embedded page asks its host for one before this runs out.
EMBED_TOKEN_TTL_SECONDS = 15 * 60
# Limits on what one key and one declaration may name.
MAX_ALLOWED_ORIGINS = 20
MAX_AGENTS = 20
MAX_DECLARED_TOOLS = 200
MAX_DECLARED_TOOL_CHARS = 200


# ---------------------------------------------------------------------------
# Secrets
# ---------------------------------------------------------------------------


def hash_embed_secret(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def new_embed_secret() -> tuple[str, str, str]:
    """``(secret, prefix shown in lists, stored hash)``."""
    raw = EMBED_KEY_PREFIX + secrets.token_urlsafe(32)
    return raw, raw[: len(EMBED_KEY_PREFIX) + 6], hash_embed_secret(raw)


# ---------------------------------------------------------------------------
# Origins
# ---------------------------------------------------------------------------

_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$")


def normalize_origin(raw: str) -> str:
    """*raw* as an origin (``scheme://host[:port]``), or :class:`ValueError`.

    Only ``http`` and ``https``, no path, query, credentials or wildcard: the
    value goes into a ``frame-ancestors`` directive and is compared with
    ``MessageEvent.origin`` as it is.
    """
    text = (raw or "").strip()
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https"):
        raise ValueError("origin must start with http:// or https://")
    if parts.username or parts.password:
        raise ValueError("origin must not carry credentials")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ValueError("origin must not have a path, query or fragment")
    host = (parts.hostname or "").lower()
    if ":" in host:
        try:
            ipaddress.IPv6Address(host)
        except ValueError as exc:
            raise ValueError("origin has no valid host") from exc
    elif not _HOST_RE.match(host):
        raise ValueError("origin has no valid host")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError("origin has an invalid port") from exc
    if ":" in host:
        host = f"[{host}]"
    default = {"http": 80, "https": 443}[parts.scheme]
    return f"{parts.scheme}://{host}" + (f":{port}" if port and port != default else "")


# ---------------------------------------------------------------------------
# Tokens
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EmbedSession:
    """An authenticated embed token: who, through which key, allowed what."""

    grant_id: str
    embed_key_id: str
    org_id: str
    user_id: str
    host_subject: str
    agent_ids: tuple[str, ...]
    # ``None``: the host declared no permissions.
    tools: frozenset[str] | None
    expires_at: datetime

    def host_grant(self) -> HostGrant:
        return HostGrant(
            embed_key_id=self.embed_key_id,
            org_id=self.org_id,
            agent_ids=frozenset(self.agent_ids),
            tools=self.tools,
        )


def create_embed_token(grant: EmbedGrant, key: EmbedKey) -> str:
    from fim_one.web.auth import ALGORITHM, SECRET_KEY

    payload = {
        "type": EMBED_TOKEN_TYPE,
        "sub": grant.user_id,
        "gid": grant.id,
        "ek": key.id,
        "iat": datetime.now(UTC),
        "exp": _as_utc(grant.expires_at),
    }
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def declared_tools(permissions: dict[str, Any] | None) -> frozenset[str] | None:
    """The tool list of a stored declaration; ``None`` when there is none."""
    if not isinstance(permissions, dict):
        return None
    tools = permissions.get("tools")
    if not isinstance(tools, list):
        return None
    return frozenset(str(t) for t in tools)


async def resolve_embed_token(
    db: AsyncSession, payload: dict[str, Any]
) -> tuple[User, EmbedSession]:
    """The account and session of a decoded embed token, or a 401/403.

    Read from the database on every request: switching the key off,
    deleting it or disabling the account takes effect at once.
    """
    if payload.get("type") != EMBED_TOKEN_TYPE:
        raise AppError("invalid_token_type", status_code=401)
    grant_id = payload.get("gid")
    user_id = payload.get("sub")
    if not isinstance(grant_id, str) or not isinstance(user_id, str):
        raise AppError("invalid_token_payload", status_code=401)
    row = (
        await db.execute(
            select(EmbedGrant, EmbedKey, Organization.is_active)
            .join(EmbedKey, EmbedKey.id == EmbedGrant.embed_key_id)
            .join(Organization, Organization.id == EmbedKey.org_id)
            .where(EmbedGrant.id == grant_id)
        )
    ).one_or_none()
    if row is None:
        raise AppError("embed_session_invalid", status_code=401)
    grant, key, org_active = row
    now = datetime.now(UTC)
    if (
        grant.user_id != user_id
        or payload.get("ek") != key.id
        or not key.is_active
        or not org_active
        or _as_utc(grant.expires_at) <= now
    ):
        raise AppError("embed_session_invalid", status_code=401)
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if user is None:
        raise AppError("embed_session_invalid", status_code=401)
    if not user.is_active:
        raise AppError("account_disabled", status_code=403)
    if user.tokens_invalidated_at is not None:
        iat = payload.get("iat")
        issued = datetime.fromtimestamp(iat, tz=UTC) if isinstance(iat, (int, float)) else None
        if issued is None or issued <= _as_utc(user.tokens_invalidated_at):
            raise AppError("embed_session_invalid", status_code=401)
    session = EmbedSession(
        grant_id=grant.id,
        embed_key_id=key.id,
        org_id=key.org_id,
        user_id=user.id,
        host_subject=grant.host_subject,
        agent_ids=tuple(str(a) for a in (key.agent_ids or [])),
        tools=declared_tools(grant.permissions),
        expires_at=_as_utc(grant.expires_at),
    )
    return user, session


def grant_expiry(now: datetime | None = None) -> datetime:
    return (now or datetime.now(UTC)) + timedelta(seconds=EMBED_TOKEN_TTL_SECONDS)


# ---------------------------------------------------------------------------
# What an embed token may call
# ---------------------------------------------------------------------------

# (method, path template). Everything else refuses an embed token.
_EMBED_ROUTES: tuple[tuple[str, str], ...] = (
    ("GET", "/api/embed/session"),
    ("GET", "/api/embed/conversations"),
    ("POST", "/api/embed/conversations"),
    ("GET", "/api/embed/conversations/latest"),
    ("GET", "/api/embed/conversations/{conversation_id}"),
    # Files the agent produced in one of the session's conversations
    # (checked against the session in ``web/api/artifacts.py``).
    ("GET", "/api/conversations/{conversation_id}/artifacts/{artifact_id}"),
    ("GET", "/api/conversations/{conversation_id}/artifacts/{artifact_id}/preview"),
    ("POST", "/api/conversations/{conversation_id}/artifacts/{artifact_id}/link"),
)


def _compile(template: str) -> re.Pattern[str]:
    parts = re.split(r"(\{[^/{}]+\})", template)
    return re.compile("^" + "".join("[^/]+" if p.startswith("{") else re.escape(p) for p in parts) + "$")


_COMPILED = tuple((method, _compile(path)) for method, path in _EMBED_ROUTES)


def embed_routes_allow(method: str, path: str) -> bool:
    method = method.upper()
    if method == "HEAD":
        method = "GET"
    return any(m == method and p.match(path) for m, p in _COMPILED)


def enforce_embed_routes(request: Request) -> None:
    """Raise 403 unless an embed token may call this request's route."""
    path: str = request.scope.get("path", "") or ""
    root: str = request.scope.get("root_path", "") or ""
    if root and path.startswith(root):
        path = path[len(root) :] or "/"
    if not embed_routes_allow(str(request.scope.get("method", "") or ""), path):
        raise AppError(
            "embed_token_route_denied",
            status_code=403,
            detail="An embed token can only be used by the embedded chat",
        )
