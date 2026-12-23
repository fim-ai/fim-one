"""The run records of chat turns, and keeping them true across processes.

A chat turn that has a conversation runs in a task of its own (started by
``fim_one.web.api.chat``); the HTTP response that asked for it is one
observer of that task. This module holds what the task is known by:

- **The run record** (``chat_turn_runs``): inserted when the turn is
  admitted, before its response starts, and closed when the turn ends:
  ``completed``, ``failed``, ``cancelled`` (its user stopped it) or
  ``interrupted`` (its client went away, the server stopped, its process
  died, its user or agent was switched off, it ran past
  :data:`MAX_BACKGROUND_SECONDS`). Closing is one ``UPDATE ... WHERE status
  = 'running'``: of the task, a stop, the shutdown and the sweep, one closes
  it and the others do nothing.
- **One ``turn.ended`` per turn.** Whoever closes the record writes the
  turn's ``turn.ended`` (after checking that the log has none), with the
  status it wrote; the turn's own recorder writes nothing once someone else
  closed the record. The record, the log and the audit records say the same.
- **A turn that keeps running is alone in its conversation.** No other turn
  is admitted while one runs, and it is not admitted while any turn runs.
  Two turns tied to their clients may run side by side, as they could
  before records existed. Admission takes a lock first (PostgreSQL: an
  advisory lock per conversation, and per user for a turn that keeps
  running; SQLite: the database's write lock), so the checks and the
  insert are one step for every process. A record left ``running`` by a
  dead process does not block the conversation for longer than
  :data:`STALE_SECONDS`: the admission that hits it closes it.
- **Heartbeat.** :class:`ChatTurnSupervisor` stamps the records of this
  process's turns every :data:`HEARTBEAT_SECONDS` with the database's
  clock. The same pass stops, here, the turns whose record was closed by
  someone else, whose user was switched off or whose agent is no longer
  usable, and turns that keep running past :data:`MAX_BACKGROUND_SECONDS`.
- **Sweep**, at startup and every :data:`SWEEP_SECONDS`: a ``running``
  record whose heartbeat is older than :data:`STALE_SECONDS` was being run
  by a process that no longer exists. It is closed as ``interrupted``
  (``process_lost``), the turn's log gets its ``turn.ended`` and
  ``chat.turn_closed`` is recorded. Nothing is written to the usage
  ledger: what the dead process's meter had written stays, what it had not
  written is lost (at most the meter's checkpoint interval).
- **Shutdown** (:func:`stop_local_turns`): this process's turns are asked
  to stop and given a while; the records of those that do not stop in
  time are closed by the shutdown itself.

The mechanism is the one workflow runs use
(``fim_one.core.workflow.run_recovery``): the database's clock on both
sides of the comparison, conditional updates, and a stale threshold of
many heartbeats.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast

from fim_one.core.audit import actions
from fim_one.core.audit import writer as audit
from fim_one.core.audit.events import Actor, EventContext
from fim_one.core.conversation_events import (
    DIRECT_WRITE_WAIT_SECONDS,
    REASON_CANCELLED,
    REASON_FAILED,
    REASON_INTERRUPTED,
    TURN_ENDED,
    EventDraft,
    TurnEventRecorder,
    append_events,
    drain,
)
from fim_one.core.utils import cancel_requested, spawn_background
from fim_one.core.workflow.run_service import WORKER_ID, db_now, db_seconds_ago
from fim_one.web.exceptions import AppError

logger = logging.getLogger(__name__)

__all__ = [
    "ChatTurnSupervisor",
    "ReservedTurn",
    "TurnHandle",
    "active_turn",
    "claim_unrecorded_turn",
    "local_turn",
    "open_turn",
    "process_stopping",
    "release_reserved_turn",
    "reserve_turn",
    "stop_local_turns",
    "stop_turn",
]

# -- Statuses ----------------------------------------------------------------

STATUS_RUNNING = "running"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"
STATUS_INTERRUPTED = "interrupted"

# Why a turn was closed by the platform (``error_code`` of its record, and
# ``closed_because`` of its ``turn.ended``).
PROCESS_LOST = "process_lost"
USER_DISABLED = "user_disabled"
AGENT_UNAVAILABLE = "agent_unavailable"
TIME_LIMIT = "time_limit"
SERVER_STOPPED = "server_stopped"
# A turn whose task raised.
TURN_FAILED = "turn_failed"
_PLATFORM_REASONS = frozenset(
    {PROCESS_LOST, USER_DISABLED, AGENT_UNAVAILABLE, TIME_LIMIT, SERVER_STOPPED}
)


def _seconds(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        return default
    return value if value > 0 else default


# How often this process stamps its turns' records.
HEARTBEAT_SECONDS = _seconds("CHAT_TURN_HEARTBEAT_SECONDS", 15.0)
# A running record with no stamp for this long belongs to a dead process.
# Twelve heartbeats: a process whose event loop is busy for a while (a
# tool that blocks it) is not taken for dead.
STALE_SECONDS = max(_seconds("CHAT_TURN_STALE_SECONDS", 180.0), 4 * HEARTBEAT_SECONDS)
# How often the sweep looks for such records, after the one at startup.
SWEEP_SECONDS = 60.0
# Turns of one user that may run on with no client watching, at once.
MAX_KEEP_RUNNING_PER_USER = int(_seconds("CHAT_MAX_BACKGROUND_TURNS_PER_USER", 5))
# Longest a turn that keeps running may run, from its admission; the
# heartbeat stops it after.
MAX_BACKGROUND_SECONDS = _seconds("CHAT_BACKGROUND_TURN_MAX_SECONDS", 3600.0)
# Turns of one user asked for through a published entry (the published
# API, the MCP endpoint) and tied to their connection, at once. A caller
# that times out and sends again cannot pile up turns past this.
MAX_INVOKES_PER_USER = int(_seconds("PUBLISHED_MAX_CONCURRENT_INVOKES_PER_USER", 10))
# Turns of one user that may run at once, of every kind together (the
# portal's, those that keep running, those asked for through a published
# entry). Each running turn may consume what was left of the user's quota
# when it was admitted, so this bounds how far turns started side by side
# can take the user past their cap. 0 = no limit.
MAX_TURNS_PER_USER = int(_seconds("CHAT_MAX_CONCURRENT_TURNS_PER_USER", 12))
# Longest a published entry waits for a turn it answers in one piece (a
# synchronous invoke, an MCP tool call); the turn is stopped after.
MAX_INVOKE_SECONDS = _seconds("PUBLISHED_INVOKE_MAX_SECONDS", 600.0)
# Longest a turn tied to its client waits for that client to read its next
# frame; the heartbeat stops it after. A turn whose client reads runs as
# long as it runs.
MAX_UNREAD_SECONDS = _seconds("CHAT_TURN_UNREAD_MAX_SECONDS", 300.0)
# A turn that is not to keep running, whose response never began to read
# it, is stopped by the heartbeat after this long.
UNWATCHED_SECONDS = 30.0
# How long the shutdown waits for this process's turns to wind down. The
# server stops waiting for open streams after 5 seconds
# (``--timeout-graceful-shutdown`` in start.sh and the image's entrypoint)
# and a container is killed 10 seconds after it is asked to stop: what is
# left of the 10 goes to this wait, the rest of the shutdown and a margin.
SHUTDOWN_GRACE_SECONDS = 3.0
# How long the shutdown waits for a turn's last events before writing its
# end (5 + 3 + 1 stays under the 10 seconds).
SHUTDOWN_DRAIN_SECONDS = 1.0
# How long a turn's close waits for its user message to be written.
PENDING_WRITE_SECONDS = 10.0
# How long a stop waits for a turn of this process to wind down before it
# closes the record itself.
STOP_WAIT_SECONDS = 10.0
# How long a turn waits for one stopped before it, while that was prepared,
# to store its message.
PREPARED_WAIT_SECONDS = 60.0


# ---------------------------------------------------------------------------
# The turns of this process
# ---------------------------------------------------------------------------

_stopping = False


def process_stopping() -> bool:
    """Whether this process is shutting down: every turn's stream stops."""
    return _stopping


