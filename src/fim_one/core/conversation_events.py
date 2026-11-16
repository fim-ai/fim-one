"""The conversation event log: one append-only list of events per conversation.

Every event has a sequence number (``seq``) that starts at 1 and rises by
one within its conversation, a type, the turn it belongs to, a time and a
JSON payload. The log is written beside the ``messages`` table, not in
place of it: :func:`project_history` rebuilds the message history from the
events alone, which is what makes the log usable for replay, for picking a
stream up after a disconnect and for tracing.

Four parts:

- :func:`append_events` is the only writer. It hands out sequence numbers
  so that two writers on one conversation never share one and a reader
  never sees a number below one it has already read.
- One queue per conversation in this process. Everything the application
  logs goes through it (:class:`TurnEventRecorder`, :func:`record_event`,
  :func:`record_event_soon`, :func:`record_after_commit`), so events are
  numbered in the order they were recorded, whoever recorded them. A
  background task writes the queue. Another process has its own queue:
  between processes the order is the order of the writes.
- :class:`TurnEventRecorder` is what a chat turn writes through. Recording
  is synchronous (the agent loop's callbacks are).
- :func:`project_history` turns events back into messages.

A payload is cut to :data:`MAX_PAYLOAD_BYTES`; the row says so in
``truncated``.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import random
import time
import uuid
import weakref
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from fim_one.core.utils import cancel_requested, spawn_background

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Event types
# ---------------------------------------------------------------------------

TURN_STARTED = "turn.started"
TURN_ERROR = "turn.error"
TURN_BLOCKED = "turn.blocked"
TURN_ENDED = "turn.ended"
MESSAGE_USER = "message.user"
MESSAGE_ASSISTANT = "message.assistant"
MESSAGE_TOOL = "message.tool"
MODEL_STARTED = "model.started"
MODEL_FINISHED = "model.finished"
TOOL_STARTED = "tool.started"
TOOL_FINISHED = "tool.finished"
STEP_STARTED = "step.started"
STEP_FINISHED = "step.finished"
STEP_VERIFICATION = "step.verification"
PHASE_CHANGED = "phase.changed"
CONFIRMATION_REQUESTED = "confirmation.requested"
CONFIRMATION_RESOLVED = "confirmation.resolved"
QUESTION_ASKED = "question.asked"
QUESTION_ANSWERED = "question.answered"
CONTEXT_COMPACTED = "context.compacted"
INJECT_ABSORBED = "inject.absorbed"
SUGGESTIONS_GENERATED = "suggestions.generated"
OTHER = "other"

# How a turn ended (``turn.ended`` payload ``reason``).
REASON_COMPLETED = "completed"
REASON_FAILED = "failed"
REASON_BLOCKED = "blocked"
REASON_INTERRUPTED = "interrupted"

# ---------------------------------------------------------------------------
# Payload size
# ---------------------------------------------------------------------------

# Hard cap on one event's payload, as serialized JSON.
MAX_PAYLOAD_BYTES = 256 * 1024
# Longest string kept in a payload that is not a message (tool arguments,
# tool output, reasoning, error text). File contents a tool read or wrote
# stay out of the log beyond this preview.
MAX_FIELD_CHARS = 8_000

# Keys of an assistant message's metadata that are not copied into its
# event: the turn's stream events (the log has them as events of their
# own) and the answer (it is the message content).
MESSAGE_METADATA_OMITTED = frozenset({"sse_events", "answer"})

_CUT_MARK = "…[truncated]"


def _size(payload: Any) -> int:
    return len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def _clip_strings(value: Any) -> tuple[Any, bool]:
    """Cut every string in *value* to :data:`MAX_FIELD_CHARS`."""
    if isinstance(value, str):
        if len(value) > MAX_FIELD_CHARS:
            return value[:MAX_FIELD_CHARS] + _CUT_MARK, True
        return value, False
    if isinstance(value, list):
        cut = False
        items = []
        for item in value:
            clipped, was_cut = _clip_strings(item)
            items.append(clipped)
            cut = cut or was_cut
        return items, cut
    if isinstance(value, dict):
        cut = False
        out: dict[str, Any] = {}
        for key, item in value.items():
            clipped, was_cut = _clip_strings(item)
            out[key] = clipped
            cut = cut or was_cut
        return out, cut
    return value, False


def _fit_content(payload: dict[str, Any]) -> dict[str, Any]:
    """Shorten ``payload["content"]`` until the payload fits the cap."""
    content = payload.get("content")
    if not isinstance(content, str):
        return payload
    low, high = 0, len(content)
    while low < high:
        mid = (low + high + 1) // 2
        if _size({**payload, "content": content[:mid] + _CUT_MARK}) <= MAX_PAYLOAD_BYTES:
            low = mid
        else:
            high = mid - 1
    return {**payload, "content": content[:low] + _CUT_MARK}


def _snapshot(payload: Mapping[str, Any]) -> tuple[dict[str, Any], int]:
    """A copy of *payload* in plain JSON types, and its length as JSON text.

    The caller may go on changing its dict, and what is stored must be
    what was recorded.
    """
    text = json.dumps(dict(payload), ensure_ascii=False, default=str)
    data: dict[str, Any] = json.loads(text)
    return data, len(text)


def _finish_payload(event_type: str, data: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Cut a payload that is already a plain copy."""
    truncated = False
    is_message = event_type.startswith("message.")
    if not is_message:
        data, truncated = _clip_strings(data)
    if _size(data) <= MAX_PAYLOAD_BYTES:
        return data, truncated
    if is_message:
        if data.get("metadata") is not None:
            data = {**data, "metadata": None}
        if _size(data) > MAX_PAYLOAD_BYTES:
            data = _fit_content(data)
        if _size(data) <= MAX_PAYLOAD_BYTES:
            return data, True
    return {"dropped": True, "keys": sorted(data)[:50]}, True


