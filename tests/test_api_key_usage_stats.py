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
from typing import Any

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
    api_key_usage.reset()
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

    arrived: list[None] = []

    def _one_more_request() -> None:
        # Once, on the write: the check that the database answers runs a
        # statement of its own.
        if not arrived:
            arrived.append(None)
            api_key_usage.record(key_id)

    broken = _FailingSession(RuntimeError("db down"), _one_more_request)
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


# ---------------------------------------------------------------------------
# A row that cannot be written
# ---------------------------------------------------------------------------


async def _two_keys() -> tuple[str, str]:
    """Two seeded keys' ids, in the order the flush writes them."""
    ids = []
    for raw_key in ("fim_row_failure_a", "fim_row_failure_b"):
        key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
        session = create_session()
        try:
            uid, key_id = str(uuid.uuid4()), str(uuid.uuid4())
            session.add(
                User(
                    id=uid,
                    email=f"{raw_key}@example.com",
                    username=raw_key,
                    password_hash="x",
                    is_active=True,
                )
            )
            await session.flush()
            session.add(
                ApiKey(
                    id=key_id,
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
            ids.append(key_id)
        finally:
            await session.close()
    first, second = sorted(ids)
    return first, second


async def _total(key_id: str) -> int:
    session = create_session()
    try:
        row = await session.get(ApiKey, key_id)
        assert row is not None
        return row.total_requests
    finally:
        await session.close()


def _fail_for(monkeypatch: pytest.MonkeyPatch, bad_id: str) -> None:
    real = api_key_usage._write_row

    async def _write(session: Any, model: Any, row_id: str, *rest: Any) -> None:
        if row_id == bad_id:
            raise RuntimeError("integer out of range")
        await real(session, model, row_id, *rest)

    monkeypatch.setattr(api_key_usage, "_write_row", _write)


@pytest.mark.asyncio()
async def test_a_failing_row_does_not_hold_up_the_rest(
    db_env: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The row written first fails: the key after it and the organization
    token are written all the same, the failed one waits for the next round,
    and the round logs one warning without a traceback."""
    import logging

    bad, good = await _two_keys()
    token_id = await _seed_org_token("fimorg_after_a_bad_key")
    api_key_usage.record(bad)
    api_key_usage.record(good)
    api_key_usage.record_org_token(token_id)
    _fail_for(monkeypatch, bad)

    with caplog.at_level(logging.WARNING, logger=api_key_usage.logger.name):
        await api_key_usage.flush()

    assert await _total(good) == 1
    assert (await _read_org_token(token_id)).total_requests == 1
    assert await _total(bad) == 0
    assert api_key_usage._pending == {bad: api_key_usage._pending[bad]}
    assert api_key_usage._pending[bad][0] == 1
    assert not api_key_usage._pending_org_tokens
    records = [r for r in caplog.records if r.name == api_key_usage.logger.name]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING and records[0].exc_info is None
    assert "1 row(s)" in records[0].getMessage()

    # The fault gone, the next round writes it, with what arrived meanwhile.
    monkeypatch.undo()
    api_key_usage.record(bad)
    await api_key_usage.flush()
    assert await _total(bad) == 2
    assert not api_key_usage._failed_rounds


@pytest.mark.asyncio()
async def test_a_row_that_keeps_failing_is_given_up(
    db_env: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """After ``_MAX_FAILED_ROUNDS`` rounds in a row its count is dropped with
    an error, so it cannot be retried and grow for ever."""
    import logging

    bad, good = await _two_keys()
    monkeypatch.setattr(api_key_usage, "_MAX_FAILED_ROUNDS", 3)
    _fail_for(monkeypatch, bad)

    for round_no in (1, 2):
        api_key_usage.record(bad)
        api_key_usage.record(good)
        await api_key_usage.flush()
        assert api_key_usage._pending[bad][0] == round_no

    api_key_usage.record(bad)
    with caplog.at_level(logging.ERROR, logger=api_key_usage.logger.name):
        await api_key_usage.flush()
    assert bad not in api_key_usage._pending
    assert not api_key_usage._failed_rounds
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and "3 use(s) dropped" in errors[0].getMessage()
    assert await _total(bad) == 0
    assert await _total(good) == 2


@pytest.mark.asyncio()
async def test_an_outage_gives_up_on_nothing(
    db_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While the database does not answer at all, rows fail for a reason
    that is not theirs: none is dropped, however long it lasts."""
    raw_key = "fim_outage_key"
    await _seed_key(raw_key)
    key_id = (await _read_key(raw_key)).id
    monkeypatch.setattr(api_key_usage, "_MAX_FAILED_ROUNDS", 3)
    monkeypatch.setattr(
        api_key_usage, "create_session", lambda: _FailingSession(RuntimeError("db down"))
    )
    for _ in range(5):
        api_key_usage.record(key_id)
        await api_key_usage.flush()
    assert api_key_usage._pending[key_id][0] == 5
    assert not api_key_usage._failed_rounds

    def _no_engine() -> None:
        raise RuntimeError("no engine")

    monkeypatch.setattr(api_key_usage, "create_session", _no_engine)
    await api_key_usage.flush()
    assert api_key_usage._pending[key_id][0] == 5

    monkeypatch.undo()
    await api_key_usage.flush()
    assert (await _read_key(raw_key)).total_requests == 5


class _CountingDownSession:
    """A session of a database that does not answer; counts the statements
    it was asked to run."""

    def __init__(self) -> None:
        self.statements = 0

    async def execute(self, *args: Any, **kwargs: Any) -> Any:
        self.statements += 1
        raise RuntimeError("db down")

    async def commit(self) -> None:
        raise RuntimeError("db down")

    async def rollback(self) -> None:
        return None

    async def close(self) -> None:
        return None


@pytest.mark.asyncio()
async def test_an_outage_ends_the_round_at_the_first_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the database down, every further row would wait a full checkout
    timeout: the round stops after one row and the probe, and keeps them all."""
    session = _CountingDownSession()
    monkeypatch.setattr(api_key_usage, "create_session", lambda: session)
    for i in range(6):
        api_key_usage.record(f"key-{i}")
    api_key_usage.record_org_token("token-0")

    await api_key_usage.flush()

    assert session.statements == 2  # the first row, then SELECT 1
    assert len(api_key_usage._pending) == 6
    assert len(api_key_usage._pending_org_tokens) == 1
    assert not api_key_usage._failed_rounds


# ---------------------------------------------------------------------------
# Shutdown
# ---------------------------------------------------------------------------


class _CancelledAfterCommit:
    """A real session whose first commit is stored and then reports a cancel,
    as when the shutdown's cancel arrives while the commit is in flight."""

    def __init__(self) -> None:
        self._session = create_session()
        self._cancelled = False

    async def execute(self, *args: Any, **kwargs: Any) -> Any:
        return await self._session.execute(*args, **kwargs)

    async def commit(self) -> None:
        await self._session.commit()
        if not self._cancelled:
            self._cancelled = True
            import asyncio

            raise asyncio.CancelledError

    async def rollback(self) -> None:
        await self._session.rollback()

    async def close(self) -> None:
        await self._session.close()


@pytest.mark.asyncio()
async def test_a_cancel_during_commit_does_not_count_twice(
    db_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row whose commit was under way is not put back; the rows after it
    are, and the closing flush writes them once."""
    import asyncio

    first, second = await _two_keys()
    api_key_usage.record(first)
    api_key_usage.record(first)
    api_key_usage.record(second)

    monkeypatch.setattr(api_key_usage, "create_session", _CancelledAfterCommit)
    with pytest.raises(asyncio.CancelledError):
        await api_key_usage.flush()
    assert first not in api_key_usage._pending
    assert api_key_usage._pending[second][0] == 1

    monkeypatch.undo()
    await api_key_usage.flush()
    assert await _total(first) == 2
    assert await _total(second) == 1


@pytest.mark.asyncio()
async def test_nothing_is_written_after_close(
    db_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``close()`` (the engine is about to be disposed) stops a flush under
    way before its next row, and later flushes open no session."""
    first, second = await _two_keys()
    api_key_usage.record(first)
    api_key_usage.record(second)

    real = api_key_usage._write_row

    async def _write_then_close(*args: Any) -> None:
        await real(*args)
        api_key_usage.close()

    monkeypatch.setattr(api_key_usage, "_write_row", _write_then_close)
    await api_key_usage.flush()
    assert await _total(first) == 1
    assert await _total(second) == 0
    assert api_key_usage._pending[second][0] == 1

    def _no_session() -> None:
        raise AssertionError("a session was opened after close()")

    monkeypatch.setattr(api_key_usage, "create_session", _no_session)
    await api_key_usage.flush()
    assert api_key_usage._pending[second][0] == 1


def test_reset_forgets_counts_and_flags() -> None:
    api_key_usage.record("k")
    api_key_usage.record_org_token("t")
    api_key_usage._failed_rounds[("api_keys", "k")] = 2
    api_key_usage.close()
    api_key_usage.reset()
    assert not api_key_usage._pending and not api_key_usage._pending_org_tokens
    assert not api_key_usage._failed_rounds
    assert api_key_usage._closed is False and api_key_usage._stop is None
