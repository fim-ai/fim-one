"""The OAuth 2 tokens users hold for connectors and MCP servers (``oauth_tokens``).

- :func:`begin_flow` / :func:`take_flow`: the authorization in progress. The
  ``state`` handed to the browser is random; only its SHA-256 is stored, with
  the PKCE verifier (encrypted) and an expiry of :data:`FLOW_TTL`. A state is
  taken once, and only by the user who started it.
- :func:`valid_access_token`: the user's access token, refreshed first when it
  expires within :data:`REFRESH_MARGIN`. A refresh the provider refuses
  (``invalid_grant``) forgets the tokens: the user authorizes again.
- :func:`revoke`: asks the provider to revoke the tokens (when it has a
  revocation endpoint) and forgets them either way.
- :func:`forget_resource`: drops every user's tokens for a deleted resource.

Refreshes of one user's token for one resource are serialised within a
process. Two processes refreshing the same token at once may both use the
refresh token; a provider that rotates refresh tokens then refuses one of
them, and that user authorizes again.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
import weakref
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, select, update

from .client import OAuth2Error, TokenSet, new_pkce_pair, refresh_tokens, revoke_token
from .config import OAuthClientConfig

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from fim_one.db.models.oauth_token import OAuthToken

__all__ = [
    "FLOW_TTL",
    "REFRESH_MARGIN",
    "RESOURCE_TYPES",
    "FlowError",
    "TokenStatus",
    "authorized_resource_ids",
    "begin_flow",
    "forget_if_retargeted",
    "forget_resource",
    "oauth_target",
    "revoke",
    "save_tokens",
    "state_hash",
    "take_flow",
    "token_status",
    "valid_access_token",
]

logger = logging.getLogger(__name__)

RESOURCE_TYPES = ("connector", "mcp_server")
FLOW_TTL = timedelta(minutes=10)
REFRESH_MARGIN = timedelta(seconds=60)

_locks: weakref.WeakValueDictionary[tuple[str, str, str], asyncio.Lock] = (
    weakref.WeakValueDictionary()
)


class FlowError(Exception):
    """A callback's state is unknown, not this user's, or expired (``code``)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def state_hash(state: str) -> str:
    return hashlib.sha256(state.encode("utf-8")).hexdigest()


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


async def _row(
    db: AsyncSession, user_id: str, resource_type: str, resource_id: str
) -> OAuthToken | None:
    from fim_one.db.models.oauth_token import OAuthToken

    result = await db.execute(
        select(OAuthToken).where(
            OAuthToken.user_id == user_id,
            OAuthToken.resource_type == resource_type,
            OAuthToken.resource_id == resource_id,
        )
    )
    return result.scalar_one_or_none()


async def begin_flow(
    db: AsyncSession, *, user_id: str, resource_type: str, resource_id: str
) -> tuple[str, str]:
    """Start an authorization; returns ``(state, code_challenge)``. The caller commits.

    A flow started earlier by the same user for the same resource is
    replaced: only the newest state is accepted.
    """
    from fim_one.db.models.oauth_token import OAuthToken

    if resource_type not in RESOURCE_TYPES:
        raise ValueError(f"unknown resource type {resource_type!r}")
    state = secrets.token_urlsafe(32)
    verifier, challenge = new_pkce_pair()
    row = await _row(db, user_id, resource_type, resource_id)
    if row is None:
        row = OAuthToken(user_id=user_id, resource_type=resource_type, resource_id=resource_id)
        db.add(row)
    row.flow_state_hash = state_hash(state)
    row.flow_verifier = verifier
    row.flow_expires_at = datetime.now(UTC) + FLOW_TTL
    await db.flush()
    return state, challenge


