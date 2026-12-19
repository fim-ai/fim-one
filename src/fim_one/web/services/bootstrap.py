"""First-administrator bootstrap: one lock, and a token only the operator has."""

from __future__ import annotations

import hashlib
import hmac
import os

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.db.models.instance_guard import InstanceGuard
from fim_one.db.models.user import User

_SETUP_TOKEN_ENV = "FIM_SETUP_TOKEN"


def _configured_setup_token() -> str:
    """``FIM_SETUP_TOKEN`` with surrounding whitespace removed."""
    return os.environ.get(_SETUP_TOKEN_ENV, "").strip()


def setup_token_configured() -> bool:
    """Whether ``FIM_SETUP_TOKEN`` is set to a non-empty value."""
    return bool(_configured_setup_token())


def setup_token_matches(provided: str | None) -> bool:
    """Constant-time check of *provided* against ``FIM_SETUP_TOKEN``.

    Both sides are stripped and then hashed so the comparison does not
    depend on length. The setup page trims the value the operator types,
    and an environment value with the same surrounding whitespace has to
    match that. An empty expected or provided value does not match.
    """
    expected = _configured_setup_token()
    candidate = (provided or "").strip()
    if not expected or not candidate:
        return False
    return hmac.compare_digest(
        hashlib.sha256(candidate.encode()).digest(),
        hashlib.sha256(expected.encode()).digest(),
    )


async def user_count(db: AsyncSession) -> int:
    """How many users exist, without taking the instance lock."""
    result = await db.execute(select(func.count(User.id)))
    return int(result.scalar_one())


async def locked_user_count(db: AsyncSession) -> int:
    """How many users exist, after taking the instance lock.

    The lock is held until this session commits or rolls back. Callers that
    create the first account must do so before that. Registration and
    provider sign-in take this lock only when ``user_count`` is still 0, so
    an ordinary signup does not hold the writer lock through password hashing.
    """
    connection = await db.connection()
    insert = pg_insert if connection.dialect.name == "postgresql" else sqlite_insert
    await db.execute(
        insert(InstanceGuard).values(id=1, nonce=0).on_conflict_do_nothing(index_elements=["id"])
    )
    await db.execute(
        update(InstanceGuard).where(InstanceGuard.id == 1).values(nonce=InstanceGuard.nonce + 1)
    )
    result = await db.execute(select(func.count(User.id)))
    return int(result.scalar_one())
