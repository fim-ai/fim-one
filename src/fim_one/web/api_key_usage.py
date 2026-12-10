"""Usage stats of API keys and organization tokens (``last_used_at`` /
``total_requests``): buffered in memory, written by a background loop.

Why authentication does not write them inline: ``_authenticate_api_key`` runs on
the request session, which already holds one pooled connection. Opening a second
session there to write the stats means every API-key request needs two
connections at once. As soon as the number of in-flight requests exceeds the
pool (10 + 20 per process), each request holds one connection while waiting for
another, nothing is left to hand out, and all of them stall until
``pool_timeout`` expires. Requests using the same key also queue on one
``api_keys`` row lock. The same holds for an organization token
(``org_tokens.authenticate_org_token``). Measured in a downstream project that carries this code:
2000 clients polling every 3 s went from 16% to 100% success once the inline
write was removed; connection hold time dropped from the pool timeout to 3 ms.

Writing on the request session is not an option either: ``get_session`` only
closes (rolls back) on exit, so read-only endpoints would lose the increment.

Trade-offs of buffering:

- The two values lag by up to ``FLUSH_INTERVAL`` seconds. Nothing decides on
  them: validity, scopes and the organization-token limits are checked on
  every request from the row and from in-process counters, never from here.
- A killed process loses the last interval of counts; a clean shutdown flushes.
  The values are display statistics, not billing or audit records.
- A count is never written twice. A commit whose outcome is unknown
  (cancelled at shutdown while in flight) is taken as written, so the count of
  that one row may be lost instead.
- A row whose write keeps failing while the database answers for others is
  given up after ``_MAX_FAILED_ROUNDS`` rounds and its count dropped, with an
  error in the log. ``total_requests`` is a 32-bit integer on PostgreSQL: a
  row at its maximum fails this way.

Each key is written in its own transaction, in id order, and a row that fails
does not hold up the others, so concurrent worker
processes never wait on each other's row locks and a revoke or rename of a key
never waits for a whole batch. Each worker process has its own buffer: the
count is added in SQL and ``last_used_at`` only moves forward, so their writes
add up in any order.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import case, or_, text
from sqlalchemy import update as sa_update

from fim_one.db import create_session
from fim_one.db.models.api_key import ApiKey
from fim_one.db.models.org_token import OrgToken

logger = logging.getLogger(__name__)

_DEFAULT_INTERVAL = 5.0
_MIN_INTERVAL = 1.0


def _interval() -> float:
    """Flush interval in seconds. Bad or sub-second values are not honoured:
    ``0`` would turn the loop into a busy spin."""
    raw = (os.environ.get("API_KEY_USAGE_FLUSH_SEC") or "").strip()
    if not raw:
        return _DEFAULT_INTERVAL
    try:
        value = float(raw)
    except ValueError:
        logger.warning(
            "API_KEY_USAGE_FLUSH_SEC=%r is not a number; using %s", raw, _DEFAULT_INTERVAL
        )
        return _DEFAULT_INTERVAL
    if value < _MIN_INTERVAL:
        logger.warning(
            "API_KEY_USAGE_FLUSH_SEC=%r is below %s; using %s", raw, _MIN_INTERVAL, _MIN_INTERVAL
        )
        return _MIN_INTERVAL
    return value


FLUSH_INTERVAL = _interval()

_Pending = dict[str, tuple[int, datetime]]

# Row id -> (uses not yet written, time of the latest one).
_pending: _Pending = {}
_pending_org_tokens: _Pending = {}

# Written in this order; both models carry ``last_used_at`` / ``total_requests``.
_BUFFERS: tuple[tuple[Any, _Pending], ...] = (
    (ApiKey, _pending),
    (OrgToken, _pending_org_tokens),
)

# Set by :func:`stop`; made by :func:`run` on the loop it runs on.
_stop: asyncio.Event | None = None

# Set by :func:`close`: the engine is about to be disposed, nothing is written
# from here on.
_closed = False

# A row that failed this many rounds in a row, while the database answered,
# is given up (one minute at the default interval).
_MAX_FAILED_ROUNDS = 12

# (table, row id) -> consecutive rounds its write failed.
_failed_rounds: dict[tuple[str, str], int] = {}


def reset() -> None:
    """Forget everything counted and every flag. For tests: the buffers are
    per process and would otherwise carry counts from one test to the next."""
    global _stop, _closed
    for _, pending in _BUFFERS:
        pending.clear()
    _failed_rounds.clear()
    _stop = None
    _closed = False


def _count(pending: _Pending, row_id: str) -> None:
    count = pending[row_id][0] if row_id in pending else 0
    pending[row_id] = (count + 1, datetime.now(UTC))


def record(api_key_id: str) -> None:
    """Count one use of an API key. Memory only, no connection; called on the
    auth path."""
    _count(_pending, api_key_id)


def record_org_token(token_id: str) -> None:
    """Count one use of an organization token. Memory only, no connection."""
    _count(_pending_org_tokens, token_id)


def _put_back(pending: _Pending, batch: _Pending, settled: set[str]) -> None:
    for row_id, (count, last_used) in batch.items():
        if row_id in settled:
            continue
        newer_count, newer_at = pending.get(row_id, (0, last_used))
        pending[row_id] = (newer_count + count, max(newer_at, last_used))


async def _write_row(
    session: Any, model: Any, row_id: str, count: int, last_used: datetime
) -> None:
    """One row's statement (not committed here)."""
    await session.execute(
        sa_update(model)
        .where(model.id == row_id)
        .values(
            last_used_at=case(
                (
                    or_(model.last_used_at.is_(None), model.last_used_at < last_used),
                    last_used,
                ),
                else_=model.last_used_at,
            ),
            total_requests=model.total_requests + count,
        )
    )