@dataclass(eq=False)
class TurnHandle:
    """A turn running in this process, as its record, its task and its observers know it."""

    turn_id: str
    conversation_id: str
    user_id: str
    mode: str
    keep_running: bool
    # The agent the turn runs, if any: the heartbeat checks it is still usable.
    agent_id: str | None = None
    # The turn's stream events (each with its ``cursor``), while it runs.
    events: list[dict[str, Any]] | None = None
    recorder: TurnEventRecorder | None = None
    # The task that runs the turn.
    task: asyncio.Task[Any] | None = None
    # The task began running the turn (a task cancelled before it starts
    # never runs its clean-up, so a stop before that only sets the flag).
    started: bool = False
    # Asked to stop, and with which status and reason the record is closed.
    stop_requested: bool = False
    stop_status: str = STATUS_CANCELLED
    stop_error: str | None = None
    stop_actor: Actor | None = None
    # Stopped while it was being prepared: it stores the user's message and
    # ends, without running an agent.
    record_only: bool = False
    # The turn stores the user's message, and has not begun to: a stop, or a
    # client that leaves, lets it do that first.
    message_pending: bool = False
    # Starts the task, once the response of the turn is set up.
    start: Callable[[], None] | None = None
    # The record was closed by someone else (a stop that could not wait,
    # the shutdown, the sweep, the conversation deleted): this process
    # writes nothing more of the turn.
    closed_elsewhere: bool = False
    # The task is closing the record: it is not cancelled from here on.
    finishing: bool = False
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    # How it ended, once ``finished`` is set.
    status: str = STATUS_RUNNING
    # The response that started the turn is reading its frames (it began
    # to, and has not gone away).
    watched: bool = True
    observer_started: bool = False
    # Set by that response when its client asked for the next frame.
    taken: asyncio.Event = field(default_factory=asyncio.Event)
    # Since when a frame waits for the client to read it (a turn tied to it).
    waiting_since: float | None = None
    # Asks the request whether its client went away (a turn tied to it).
    client_gone: Callable[[], Awaitable[bool]] | None = None
    created: float = field(default_factory=time.monotonic)

    def cancel_task(self) -> bool:
        """Cancel the task that runs the turn, if it is running it; whether it was."""
        if self.message_pending and not self.closed_elsewhere:
            self.record_only = True
            # It waits no longer for its client to read a frame.
            self.taken.set()
        if self.record_only:
            # Ends on its own once the message is stored; a cancel would lose it.
            return False
        if not self.started or self.finishing or self.task is None or self.task.done():
            return False
        self.task.cancel()
        return True

    def request_stop(
        self,
        status: str = STATUS_CANCELLED,
        error_code: str | None = None,
        *,
        actor: Actor | None = None,
        closed_elsewhere: bool = False,
    ) -> None:
        """Stop the turn: its task is cancelled; its record is closed with *status*.

        The first request decides the status. With *closed_elsewhere* the
        record is already closed and its end written: the turn's recorder
        takes nothing more.
        """
        if self.finished.is_set():
            return
        if not self.stop_requested:
            self.stop_requested = True
            self.stop_status = status
            self.stop_error = error_code
            self.stop_actor = actor
        if closed_elsewhere:
            self.closed_elsewhere = True
            if self.recorder is not None:
                self.recorder.close_silently()
        self.cancel_task()

    def final_status(self) -> str:
        """The status the turn's record is closed with, from how it ended.

        A turn that finished, was blocked or failed before a stop reached
        it keeps that.
        """
        outcome = self.recorder.outcome if self.recorder is not None else None
        if outcome in ("completed", "blocked"):
            return STATUS_COMPLETED
        if outcome == "failed":
            return STATUS_FAILED
        if self.stop_requested:
            return self.stop_status
        return STATUS_INTERRUPTED


_TURNS: dict[str, TurnHandle] = {}


def local_turn(turn_id: str) -> TurnHandle | None:
    """The turn *turn_id* if this process runs it."""
    return _TURNS.get(turn_id)


def local_turns_of(conversation_ids: Iterable[str]) -> list[TurnHandle]:
    wanted = set(conversation_ids)
    return [h for h in _TURNS.values() if h.conversation_id in wanted]


def stop_local_turns_of(conversation_ids: Iterable[str]) -> None:
    """Stop this process's turns of conversations that were deleted."""
    for handle in local_turns_of(conversation_ids):
        handle.request_stop(closed_elsewhere=True)


def _forget(handle: TurnHandle) -> None:
    if _TURNS.get(handle.turn_id) is handle:
        del _TURNS[handle.turn_id]


def _dialect(db: Any) -> str:
    return str(db.get_bind().dialect.name)


# ---------------------------------------------------------------------------
# Turns at once, of every kind: the pool a turn is counted in
# ---------------------------------------------------------------------------

# Turns of this process that have no record (no conversation, or the
# record could not be written), by user: they count against
# :data:`MAX_TURNS_PER_USER` too. Other processes' are not seen from here.
_UNRECORDED: dict[str, int] = {}


def unrecorded_turns(key: str) -> int:
    """This process's running turns of a user (or pool) that have no record."""
    return _UNRECORDED.get(key, 0)


def _too_many_turns(running: int, limit: int) -> AppError:
    return AppError(
        "too_many_concurrent_turns",
        status_code=429,
        detail=(
            f"{running} of your turns are already running. Wait for one to "
            "finish or stop one."
        ),
        detail_args={"limit": limit},
        headers={"Retry-After": "5"},
    )