def clamp_payload(
    event_type: str, payload: Mapping[str, Any] | None
) -> tuple[dict[str, Any] | None, bool]:
    """Return *payload* as it is stored, and whether it was cut.

    A message keeps its text whole up to the hard cap: over it, the
    metadata goes first, then the end of the content. Any other event has
    each string cut to :data:`MAX_FIELD_CHARS`; if it is still over the
    cap, only the names of its fields are kept.
    """
    if payload is None:
        return None, False
    data, _chars = _snapshot(payload)
    return _finish_payload(event_type, data)


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EventDraft:
    """An event that has not been given its sequence number yet."""

    type: str
    payload: Mapping[str, Any] | None = None
    # The payload was already cut by :func:`clamp_payload`.
    truncated: bool = False
    # When it happened, if that is earlier than when it is written.
    at: datetime | None = None
    # The turn it belongs to; ``None`` takes the turn of the batch.
    turn_id: str | None = field(default=None, compare=False)
    # Set when the payload is already a plain copy the log owns
    # (:func:`_snapshot`): its length as JSON text.
    snapshot_chars: int | None = field(default=None, compare=False)


# A writer that loses the race for a number tries again with the next one;
# with N writers on one conversation the unluckiest needs N attempts.
# Writers of one process take turns (:data:`_APPEND_LOCKS`), so N is the
# number of processes writing to the conversation at that moment.
_MAX_APPEND_ATTEMPTS = 64

# One lock per conversation being written to in this process.
_APPEND_LOCKS: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()

# A payload longer than this as JSON text is cut in a worker thread, off
# the event loop.
_PREPARE_INLINE_CHARS = 64_000


async def _stored_payload(draft: EventDraft) -> tuple[dict[str, Any] | None, bool]:
    """The payload of *draft* as it goes into its row, and whether it was cut."""
    if draft.payload is None:
        return None, False
    if draft.snapshot_chars is None:
        data, chars = _snapshot(draft.payload)
    else:
        data, chars = dict(draft.payload), draft.snapshot_chars
    if chars > _PREPARE_INLINE_CHARS:
        return await asyncio.to_thread(_finish_payload, draft.type, data)
    return _finish_payload(draft.type, data)


