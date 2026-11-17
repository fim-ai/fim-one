"""Turn traces: one chat turn's events as a tree of timed nodes.

The conversation event log (:mod:`fim_one.core.conversation_events`) is
the only source; nothing is stored here. A turn is the events that carry
one ``turn_id``, plus the events written by other requests in the middle
of it (a confirmation decided, a question answered), which carry none
and are taken by their place in the conversation's sequence.

What a node is made of:

- ``model``: ``model.started`` to ``model.finished`` (one step of the
  ReAct loop, by its iteration).
- ``tool``: ``tool.started`` to ``tool.finished`` (by step, iteration and
  tool name, first in first out).
- ``step``: ``step.started`` to ``step.finished`` (a plan step, by its id).
- ``phase``: ``phase.changed`` with ``status`` start to done (planning,
  executing, analyzing; one per round), or a moment (tool selection,
  replanning).
- ``confirmation`` / ``question``: requested to decided, the time spent
  waiting for a person.
- ``answer``: from the end of the last node before it to the
  ``message.assistant`` event (the answer being written).
- ``compaction``, ``error``, ``blocked``, ``inject``, ``verification``:
  moments.

Times come from the events' ``created_at``. Tokens come from the usage
ledger rows that name the turn (``usage_ledger.turn_id``); a turn whose
rows do not name it (written before the column existed) has no token
figures, and none are estimated. A plan step reports its own tokens in
``step.finished``; that figure is shown on the step as the step reported it.

Who reads what is decided by *with_content*: the conversation's owner gets
the previews the log holds (tool arguments and results, reasoning, the
question and the answer, error text); anyone else gets the structure,
times, names, outcomes and tokens, and no text the conversation produced.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, case, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from fim_one.core import conversation_events as ce
from fim_one.db.models import Agent, Conversation, ConversationEvent, User
from fim_one.db.models.organization import OrgMembership
from fim_one.db.models.usage_ledger import UsageLedger

__all__ = [
    "LIST_MAX_DAYS",
    "MAX_TRACE_EVENTS",
    "TurnFilter",
    "TurnPage",
    "list_turns",
    "load_turn_trace",
    "project_turn",
]

# Most events one turn's trace is built from. A turn with more is cut at
# this many, and its trace says so.
MAX_TRACE_EVENTS = 2_000
# Longest text a node carries for its owner (the log's own preview length).
MAX_PREVIEW_CHARS = ce.MAX_FIELD_CHARS
# Widest period a list of turns covers.
LIST_MAX_DAYS = 90

# Events with no turn that belong to the turn whose sequence they fall in.
_LOOSE_TYPES = (
    ce.CONFIRMATION_REQUESTED,
    ce.CONFIRMATION_RESOLVED,
    ce.QUESTION_ASKED,
    ce.QUESTION_ANSWERED,
    ce.INJECT_RECALLED,
)
# A short identifier an event carries (an error code, a status): kept for
# every reader only when it looks like one.
_IDENTIFIER = re.compile(r"[A-Za-z0-9_.:\-]{1,64}")


# A tool's name: no white space, at most 128 characters.
_TOOL_NAME = re.compile(r"\S{1,128}")


def _tool_name(value: Any) -> str:
    if isinstance(value, str) and _TOOL_NAME.fullmatch(value):
        return value
    return "tool"


def _key(value: Any) -> str | int | float | None:
    """*value* as part of a dict key: a payload may hold anything there."""
    if value is None or isinstance(value, str | int | float):
        return value
    return repr(value)


def _ident(value: Any) -> str | None:
    if isinstance(value, str) and _IDENTIFIER.fullmatch(value):
        return value
    return None


def _number(value: Any) -> int | float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        return float(value)
    return None


def _aware(moment: datetime) -> datetime:
    """SQLite hands timestamps back without a zone; they are stored in UTC."""
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _preview(value: Any) -> Any:
    """A message's text cut to :data:`MAX_PREVIEW_CHARS`; other values as stored."""
    if isinstance(value, str) and len(value) > MAX_PREVIEW_CHARS:
        return value[:MAX_PREVIEW_CHARS] + "…[truncated]"
    return value


# ---------------------------------------------------------------------------
# Projection
# ---------------------------------------------------------------------------


