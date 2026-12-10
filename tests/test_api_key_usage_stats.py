"""Tests for API-key usage stats (``total_requests`` / ``last_used_at``).

``_authenticate_api_key`` counts each authenticated request in memory
(``api_key_usage.record``) and a background loop writes the counts
(``api_key_usage.flush``). Two things are pinned here:

- Durability: the count must reach the database even when the request session
  is closed without committing (every read-only API-key endpoint). The request
  session only closes — rolls back — on exit, so the increment must not ride
  on it.
- No second connection on the auth path: authentication must not write the
  stats inline. Doing so made every API-key request hold two pooled
  connections at once and stalled all of them under concurrency.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import select

import fim_one.db.models  # noqa: F401 — register all models with metadata
from fim_one.db import create_session, get_session, init_db, shutdown_db
from fim_one.db.base import Base
from fim_one.db.engine import _engine  # noqa: F401 — presence check only
from fim_one.db.models import ApiKey, User
from fim_one.db.models.org_token import OrgToken
from fim_one.db.models.organization import Organization
from fim_one.web import api_key_usage
from fim_one.web.auth import _authenticate_api_key
from fim_one.web.org_tokens import authenticate_org_token, hash_org_token


@pytest_asyncio.fixture()
async def db_env() -> AsyncIterator[None]:
    """Initialise the global engine/session factory against a temp SQLite file.

    Both ``get_session`` (request session) and ``create_session`` (the stats
    session used by the fix) resolve through the same global factory, so they
    must share one on-disk database for the cross-session read-back to be
    meaningful — a temp file, not ``:memory:``.
    """
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    prev_url = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{path}"
    api_key_usage._pending.clear()
    api_key_usage._pending_org_tokens.clear()
    await init_db()

    # Import the engine lazily so create_all runs against the just-built engine.
    from fim_one.db import engine as engine_mod

    assert engine_mod._engine is not None
    async with engine_mod._engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    try:
        yield
    finally:
        await shutdown_db()
        if prev_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = prev_url
        os.unlink(path)


async def _seed_key(raw_key: str) -> str:
    """Create an active user + API key with ``total_requests=0``; return user id."""
    key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
    uid = str(uuid.uuid4())
    session = create_session()
    try:
        session.add(
            User(id=uid, email="u@example.com", username="u", password_hash="x", is_active=True)
        )
        session.add(
            ApiKey(
                id=str(uuid.uuid4()),
                key_hash=key_hash,
                user_id=uid,
                name="t",
                key_prefix="fim_test",
                is_active=True,
                total_requests=0,
                scopes=None,
            )
        )
        await session.commit()
    finally:
        await session.close()
    return uid


async def _read_key(raw_key: str) -> ApiKey:
    key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
    session = create_session()
    try:
        return (
            await session.execute(select(ApiKey).where(ApiKey.key_hash == key_hash))
        ).scalar_one()
    finally:
        await session.close()


@pytest.mark.asyncio()
async def test_read_only_endpoint_persists_usage_stats(db_env: None) -> None:
    """A read-only endpoint (request session closed without commit) must still
    persist the usage-stat increment."""
    raw_key = "fim_readonly_key"
    uid = await _seed_key(raw_key)

    # Drive get_session like FastAPI's Depends would, then close WITHOUT
    # committing — exactly what a read-only endpoint leaves behind.
    agen = get_session()
    db = await agen.__anext__()
    user, _scopes = await _authenticate_api_key(raw_key, db)
    assert user.id == uid
    await agen.aclose()  # request session closed → uncommitted work rolled back

    # Nothing is written on the auth path itself…
    assert (await _read_key(raw_key)).total_requests == 0
    # …the background flush writes it.
    await api_key_usage.flush()

    api_key = await _read_key(raw_key)
    assert api_key.total_requests == 1
    assert api_key.last_used_at is not None


@pytest.mark.asyncio()
async def test_usage_stats_increment_is_monotonic(db_env: None) -> None:
    """Repeated authentications accumulate the counter across closed sessions."""
    raw_key = "fim_repeat_key"
    await _seed_key(raw_key)

    for _ in range(3):
        agen = get_session()
        db = await agen.__anext__()
        await _authenticate_api_key(raw_key, db)
        await agen.aclose()

    await api_key_usage.flush()
    api_key = await _read_key(raw_key)
    assert api_key.total_requests == 3

    # A second round adds to the stored count instead of replacing it.
    agen = get_session()
    db = await agen.__anext__()
    await _authenticate_api_key(raw_key, db)
    await agen.aclose()
    await api_key_usage.flush()
    assert (await _read_key(raw_key)).total_requests == 4


@pytest.mark.asyncio()
async def test_last_used_never_moves_backwards(db_env: None) -> None:
    """A late batch from another worker carrying an older timestamp adds its
    count but does not move ``last_used_at`` back."""
    from datetime import UTC, datetime, timedelta

    raw_key = "fim_monotonic_key"
    await _seed_key(raw_key)
    key_id = (await _read_key(raw_key)).id

    api_key_usage.record(key_id)
    await api_key_usage.flush()
    first = (await _read_key(raw_key)).last_used_at

    api_key_usage._pending[key_id] = (2, datetime.now(UTC) - timedelta(hours=1))
    await api_key_usage.flush()
    api_key = await _read_key(raw_key)
    assert api_key.total_requests == 3
    assert api_key.last_used_at == first


class _FailingSession:
    """Stands in for a session whose first statement fails with *exc*."""

    def __init__(self, exc: BaseException, on_execute: object = None) -> None:
        self._exc = exc
        self._on_execute = on_execute

    async def execute(self, *_args: object, **_kwargs: object) -> None:
        if callable(self._on_execute):
            self._on_execute()
        raise self._exc

    async def close(self) -> None:
        return None


@pytest.mark.asyncio()
async def test_failed_flush_keeps_counts(
    db_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed write puts the counts back, together with requests that
    arrived meanwhile; the next round writes all of them."""
    raw_key = "fim_retry_key"
    await _seed_key(raw_key)
    key_id = (await _read_key(raw_key)).id
    api_key_usage.record(key_id)
    api_key_usage.record(key_id)

    broken = _FailingSession(RuntimeError("db down"), lambda: api_key_usage.record(key_id))
    monkeypatch.setattr(api_key_usage, "create_session", lambda: broken)
    await api_key_usage.flush()
    assert api_key_usage._pending[key_id][0] == 3

    monkeypatch.undo()
    await api_key_usage.flush()
    assert (await _read_key(raw_key)).total_requests == 3