async def append_events(
    conversation_id: str,
    drafts: Sequence[EventDraft],
    *,
    turn_id: str | None = None,
) -> list[int]:
    """Append *drafts* to the conversation's log, in order; return their numbers.

    Each row takes ``max(seq) + 1`` in the statement that inserts it, and
    the unique constraint on ``(conversation_id, seq)`` settles a tie: on
    PostgreSQL the second writer waits for the first to commit and then
    fails, on SQLite writers are serial anyway. The loser starts over, so
    numbers are handed out in commit order with no gaps and no repeats.
    The batch is one short transaction of its own.

    Raises ``LookupError`` when the conversation does not exist.
    """
    if not drafts:
        return []
    from sqlalchemy import func, insert, select
    from sqlalchemy.exc import IntegrityError

    from fim_one.db import create_session
    from fim_one.db.models import Conversation, ConversationEvent

    next_seq = (
        select(func.coalesce(func.max(ConversationEvent.seq), 0) + 1)
        .where(ConversationEvent.conversation_id == conversation_id)
        .scalar_subquery()
    )
    now = datetime.now(UTC)
    rows: list[dict[str, Any]] = []
    for draft in drafts:
        payload, truncated = await _stored_payload(draft)
        rows.append(
            {
                "id": str(uuid.uuid4()),
                "conversation_id": conversation_id,
                "type": draft.type,
                "turn_id": draft.turn_id if draft.turn_id is not None else turn_id,
                "payload": payload,
                "truncated": truncated or draft.truncated,
                # Set here, not by the database: SQLite's clock has whole
                # seconds, too coarse to time a tool call by.
                "created_at": draft.at or now,
            }
        )
    ids = [row["id"] for row in rows]

    lock = _APPEND_LOCKS.get(conversation_id)
    if lock is None:
        lock = _APPEND_LOCKS[conversation_id] = asyncio.Lock()
    async with lock:
        for attempt in range(_MAX_APPEND_ATTEMPTS):
            async with create_session() as db:
                try:
                    for row in rows:
                        await db.execute(insert(ConversationEvent).values(seq=next_seq, **row))
                    found = (
                        await db.execute(
                            select(ConversationEvent.id, ConversationEvent.seq).where(
                                ConversationEvent.id.in_(ids)
                            )
                        )
                    ).all()
                    await db.commit()
                except IntegrityError:
                    await db.rollback()
                    exists = (
                        await db.execute(
                            select(Conversation.id).where(Conversation.id == conversation_id)
                        )
                    ).scalar_one_or_none()
                    if exists is None:
                        raise LookupError(
                            f"conversation {conversation_id} does not exist"
                        ) from None
                else:
                    seq_of = {str(row_id): int(seq) for row_id, seq in found}
                    return [seq_of[row_id] for row_id in ids]
            # Lost the number to another writer: let it finish, then retry.
            await asyncio.sleep(random.uniform(0, 0.005 * min(attempt + 1, 8)))
    raise RuntimeError(
        f"could not append to the event log of conversation {conversation_id} "
        f"after {_MAX_APPEND_ATTEMPTS} attempts"
    )


# ---------------------------------------------------------------------------
# The queue of a conversation
# ---------------------------------------------------------------------------

# The turn whose task is running, for events recorded from inside it by
# something other than its recorder (a confirmation being requested).
_CURRENT_TURN: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "conversation_events_turn", default=None
)

# Longest a writer outside a turn waits for its own event to be written.
DIRECT_WRITE_WAIT_SECONDS = 5.0


class _Queue:
    """What this process has recorded for one conversation and not written yet."""

    def __init__(self) -> None:
        self.pending: list[EventDraft] = []
        self.task: asyncio.Task[Any] | None = None


_QUEUES: dict[str, _Queue] = {}


def _enqueue(conversation_id: str, drafts: Sequence[EventDraft]) -> None:
    """Queue *drafts* behind everything already recorded for the conversation.

    Synchronous: the place in the queue is taken when the event is
    recorded, not when a task gets to run. Raises ``RuntimeError`` when
    there is no event loop to write on.
    """
    loop = asyncio.get_running_loop()
    queue = _QUEUES.get(conversation_id)
    if queue is None:
        queue = _QUEUES[conversation_id] = _Queue()
    queue.pending.extend(drafts)
    task = queue.task
    if task is None or task.done() or task.get_loop() is not loop:
        queue.task = spawn_background(_drain(conversation_id, queue), name="conversation-events")


async def _drain(conversation_id: str, queue: _Queue) -> None:
    """Write the queue, oldest first, one batch at a time, until it is empty."""
    try:
        while queue.pending:
            batch, queue.pending = queue.pending, []
            try:
                await append_events(conversation_id, batch)
            except Exception:
                logger.warning(
                    "Failed to write %d event(s) of conversation %s",
                    len(batch),
                    conversation_id,
                    exc_info=True,
                )
                if cancel_requested():
                    # The process is stopping: a cancellation can come out
                    # of the database driver as an ordinary error.
                    return
    finally:
        # Whatever is left when the task is stopped goes with the process.
        if _QUEUES.get(conversation_id) is queue and queue.task is asyncio.current_task():
            del _QUEUES[conversation_id]