async def take_flow(db: AsyncSession, *, user_id: str, state: str) -> tuple[OAuthToken, str]:
    """The row and verifier of the flow *state* names, for *user_id* only; the flow ends.

    Raises :class:`FlowError` ``oauth_state_invalid`` (unknown, or another
    user's: the two are not told apart) or ``oauth_state_expired``. The caller
    commits.
    """
    from fim_one.db.models.oauth_token import OAuthToken

    if not state or len(state) > 200:
        raise FlowError("oauth_state_invalid")
    hashed = state_hash(state)
    result = await db.execute(select(OAuthToken).where(OAuthToken.flow_state_hash == hashed))
    row = result.scalar_one_or_none()
    if row is None or not secrets.compare_digest(row.user_id.encode(), user_id.encode()):
        raise FlowError("oauth_state_invalid")
    verifier = row.flow_verifier or ""
    expires = _aware(row.flow_expires_at)
    # Taken by a conditional update: of two callbacks with the same state,
    # only the one whose update finds it still there goes on.
    taken = await db.execute(
        update(OAuthToken)
        .where(OAuthToken.id == row.id, OAuthToken.flow_state_hash == hashed)
        .values(flow_state_hash=None, flow_verifier=None, flow_expires_at=None)
        .execution_options(synchronize_session=False)
    )
    if getattr(taken, "rowcount", 0) != 1:
        raise FlowError("oauth_state_invalid")
    if not verifier or expires is None or expires <= datetime.now(UTC):
        raise FlowError("oauth_state_expired")
    return row, verifier


def save_tokens(row: OAuthToken, tokens: TokenSet) -> None:
    row.access_token = tokens.access_token
    row.refresh_token = tokens.refresh_token
    row.token_type = tokens.token_type
    row.scope = tokens.scope
    row.expires_at = tokens.expires_at


def _clear_tokens(row: OAuthToken) -> None:
    row.access_token = None
    row.refresh_token = None
    row.token_type = None
    row.scope = None
    row.expires_at = None


def _lock(key: tuple[str, str, str]) -> asyncio.Lock:
    lock = _locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _locks[key] = lock
    return lock


async def valid_access_token(
    *,
    user_id: str,
    resource_type: str,
    resource_id: str,
    cfg: OAuthClientConfig,
    force_refresh: bool = False,
) -> str | None:
    """*user_id*'s access token for the resource, refreshed when due; ``None`` when there is none.

    Opens a session of its own, so that a refresh is committed whatever the
    caller's transaction does. Raises :class:`OAuth2Error` when a refresh
    was needed and the provider could not be reached or answered with
    something other than a refusal; a token that has not yet expired is
    returned instead in that case.
    """
    from fim_one.db import create_session

    async with _lock((user_id, resource_type, resource_id)):
        async with create_session() as db:
            row = await _row(db, user_id, resource_type, resource_id)
            if row is None or not row.access_token:
                return None
            expires = _aware(row.expires_at)
            now = datetime.now(UTC)
            due = force_refresh or (expires is not None and expires - now <= REFRESH_MARGIN)
            if not due:
                return row.access_token
            if not row.refresh_token:
                if expires is not None and expires <= now:
                    _clear_tokens(row)
                    await db.commit()
                    return None
                return row.access_token
            try:
                tokens = await refresh_tokens(cfg, row.refresh_token)
            except OAuth2Error as exc:
                if exc.code == "oauth_invalid_grant":
                    logger.info(
                        "OAuth refresh refused for %s %s; the user must authorize again",
                        resource_type,
                        resource_id,
                    )
                    _clear_tokens(row)
                    await db.commit()
                    return None
                if not force_refresh and expires is not None and expires > now:
                    logger.warning("OAuth refresh failed, using the current token: %s", exc)
                    return row.access_token
                raise
            save_tokens(row, tokens)
            await db.commit()
            return tokens.access_token


@dataclass(frozen=True)
class TokenStatus:
    authorized: bool
    expires_at: datetime | None
    scope: str | None
    has_refresh_token: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "authorized": self.authorized,
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
            "scope": self.scope,
            "has_refresh_token": self.has_refresh_token,
        }