@dataclass
class _Node:
    kind: str
    name: str
    started_at: datetime
    ended_at: datetime | None = None
    status: str = "ok"
    label: str | None = None
    attrs: dict[str, Any] = field(default_factory=dict)
    input: Any = None
    output: Any = None
    error: str | None = None
    children: list[_Node] = field(default_factory=list)
    instant: bool = False
    seq: int = 0

    def to_dict(self, t0: datetime, t_end: datetime) -> dict[str, Any]:
        end = self.started_at if self.instant else (self.ended_at or t_end)
        return {
            "id": f"{self.kind}-{self.seq}",
            "kind": self.kind,
            "name": self.name,
            "label": self.label,
            "status": self.status,
            "started_at": self.started_at.isoformat(),
            "ended_at": None if self.ended_at is None else self.ended_at.isoformat(),
            "offset_ms": _ms(self.started_at - t0),
            "duration_ms": max(0, _ms(end - self.started_at)),
            "instant": self.instant,
            "attrs": self.attrs,
            "input": self.input,
            "output": self.output,
            "error": self.error,
            "children": [child.to_dict(t0, t_end) for child in self.children],
        }


def _ms(delta: timedelta) -> int:
    return int(round(delta.total_seconds() * 1000))


class _Builder:
    """Walks one turn's events in order and hangs each node where it belongs."""

    def __init__(self, with_content: bool) -> None:
        self.with_content = with_content
        self.roots: list[_Node] = []
        self.models: dict[tuple[Any, Any], _Node] = {}
        self.tools: dict[tuple[Any, Any, Any], list[_Node]] = {}
        self.open_tools: list[_Node] = []
        self.steps: dict[str, list[_Node]] = {}
        self.last_step: dict[str, _Node] = {}
        self.phases: dict[tuple[Any, Any], _Node] = {}
        self.waits: dict[str, _Node] = {}
        self.query: Any = None

    # -- placing ----------------------------------------------------------

    def _executing_phase(self) -> _Node | None:
        for node in reversed(self.roots):
            if node.kind == "phase" and node.name == "executing":
                return node if node.ended_at is None else None
        return None

    def _parent_of_step(self, step_id: Any) -> _Node | None:
        if not isinstance(step_id, str):
            return None
        open_ones = self.steps.get(step_id)
        if open_ones:
            return open_ones[-1]
        return self.last_step.get(step_id)

    def _place(self, node: _Node, parent: _Node | None) -> None:
        (parent.children if parent is not None else self.roots).append(node)

    # -- content ----------------------------------------------------------

    def _content(self, node: _Node, *, input: Any = None, output: Any = None, error: Any = None) -> None:
        if not self.with_content:
            return
        node.input = _preview(input) if input is not None else None
        node.output = _preview(output) if output is not None else None
        if error is not None:
            node.error = error if isinstance(error, str) else str(error)

    # -- events -----------------------------------------------------------

    def add(self, event: Any) -> None:
        kind = str(event.type)
        payload: dict[str, Any] = event.payload if isinstance(event.payload, dict) else {}
        at = _aware(event.created_at)
        seq = int(event.seq)
        truncated = bool(event.truncated)

        def node(node_kind: str, name: str, **kw: Any) -> _Node:
            made = _Node(kind=node_kind, name=name, started_at=at, seq=seq, **kw)
            if truncated:
                made.attrs["truncated"] = True
            return made

        if kind == ce.MESSAGE_USER:
            if self.query is None and self.with_content:
                self.query = _preview(payload.get("content"))
            return
        if kind == ce.MODEL_STARTED:
            iteration = _number(payload.get("iteration"))
            made = node("model", "model", attrs={"iteration": iteration})
            self.models[(_key(payload.get("step_id")), iteration)] = made
            self._place(made, None)
            return
        if kind == ce.MODEL_FINISHED:
            iteration = _number(payload.get("iteration"))
            made_or_open = self.models.pop((_key(payload.get("step_id")), iteration), None)
            if made_or_open is None:
                made_or_open = node("model", "model", attrs={"iteration": iteration})
                self._place(made_or_open, None)
            made_or_open.ended_at = at
            if truncated:
                made_or_open.attrs["truncated"] = True
            self._content(made_or_open, output=payload.get("reasoning") or None)
            return
        if kind == ce.TOOL_STARTED:
            name = _tool_name(payload.get("tool_name"))
            step_id = payload.get("step_id")
            made = node(
                "tool",
                name,
                attrs={"iteration": _number(payload.get("iteration"))},
            )
            self._content(made, input=payload.get("tool_args"))
            key = (_key(step_id), _key(payload.get("iteration")), _key(payload.get("tool_name")))
            self.tools.setdefault(key, []).append(made)
            self.open_tools.append(made)
            self._place(made, self._parent_of_step(step_id))
            return
        if kind == ce.TOOL_FINISHED:
            step_id = payload.get("step_id")
            key = (_key(step_id), _key(payload.get("iteration")), _key(payload.get("tool_name")))
            waiting = self.tools.get(key)
            if waiting:
                made = waiting.pop(0)
            else:
                made = node(
                    "tool",
                    _tool_name(payload.get("tool_name")),
                    attrs={"iteration": _number(payload.get("iteration"))},
                )
                self._content(made, input=payload.get("tool_args"))
                self._place(made, self._parent_of_step(step_id))
            if made in self.open_tools:
                self.open_tools.remove(made)
            made.ended_at = at
            failed = payload.get("error") not in (None, "", False)
            made.status = "error" if failed else "ok"
            if truncated:
                made.attrs["truncated"] = True
            content_type = _ident(payload.get("content_type"))
            if content_type:
                made.attrs["content_type"] = content_type
            artifacts = payload.get("artifacts")
            if isinstance(artifacts, list) and artifacts:
                made.attrs["artifacts"] = len(artifacts)
            self._content(
                made,
                input=made.input if self.with_content else None,
                output=payload.get("observation"),
                error=payload.get("error") if failed else None,
            )
            return
        if kind == ce.STEP_STARTED:
            step_id = str(payload.get("step_id") or "step")[:64]
            made = node(
                "step",
                step_id,
                attrs={"step_type": _ident(payload.get("step_type"))},
            )
            if self.with_content and isinstance(payload.get("task"), str):
                made.label = _preview(payload["task"])
            self.steps.setdefault(step_id, []).append(made)
            self.last_step[step_id] = made
            self._place(made, self._executing_phase())
            return
        if kind == ce.STEP_FINISHED:
            step_id = str(payload.get("step_id") or "step")[:64]
            open_ones = self.steps.get(step_id)
            if open_ones:
                made = open_ones.pop(0)
            else:
                # Finished without starting: a step skipped or failed
                # because a step it depends on failed.
                made = node("step", step_id)
                if self.with_content and isinstance(payload.get("task"), str):
                    made.label = _preview(payload["task"])
                self.last_step[step_id] = made
                self._place(made, self._executing_phase())
            made.ended_at = at
            status = _ident(payload.get("status")) or "completed"
            made.status = {"completed": "ok", "failed": "error"}.get(status, status)
            usage = payload.get("usage")
            if isinstance(usage, dict):
                made.attrs["reported_usage"] = {
                    key: _number(usage.get(key))
                    for key in ("prompt_tokens", "completion_tokens", "total_tokens")
                }
            self._content(made, output=payload.get("result"))
            return
        if kind == ce.STEP_VERIFICATION:
            step_id = payload.get("step_id")
            made = node(
                "verification",
                _ident(payload.get("event")) or "verification",
                instant=True,
            )
            passed = payload.get("passed")
            if isinstance(passed, bool):
                made.attrs["passed"] = passed
                made.status = "ok" if passed else "error"
            self._place(made, self._parent_of_step(step_id))
            return
        if kind == ce.PHASE_CHANGED:
            self._phase(payload, node, at)
            return
        if kind in (ce.CONFIRMATION_REQUESTED, ce.QUESTION_ASKED):
            is_question = kind == ce.QUESTION_ASKED
            wait_id = str(payload.get("question_id" if is_question else "confirmation_id") or "")
            made = node(
                "question" if is_question else "confirmation",
                "question" if is_question else _tool_name(payload.get("tool_name")),
                status="waiting",
                attrs={
                    "kind": _ident(payload.get("kind")),
                    "mode": _ident(payload.get("mode")),
                },
            )
            if is_question:
                self._content(made, input=payload.get("questions"))
            else:
                self._content(made, input=payload.get("arguments"))
                if self.with_content and isinstance(payload.get("title"), str):
                    made.label = payload["title"]
            if wait_id:
                self.waits[wait_id] = made
            self._place(made, self._open_tool(payload.get("tool_name")))
            return
        if kind in (ce.CONFIRMATION_RESOLVED, ce.QUESTION_ANSWERED):
            is_question = kind == ce.QUESTION_ANSWERED
            wait_id = str(payload.get("question_id" if is_question else "confirmation_id") or "")
            waited = self.waits.pop(wait_id, None)
            if waited is None:
                return
            waited.ended_at = at
            decision = _ident(payload.get("status")) or "decided"
            waited.attrs["decision"] = decision
            waited.status = {"approved": "ok", "answered": "ok"}.get(decision, decision)
            if is_question:
                self._content(waited, input=waited.input, output=payload.get("answers"))
            return
        if kind == ce.CONTEXT_COMPACTED:
            made = node(
                "compaction",
                "compaction",
                instant=True,
                attrs={
                    "original_messages": _number(payload.get("original_messages")),
                    "kept_messages": _number(payload.get("kept_messages")),
                },
            )
            self._place(made, None)
            return
        if kind == ce.TURN_ERROR:
            made = node("error", "error", instant=True, status="error")
            code = _ident(payload.get("code")) or _ident(payload.get("error_code"))
            if code:
                made.attrs["code"] = code
            text = payload.get("detail") or payload.get("error") or payload.get("message")
            self._content(made, error=text if text else None)
            self._place(made, None)
            return
        if kind == ce.TURN_BLOCKED:
            made = node("blocked", "blocked", instant=True, status="error")
            for field_name in ("kind", "guardrail_name"):
                value = _ident(payload.get(field_name))
                if value:
                    made.attrs[field_name] = value
            self._content(made, output=payload.get("reason"))
            self._place(made, None)
            return
        if kind == ce.INJECT_ABSORBED:
            made = node("inject", "inject", instant=True)
            self._content(made, input=payload.get("content"))
            self._place(made, None)
            return
        if kind == ce.MESSAGE_ASSISTANT:
            start = self._last_end() or at
            made = _Node(kind="answer", name="answer", started_at=start, ended_at=at, seq=seq)
            if truncated:
                made.attrs["truncated"] = True
            self._content(made, output=payload.get("content"))
            self._place(made, None)
            return

    def _open_tool(self, tool_name: Any) -> _Node | None:
        for tool in reversed(self.open_tools):
            if tool_name is None or tool.name == tool_name:
                return tool
        return None

    def _last_end(self) -> datetime | None:
        ends = [n.ended_at or n.started_at for n in self.roots]
        return max(ends) if ends else None

    def _phase(self, payload: dict[str, Any], node: Any, at: datetime) -> None:
        name = _ident(payload.get("name")) or _ident(payload.get("phase")) or "phase"
        status = payload.get("status")
        round_num = _number(payload.get("round"))
        key = (name, round_num)
        if status == "start":
            made = node("phase", name, attrs={"round": round_num})
            self.phases[key] = made
            self._place(made, None)
            return
        if status == "done" and key in self.phases:
            made = self.phases.pop(key)
            made.ended_at = at
            for flag in ("achieved",):
                if isinstance(payload.get(flag), bool):
                    made.attrs[flag] = payload[flag]
            confidence = _number(payload.get("confidence"))
            if confidence is not None:
                made.attrs["confidence"] = confidence
            self._content(
                made,
                output=payload.get("steps") or payload.get("results") or payload.get("reasoning"),
            )
            return
        made = node("phase", name, instant=True, attrs={"round": round_num})
        total = _number(payload.get("total_tools"))
        if total is not None:
            made.attrs["total_tools"] = total
        self._place(made, None)