@dataclass(frozen=True)
class _TurnPool:
    """The accounts whose turns are counted together, and how many may run at once.

    A person's turns are their own account's, at most
    :data:`MAX_TURNS_PER_USER`. Organization tokens act through accounts
    of their own and spend the quota of the member who created them: the
    tokens one member created are counted together, across organizations,
    and run at most as many turns at once as one organization's tokens may
    (``ORG_TOKEN_ORG_CONCURRENCY``), so creating tokens or organizations
    does not add turns running against the same quota.
    """

    key: str
    accounts: tuple[str, ...]
    limit: int


async def _turn_pool_on(db: Any, user_id: str) -> _TurnPool:
    """The pool of *user_id*, read on *db*."""
    from fim_one.web.org_tokens import instance_limits
    from fim_one.web.services.quota_backend import org_token_pool

    found = await org_token_pool(db, user_id)
    if found is None:
        return _TurnPool(user_id, (user_id,), MAX_TURNS_PER_USER)
    creator_id, accounts = found
    return _TurnPool(
        f"org-tokens-of:{creator_id}", tuple(accounts), instance_limits().org_concurrency
    )


async def _turn_pool(user_id: str) -> _TurnPool:
    own = _TurnPool(user_id, (user_id,), MAX_TURNS_PER_USER)
    if MAX_TURNS_PER_USER <= 0:
        return own
    try:
        from fim_one.db import create_session

        async with create_session() as db:
            return await _turn_pool_on(db, user_id)
    except Exception:
        if cancel_requested():
            raise
        logger.warning("Turn pool of user %s could not be read", user_id, exc_info=True)
        return own


def _count_running_turns_of_pool(db: Any, accounts: tuple[str, ...]) -> Any:
    """Count the running turns of *accounts*, of every kind. Records whose
    process is gone do not count: the sweep has yet to close them."""
    from sqlalchemy import func, select

    from fim_one.db.models import ChatTurnRun

    return (
        select(func.count())
        .select_from(ChatTurnRun)
        .where(
            ChatTurnRun.user_id.in_(accounts),
            ChatTurnRun.status == STATUS_RUNNING,
            func.coalesce(ChatTurnRun.heartbeat_at, ChatTurnRun.started_at)
            >= db_seconds_ago(_dialect(db), STALE_SECONDS),
        )
    )


async def _refuse_past_pool_limit(db: Any, user_id: str) -> None:
    """Inside an admission's transaction: refuse (429
    ``too_many_concurrent_turns``, after rolling back) a turn past the
    limit of its user's pool.

    On PostgreSQL the count and the insert that follows are one step for
    the pool: its advisory lock is taken here, after the admission's own
    (the user's, then the conversation's), and no lock is taken after it,
    so admissions cannot wait for each other. On SQLite the admission
    already holds the write lock.
    """
    if MAX_TURNS_PER_USER <= 0:
        return
    from sqlalchemy import func, select

    pool = await _turn_pool_on(db, user_id)
    if _dialect(db) == "postgresql":
        await db.execute(
            select(
                func.pg_advisory_xact_lock(func.hashtextextended(f"chat_turn_pool:{pool.key}", 0))
            )
        )
    running = (await db.execute(_count_running_turns_of_pool(db, pool.accounts))).scalar_one()
    running += unrecorded_turns(pool.key) + _reserved_turns(pool.key)
    if running >= pool.limit:
        await db.rollback()
        raise _too_many_turns(running, pool.limit)


async def _recorded_turns(accounts: tuple[str, ...]) -> int:
    """The running turns of *accounts* that have a record, in any process.

    ``0`` when they cannot be read: the count then rests on what this
    process knows.
    """
    try:
        from fim_one.db import create_session

        async with create_session() as db:
            return int(
                (await db.execute(_count_running_turns_of_pool(db, accounts))).scalar_one()
            )
    except Exception:
        if cancel_requested():
            raise
        logger.warning("Running turns of %s could not be counted", accounts, exc_info=True)
        return 0


# Turns of this process that passed :func:`reserve_turn` and have not yet
# been admitted or given up, by user: when each was reserved. A turn calls
# a model before its record exists (the domain of the question, Auto
# mode's routing), so its place is held from before that call. A place
# nobody took or gave back is forgotten after :data:`RESERVED_SECONDS`.
RESERVED_SECONDS = 60.0


@dataclass(eq=False)
class ReservedTurn:
    """One place held with :func:`reserve_turn`: whose pool, and since when.

    Compared by identity: a release gives up this place and no other, so a
    request whose own place was forgotten (its preparation took longer than
    :data:`RESERVED_SECONDS`) does not give up the place of another request
    of the same pool.
    """

    key: str
    at: float


_RESERVED: dict[str, list[ReservedTurn]] = {}


def _reserved_turns(key: str) -> int:
    places = _RESERVED.get(key)
    if not places:
        return 0
    horizon = time.monotonic() - RESERVED_SECONDS
    places[:] = [place for place in places if place.at > horizon]
    if not places:
        del _RESERVED[key]
    return len(places)


async def reserve_turn(user_id: str) -> ReservedTurn | None:
    """Hold a place for a turn of *user_id* that is about to be prepared.

    Called by the chat endpoints before the turn's first model call.
    Refuses with 429 ``too_many_concurrent_turns`` when the running turns
    of the user's pool (:class:`_TurnPool`; recorded ones in any process,
    unrecorded and reserved ones in this one) already number its limit.
    Returns what :func:`release_reserved_turn` gives the place up with:
    when the turn is admitted (:func:`open_turn`,
    :func:`claim_unrecorded_turn`) or refused. ``None``: nothing is held.
    """
    if MAX_TURNS_PER_USER <= 0:
        return None
    pool = await _turn_pool(user_id)
    recorded = await _recorded_turns(pool.accounts)
    # No wait between this count and the reservation: one step in this process.
    running = recorded + unrecorded_turns(pool.key) + _reserved_turns(pool.key)
    if running >= pool.limit:
        raise _too_many_turns(running, pool.limit)
    place = ReservedTurn(key=pool.key, at=time.monotonic())
    _RESERVED.setdefault(pool.key, []).append(place)
    return place


def release_reserved_turn(place: ReservedTurn | None) -> None:
    """Give up the place :func:`reserve_turn` returned (none held: nothing).

    Only that place: one that was already forgotten, or given up before,
    releases nothing.
    """
    if place is None:
        return
    places = _RESERVED.get(place.key)
    if not places:
        return
    places[:] = [held for held in places if held is not place]
    if not places:
        del _RESERVED[place.key]