async def token_status(
    db: AsyncSession, *, user_id: str, resource_type: str, resource_id: str
) -> TokenStatus:
    row = await _row(db, user_id, resource_type, resource_id)
    if row is None or not row.access_token:
        return TokenStatus(False, None, None, False)
    return TokenStatus(True, _aware(row.expires_at), row.scope, bool(row.refresh_token))


async def authorized_resource_ids(
    db: AsyncSession, *, user_id: str, resource_type: str, resource_ids: list[str]
) -> set[str]:
    """Which of *resource_ids* *user_id* holds an access token for."""
    from fim_one.db.models.oauth_token import OAuthToken

    if not resource_ids:
        return set()
    rows = await db.execute(
        select(OAuthToken.resource_id, OAuthToken.access_token).where(
            OAuthToken.user_id == user_id,
            OAuthToken.resource_type == resource_type,
            OAuthToken.resource_id.in_(resource_ids),
        )
    )
    return {rid for rid, access in rows.all() if access}


async def revoke(
    db: AsyncSession,
    *,
    user_id: str,
    resource_type: str,
    resource_id: str,
    cfg: OAuthClientConfig,
) -> tuple[bool, bool]:
    """Revoke and forget *user_id*'s tokens; ``(had_tokens, provider_revoked)``. The caller commits."""
    async with _lock((user_id, resource_type, resource_id)):
        row = await _row(db, user_id, resource_type, resource_id)
        if row is None:
            return False, False
        had = bool(row.access_token or row.refresh_token)
        revoked = False
        # The refresh token first: revoking it ends the grant at most providers.
        if row.refresh_token:
            revoked = await revoke_token(cfg, row.refresh_token, hint="refresh_token")
        if row.access_token:
            revoked = await revoke_token(cfg, row.access_token, hint="access_token") or revoked
        await db.delete(row)
        await db.flush()
        return had, revoked


async def forget_resource(db: AsyncSession, resource_type: str, resource_id: str) -> None:
    """Delete every user's tokens and flows for a resource that is going. The caller commits."""
    from fim_one.db.models.oauth_token import OAuthToken

    await db.execute(
        delete(OAuthToken).where(
            OAuthToken.resource_type == resource_type, OAuthToken.resource_id == resource_id
        )
    )


def oauth_target(resource_type: str, resource: Any) -> tuple[Any, ...]:
    """What a resource's tokens were issued for: the address, the auth type, the client.

    Two values that differ mean the tokens would go somewhere else, or were
    issued to another client: :func:`forget_if_retargeted` drops them.
    """
    cfg = OAuthClientConfig.from_stored(getattr(resource, "oauth_config", None))
    client = (
        cfg.client_id,
        cfg.authorization_endpoint,
        cfg.token_endpoint,
        cfg.revocation_endpoint,
        cfg.scope,
        cfg.resource,
        # The issuer a callback is held to, whether typed or defaulted.
        (cfg.expected_issuer[0] or "").rstrip("/") or None,
    )
    if resource_type == "mcp_server":
        address: tuple[Any, ...] = (
            getattr(resource, "url", None),
            getattr(resource, "transport", None),
        )
    else:
        address = (getattr(resource, "base_url", None),)
    return (*address, getattr(resource, "auth_type", None) or "none", *client)


async def forget_if_retargeted(
    db: AsyncSession, resource_type: str, resource: Any, before: tuple[Any, ...]
) -> bool:
    """Drop every user's tokens for *resource* when :func:`oauth_target` moved from *before*.

    Every path that changes a connector or an MCP server (the forms, the
    builder tools, the AI builder) calls this after applying its change, so
    that no token goes to an address or a client other than the one it was
    issued for. The caller commits. Returns whether tokens were dropped.
    """
    if oauth_target(resource_type, resource) == before:
        return False
    await forget_resource(db, resource_type, resource.id)
    return True