def _walk(nodes: Iterable[_Node]) -> Iterable[_Node]:
    for node in nodes:
        yield node
        yield from _walk(node.children)


def _union_ms(spans: list[tuple[datetime, datetime]]) -> int:
    """How long at least one of *spans* was running."""
    total = 0
    current: tuple[datetime, datetime] | None = None
    for start, end in sorted(spans):
        if current is None or start > current[1]:
            if current is not None:
                total += _ms(current[1] - current[0])
            current = (start, end)
        else:
            current = (current[0], max(current[1], end))
    if current is not None:
        total += _ms(current[1] - current[0])
    return total


def _usage(rows: Sequence[Any]) -> dict[str, Any] | None:
    """The ledger rows of a turn, summed per model and entry; ``None`` for none."""
    if not rows:
        return None
    grouped: dict[tuple[str | None, str], dict[str, Any]] = {}
    for row in rows:
        key = (row.model, row.entry)
        item = grouped.setdefault(
            key,
            {
                "model": row.model,
                "entry": row.entry,
                "prompt_tokens": None,
                "completion_tokens": None,
                "cache_read_tokens": None,
                "cache_creation_tokens": None,
                "total_tokens": 0,
                "estimated": False,
            },
        )
        for column in (
            "prompt_tokens",
            "completion_tokens",
            "cache_read_tokens",
            "cache_creation_tokens",
        ):
            value = getattr(row, column)
            if value is not None:
                item[column] = (item[column] or 0) + int(value)
        item["total_tokens"] += int(row.total_tokens or 0)
        item["estimated"] = item["estimated"] or bool(row.estimated)
    items = sorted(grouped.values(), key=lambda i: (-i["total_tokens"], str(i["model"])))
    return {"rows": items, "total_tokens": sum(i["total_tokens"] for i in items)}