async def claim_unrecorded_turn(user_id: str) -> Callable[[], None]:
    """Count a turn that has no record against the user's limit of turns at once.

    Refuses with 429 ``too_many_concurrent_turns`` past the limit of the
    user's pool, counting its recorded turns and the places held for
    turns being prepared as well. Returns what releases the claim; calling
    it twice releases once.
    """
    key = user_id
    if MAX_TURNS_PER_USER > 0:
        pool = await _turn_pool(user_id)
        key = pool.key
        recorded = await _recorded_turns(pool.accounts)
        # No wait between this check and the claim: one step in this process.
        running = recorded + unrecorded_turns(key) + _reserved_turns(key)
        if running >= pool.limit:
            raise _too_many_turns(running, pool.limit)
    _UNRECORDED[key] = _UNRECORDED.get(key, 0) + 1
    released = False

    def release() -> None:
        nonlocal released
        if released:
            return
        released = True
        left = _UNRECORDED.get(key, 0) - 1
        if left > 0:
            _UNRECORDED[key] = left
        else:
            _UNRECORDED.pop(key, None)

    return release


# ---------------------------------------------------------------------------
# Admission
# ---------------------------------------------------------------------------


async def _lock_admission(db: Any, conversation_id: str, user_id: str | None) -> None:
    """Make this transaction's admission checks and insert one step.

    PostgreSQL: transaction-level advisory locks, the user's first (taken
    only for a turn that counts against one of the user's limits: one that
    keeps running, one asked for through a published entry), then the
    conversation's; always in that order, so two
    admissions cannot wait for each other. SQLite: the database's write
    lock, taken by a statement that writes nothing.
    """
    from sqlalchemy import func, select, text

    if _dialect(db) == "postgresql":
        keys = ([f"chat_turn_user:{user_id}"] if user_id else []) + [
            f"chat_turn_conversation:{conversation_id}"
        ]
        for key in keys:
            await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0))))
    else:
        await db.execute(text("UPDATE chat_turn_runs SET status = status WHERE 1 = 0"))


async def open_turn(
    *,
    conversation_id: str,
    user_id: str,
    mode: str,
    keep_running: bool,
    turn_id: str,
    agent_id: str | None = None,
    entry: str | None = None,
    message_pending: bool = False,
) -> TurnHandle | None:
    """Insert the running record of a turn that is about to start.

    *entry* names where the turn was asked for when it is not the portal's
    chat (``api``, ``mcp``); it is stored on the record. *message_pending*:
    the turn stores the user's message once it runs
    (:attr:`TurnHandle.message_pending`).

    Refuses with 429 ``too_many_concurrent_turns`` when the user already
    runs :data:`MAX_TURNS_PER_USER` turns of any kind, with 409
    ``turn_already_running`` when the conversation's
    running turns do not allow this one, and with 429
    ``too_many_background_turns`` when a turn that keeps running would be
    one too many for the user. A turn with an *entry* that does not keep
    running (a synchronous or streamed invoke, an MCP tool call) is refused
    with 429 ``too_many_concurrent_invokes`` past
    :data:`MAX_INVOKES_PER_USER` of them. ``None`` when the record could not be
    written for another reason (the database is failing): the turn then
    runs as before records existed, tied to its connection.

    The admission runs in a task of its own: a caller cancelled half-way
    (its client went away) does not leave the transaction that holds the
    admission's lock open, and a record that was inserted all the same is
    closed again.
    """
    task = asyncio.ensure_future(
        _admit(
            conversation_id=conversation_id,
            user_id=user_id,
            mode=mode,
            keep_running=keep_running,
            turn_id=turn_id,
            agent_id=agent_id,
            entry=entry,
            message_pending=message_pending,
        )
    )
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        task.add_done_callback(_abandon_admission)
        raise


def _abandon_admission(task: asyncio.Task[TurnHandle | None]) -> None:
    """The caller of an admission went away: close the record it inserted, if any."""
    if task.cancelled() or task.exception() is not None:
        return
    handle = task.result()
    if handle is not None:
        _forget(handle)
        spawn_background(
            _close_record(handle.turn_id, STATUS_INTERRUPTED, None),
            name=f"chat-turn-abandoned-{handle.turn_id}",
        )


async def _admit(
    *,
    conversation_id: str,
    user_id: str,
    mode: str,
    keep_running: bool,
    turn_id: str,
    agent_id: str | None,
    entry: str | None = None,
    message_pending: bool = False,
) -> TurnHandle | None:
    """The body of :func:`open_turn`."""
    from sqlalchemy import func, insert, select
    from sqlalchemy.exc import IntegrityError

    from fim_one.db import create_session
    from fim_one.db.models import ChatTurnRun

    handle = TurnHandle(
        turn_id=turn_id,
        conversation_id=conversation_id,
        user_id=user_id,
        mode=mode,
        keep_running=keep_running,
        agent_id=agent_id,
        message_pending=message_pending,
    )
    # Asked for through a published entry and tied to its connection: it
    # counts against the user's limit of such turns.
    invoked = entry is not None and not keep_running
    try:
        for attempt in range(2):
            async with create_session() as db:
                await _lock_admission(
                    db, conversation_id, user_id if keep_running or invoked else None
                )
                # -- Turns at once, of every kind (the user's pool) ---------
                await _refuse_past_pool_limit(db, user_id)
                # -----------------------------------------------------------
                if invoked:
                    # Records whose process is gone do not count: the sweep
                    # has yet to close them.
                    running = (
                        await db.execute(
                            select(func.count())
                            .select_from(ChatTurnRun)
                            .where(
                                ChatTurnRun.user_id == user_id,
                                ChatTurnRun.status == STATUS_RUNNING,
                                ChatTurnRun.keep_running.is_(False),
                                ChatTurnRun.entry.is_not(None),
                                func.coalesce(ChatTurnRun.heartbeat_at, ChatTurnRun.started_at)
                                >= db_seconds_ago(_dialect(db), STALE_SECONDS),
                            )
                        )
                    ).scalar_one()
                    if running >= MAX_INVOKES_PER_USER:
                        await db.rollback()
                        raise AppError(
                            "too_many_concurrent_invokes",
                            status_code=429,
                            detail=(
                                f"{running} of your calls are already running. Wait for "
                                "one to finish, or submit the call with /invoke/async."
                            ),
                            detail_args={"limit": MAX_INVOKES_PER_USER},
                            headers={"Retry-After": "5"},
                        )
                if keep_running:
                    running = (
                        await db.execute(
                            select(func.count())
                            .select_from(ChatTurnRun)
                            .where(
                                ChatTurnRun.user_id == user_id,
                                ChatTurnRun.status == STATUS_RUNNING,
                                ChatTurnRun.keep_running.is_(True),
                            )
                        )
                    ).scalar_one()
                    if running >= MAX_KEEP_RUNNING_PER_USER:
                        await db.rollback()
                        raise AppError(
                            "too_many_background_turns",
                            status_code=429,
                            detail=(
                                f"{running} of your turns are already running in the "
                                "background. Wait for one to finish or stop one."
                            ),
                            detail_args={"limit": MAX_KEEP_RUNNING_PER_USER},
                        )
                # A turn that keeps running is alone in its conversation; two
                # turns tied to their clients may run side by side, as before.
                blocking = [
                    ChatTurnRun.conversation_id == conversation_id,
                    ChatTurnRun.status == STATUS_RUNNING,
                ]
                if not keep_running:
                    blocking.append(ChatTurnRun.keep_running.is_(True))
                blocked = (
                    await db.execute(select(ChatTurnRun.turn_id).where(*blocking).limit(1))
                ).scalar_one_or_none() is not None
                if not blocked:
                    try:
                        await db.execute(
                            insert(ChatTurnRun).values(
                                id=turn_id,
                                turn_id=turn_id,
                                conversation_id=conversation_id,
                                user_id=user_id,
                                mode=mode,
                                keep_running=keep_running,
                                entry=entry,
                                status=STATUS_RUNNING,
                                worker_id=WORKER_ID,
                                started_at=datetime.now(UTC),
                                heartbeat_at=db_now(_dialect(db)),
                            )
                        )
                        await db.commit()
                        # Registered once committed, with no wait in between:
                        # a heartbeat that ran before the commit would not
                        # find the record and take the turn for closed.
                        _TURNS[turn_id] = handle
                        return handle
                    except IntegrityError:
                        # Another turn that keeps running got in first (a
                        # database the lock does not cover).
                        await db.rollback()
                else:
                    await db.rollback()
            # The conversation has a running turn. If its process is gone,
            # its record is closed and the admission tries once more.
            if attempt == 0 and await _close_stale_turns_of(conversation_id):
                continue
            break
    except AppError:
        raise
    except Exception:
        _forget(handle)
        if cancel_requested():
            raise
        logger.warning(
            "Could not record the turn of conversation %s; it runs without a record",
            conversation_id,
            exc_info=True,
        )
        return None
    raise AppError(
        "turn_already_running",
        status_code=409,
        detail="A turn is already running in this conversation. Wait for it or stop it.",
    )