async def drain(conversation_id: str, *, timeout: float | None = None) -> bool:
    """Wait until what this process recorded for the conversation is written.

    At most *timeout* seconds; returns whether it is. The write is a task
    of its own: it goes on when the wait gives up or is cancelled.
    """
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        queue = _QUEUES.get(conversation_id)
        task = queue.task if queue is not None else None
        if task is None or task.done() or task.get_loop() is not asyncio.get_running_loop():
            return True
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            return False
        # ``asyncio.wait`` leaves the task alone on a timeout and when the
        # waiter is cancelled.
        await asyncio.wait({task}, timeout=remaining)


def record_event_soon(
    conversation_id: str | None,
    event_type: str,
    payload: Mapping[str, Any] | None = None,
    *,
    turn_id: str | None = None,
) -> None:
    """Queue one event and return; a failure is logged, never raised.

    For a writer that holds a database connection, or must not wait for
    the log: the write happens in the background, in the order recorded.
    The event belongs to *turn_id*, or to the turn it is recorded from
    inside, or to none.
    """
    if not conversation_id:
        return
    try:
        data, chars = (None, None) if payload is None else _snapshot(payload)
        _enqueue(
            conversation_id,
            [
                EventDraft(
                    event_type,
                    data,
                    at=datetime.now(UTC),
                    turn_id=turn_id or _CURRENT_TURN.get(),
                    snapshot_chars=chars,
                )
            ],
        )
    except Exception:
        logger.warning(
            "Failed to record %s for conversation %s",
            event_type,
            conversation_id,
            exc_info=True,
        )


async def record_event(
    conversation_id: str | None,
    event_type: str,
    payload: Mapping[str, Any] | None = None,
    *,
    turn_id: str | None = None,
) -> None:
    """Record one event and wait for it to be written; a failure is logged, never raised.

    For writers outside a turn's own stream (the inject endpoint, a
    question being answered): the log must not break what it observes,
    nor hold it up for more than :data:`DIRECT_WRITE_WAIT_SECONDS`.
    """
    if not conversation_id:
        return
    record_event_soon(conversation_id, event_type, payload, turn_id=turn_id)
    await drain(conversation_id, timeout=DIRECT_WRITE_WAIT_SECONDS)


# -- After the caller's transaction ------------------------------------------

_AFTER_COMMIT = "conversation_events_after_commit"
_session_hooks_installed = False


def _install_session_hooks() -> None:
    global _session_hooks_installed
    if _session_hooks_installed:
        return
    from sqlalchemy import event
    from sqlalchemy.orm import Session

    def _committed(session: Session) -> None:
        for conversation_id, event_type, payload, turn_id in session.info.pop(_AFTER_COMMIT, ()):
            record_event_soon(conversation_id, event_type, payload, turn_id=turn_id)

    def _rolled_back(session: Session, *_args: Any) -> None:
        session.info.pop(_AFTER_COMMIT, None)

    event.listen(Session, "after_commit", _committed)
    event.listen(Session, "after_soft_rollback", _rolled_back)
    _session_hooks_installed = True


def record_after_commit(
    db: Any,
    conversation_id: str | None,
    event_type: str,
    payload: Mapping[str, Any] | None = None,
) -> None:
    """Record one event if and when *db*'s transaction commits.

    For a change the event reports that is not durable yet: rolled back,
    nothing is logged. *db* is a session, async or not, with the change
    already made in it. The write is queued at the commit and happens in
    the background.
    """
    if not conversation_id:
        return
    _install_session_hooks()
    session = getattr(db, "sync_session", db)
    kept = None if payload is None else dict(payload)
    session.info.setdefault(_AFTER_COMMIT, []).append(
        (conversation_id, event_type, kept, _CURRENT_TURN.get())
    )