def project_turn(
    events: Sequence[Any],
    usage_rows: Sequence[Any],
    *,
    with_content: bool,
    events_truncated: bool = False,
) -> dict[str, Any]:
    """One turn's events (in ``seq`` order) and ledger rows as a trace.

    *events* are rows of ``conversation_events`` or anything with their
    attributes. ``with_content=False`` leaves out every text the
    conversation produced; see the module's description.
    """
    ordered = sorted(events, key=lambda e: int(e.seq))
    builder = _Builder(with_content)
    started = next((e for e in ordered if e.type == ce.TURN_STARTED), None)
    ended = next((e for e in reversed(ordered) if e.type == ce.TURN_ENDED), None)
    head = started if started is not None else (ordered[0] if ordered else None)
    t0 = _aware(head.created_at) if head is not None else datetime.now(UTC)
    for event in ordered:
        builder.add(event)
    last_at = max((_aware(e.created_at) for e in ordered), default=t0)
    t_end = _aware(ended.created_at) if ended is not None else last_at
    nodes = builder.roots
    # What never finished: cut off when the turn ended (or its log did).
    for node in _walk(nodes):
        if not node.instant and node.ended_at is None and node.status in ("ok", "waiting"):
            node.status = "unfinished"

    start_payload = started.payload if started is not None and isinstance(started.payload, dict) else {}
    end_payload = ended.payload if ended is not None and isinstance(ended.payload, dict) else {}

    every = list(_walk(nodes))

    def spans(*kinds: str) -> list[tuple[datetime, datetime]]:
        return [
            (n.started_at, n.ended_at or t_end)
            for n in every
            if n.kind in kinds and not n.instant
        ]

    return {
        "turn_id": head.turn_id if head is not None else None,
        "mode": _ident(start_payload.get("mode")),
        "agent_id": _ident(start_payload.get("agent_id")),
        "started_at": t0.isoformat(),
        "ended_at": t_end.isoformat() if ended is not None else None,
        "duration_ms": max(0, _ms(t_end - t0)),
        "outcome": _ident(end_payload.get("reason")),
        "event_count": len(ordered),
        "events_truncated": events_truncated,
        "max_events": MAX_TRACE_EVENTS,
        "content_included": with_content,
        "query": builder.query,
        "counts": {
            "model_steps": sum(1 for n in every if n.kind == "model"),
            "plan_steps": sum(1 for n in every if n.kind == "step"),
            "tool_calls": sum(1 for n in every if n.kind == "tool"),
            "tool_errors": sum(1 for n in every if n.kind == "tool" and n.status == "error"),
            "errors": sum(1 for n in every if n.kind in ("error", "blocked")),
            "waits": sum(1 for n in every if n.kind in ("confirmation", "question")),
        },
        "breakdown": {
            "model_ms": _union_ms(spans("model")),
            "tool_ms": _union_ms(spans("tool")),
            "wait_ms": _union_ms(spans("confirmation", "question")),
            "answer_ms": _union_ms(spans("answer")),
        },
        "usage": _usage(usage_rows),
        "nodes": [node.to_dict(t0, t_end) for node in nodes],
    }