# ---------------------------------------------------------------------------
# Closing
# ---------------------------------------------------------------------------


def _ended_payload(status: str, outcome: str | None, error_code: str | None) -> dict[str, Any]:
    """The ``turn.ended`` payload of a turn closed with *status*."""
    if status == STATUS_COMPLETED:
        reason = outcome if outcome in ("completed", "blocked") else "completed"
    elif status == STATUS_FAILED:
        reason = REASON_FAILED
    elif status == STATUS_CANCELLED:
        reason = REASON_CANCELLED
    else:
        reason = REASON_INTERRUPTED
    payload: dict[str, Any] = {"reason": reason}
    if error_code in _PLATFORM_REASONS:
        payload["closed_because"] = error_code
    return payload


async def close_turn(handle: TurnHandle) -> str:
    """Close *handle*'s record with how the turn ended; return that status.

    When this call closes the record it also writes the turn's
    ``turn.ended`` and the audit record of a stop or of the platform
    closing the turn. A record someone else closed first keeps what they
    wrote, and so does the log. Never raises.
    """
    status = handle.final_status()
    error_code: str | None = None
    if status == STATUS_FAILED:
        error_code = TURN_FAILED
    elif handle.stop_requested and status == handle.stop_status:
        error_code = handle.stop_error
    won = False
    try:
        if not handle.closed_elsewhere:
            won = await _close_record(handle.turn_id, status, error_code)
    except Exception:
        logger.warning("Could not close the record of turn %s", handle.turn_id, exc_info=True)
    try:
        # The user message a cancelled turn was writing: logged before the
        # end. Waited for at most PENDING_WRITE_SECONDS; the write goes on
        # by itself if this wait is cut short.
        pending = getattr(handle.events, "pending_write", None)
        if isinstance(pending, asyncio.Future) and not pending.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({pending}, timeout=PENDING_WRITE_SECONDS)
        recorder = handle.recorder
        if recorder is not None:
            if won:
                outcome = recorder.outcome
                await recorder.flush(timeout=5.0)
                if await _has_ended(handle.conversation_id, handle.turn_id):
                    recorder.close_silently()
                else:
                    ended = _ended_payload(status, outcome, error_code)
                    reason = ended.pop("reason")
                    recorder.end_as(reason, ended)
                await recorder.flush(timeout=5.0)
            else:
                recorder.close_silently()
        if won:
            await _record_closing(
                handle.conversation_id,
                status,
                error_code,
                handle.stop_actor,
                keep_running=handle.keep_running,
            )
    except Exception:
        logger.warning("Could not end turn %s in its log", handle.turn_id, exc_info=True)
    finally:
        handle.status = status
        handle.events = None
        _forget(handle)
        handle.finished.set()
    return status


async def _record_closing(
    conversation_id: str,
    status: str,
    error_code: str | None,
    actor: Actor | None,
    *,
    keep_running: bool,
) -> None:
    """The audit record of a turn that was stopped or that the platform closed."""
    if status == STATUS_CANCELLED and actor is not None:
        await audit.record(
            actions.CHAT_TURN_CANCELLED,
            actor=actor,
            target_type="conversation",
            target_id=conversation_id,
            detail="kept running" if keep_running else None,
            context=EventContext(conversation_id=conversation_id),
        )
    elif error_code in _PLATFORM_REASONS:
        await audit.record(
            actions.CHAT_TURN_CLOSED,
            actor=audit.system_actor("chat turns"),
            target_type="conversation",
            target_id=conversation_id,
            outcome="failed",
            detail=error_code,
            context=EventContext(conversation_id=conversation_id),
        )


async def _close_record(
    turn_id: str,
    status: str,
    error_code: str | None,
    *,
    stale_seconds: float | None = None,
) -> bool:
    """``running`` → *status* on the record of *turn_id*; whether this call did it.

    With *stale_seconds*, only a record whose heartbeat is older than that,
    by the database's clock, is closed.
    """
    from sqlalchemy import CursorResult, func, update

    from fim_one.db import create_session
    from fim_one.db.models import ChatTurnRun

    async with create_session() as db:
        conditions = [ChatTurnRun.turn_id == turn_id, ChatTurnRun.status == STATUS_RUNNING]
        if stale_seconds is not None:
            conditions.append(
                func.coalesce(ChatTurnRun.heartbeat_at, ChatTurnRun.started_at)
                < db_seconds_ago(_dialect(db), stale_seconds)
            )
        result = await db.execute(
            update(ChatTurnRun)
            .where(*conditions)
            .values(status=status, ended_at=datetime.now(UTC), error_code=error_code)
            .execution_options(synchronize_session=False)
        )
        await db.commit()
    return (cast(CursorResult[Any], result).rowcount or 0) == 1