async def _database_answers(session: Any) -> bool:
    try:
        await session.execute(text("SELECT 1"))
        await session.rollback()
    except Exception:
        return False
    return True


async def flush() -> None:
    """Write the buffered counts, each row in a transaction of its own.

    A row whose write fails is kept for the next round and the rest are
    still written. Raises nothing except cancellation, which leaves the
    unwritten rows in the buffer.
    """
    if _closed or not any(pending for _, pending in _BUFFERS):
        return
    # (model, buffer, this round's rows, rows not to put back)
    batches: list[tuple[Any, _Pending, _Pending, set[str]]] = []
    for model, pending in _BUFFERS:
        batches.append((model, pending, dict(pending), set()))
        pending.clear()
    failed: list[tuple[str, str]] = []
    first_error: BaseException | None = None
    wrote_any = False
    outage = False
    session: Any = None
    try:
        try:
            session = create_session()
        except Exception as exc:
            first_error = exc
        for model, _, batch, settled in batches:
            if session is None or outage:
                break
            for row_id in sorted(batch):
                if _closed or outage:
                    break
                count, last_used = batch[row_id]
                try:
                    await _write_row(session, model, row_id, count, last_used)
                    # Settled before the commit is awaited: a cancel that
                    # arrives while it is in flight must not put back a row
                    # the database may already have counted.
                    settled.add(row_id)
                    try:
                        await session.commit()
                    except Exception:
                        settled.discard(row_id)
                        raise
                except Exception as exc:  # usage stats are non-critical
                    failed.append((model.__tablename__, row_id))
                    first_error = first_error or exc
                    logger.debug("Usage stats of %s %s not written", *failed[-1], exc_info=True)
                    with contextlib.suppress(Exception):
                        await session.rollback()
                    # No answer from the database: the remaining rows would
                    # each wait a full checkout timeout. End the round; all
                    # of them are kept and none is counted as failing.
                    if not await _database_answers(session):
                        outage = True
                    continue
                wrote_any = True
                _failed_rounds.pop((model.__tablename__, row_id), None)
        if first_error is not None:
            kept = sum(len(batch) - len(settled) for _, _, batch, settled in batches)
            # The rows are at fault only if the database answers: during an
            # outage every row fails and none of them is given up.
            if failed and not outage and (wrote_any or await _database_answers(session)):
                kept -= _give_up_on_repeated_failures(failed, batches)
            logger.warning(
                "API key usage stats: %d row(s) not written, kept for the next round (%r)",
                kept,
                first_error,
            )
    finally:
        # In ``finally`` because CancelledError (process shutdown) skips
        # everything above; the closing flush in ``run`` writes what is left.
        for _, pending, batch, settled in batches:
            _put_back(pending, batch, settled)
        if session is not None:
            with contextlib.suppress(Exception):
                await session.close()


def _give_up_on_repeated_failures(
    failed: list[tuple[str, str]],
    batches: list[tuple[Any, _Pending, _Pending, set[str]]],
) -> int:
    """Count this round against each failed row; the ones at the limit are
    not put back. Returns how many were given up."""
    given_up = 0
    for model, _, batch, settled in batches:
        for table, row_id in failed:
            if table != model.__tablename__:
                continue
            rounds = _failed_rounds.get((table, row_id), 0) + 1
            if rounds < _MAX_FAILED_ROUNDS:
                _failed_rounds[(table, row_id)] = rounds
                continue
            _failed_rounds.pop((table, row_id), None)
            settled.add(row_id)
            given_up += 1
            logger.error(
                "API key usage stats: %s %s failed %d rounds in a row; %d use(s) dropped",
                table,
                row_id,
                rounds,
                batch[row_id][0],
            )
    return given_up


def stop() -> None:
    """Ask :func:`run` to write what is buffered and return. Used at shutdown
    instead of a cancel, which could interrupt a write halfway."""
    if _stop is not None:
        _stop.set()


def close() -> None:
    """Nothing is written after this: a flush under way stops before its next
    row and later ones do nothing. Called once the loop has been given its
    time at shutdown, before the engine is disposed."""
    global _closed
    _closed = True


async def run() -> None:
    """Background loop, started in the app lifespan. Flushes once more when
    stopped or cancelled. No exception may end the loop: the stats would stop
    updating with nothing to signal it."""
    global _stop, _closed
    stop_event = asyncio.Event()
    _stop = stop_event
    _closed = False
    try:
        while not stop_event.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=FLUSH_INTERVAL)
            if stop_event.is_set():
                break
            try:
                await flush()
            except Exception:
                logger.exception("API key usage flush loop failed; continuing")
    finally:
        with contextlib.suppress(Exception):
            await flush()