# ---------------------------------------------------------------------------
# Reading one turn
# ---------------------------------------------------------------------------


async def _turn_events(
    db: AsyncSession, conversation_id: str, turn_id: str
) -> tuple[list[Any], bool]:
    """The turn's events in ``seq`` order, at most :data:`MAX_TRACE_EVENTS`."""
    own = list(
        (
            await db.execute(
                select(ConversationEvent)
                .where(
                    ConversationEvent.turn_id == turn_id,
                    ConversationEvent.conversation_id == conversation_id,
                )
                .order_by(ConversationEvent.seq)
                .limit(MAX_TRACE_EVENTS + 1)
            )
        )
        .scalars()
        .all()
    )
    if not own:
        return [], False
    truncated = len(own) > MAX_TRACE_EVENTS
    own = own[:MAX_TRACE_EVENTS]
    first_seq, last_seq = own[0].seq, own[-1].seq
    loose = list(
        (
            await db.execute(
                select(ConversationEvent)
                .where(
                    ConversationEvent.conversation_id == conversation_id,
                    ConversationEvent.seq > first_seq,
                    ConversationEvent.seq < last_seq,
                    ConversationEvent.turn_id.is_(None),
                    ConversationEvent.type.in_(_LOOSE_TYPES),
                )
                .order_by(ConversationEvent.seq)
                .limit(MAX_TRACE_EVENTS)
            )
        )
        .scalars()
        .all()
    )
    merged = sorted(own + loose, key=lambda e: e.seq)
    if len(merged) > MAX_TRACE_EVENTS:
        merged, truncated = merged[:MAX_TRACE_EVENTS], True
    return merged, truncated


