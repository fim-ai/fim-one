"""The run records of chat turns, and keeping them true across processes.

A chat turn that has a conversation runs in a task of its own (started by
``fim_one.web.api.chat``); the HTTP response that asked for it is one
observer of that task. This module holds what the task is known by:

- **The run record** (``chat_turn_runs``): inserted when the turn is
  admitted, before its response starts, and closed by the task when the
  turn ends: ``completed``, ``failed``, ``cancelled`` (its user stopped
  it) or ``interrupted`` (its client went away, the server stopped, or its
  process died). Closing is one ``UPDATE ... WHERE status = 'running'``, so
  of the task, a stop from another process and the sweep, one closes it
  and the others do nothing.
- **A turn that keeps running is alone in its conversation.** No other
  turn is admitted while one runs, and it is not admitted while any turn
  runs. Two turns tied to their clients may run side by side, as they
  could before records existed. Between two turns that keep running a
  partial unique index decides, from any process; against a turn tied to
  its client it is a check made at admission (two admissions at the same
  instant can both pass it). A record left ``running`` by a dead process
  does not block the conversation for longer than :data:`STALE_SECONDS`:
  the admission that hits it closes it when its heartbeat is that old.
- **Heartbeat.** :class:`ChatTurnSupervisor` stamps the records of this
  process's turns every :data:`HEARTBEAT_SECONDS` with the database's
  clock. The same pass finds this process's turns whose record was closed
  by someone else (a stop that reached another process, the conversation
  deleted) and stops them here.
- **Sweep**, at startup and every :data:`SWEEP_SECONDS`: a ``running``
  record whose heartbeat is older than :data:`STALE_SECONDS` was being run
  by a process that no longer exists. It is closed as ``interrupted``
  (``process_lost``), the turn's log gets the ``turn.ended`` its task never
  wrote, and ``chat.turn_closed`` is recorded. Nothing is written to the
  usage ledger: what the dead process's meter had written stays, what it
  had not written is lost (at most the meter's checkpoint interval).

The mechanism is the one workflow runs use
(``fim_one.core.workflow.run_recovery``): the database's clock on both
sides of the comparison, conditional updates, and a stale threshold of
many heartbeats.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast

from fim_one.core.audit import actions
from fim_one.core.audit import writer as audit
from fim_one.core.audit.events import Actor, EventContext
from fim_one.core.conversation_events import (
    REASON_INTERRUPTED,
    TURN_ENDED,
    EventDraft,
    TurnEventRecorder,
    append_events,
)
from fim_one.core.utils import cancel_requested
from fim_one.core.workflow.run_service import WORKER_ID, db_now, db_seconds_ago
from fim_one.web.exceptions import AppError

logger = logging.getLogger(__name__)

__all__ = [
    "ChatTurnSupervisor",
    "TurnHandle",
    "active_turn",
    "local_turn",
    "open_turn",
    "stop_local_turns",
    "stop_turn",
]

# -- Statuses ----------------------------------------------------------------

STATUS_RUNNING = "running"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"
STATUS_INTERRUPTED = "interrupted"

# A turn whose process stopped (no heartbeat for STALE_SECONDS).
PROCESS_LOST = "process_lost"
# A turn whose task raised.
TURN_FAILED = "turn_failed"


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
# A turn that is not to keep running, whose response never began to read
# it, is stopped by the heartbeat after this long.
UNWATCHED_SECONDS = 30.0
# How long the shutdown waits for this process's turns to wind down.
SHUTDOWN_GRACE_SECONDS = 10.0


# ---------------------------------------------------------------------------
# The turns of this process
# ---------------------------------------------------------------------------


@dataclass(eq=False)
class TurnHandle:
    """A turn running in this process, as its record, its task and its observers know it."""

    turn_id: str
    conversation_id: str
    user_id: str
    mode: str
    keep_running: bool
    # The turn's stream events (each with its ``cursor``), once it has started.
    events: list[dict[str, Any]] | None = None
    recorder: TurnEventRecorder | None = None
    # The task that runs the turn.
    task: asyncio.Task[Any] | None = None
    # The task began running the turn (a task cancelled before it starts
    # never runs its clean-up, so a stop before that only sets the flag).
    started: bool = False
    stop_requested: bool = False
    # The record was closed by someone else (a stop that reached another
    # process, the conversation deleted).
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
    created: float = field(default_factory=time.monotonic)

    def cancel_task(self) -> bool:
        """Cancel the task that runs the turn, if it is running it; whether it was."""
        if not self.started or self.finishing or self.task is None or self.task.done():
            return False
        self.task.cancel()
        return True

    def request_stop(self, *, closed_elsewhere: bool = False) -> None:
        """Stop the turn: its task is cancelled; it ends as cancelled."""
        if self.finished.is_set():
            return
        self.stop_requested = True
        self.closed_elsewhere = self.closed_elsewhere or closed_elsewhere
        if self.recorder is not None:
            self.recorder.cancelled()
        self.cancel_task()

    def final_status(self) -> str:
        """The status the turn's record is closed with, from how it ended."""
        if self.stop_requested:
            return STATUS_CANCELLED
        outcome = self.recorder.outcome if self.recorder is not None else None
        if outcome in ("completed", "blocked"):
            return STATUS_COMPLETED
        if outcome == "failed":
            return STATUS_FAILED
        return STATUS_INTERRUPTED