def message_payload(
    *,
    message_id: str,
    content: str | None,
    message_type: str,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The payload of a ``message.*`` event for one row of ``messages``."""
    kept = (
        {k: v for k, v in metadata.items() if k not in MESSAGE_METADATA_OMITTED}
        if metadata
        else None
    )
    return {
        "message_id": message_id,
        "content": content,
        "message_type": message_type,
        "metadata": kept or None,
    }


# ---------------------------------------------------------------------------
# From a turn's stream events
# ---------------------------------------------------------------------------


def _without(data: Mapping[str, Any], *keys: str) -> dict[str, Any]:
    return {k: v for k, v in data.items() if k not in keys}


def event_from_sse(event: str, data: Any) -> EventDraft | None:
    """Map one stream event of a chat turn to a log event, or ``None`` to skip it.

    Skipped: token deltas (the finished text is logged once), the answer
    stream (the assistant message carries it), step titles and other
    decoration. A stream event this function does not know is kept as
    ``other`` so that a new one is not lost silently.
    """
    body: Mapping[str, Any] = data if isinstance(data, Mapping) else {"value": data}
    if event == "step":
        kind, status = body.get("type"), body.get("status")
        if kind == "thinking":
            if status == "start":
                return EventDraft(MODEL_STARTED, {"iteration": body.get("iteration")})
            if status == "done":
                return EventDraft(MODEL_FINISHED, _without(body, "type", "status"))
            return None
        if kind == "iteration":
            if status == "start":
                return EventDraft(TOOL_STARTED, _without(body, "type", "status", "reasoning"))
            return EventDraft(TOOL_FINISHED, _without(body, "type", "status", "reasoning"))
        return None
    if event == "step_progress":
        kind = body.get("event")
        if kind == "started":
            return EventDraft(STEP_STARTED, _without(body, "event"))
        if kind == "completed":
            return EventDraft(STEP_FINISHED, _without(body, "event"))
        if kind == "iteration":
            if body.get("type") != "tool_call":
                return None
            tool = _without(body, "event", "type", "status", "reasoning")
            if body.get("status") == "start":
                return EventDraft(TOOL_STARTED, _without(tool, "observation", "error"))
            return EventDraft(TOOL_FINISHED, tool)
        if kind == "thinking_delta":
            return None
        return EventDraft(STEP_VERIFICATION, dict(body))
    if event == "phase":
        return EventDraft(PHASE_CHANGED, dict(body))
    if event == "awaiting_confirmation":
        return EventDraft(CONFIRMATION_REQUESTED, _without(body, "type"))
    if event == "awaiting_user_question":
        return EventDraft(QUESTION_ASKED, _without(body, "type"))
    if event == "compact":
        return EventDraft(CONTEXT_COMPACTED, dict(body))
    if event == "inject":
        return EventDraft(INJECT_ABSORBED, _without(body, "type"))
    if event == "error":
        return EventDraft(TURN_ERROR, dict(body))
    if event == "guardrail_tripwired":
        return EventDraft(TURN_BLOCKED, dict(body))
    if event == "suggestions":
        return EventDraft(SUGGESTIONS_GENERATED, dict(body))
    if event in ("answer", "done", "step_title", "post_processing"):
        return None
    return EventDraft(OTHER, {"event": event, "data": data})


class TurnEventRecorder:
    """What one chat turn writes its events through.

    :meth:`record` and :meth:`observe_sse` are synchronous and never raise:
    they put the event on the conversation's queue, which a background
    task writes in order. The task is not part of the request, so a turn
    whose client went away still gets its ``turn.ended`` written.
    """

    def __init__(self, conversation_id: str, *, turn_id: str | None = None) -> None:
        self.conversation_id = conversation_id
        self.turn_id = turn_id or str(uuid.uuid4())
        self._outcome: str | None = None
        self._closed = False

    @property
    def ended(self) -> bool:
        """Whether :meth:`end` was called."""
        return self._closed

    def record(self, event_type: str, payload: Mapping[str, Any] | None = None) -> None:
        """Queue one event for writing. After :meth:`end` nothing more is taken."""
        if self._closed:
            return
        try:
            # Copied here, while the caller's dict is what it was at the
            # time; cut where it is written.
            data, chars = (None, None) if payload is None else _snapshot(payload)
        except Exception:
            logger.warning(
                "Dropping %s of conversation %s: payload is not JSON data",
                event_type,
                self.conversation_id,
                exc_info=True,
            )
            return
        draft = EventDraft(
            event_type, data, at=datetime.now(UTC), turn_id=self.turn_id, snapshot_chars=chars
        )
        try:
            _enqueue(self.conversation_id, [draft])
        except RuntimeError:
            # No running loop: nothing can write it.
            logger.warning("No event loop to record %s on", event_type)

    def message(
        self,
        role: str,
        *,
        message_id: str,
        content: str | None,
        message_type: str,
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        """Record that a row was added to ``messages``."""
        self.record(
            f"message.{role}",
            message_payload(
                message_id=message_id,
                content=content,
                message_type=message_type,
                metadata=metadata,
            ),
        )

    def observe_sse(self, event: str, data: Any) -> None:
        """Record what a stream event of the turn says, if it says anything."""
        try:
            draft = event_from_sse(event, data)
        except Exception:
            logger.warning("Could not map stream event %s to a log event", event, exc_info=True)
            return
        if event == "done":
            self._outcome = REASON_COMPLETED
        elif event == "guardrail_tripwired":
            self._outcome = REASON_BLOCKED
        elif event == "error" and self._outcome is None:
            self._outcome = REASON_FAILED
        if draft is not None:
            self.record(draft.type, draft.payload)

    def error(self, payload: Mapping[str, Any]) -> None:
        """Record an error the turn did not put on its stream as one."""
        if self._outcome is None:
            self._outcome = REASON_FAILED
        self.record(TURN_ERROR, payload)

    def end(self) -> None:
        """Record how the turn ended. Once; later calls do nothing.

        A turn that neither finished, failed nor was blocked was cut
        short: its client went away or it was cancelled.
        """
        if self._closed:
            return
        self.record(TURN_ENDED, {"reason": self._outcome or REASON_INTERRUPTED})
        # A turn's task that is slow to stop may still report; ``turn.ended``
        # stays the turn's last event.
        self._closed = True

    async def flush(self, *, timeout: float | None = None) -> bool:
        """Wait until everything recorded so far is written, at most *timeout* seconds.

        Returns whether it is. The write goes on in the background when
        the wait gives up or the waiter is cancelled.
        """
        return await drain(self.conversation_id, timeout=timeout)


def enter_turn(turn_id: str | None) -> None:
    """Say which turn the current task is running (``None``: none).

    Tasks started from here on inherit it, so an event recorded from
    inside the turn by :func:`record_event_soon` or
    :func:`record_after_commit` names its turn.
    """
    _CURRENT_TURN.set(turn_id)


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


class EventLike(Protocol):
    """What :func:`project_history` reads of an event."""

    @property
    def seq(self) -> int: ...
    @property
    def type(self) -> str: ...
    @property
    def payload(self) -> Any: ...
    @property
    def truncated(self) -> bool: ...


async def load_events(
    db: Any,
    conversation_id: str,
    *,
    after_seq: int = 0,
    limit: int | None = None,
) -> list[Any]:
    """The conversation's events with ``seq > after_seq``, oldest first."""
    from sqlalchemy import select

    from fim_one.db.models import ConversationEvent

    stmt = (
        select(ConversationEvent)
        .where(
            ConversationEvent.conversation_id == conversation_id,
            ConversationEvent.seq > after_seq,
        )
        .order_by(ConversationEvent.seq)
    )
    if limit is not None:
        stmt = stmt.limit(limit)
    return list((await db.execute(stmt)).scalars().all())


@dataclass
class ProjectedMessage:
    """A row of ``messages`` as rebuilt from the event log."""

    id: str
    role: str
    content: str | None
    message_type: str
    metadata: dict[str, Any] | None = None
    seq: int = 0
    # The event's payload was cut, so content or metadata is incomplete.
    truncated: bool = False


def project_history(events: Iterable[EventLike]) -> list[ProjectedMessage]:
    """Rebuild the conversation's messages from its events.

    One message per ``message.*`` event, in ``seq`` order. The metadata is
    the stored row's without :data:`MESSAGE_METADATA_OMITTED`; follow-up
    suggestions, which the chat endpoint adds to the assistant row after
    it is written, are taken from the ``suggestions.generated`` event.
    """
    history: list[ProjectedMessage] = []
    for event in sorted(events, key=lambda e: e.seq):
        payload = event.payload if isinstance(event.payload, dict) else {}
        if event.type.startswith("message."):
            metadata = payload.get("metadata")
            history.append(
                ProjectedMessage(
                    id=str(payload.get("message_id") or ""),
                    role=event.type.split(".", 1)[1],
                    content=payload.get("content"),
                    message_type=str(payload.get("message_type") or "text"),
                    metadata=dict(metadata) if isinstance(metadata, dict) else None,
                    seq=event.seq,
                    truncated=bool(event.truncated),
                )
            )
        elif event.type == SUGGESTIONS_GENERATED:
            items = payload.get("items")
            if not items:
                continue
            for message in reversed(history):
                if message.role == "assistant":
                    message.metadata = {**(message.metadata or {}), "suggestions": items}
                    break
    return history