async def _usage_rows(db: AsyncSession, turn_ids: Sequence[str]) -> list[Any]:
    if not turn_ids:
        return []
    return list(
        (
            await db.execute(
                select(UsageLedger).where(
                    UsageLedger.turn_id.in_(list(turn_ids)),
                    UsageLedger.kind == "usage",
                )
            )
        )
        .scalars()
        .all()
    )


async def load_turn_trace(
    db: AsyncSession,
    conversation_id: str,
    turn_id: str,
    *,
    with_content: bool,
    org_id: str | None = None,
) -> dict[str, Any] | None:
    """The trace of one turn, or ``None`` when the conversation has no such turn.

    With *org_id*, also ``None`` unless the turn ran through that
    organization (``turn.started`` names it).
    """
    events, truncated = await _turn_events(db, conversation_id, turn_id)
    if not events:
        return None
    if org_id is not None:
        started = next((e for e in events if e.type == ce.TURN_STARTED), None)
        payload = started.payload if started is not None and isinstance(started.payload, dict) else {}
        if payload.get("org_id") != org_id:
            return None
    trace = project_turn(
        events,
        await _usage_rows(db, [turn_id]),
        with_content=with_content,
        events_truncated=truncated,
    )
    trace["conversation_id"] = conversation_id
    return trace


# ---------------------------------------------------------------------------
# Lists of turns
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TurnFilter:
    """Which turns to list. Every field narrows; an empty one does not."""

    since: datetime | None = None
    until: datetime | None = None
    conversation_id: str | None = None
    # Text in the user's name or address / the agent's name.
    user: str | None = None
    agent: str | None = None
    errored: bool | None = None
    min_duration_ms: int | None = None
    # Only turns that ran through this organization; the user filter then
    # matches its members only.
    org_id: str | None = None


@dataclass
class TurnPage:
    items: list[dict[str, Any]]
    total: int


def _seconds_between(dialect: str, start: Any, end: Any) -> Any:
    if dialect == "sqlite":
        return (func.julianday(end) - func.julianday(start)) * 86400.0
    return func.extract("epoch", end - start)


def _errored_clause(started: Any) -> Any:
    """The turn of *started* reported an error, or one of its tool calls failed."""
    event = aliased(ConversationEvent)
    return exists(
        select(event.id).where(
            event.turn_id == started.turn_id,
            or_(
                event.type == ce.TURN_ERROR,
                and_(
                    event.type == ce.TOOL_FINISHED,
                    event.payload["error"].as_string().is_not(None),
                    event.payload["error"].as_string() != "",
                ),
            ),
        )
    )


