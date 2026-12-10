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
- If the connection drops after COMMIT is sent but before it is acknowledged,
  the batch is written again and a key may be counted twice.

Each key is written in its own transaction, in id order, so concurrent worker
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

from sqlalchemy import case, or_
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


def _put_back(pending: _Pending, batch: _Pending, written: set[str]) -> None:
    for row_id, (count, last_used) in batch.items():
        if row_id in written:
            continue
        newer_count, newer_at = pending.get(row_id, (0, last_used))
        pending[row_id] = (newer_count + count, max(newer_at, last_used))


async def flush() -> None:
    """Write the buffered counts. Rows that were not written go back into the
    buffer for the next round. Raises nothing except cancellation."""
    if not any(pending for _, pending in _BUFFERS):
        return
    batches: list[tuple[Any, _Pending, _Pending, set[str]]] = []
    for model, pending in _BUFFERS:
        batches.append((model, pending, dict(pending), set()))
        pending.clear()
    session = None
    try:
        session = create_session()
        for model, _, batch, written in batches:
            for row_id in sorted(batch):
                count, last_used = batch[row_id]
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
                await session.commit()
                written.add(row_id)
    except Exception:  # usage stats are non-critical
        logger.warning(
            "Failed to write API key usage stats; %d row(s) kept for the next round",
            sum(len(batch) - len(written) for _, _, batch, written in batches),
            exc_info=True,
        )
    finally:
        # In ``finally`` because CancelledError (process shutdown) skips the
        # ``except`` above; the closing flush in ``run`` then writes what is left.
        for _, pending, batch, written in batches:
            _put_back(pending, batch, written)
        if session is not None:
            with contextlib.suppress(Exception):
                await session.close()


def stop() -> None:
    """Ask :func:`run` to write what is buffered and return. Used at shutdown
    instead of a cancel, which could interrupt a write halfway."""
    if _stop is not None:
        _stop.set()


async def run() -> None:
    """Background loop, started in the app lifespan. Flushes once more when
    stopped or cancelled. No exception may end the loop: the stats would stop
    updating with nothing to signal it."""
    global _stop
    stop_event = asyncio.Event()
    _stop = stop_event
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
