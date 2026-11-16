"""The conversation event log: one append-only list of events per conversation.

Every event has a sequence number (``seq``) that starts at 1 and rises by
one within its conversation, a type, the turn it belongs to, a time and a
JSON payload. The log is written beside the ``messages`` table, not in
place of it: :func:`project_history` rebuilds the message history from the
events alone, which is what makes the log usable for replay, for picking a
stream up after a disconnect and for tracing.

Three parts:

- :func:`append_events` is the only writer. It hands out sequence numbers
  so that two writers on one conversation never share one and a reader
  never sees a number below one it has already read.
- :class:`TurnEventRecorder` is what a chat turn writes through. Recording
  is synchronous (the agent loop's callbacks are); the database write
  happens in a background task, in order.
- :func:`project_history` turns events back into messages.

A payload is cut to :data:`MAX_PAYLOAD_BYTES`; the row says so in
``truncated``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from fim_one.core.utils import spawn_background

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


def clamp_payload(
    event_type: str, payload: Mapping[str, Any] | None
) -> tuple[dict[str, Any] | None, bool]:
    """Return *payload* as plain JSON data within the size limit, and whether it was cut.

    A message keeps its text whole up to the hard cap: over it, the
    metadata goes first, then the end of the content. Any other event has
    each string cut to :data:`MAX_FIELD_CHARS`; if it is still over the
    cap, only the names of its fields are kept.
    """
    if payload is None:
        return None, False
    # A copy in plain JSON types: the caller may go on changing its dict,
    # and what is stored must be what was recorded.
    data: dict[str, Any] = json.loads(json.dumps(dict(payload), ensure_ascii=False, default=str))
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


# A writer that loses the race for a number tries again with the next one;
# with N writers on one conversation the unluckiest needs N attempts.
_MAX_APPEND_ATTEMPTS = 64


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
        payload, truncated = clamp_payload(draft.type, draft.payload)
        rows.append(
            {
                "id": str(uuid.uuid4()),
                "conversation_id": conversation_id,
                "type": draft.type,
                "turn_id": turn_id,
                "payload": payload,
                "truncated": truncated or draft.truncated,
                # Set here, not by the database: SQLite's clock has whole
                # seconds, too coarse to time a tool call by.
                "created_at": draft.at or now,
            }
        )
    ids = [row["id"] for row in rows]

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
                    raise LookupError(f"conversation {conversation_id} does not exist") from None
            else:
                seq_of = {str(row_id): int(seq) for row_id, seq in found}
                return [seq_of[row_id] for row_id in ids]
        # Lost the number to another writer: let it finish, then retry.
        await asyncio.sleep(random.uniform(0, 0.005 * min(attempt + 1, 8)))
    raise RuntimeError(
        f"could not append to the event log of conversation {conversation_id} "
        f"after {_MAX_APPEND_ATTEMPTS} attempts"
    )


async def record_event(
    conversation_id: str | None,
    event_type: str,
    payload: Mapping[str, Any] | None = None,
    *,
    turn_id: str | None = None,
) -> None:
    """Append one event; a failure is logged, never raised.

    For writers outside a turn's own stream (the inject endpoint, a
    confirmation being decided): the log must not break what it observes.
    """
    if not conversation_id:
        return
    try:
        await append_events(conversation_id, [EventDraft(event_type, payload)], turn_id=turn_id)
    except Exception:
        logger.warning(
            "Failed to record %s for conversation %s",
            event_type,
            conversation_id,
            exc_info=True,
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
    they queue the event and a background task writes the queue in order,
    one batch at a time. The task is not part of the request, so a turn
    whose client went away still gets its ``turn.ended`` written.
    """

    def __init__(self, conversation_id: str, *, turn_id: str | None = None) -> None:
        self.conversation_id = conversation_id
        self.turn_id = turn_id or str(uuid.uuid4())
        self._pending: list[EventDraft] = []
        self._task: asyncio.Task[Any] | None = None
        self._outcome: str | None = None
        self._closed = False

    def record(self, event_type: str, payload: Mapping[str, Any] | None = None) -> None:
        """Queue one event for writing. After :meth:`end` nothing more is taken."""
        if self._closed:
            return
        try:
            data, truncated = clamp_payload(event_type, payload)
        except Exception:
            logger.warning(
                "Dropping %s of conversation %s: payload is not JSON data",
                event_type,
                self.conversation_id,
                exc_info=True,
            )
            return
        # Clamped here, while the caller's dict is what it was at the time.
        self._pending.append(EventDraft(event_type, data, truncated, datetime.now(UTC)))
        if self._task is None or self._task.done():
            try:
                self._task = spawn_background(self._drain(), name="conversation-events")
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

    async def flush(self) -> None:
        """Wait until everything recorded so far is written."""
        while (task := self._task) is not None and not task.done():
            # Shielded: the write goes on when the waiter is cancelled.
            await asyncio.shield(task)

    async def _drain(self) -> None:
        while self._pending:
            batch, self._pending = self._pending, []
            try:
                await append_events(self.conversation_id, batch, turn_id=self.turn_id)
            except Exception:
                logger.warning(
                    "Failed to write %d event(s) of conversation %s",
                    len(batch),
                    self.conversation_id,
                    exc_info=True,
                )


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