def _like(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


async def list_turns(
    db: AsyncSession, filters: TurnFilter, *, offset: int, limit: int
) -> TurnPage:
    """Turns newest first, with what a list shows of each (no conversation text)."""
    started = aliased(ConversationEvent)
    ended = aliased(ConversationEvent)
    dialect = db.get_bind().dialect.name
    clauses: list[Any] = [started.type == ce.TURN_STARTED, started.turn_id.is_not(None)]
    if filters.since is not None:
        clauses.append(started.created_at >= filters.since)
    if filters.until is not None:
        clauses.append(started.created_at < filters.until)
    if filters.conversation_id is not None:
        clauses.append(started.conversation_id == filters.conversation_id)
    if filters.org_id is not None:
        clauses.append(started.payload["org_id"].as_string() == filters.org_id)
    if filters.user:
        users = select(User.id).where(
            or_(
                User.username.ilike(_like(filters.user), escape="\\"),
                User.email.ilike(_like(filters.user), escape="\\"),
            )
        )
        if filters.org_id is not None:
            users = users.join(OrgMembership, OrgMembership.user_id == User.id).where(
                OrgMembership.org_id == filters.org_id
            )
        clauses.append(
            started.conversation_id.in_(
                select(Conversation.id).where(Conversation.user_id.in_(users))
            )
        )
    if filters.agent:
        agents = select(Agent.id).where(Agent.name.ilike(_like(filters.agent), escape="\\"))
        clauses.append(
            started.conversation_id.in_(
                select(Conversation.id).where(Conversation.agent_id.in_(agents))
            )
        )
    if filters.errored is True:
        clauses.append(_errored_clause(started))
    elif filters.errored is False:
        clauses.append(~_errored_clause(started))
    if filters.min_duration_ms:
        clauses.append(ended.id.is_not(None))
        clauses.append(
            _seconds_between(dialect, started.created_at, ended.created_at)
            >= filters.min_duration_ms / 1000.0
        )

    base = (
        select(
            started.conversation_id,
            started.turn_id,
            started.created_at,
            started.payload["mode"].as_string().label("mode"),
            ended.created_at.label("ended_at"),
            ended.payload["reason"].as_string().label("reason"),
        )
        # No join to ``conversations`` here: with a period of many turns
        # PostgreSQL misjudges the row count of the join below and loops
        # over the whole table. The owners are read for the page alone.
        .outerjoin(
            ended,
            and_(
                ended.turn_id == started.turn_id,
                ended.conversation_id == started.conversation_id,
                ended.type == ce.TURN_ENDED,
            ),
        )
        .where(*clauses)
    )
    total = int(
        (await db.execute(select(func.count()).select_from(base.subquery()))).scalar_one() or 0
    )
    rows = (
        await db.execute(
            base.order_by(started.created_at.desc(), started.seq.desc()).offset(offset).limit(limit)
        )
    ).all()
    if not rows:
        return TurnPage(items=[], total=total)

    turn_ids = [str(r.turn_id) for r in rows]
    counted = (
        await db.execute(
            select(
                ConversationEvent.turn_id,
                ConversationEvent.type,
                func.count(),
                func.sum(
                    case(
                        (
                            and_(
                                ConversationEvent.type == ce.TOOL_FINISHED,
                                ConversationEvent.payload["error"].as_string().is_not(None),
                                ConversationEvent.payload["error"].as_string() != "",
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ),
            )
            .where(
                ConversationEvent.turn_id.in_(turn_ids),
                ConversationEvent.type.in_(
                    (
                        ce.MODEL_STARTED,
                        ce.STEP_STARTED,
                        ce.TOOL_STARTED,
                        ce.TOOL_FINISHED,
                        ce.TURN_ERROR,
                    )
                ),
            )
            .group_by(ConversationEvent.turn_id, ConversationEvent.type)
        )
    ).all()
    counts: dict[str, dict[str, int]] = {}
    for turn_id, event_type, number, failed in counted:
        per_turn = counts.setdefault(str(turn_id), {})
        per_turn[str(event_type)] = int(number or 0)
        if event_type == ce.TOOL_FINISHED:
            per_turn["tool_errors"] = int(failed or 0)

    tokens: dict[str, int] = {}
    for turn_id, total_tokens in (
        await db.execute(
            select(UsageLedger.turn_id, func.sum(UsageLedger.total_tokens))
            .where(UsageLedger.turn_id.in_(turn_ids), UsageLedger.kind == "usage")
            .group_by(UsageLedger.turn_id)
        )
    ).all():
        tokens[str(turn_id)] = int(total_tokens or 0)

    owners = {
        str(conversation_id): (user_id, agent_id)
        for conversation_id, user_id, agent_id in (
            await db.execute(
                select(Conversation.id, Conversation.user_id, Conversation.agent_id).where(
                    Conversation.id.in_({str(r.conversation_id) for r in rows})
                )
            )
        ).all()
    }

    items: list[dict[str, Any]] = []
    for r in rows:
        user_id, agent_id = owners.get(str(r.conversation_id), (None, None))
        turn_id = str(r.turn_id)
        start = _aware(r.created_at)
        end = _aware(r.ended_at) if r.ended_at is not None else None
        per_turn = counts.get(turn_id, {})
        tool_errors = per_turn.get("tool_errors", 0)
        errors = per_turn.get(ce.TURN_ERROR, 0)
        items.append(
            {
                "conversation_id": str(r.conversation_id),
                "turn_id": turn_id,
                "started_at": start.isoformat(),
                "ended_at": end.isoformat() if end is not None else None,
                "duration_ms": max(0, _ms(end - start)) if end is not None else None,
                "mode": _ident(r.mode),
                "outcome": _ident(r.reason),
                "user_id": user_id,
                "agent_id": agent_id,
                "model_steps": per_turn.get(ce.MODEL_STARTED, 0),
                "plan_steps": per_turn.get(ce.STEP_STARTED, 0),
                "tool_calls": per_turn.get(ce.TOOL_STARTED, 0),
                "tool_errors": tool_errors,
                "errored": bool(errors or tool_errors),
                "total_tokens": tokens.get(turn_id),
            }
        )
    return TurnPage(items=items, total=total)


async def assistant_messages(db: AsyncSession, turn_ids: Sequence[str]) -> dict[str, list[str]]:
    """The ids of the assistant messages each turn wrote."""
    if not turn_ids:
        return {}
    found: dict[str, list[str]] = {}
    rows = (
        await db.execute(
            select(
                ConversationEvent.turn_id,
                ConversationEvent.payload["message_id"].as_string(),
            )
            .where(
                ConversationEvent.turn_id.in_(list(turn_ids)),
                ConversationEvent.type == ce.MESSAGE_ASSISTANT,
            )
            .order_by(ConversationEvent.seq)
        )
    ).all()
    for turn_id, message_id in rows:
        if message_id:
            found.setdefault(str(turn_id), []).append(str(message_id))
    return found


async def labels(
    db: AsyncSession,
    items: Sequence[dict[str, Any]],
    *,
    org_id: str | None = None,
) -> None:
    """Add ``user_label`` and ``agent_name`` to each listed turn, in place.

    With *org_id* a user is named only when they are a member of that
    organization, as the organization's audit records name callers.
    """
    user_ids = {i["user_id"] for i in items if i.get("user_id")}
    agent_ids = {i["agent_id"] for i in items if i.get("agent_id")}
    names: dict[str, str] = {}
    if user_ids:
        query = select(User.id, User.username, User.email).where(User.id.in_(user_ids))
        if org_id is not None:
            query = query.join(OrgMembership, OrgMembership.user_id == User.id).where(
                OrgMembership.org_id == org_id
            )
        names = {
            str(uid): str(username or email or "")
            for uid, username, email in (await db.execute(query)).all()
        }
    agents: dict[str, str] = {}
    if agent_ids:
        agents = {
            str(aid): str(name)
            for aid, name in (
                await db.execute(select(Agent.id, Agent.name).where(Agent.id.in_(agent_ids)))
            ).all()
        }
    for item in items:
        item["user_label"] = names.get(item.get("user_id") or "")
        if org_id is not None and item["user_label"] is None:
            item["user_id"] = None
        item["agent_name"] = agents.get(item.get("agent_id") or "")