_TURNS: dict[str, TurnHandle] = {}


def local_turn(turn_id: str) -> TurnHandle | None:
    """The turn *turn_id* if this process runs it."""
    return _TURNS.get(turn_id)


def local_turns_of(conversation_ids: Iterable[str]) -> list[TurnHandle]:
    wanted = set(conversation_ids)
    return [h for h in _TURNS.values() if h.conversation_id in wanted]


def stop_local_turns_of(conversation_ids: Iterable[str]) -> None:
    """Stop this process's turns of conversations that are being deleted."""
    for handle in local_turns_of(conversation_ids):
        handle.request_stop(closed_elsewhere=True)


def _forget(handle: TurnHandle) -> None:
    if _TURNS.get(handle.turn_id) is handle:
        del _TURNS[handle.turn_id]


def _dialect(db: Any) -> str:
    return str(db.get_bind().dialect.name)


# ---------------------------------------------------------------------------
# Admission and closing
# ---------------------------------------------------------------------------


async def open_turn(
    *, conversation_id: str, user_id: str, mode: str, keep_running: bool, turn_id: str
) -> TurnHandle | None:
    """Insert the running record of a turn that is about to start.

    Refuses with 409 ``turn_already_running`` when the conversation has a
    running turn, and with 429 ``too_many_background_turns`` when a turn
    that keeps running would be one too many for the user. ``None`` when
    the record could not be written for another reason (the database is
    failing): the turn then runs as before records existed, tied to its
    connection.
    """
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
    )
    try:
        for attempt in range(2):
            async with create_session() as db:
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
                                status=STATUS_RUNNING,
                                worker_id=WORKER_ID,
                                started_at=datetime.now(UTC),
                                heartbeat_at=db_now(_dialect(db)),
                            )
                        )
                        # Registered before the commit: the heartbeat must
                        # know the record from the moment another process
                        # can see it.
                        _TURNS[turn_id] = handle
                        await db.commit()
                        return handle
                    except IntegrityError:
                        # Another turn that keeps running got in first.
                        _forget(handle)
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


async def close_turn(handle: TurnHandle, *, error_code: str | None = None) -> str:
    """Close *handle*'s record with how the turn ended; return that status.

    A record someone else closed first (a stop from another process, the
    sweep, the conversation deleted) keeps what they wrote. Never raises.
    """
    status = handle.final_status()
    if status == STATUS_FAILED and error_code is None:
        error_code = TURN_FAILED
    try:
        await _close_record(handle.turn_id, status, error_code)
    except Exception:
        logger.warning("Could not close the record of turn %s", handle.turn_id, exc_info=True)
    finally:
        handle.status = status
        _forget(handle)
        handle.finished.set()
    return status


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


async def _close_dead_turn(turn_id: str, conversation_id: str) -> bool:
    """Close a turn whose process is gone, if it still is: record, log, audit."""
    if turn_id in _TURNS:
        return False
    if not await _close_record(
        turn_id, STATUS_INTERRUPTED, PROCESS_LOST, stale_seconds=STALE_SECONDS
    ):
        return False
    await _end_in_log(conversation_id, turn_id)
    await audit.record(
        actions.CHAT_TURN_CLOSED,
        actor=audit.system_actor("chat turns"),
        target_type="conversation",
        target_id=conversation_id,
        outcome="failed",
        detail=PROCESS_LOST,
        context=EventContext(conversation_id=conversation_id),
    )
    logger.info("Closed turn %s of conversation %s: its process is gone", turn_id, conversation_id)
    return True