async def _has_ended(conversation_id: str, turn_id: str) -> bool:
    """Whether the log already has the turn's ``turn.ended``."""
    from sqlalchemy import select

    from fim_one.db import create_session
    from fim_one.db.models import ConversationEvent

    async with create_session() as db:
        found = (
            await db.execute(
                select(ConversationEvent.id)
                .where(
                    ConversationEvent.conversation_id == conversation_id,
                    ConversationEvent.turn_id == turn_id,
                    ConversationEvent.type == TURN_ENDED,
                )
                .limit(1)
            )
        ).scalar_one_or_none()
    return found is not None


async def _end_in_log(conversation_id: str, turn_id: str, payload: Mapping[str, Any]) -> None:
    """Give the turn its ``turn.ended`` from outside its task, unless the log has one."""
    try:
        if not await _has_ended(conversation_id, turn_id):
            await append_events(
                conversation_id, [EventDraft(TURN_ENDED, dict(payload))], turn_id=turn_id
            )
    except LookupError:
        pass  # the conversation is gone
    except Exception:
        if cancel_requested():
            raise
        logger.warning("Could not end turn %s in its log", turn_id, exc_info=True)


async def _close_from_outside(
    turn_id: str,
    conversation_id: str,
    status: str,
    error_code: str | None,
    *,
    actor: Actor | None = None,
    keep_running: bool = False,
    stale_seconds: float | None = None,
) -> bool:
    """Close a turn's record without its task: record, log, audit. Whether this call did."""
    if not await _close_record(turn_id, status, error_code, stale_seconds=stale_seconds):
        return False
    handle = _TURNS.get(turn_id)
    if handle is not None:
        # Its task, when it gets there, writes nothing more; what it has
        # recorded so far is written before the end, so the end stays last.
        handle.closed_elsewhere = True
        if handle.recorder is not None:
            handle.recorder.close_silently()
        try:
            # Short while the server is stopping: its shutdown has a budget.
            await drain(
                conversation_id,
                timeout=SHUTDOWN_DRAIN_SECONDS if _stopping else DIRECT_WRITE_WAIT_SECONDS,
            )
        except Exception:
            if cancel_requested():
                raise
            logger.warning("Could not write turn %s's events before its end", turn_id)
    await _end_in_log(conversation_id, turn_id, _ended_payload(status, None, error_code))
    await _record_closing(conversation_id, status, error_code, actor, keep_running=keep_running)
    return True


async def _close_dead_turn(turn_id: str, conversation_id: str) -> bool:
    """Close a turn whose process is gone, if it still is."""
    if turn_id in _TURNS:
        return False
    closed = await _close_from_outside(
        turn_id, conversation_id, STATUS_INTERRUPTED, PROCESS_LOST, stale_seconds=STALE_SECONDS
    )
    if closed:
        logger.info(
            "Closed turn %s of conversation %s: its process is gone", turn_id, conversation_id
        )
    return closed


async def _close_stale_turns_of(conversation_id: str) -> bool:
    """Close the conversation's running turns whose process is gone; whether any was."""
    from sqlalchemy import func, select

    from fim_one.db import create_session
    from fim_one.db.models import ChatTurnRun

    async with create_session() as db:
        turn_ids = (
            (
                await db.execute(
                    select(ChatTurnRun.turn_id).where(
                        ChatTurnRun.conversation_id == conversation_id,
                        ChatTurnRun.status == STATUS_RUNNING,
                        func.coalesce(ChatTurnRun.heartbeat_at, ChatTurnRun.started_at)
                        < db_seconds_ago(_dialect(db), STALE_SECONDS),
                    )
                )
            )
            .scalars()
            .all()
        )
    closed = False
    for turn_id in turn_ids:
        closed = await _close_dead_turn(turn_id, conversation_id) or closed
    return closed


# ---------------------------------------------------------------------------
# What the endpoints ask
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TurnRecord:
    turn_id: str
    conversation_id: str
    mode: str
    keep_running: bool
    status: str
    error_code: str | None
    started_at: datetime | None
    ended_at: datetime | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "turn_id": self.turn_id,
            "mode": self.mode,
            "keep_running": self.keep_running,
            "status": self.status,
            "error_code": self.error_code,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "ended_at": self.ended_at.isoformat() if self.ended_at else None,
        }


def _record_of(row: Any) -> TurnRecord:
    return TurnRecord(
        turn_id=row.turn_id,
        conversation_id=row.conversation_id,
        mode=row.mode,
        keep_running=bool(row.keep_running),
        status=row.status,
        error_code=row.error_code,
        started_at=row.started_at,
        ended_at=row.ended_at,
    )


async def running_turns(conversation_id: str, user_id: str) -> list[TurnRecord]:
    """The running turns of the user's conversation, the latest started first."""
    from sqlalchemy import select

    from fim_one.db import create_session
    from fim_one.db.models import ChatTurnRun

    async with create_session() as db:
        rows = (
            (
                await db.execute(
                    select(ChatTurnRun)
                    .where(
                        ChatTurnRun.conversation_id == conversation_id,
                        ChatTurnRun.user_id == user_id,
                        ChatTurnRun.status == STATUS_RUNNING,
                    )
                    .order_by(ChatTurnRun.started_at.desc(), ChatTurnRun.id.desc())
                )
            )
            .scalars()
            .all()
        )
    return [_record_of(row) for row in rows]


async def active_turn(conversation_id: str, user_id: str) -> TurnRecord | None:
    """The latest started running turn of the user's conversation, or ``None``.

    Two turns tied to their clients can run in one conversation at once;
    the latest is the one a client coming back follows.
    """
    turns = await running_turns(conversation_id, user_id)
    return turns[0] if turns else None


async def turn_record(turn_id: str, conversation_id: str, user_id: str) -> TurnRecord | None:
    """The record of the user's turn *turn_id* in *conversation_id*, or ``None``."""
    from sqlalchemy import select

    from fim_one.db import create_session
    from fim_one.db.models import ChatTurnRun

    async with create_session() as db:
        row = (
            await db.execute(
                select(ChatTurnRun).where(
                    ChatTurnRun.turn_id == turn_id,
                    ChatTurnRun.conversation_id == conversation_id,
                    ChatTurnRun.user_id == user_id,
                )
            )
        ).scalar_one_or_none()
    return _record_of(row) if row is not None else None


@dataclass(eq=False)
class PreparingTurn:
    """A turn this process prepares: admitted, and without a record yet.

    Its domain or its route may be asked of a model first, which takes
    seconds. ``stopped_by``: who asked to stop it meanwhile.
    """

    conversation_id: str
    user_id: str
    stopped_by: Actor | None = None
    # Set once it is prepared or refused; ``handle`` is its turn, if it has one.
    prepared: asyncio.Event = field(default_factory=asyncio.Event)
    handle: TurnHandle | None = None