@pytest.mark.asyncio()
async def test_cancel_mid_flush_keeps_counts(
    db_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancellation during a write (process shutdown) propagates, and the
    unwritten counts are still there for the closing flush."""
    import asyncio

    raw_key = "fim_cancel_key"
    await _seed_key(raw_key)
    key_id = (await _read_key(raw_key)).id
    api_key_usage.record(key_id)

    monkeypatch.setattr(
        api_key_usage, "create_session", lambda: _FailingSession(asyncio.CancelledError())
    )
    with pytest.raises(asyncio.CancelledError):
        await api_key_usage.flush()
    assert api_key_usage._pending[key_id][0] == 1

    monkeypatch.undo()
    await api_key_usage.flush()
    assert (await _read_key(raw_key)).total_requests == 1


def test_interval_rejects_bad_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """Zero, negative and non-numeric intervals are not honoured: zero would
    turn the background loop into a busy spin."""
    monkeypatch.setenv("API_KEY_USAGE_FLUSH_SEC", "0")
    assert api_key_usage._interval() == 1.0
    monkeypatch.setenv("API_KEY_USAGE_FLUSH_SEC", "5s")
    assert api_key_usage._interval() == 5.0
    monkeypatch.setenv("API_KEY_USAGE_FLUSH_SEC", "12")
    assert api_key_usage._interval() == 12.0
    monkeypatch.delenv("API_KEY_USAGE_FLUSH_SEC")
    assert api_key_usage._interval() == 5.0


# ---------------------------------------------------------------------------
# The organization-token buffer, and the auth path
# ---------------------------------------------------------------------------


async def _seed_org_token(raw: str) -> str:
    """An active organization, its token and the token's account; the token id."""
    uid, org_id, token_id = (str(uuid.uuid4()) for _ in range(3))
    session = create_session()
    try:
        session.add(
            User(id=uid, email="svc@example.com", username="svc", password_hash="x", is_active=True)
        )
        # Flushed in dependency order: SQLite checks each foreign key at once.
        await session.flush()
        session.add(Organization(id=org_id, name="Org", slug=f"org-{org_id[:8]}", owner_id=uid))
        await session.flush()
        session.add(
            OrgToken(
                id=token_id,
                org_id=org_id,
                name="t",
                key_hash=hash_org_token(raw),
                key_prefix=raw[:12],
                service_user_id=uid,
                agent_ids=[],
            )
        )
        await session.commit()
    finally:
        await session.close()
    return token_id


async def _read_org_token(token_id: str) -> OrgToken:
    session = create_session()
    try:
        return (
            await session.execute(select(OrgToken).where(OrgToken.id == token_id))
        ).scalar_one()
    finally:
        await session.close()


@pytest.mark.asyncio()
async def test_org_token_buffer_is_written_like_a_key(db_env: None) -> None:
    """``record_org_token`` counts in memory; the flush adds to the stored
    count and does not move ``last_used_at`` back."""
    from datetime import UTC, datetime, timedelta

    token_id = await _seed_org_token("fimorg_usage_probe_token")
    api_key_usage.record_org_token(token_id)
    api_key_usage.record_org_token(token_id)
    assert (await _read_org_token(token_id)).total_requests == 0

    await api_key_usage.flush()
    token = await _read_org_token(token_id)
    assert token.total_requests == 2
    assert token.last_used_at is not None
    assert not api_key_usage._pending_org_tokens

    api_key_usage._pending_org_tokens[token_id] = (1, datetime.now(UTC) - timedelta(hours=1))
    await api_key_usage.flush()
    later = await _read_org_token(token_id)
    assert later.total_requests == 3
    assert later.last_used_at == token.last_used_at


@pytest.mark.asyncio()
async def test_api_key_auth_opens_no_second_session(
    db_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_key = "fim_single_session_key"
    await _seed_key(raw_key)

    def _no_session() -> None:
        raise AssertionError("authentication opened a second session")

    import fim_one.db as db_pkg

    agen = get_session()
    db = await agen.__anext__()
    with monkeypatch.context() as patched:
        patched.setattr(db_pkg, "create_session", _no_session)
        patched.setattr(api_key_usage, "create_session", _no_session)
        await _authenticate_api_key(raw_key, db)
    await agen.aclose()
    assert sum(count for count, _ in api_key_usage._pending.values()) == 1


@pytest.mark.asyncio()
async def test_disabled_key_is_refused_at_once_and_not_counted(db_env: None) -> None:
    """The buffer defers the counters only: a key switched off is refused by
    the next request, before any flush, and the refusal is not counted."""
    from fastapi import HTTPException

    raw_key = "fim_switched_off_key"
    await _seed_key(raw_key)
    key_id = (await _read_key(raw_key)).id

    agen = get_session()
    db = await agen.__anext__()
    await _authenticate_api_key(raw_key, db)
    await agen.aclose()

    session = create_session()
    try:
        row = await session.get(ApiKey, key_id)
        assert row is not None
        row.is_active = False
        await session.commit()
    finally:
        await session.close()

    agen = get_session()
    db = await agen.__anext__()
    with pytest.raises(HTTPException) as refused:
        await _authenticate_api_key(raw_key, db)
    assert refused.value.status_code == 401
    await agen.aclose()

    await api_key_usage.flush()
    assert (await _read_key(raw_key)).total_requests == 1


@pytest.mark.asyncio()
async def test_org_token_auth_counts_without_a_second_session(
    db_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Authenticating an organization token opens no session of its own; the
    count reaches the database with the flush, also when the request session
    closes without committing."""
    import fim_one.db as db_pkg

    raw = "fimorg_auth_probe_token"
    token_id = await _seed_org_token(raw)

    def _no_session() -> None:
        raise AssertionError("authentication opened a second session")

    for _ in range(2):
        agen = get_session()
        db = await agen.__anext__()
        with monkeypatch.context() as patched:
            patched.setattr(db_pkg, "create_session", _no_session)
            patched.setattr(api_key_usage, "create_session", _no_session)
            _user, session = await authenticate_org_token(raw, db)
        assert session.token_id == token_id
        await agen.aclose()

    assert (await _read_org_token(token_id)).total_requests == 0
    await api_key_usage.flush()
    token = await _read_org_token(token_id)
    assert token.total_requests == 2
    assert token.last_used_at is not None


@pytest.mark.asyncio()
async def test_switched_off_token_is_refused_at_once_and_not_counted(db_env: None) -> None:
    """A token switched off is refused by the next request, before any flush,
    and the refusal is not counted."""
    from fim_one.web.exceptions import AppError

    raw = "fimorg_switched_off_token"
    token_id = await _seed_org_token(raw)

    agen = get_session()
    db = await agen.__anext__()
    await authenticate_org_token(raw, db)
    await agen.aclose()

    session = create_session()
    try:
        row = await session.get(OrgToken, token_id)
        assert row is not None
        row.is_active = False
        await session.commit()
    finally:
        await session.close()

    agen = get_session()
    db = await agen.__anext__()
    with pytest.raises(AppError) as refused:
        await authenticate_org_token(raw, db)
    assert refused.value.status_code == 401
    await agen.aclose()

    await api_key_usage.flush()
    assert (await _read_org_token(token_id)).total_requests == 1


@pytest.mark.asyncio()
async def test_failed_flush_keeps_both_kinds(
    db_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write that fails on the first row keeps the keys and the tokens."""
    raw_key = "fim_both_kinds_key"
    await _seed_key(raw_key)
    key_id = (await _read_key(raw_key)).id
    token_id = await _seed_org_token("fimorg_both_kinds_token")
    api_key_usage.record(key_id)
    api_key_usage.record_org_token(token_id)
    api_key_usage.record_org_token(token_id)

    monkeypatch.setattr(
        api_key_usage, "create_session", lambda: _FailingSession(RuntimeError("db down"))
    )
    await api_key_usage.flush()
    assert api_key_usage._pending[key_id][0] == 1
    assert api_key_usage._pending_org_tokens[token_id][0] == 2

    monkeypatch.undo()
    await api_key_usage.flush()
    assert (await _read_key(raw_key)).total_requests == 1
    assert (await _read_org_token(token_id)).total_requests == 2


# ---------------------------------------------------------------------------
# The loop
# ---------------------------------------------------------------------------


@pytest.mark.asyncio()
async def test_stop_writes_what_is_buffered_and_ends_the_loop(db_env: None) -> None:
    """``stop()`` (the shutdown path) ends the loop without a cancel, after a
    last write."""
    import asyncio

    raw_key = "fim_stop_key"
    await _seed_key(raw_key)
    key_id = (await _read_key(raw_key)).id

    task = asyncio.create_task(api_key_usage.run())
    await asyncio.sleep(0)  # the loop is waiting for its first interval
    api_key_usage.record(key_id)
    api_key_usage.stop()
    await asyncio.wait_for(task, timeout=5)

    assert not task.cancelled()
    assert (await _read_key(raw_key)).total_requests == 1


@pytest.mark.asyncio()
async def test_cancel_also_writes_what_is_buffered(db_env: None) -> None:
    import asyncio

    raw_key = "fim_cancelled_loop_key"
    await _seed_key(raw_key)
    key_id = (await _read_key(raw_key)).id

    task = asyncio.create_task(api_key_usage.run())
    await asyncio.sleep(0)
    api_key_usage.record(key_id)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await _read_key(raw_key)).total_requests == 1