async def _end_in_log(conversation_id: str, turn_id: str) -> None:
    """Give the turn the ``turn.ended`` its task did not write (if it did not)."""
    from sqlalchemy import select

    from fim_one.db import create_session
    from fim_one.db.models import ConversationEvent

    try:
        async with create_session() as db:
            ended = (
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
        if ended is None:
            await append_events(
                conversation_id,
                [EventDraft(TURN_ENDED, {"reason": REASON_INTERRUPTED, "closed_because": PROCESS_LOST})],
                turn_id=turn_id,
            )
    except LookupError:
        pass  # the conversation is gone
    except Exception:
        if cancel_requested():
            raise
        logger.warning("Could not end turn %s in its log", turn_id, exc_info=True)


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


async def active_turn(conversation_id: str, user_id: str) -> TurnRecord | None:
    """The running turn of the user's conversation, or ``None``."""
    from sqlalchemy import select

    from fim_one.db import create_session
    from fim_one.db.models import ChatTurnRun

    async with create_session() as db:
        row = (
            await db.execute(
                select(ChatTurnRun).where(
                    ChatTurnRun.conversation_id == conversation_id,
                    ChatTurnRun.user_id == user_id,
                    ChatTurnRun.status == STATUS_RUNNING,
                )
            )
        ).scalar_one_or_none()
    return _record_of(row) if row is not None else None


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


async def stop_turn(conversation_id: str, user_id: str, actor: Actor) -> str:
    """Stop the user's running turn in *conversation_id*; return its id.

    The record is closed as ``cancelled`` here, whichever process runs the
    turn; the process that runs it stops it now (this one) or at its next
    heartbeat (another one). ``chat.turn_cancelled`` is recorded by the
    caller that closed the record, once. 404 ``no_active_execution`` when
    the conversation has no running turn of this user.
    """
    record = await active_turn(conversation_id, user_id)
    if record is None or not await _close_record(record.turn_id, STATUS_CANCELLED, None):
        raise AppError("no_active_execution", status_code=404)
    handle = _TURNS.get(record.turn_id)
    if handle is not None:
        handle.request_stop()
    await audit.record(
        actions.CHAT_TURN_CANCELLED,
        actor=actor,
        target_type="conversation",
        target_id=conversation_id,
        detail="kept running" if record.keep_running else None,
        context=EventContext(conversation_id=conversation_id),
    )
    return record.turn_id


# ---------------------------------------------------------------------------
# Heartbeat and sweep
# ---------------------------------------------------------------------------


@dataclass
class SweepReport:
    closed: list[str] = field(default_factory=list)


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
        """Stamp this process's turns; stop those closed elsewhere. Returns their ids."""
        from sqlalchemy import select, update

        from fim_one.db import create_session
        from fim_one.db.models import ChatTurnRun

        handles = [h for h in list(_TURNS.values()) if not h.finished.is_set()]
        for handle in handles:
            # A response that never began to read its turn (the client went
            # away before the stream started) cannot cancel it on the way
            # out; a turn that is not to keep running is stopped here.
            if (
                not handle.keep_running
                and not handle.observer_started
                and time.monotonic() - handle.created > UNWATCHED_SECONDS
            ):
                logger.info("Turn %s was never read by its client; stopping it", handle.turn_id)
                handle.cancel_task()
        if not handles:
            return []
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
        stopped: list[str] = []
        for handle in handles:
            if handle.turn_id not in still_running and not handle.finished.is_set():
                logger.info(
                    "Turn %s was closed from elsewhere; stopping it here", handle.turn_id
                )
                handle.request_stop(closed_elsewhere=True)
                stopped.append(handle.turn_id)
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
    """The server is stopping: cancel this process's turns and wait for them a while.

    Each closes its record as ``interrupted`` and writes its ``turn.ended``
    on the way out; one that does not finish in time is left for the next
    process's sweep.
    """
    handles = [h for h in list(_TURNS.values()) if h.task is not None and not h.task.done()]
    for handle in handles:
        handle.cancel_task()
    tasks = {h.task for h in handles if h.task is not None}
    if tasks:
        await asyncio.wait(tasks, timeout=timeout)