_PREPARING: list[PreparingTurn] = []


def begin_preparing(conversation_id: str, user_id: str) -> PreparingTurn:
    """Name a turn that is about to be prepared, so that a stop finds it."""
    turn = PreparingTurn(conversation_id=conversation_id, user_id=user_id)
    _PREPARING.append(turn)
    return turn


def end_preparing(turn: PreparingTurn) -> None:
    """The turn has its record now, or was refused."""
    if turn in _PREPARING:
        _PREPARING.remove(turn)
    turn.prepared.set()


async def wait_for_stopped_before(turn: PreparingTurn) -> None:
    """Wait until the turns stopped while they were prepared have stored their messages.

    The user stopped one and sent the next message: the messages are kept in
    the order they were sent. Waits at most :data:`PREPARED_WAIT_SECONDS`.
    """
    before = [
        other
        for other in _PREPARING[: _PREPARING.index(turn)]
        if other.conversation_id == turn.conversation_id
        and other.user_id == turn.user_id
        and other.stopped_by is not None
    ]

    async def stored(other: PreparingTurn) -> None:
        await other.prepared.wait()
        if other.handle is not None:
            await other.handle.finished.wait()

    if not before:
        return
    try:
        async with asyncio.timeout(PREPARED_WAIT_SECONDS):
            for other in before:
                await stored(other)
    except TimeoutError:
        logger.warning("A stopped turn of %s is still being prepared", turn.conversation_id)
        # Waited for once: the turns after this one do not wait for it again.
        for other in before:
            if other in _PREPARING:
                _PREPARING.remove(other)


async def stop_turn(
    conversation_id: str, user_id: str, actor: Actor, turn_id: str | None = None
) -> list[str]:
    """Stop the user's running turn *turn_id*, or all their running turns of the
    conversation; return the ids of those this call stopped.

    A turn this process runs is cancelled and given
    :data:`STOP_WAIT_SECONDS` to wind down, and its task closes the record
    as ``cancelled``; one that does not finish in time, or that another
    process runs, has its record closed here (that process stops it at its
    next heartbeat). Whoever closes a record writes the turn's
    ``turn.ended`` and ``chat.turn_cancelled``. A turn that finished before
    the stop reached it is not counted. 404 ``no_active_execution`` when
    nothing was stopped.

    Without *turn_id*, turns this process is still preparing are stopped
    too: each ends as ``cancelled`` as soon as it has a record. They have no
    id to return yet.
    """
    preparing = [
        turn
        for turn in _PREPARING
        if turn_id is None and turn.conversation_id == conversation_id and turn.user_id == user_id
    ]
    for turn in preparing:
        turn.stopped_by = turn.stopped_by or actor
    records = await running_turns(conversation_id, user_id)
    if turn_id is not None:
        records = [r for r in records if r.turn_id == turn_id]
    stopped: list[str] = []
    for record in records:
        handle = _TURNS.get(record.turn_id)
        if handle is not None and handle.task is None and handle.message_pending:
            # Admitted and not started: it stores the message and ends. Without
            # ``start`` its response is being set up, and starts it.
            handle.request_stop(STATUS_CANCELLED, actor=actor)
            if handle.start is not None:
                handle.start()
        elif handle is not None and handle.task is None:
            # Admitted, and its response never began to be read: it has not
            # started and has logged nothing. Its record is closed here,
            # with no end in a log that has no start.
            handle.request_stop(STATUS_CANCELLED, actor=actor)
            handle.closed_elsewhere = True
            if await _close_record(record.turn_id, STATUS_CANCELLED, None):
                await _record_closing(
                    conversation_id, STATUS_CANCELLED, None, actor,
                    keep_running=record.keep_running,
                )
                stopped.append(record.turn_id)
            _forget(handle)
            handle.status = STATUS_CANCELLED
            handle.finished.set()
            continue
        if handle is not None:
            handle.request_stop(STATUS_CANCELLED, actor=actor)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(handle.finished.wait()), STOP_WAIT_SECONDS)
            if handle.finished.is_set():
                if handle.status == STATUS_CANCELLED:
                    stopped.append(record.turn_id)
                continue
        if await _close_from_outside(
            record.turn_id,
            conversation_id,
            STATUS_CANCELLED,
            None,
            actor=actor,
            keep_running=record.keep_running,
        ):
            stopped.append(record.turn_id)
    if not stopped and not preparing:
        raise AppError("no_active_execution", status_code=404)
    return stopped


# ---------------------------------------------------------------------------
# Heartbeat and sweep
# ---------------------------------------------------------------------------


@dataclass
class SweepReport:
    closed: list[str] = field(default_factory=list)


async def _no_longer_allowed(handles: list[TurnHandle]) -> dict[str, str]:
    """The turns whose user was switched off or whose agent is no longer usable.

    The agent is judged as when the turn was admitted
    (``fim_one.core.assembly.visibility.authorize_use``): one the user owns
    or is subscribed to, published and switched on. A check that fails is
    logged and the turn left alone until the next heartbeat; it does not
    keep the others from being checked.
    """
    from sqlalchemy import select

    from fim_one.core.assembly.principal import CallContext, provisional_principal
    from fim_one.core.assembly.visibility import ResourceKind, authorize_use
    from fim_one.db import create_session
    from fim_one.db.models import User

    found: dict[str, str] = {}
    if not handles:
        return found
    try:
        async with create_session() as db:
            rows = (
                await db.execute(
                    select(User.id, User.is_active).where(
                        User.id.in_({h.user_id for h in handles})
                    )
                )
            ).all()
        active: dict[str, bool] = {str(row[0]): bool(row[1]) for row in rows}
    except Exception:
        if cancel_requested():
            raise
        logger.warning("Could not check the users of this process's turns", exc_info=True)
        return found
    for handle in handles:
        if not active.get(handle.user_id, False):
            found[handle.turn_id] = USER_DISABLED
            continue
        if not handle.agent_id:
            continue
        try:
            async with create_session() as db:
                decision = await authorize_use(
                    db,
                    CallContext(
                        principal=provisional_principal(handle.user_id),
                        binding=None,
                        entry="chat",
                    ),
                    ResourceKind.AGENT,
                    [handle.agent_id],
                )
        except Exception:
            if cancel_requested():
                raise
            logger.warning(
                "Could not check the agent of turn %s", handle.turn_id, exc_info=True
            )
            continue
        if not decision.usable:
            found[handle.turn_id] = AGENT_UNAVAILABLE
    return found


