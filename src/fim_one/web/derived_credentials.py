"""Short-lived credentials minted from another credential.

Two tokens are handed out to a caller that has already authenticated: the
stream ticket (``POST /api/chat/ticket``, for the chat stream endpoints)
and the artifact link (``web/api/artifacts.py``). Each is a signed JWT with
its own ``type``, accepted only where it was minted for.

A token minted with an API key names that key (its row id, never its
value). Where the token is used, the key is read again: the token reaches
what the key reaches at that moment, and stops working when the key is
switched off, deleted or expired.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core.assembly.principal import AuthMethod
from fim_one.core.audit.context import current_request_auth
from fim_one.db.models.api_key import ApiKey
from fim_one.db.models.user import User
from fim_one.web.api_key_scopes import parse_scopes
from fim_one.web.exceptions import AppError

__all__ = [
    "STREAM_TICKET_TTL_SECONDS",
    "STREAM_TICKET_TYPE",
    "create_stream_ticket",
    "minting_credential",
    "resolve_minting_api_key",
    "ticket_api_key_id",
]

#: The ``type`` claim of a stream ticket.
STREAM_TICKET_TYPE = "sse_ticket"
STREAM_TICKET_TTL_SECONDS = 60
# Claim naming the API key a stream ticket was minted with.
_KEY_CLAIM = "kid"


def minting_credential() -> tuple[AuthMethod, str | None]:
    """How the current request authenticated, for a token minted from it:
    ``(method, API key id)``.

    Only a signed-in session and an API key mint tokens. Any other caller
    (an embed token, an organization token, a request whose authentication
    left no record) is refused, so a credential added later mints nothing
    until it is listed here.
    """
    auth = current_request_auth()
    if auth is not None:
        method, reference = auth
        if method == AuthMethod.SESSION.value:
            return AuthMethod.SESSION, None
        if method == AuthMethod.API_KEY.value and reference:
            return AuthMethod.API_KEY, reference
    raise AppError(
        "credential_cannot_mint",
        status_code=403,
        detail="This credential cannot be exchanged for another token",
    )


def create_stream_ticket(
    user_id: str,
    *,
    api_key_id: str | None = None,
    session_generation: int = 0,
    ttl: int = STREAM_TICKET_TTL_SECONDS,
) -> str:
    """A ticket for the chat stream endpoints, bound to *api_key_id* when
    it was asked for with an API key."""
    from fim_one.web.auth import ALGORITHM, SECRET_KEY

    now = datetime.now(UTC)
    payload: dict[str, Any] = {
        "sub": user_id,
        "type": STREAM_TICKET_TYPE,
        "exp": now + timedelta(seconds=ttl),
        "iat": now,
        "gen": session_generation,
    }
    if api_key_id:
        payload[_KEY_CLAIM] = api_key_id
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


def ticket_api_key_id(payload: dict[str, Any]) -> str | None:
    """The API key a decoded stream ticket was minted with, if any.

    A claim that is present but not a key id refuses the ticket: it is
    never read as a session's.
    """
    if _KEY_CLAIM not in payload:
        return None
    key_id = payload[_KEY_CLAIM]
    if not isinstance(key_id, str) or not key_id:
        raise AppError("invalid_token_payload", status_code=401)
    return key_id


async def resolve_minting_api_key(
    db: AsyncSession, key_id: str, user_id: str
) -> tuple[User, set[str] | None]:
    """The owner and current scopes of the API key a token was minted with.

    One lookup by primary key. 401 ``api_key_revoked`` when the key is
    gone, switched off, expired or not *user_id*'s; 403 when the account is
    disabled. Usage is not counted: the request that minted the token was.
    """
    key = await db.get(ApiKey, key_id)
    if key is None or not key.is_active or key.user_id != user_id:
        raise _revoked()
    if key.expires_at is not None:
        expires = key.expires_at
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        if expires <= datetime.now(UTC):
            raise _revoked()
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if user is None:
        raise _revoked()
    if not user.is_active:
        raise AppError("account_disabled", status_code=403)
    return user, parse_scopes(key.scopes)


def _revoked() -> AppError:
    return AppError(
        "api_key_revoked",
        status_code=401,
        detail="The API key this token was issued with is no longer valid",
    )