class ChatTurnSupervisor:
    """Heartbeat and sweep of one server process. See the module docstring."""

    def __init__(
        self,
        *,
        heartbeat_seconds: float = HEARTBEAT_SECONDS,
        sweep_seconds: float = SWEEP_SECONDS,
    ) -> None:
        self.heartbeat_seconds = heartbeat_seconds
        self.sweep_seconds = sweep_seconds
        self._stopping = asyncio.Event()

    async def beat(self) -> list[str]:
        """Stamp this process's turns and stop those that must stop. Returns their ids."""
        from sqlalchemy import select, update

        from fim_one.db import create_session
        from fim_one.db.models import ChatTurnRun

        handles = [h for h in list(_TURNS.values()) if not h.finished.is_set()]
        if not handles:
            return []
        stopped: list[str] = []
        # Stamped first: nothing checked after this can keep a live turn
        # from looking alive to the other processes.
        ids = [h.turn_id for h in handles]
        async with create_session() as db:
            await db.execute(
                update(ChatTurnRun)
                .where(ChatTurnRun.turn_id.in_(ids), ChatTurnRun.status == STATUS_RUNNING)
                .values(heartbeat_at=db_now(_dialect(db)))
                .execution_options(synchronize_session=False)
            )
            await db.commit()
            still_running = set(
                (
                    await db.execute(
                        select(ChatTurnRun.turn_id).where(
                            ChatTurnRun.turn_id.in_(ids),
                            ChatTurnRun.status == STATUS_RUNNING,
                        )
                    )
                )
                .scalars()
                .all()
            )
        for handle in handles:
            # A task that is closing its record has closed it itself.
            if handle.finishing:
                continue
            if handle.turn_id not in still_running and not handle.finished.is_set():
                logger.info(
                    "Turn %s was closed from elsewhere; stopping it here", handle.turn_id
                )
                handle.request_stop(closed_elsewhere=True)
                stopped.append(handle.turn_id)
        now = time.monotonic()
        for handle in handles:
            if handle.stop_requested or handle.finished.is_set():
                continue
            # A response that never began to read its turn (the client went
            # away before the stream started) cannot cancel it on the way
            # out; a turn that is not to keep running is stopped here.
            if (
                not handle.keep_running
                and not handle.observer_started
                and now - handle.created > UNWATCHED_SECONDS
            ):
                logger.info("Turn %s was never read by its client; closing it", handle.turn_id)
                if handle.task is None:
                    # It never started (and logged nothing): nothing else
                    # will close its record.
                    handle.closed_elsewhere = True
                    try:
                        await _close_record(handle.turn_id, STATUS_INTERRUPTED, None)
                    except Exception:
                        if cancel_requested():
                            raise
                        logger.warning("Could not close turn %s", handle.turn_id, exc_info=True)
                    _forget(handle)
                    handle.status = STATUS_INTERRUPTED
                    handle.finished.set()
                    continue
                handle.cancel_task()
            # A turn that keeps running stops at its time limit; one tied to
            # its client when that client stopped reading (it stays
            # connected and takes no frame).
            waiting = handle.waiting_since
            if (handle.keep_running and now - handle.created > MAX_BACKGROUND_SECONDS) or (
                not handle.keep_running
                and waiting is not None
                and now - waiting > MAX_UNREAD_SECONDS
            ):
                logger.info("Turn %s ran past its time limit; stopping it", handle.turn_id)
                handle.request_stop(STATUS_INTERRUPTED, TIME_LIMIT)
                stopped.append(handle.turn_id)
        checked = [h for h in handles if not h.stop_requested and not h.finished.is_set()]
        for turn_id, reason in (await _no_longer_allowed(checked)).items():
            barred = _TURNS.get(turn_id)
            if barred is not None and not barred.stop_requested:
                logger.info("Turn %s may no longer run (%s); stopping it", turn_id, reason)
                barred.request_stop(STATUS_INTERRUPTED, reason)
                stopped.append(turn_id)
        return stopped

    async def sweep(self) -> SweepReport:
        """Close the running turns whose process is gone."""
        from sqlalchemy import func, select

        from fim_one.db import create_session
        from fim_one.db.models import ChatTurnRun

        report = SweepReport()
        async with create_session() as db:
            candidates = (
                await db.execute(
                    select(ChatTurnRun.turn_id, ChatTurnRun.conversation_id)
                    .where(
                        ChatTurnRun.status == STATUS_RUNNING,
                        func.coalesce(ChatTurnRun.heartbeat_at, ChatTurnRun.started_at)
                        < db_seconds_ago(_dialect(db), STALE_SECONDS),
                    )
                    .limit(500)
                )
            ).all()
        for turn_id, conversation_id in candidates:
            try:
                if await _close_dead_turn(turn_id, conversation_id):
                    report.closed.append(turn_id)
            except Exception:
                if cancel_requested():
                    raise
                logger.exception("Could not close dead turn %s", turn_id)
        return report

    def stop(self) -> None:
        """Ask :meth:`run_loop` to end after the pass it is in."""
        self._stopping.set()

    async def run_loop(self) -> None:
        """Sweep once, then heartbeat and sweep until stopped."""
        stopping = asyncio.ensure_future(self._stopping.wait())
        last_sweep = float("-inf")
        try:
            while True:
                try:
                    if time.monotonic() - last_sweep >= self.sweep_seconds:
                        last_sweep = time.monotonic()
                        await self.sweep()
                    await asyncio.wait({stopping}, timeout=self.heartbeat_seconds)
                    if stopping.done():
                        break
                    await self.beat()
                    if cancel_requested():
                        break
                except asyncio.CancelledError:
                    break
                except Exception:
                    if cancel_requested():
                        break
                    logger.exception("Chat turn supervisor pass failed")
        finally:
            stopping.cancel()


async def stop_local_turns(timeout: float = SHUTDOWN_GRACE_SECONDS) -> None:
    """The server is stopping: stop this process's turns, and close what does not stop.

    Every turn is asked to stop (its stream's disconnect check says yes
    from now on, and its task is cancelled) and given *timeout* seconds;
    each closes its record as ``interrupted`` (``server_stopped``) and
    writes its ``turn.ended``. The record of a turn that has not finished
    by then is closed here, with its end, instead of being left for the
    next process's sweep.
    """
    global _stopping
    _stopping = True
    try:
        handles = [h for h in list(_TURNS.values()) if not h.finished.is_set()]
        for handle in handles:
            handle.request_stop(STATUS_INTERRUPTED, SERVER_STOPPED)
        tasks = {h.task for h in handles if h.task is not None and not h.task.done()}
        if tasks:
            await asyncio.wait(tasks, timeout=timeout)
        for handle in handles:
            if handle.finished.is_set():
                continue
            logger.warning("Turn %s did not stop with the server; closing it", handle.turn_id)
            try:
                await _close_from_outside(
                    handle.turn_id,
                    handle.conversation_id,
                    STATUS_INTERRUPTED,
                    SERVER_STOPPED,
                    keep_running=handle.keep_running,
                )
            except Exception:
                logger.warning("Could not close turn %s", handle.turn_id, exc_info=True)
    finally:
        _stopping = False
