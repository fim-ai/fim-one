"""Turn traces: one chat turn's events as a tree of timed nodes.

The conversation event log (:mod:`fim_one.core.conversation_events`) is
the only source; nothing is stored here. A turn is the events that carry
one ``turn_id``, plus the events written by other requests in the middle
of it (a confirmation decided, a question answered), which carry none
and are taken by their place in the conversation's sequence.

What a node is made of:

- ``model``: ``model.started`` to ``model.finished`` (one step of the
  ReAct loop, by its iteration).
- ``tool``: ``tool.started`` to ``tool.finished`` (by the call's id when
  the events carry one; otherwise by step, iteration and tool name, first
  in first out). ``tool.progress`` in between sets how far along it is.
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

import math
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import String, all_, and_, any_, bindparam, case, func, or_, select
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
# A short identifier an event carries (an error code, a status). The
# conversation's owner is shown one when it looks like one; anyone else
# only when it is one of the values the server itself writes (below),
# since a step id, a tool name or an error code can be text a model or a
# remote server produced.
_IDENTIFIER = re.compile(r"[A-Za-z0-9_.:\-]{1,64}")
_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")

# The values the server writes, by field.
TURN_MODES = frozenset({"react", "dag"})
OUTCOMES = frozenset(
    {
        ce.REASON_COMPLETED,
        ce.REASON_FAILED,
        ce.REASON_BLOCKED,
        ce.REASON_INTERRUPTED,
        ce.REASON_CANCELLED,
    }
)
# Why the platform closed a turn (``turn.ended`` ``closed_because``).
CLOSE_REASONS = frozenset(
    {"process_lost", "user_disabled", "agent_unavailable", "time_limit", "server_stopped"}
)
PHASE_NAMES = frozenset(
    {"planning", "executing", "analyzing", "replanning", "checkpoint_resume", "selecting_tools", "done"}
)
STEP_STATUSES = frozenset({"completed", "failed", "skipped", "running"})
STEP_TYPES = frozenset({"react", "llm_direct"})
VERIFICATION_EVENTS = frozenset(
    {"verifying", "verification", "re_verification", "citation_verification"}
)
DECISIONS = frozenset({"approved", "rejected", "expired", "answered", "dismissed"})
REQUEST_KINDS = frozenset({"confirmation", "user_question", "workflow_approval"})
REQUEST_MODES = frozenset({"channel", "inline"})
ERROR_CODES = frozenset({"AGENT_ERROR", "QUOTA_EXCEEDED", "structured_output_failed", "turn_failed"})
CONTENT_TYPES = frozenset({"text", "html", "markdown", "json"})
GUARDRAIL_KINDS = frozenset({"input", "output"})
TOOL_SOURCES = frozenset({ce.TOOL_BUILTIN, ce.TOOL_MCP, ce.TOOL_CONNECTOR, ce.TOOL_UNREGISTERED})
# What a tool is called for an organization when its own name is not shown.
_TOOL_KIND_NAMES = {ce.TOOL_MCP: "mcp tool", ce.TOOL_CONNECTOR: "connector action"}


def _guardrail_names() -> frozenset[str]:
    """The names of the guardrails the platform ships (the only ones a turn can name)."""
    from fim_one.core.agent import builtin_guardrails as guardrails

    return frozenset(
        str(getattr(cls, "name", ""))
        for registry in (guardrails._INPUT_REGISTRY, guardrails._OUTPUT_REGISTRY)
        for cls in registry.values()
    )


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
    """A finite number, or ``None`` (``NaN`` and infinities are no data)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float) and math.isfinite(value):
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
    # What the node is matched by while the events are walked (a tool's or
    # a phase's own name); never sent.
    raw: str = ""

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
            "offset_ms": max(0, _ms(self.started_at - t0)),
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

    def __init__(self, with_content: bool, org_view: bool = False) -> None:
        self.with_content = with_content
        self.org_view = org_view
        self.step_numbers: dict[str, int] = {}
        self.guardrails = _guardrail_names()
        self.roots: list[_Node] = []
        self.models: dict[tuple[Any, Any], _Node] = {}
        self.tools: dict[tuple[Any, Any, Any], list[_Node]] = {}
        self.tool_calls: dict[tuple[Any, str], _Node] = {}
        self.open_tools: list[_Node] = []
        self.steps: dict[str, list[_Node]] = {}
        self.last_step: dict[str, _Node] = {}
        self.phases: dict[tuple[Any, Any], _Node] = {}
        self.waits: dict[str, _Node] = {}
        self.query: Any = None

    # -- placing ----------------------------------------------------------

    def _executing_phase(self) -> _Node | None:
        for node in reversed(self.roots):
            if node.kind == "phase" and node.raw == "executing":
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

    # -- what a reader other than the owner is shown ---------------------

    def _value(self, value: Any, allowed: frozenset[str]) -> str | None:
        """*value* when it is an identifier and, for anyone but the owner, one the server writes."""
        found = _ident(value)
        if found is None or self.with_content or found in allowed:
            return found
        return None

    def _step_name(self, step_id: str) -> str:
        """A plan step's id for its owner; ``step N`` (order of appearance) for anyone else."""
        number = self.step_numbers.setdefault(step_id, len(self.step_numbers) + 1)
        return step_id if self.with_content else f"step {number}"

    def _tool_display(self, name: Any, source: Any) -> str:
        """A tool's name, or what it is called when its own name is not shown.

        The owner sees every name. Anyone else sees the name of a tool the
        platform ships; the name of an MCP server's tool or a connector's
        action to a platform administrator, and the kind of tool to an
        organization; and ``tool`` for a name that is not one of the
        turn's tools (a model can make one up) or a call logged before
        events said where the tool came from.
        """
        if self.with_content:
            return _tool_name(name)
        if source == ce.TOOL_BUILTIN:
            return _tool_name(name)
        if source in _TOOL_KIND_NAMES:
            return _TOOL_KIND_NAMES[str(source)] if self.org_view else _tool_name(name)
        return "tool"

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
            source = self._value(payload.get("tool_source"), TOOL_SOURCES)
            step_id = payload.get("step_id")
            made = node(
                "tool",
                self._tool_display(payload.get("tool_name"), source),
                attrs={"iteration": _number(payload.get("iteration")), "source": source},
                raw=str(payload.get("tool_name")),
            )
            self._content(made, input=payload.get("tool_args"))
            call_id = _ident(payload.get("tool_call_id"))
            if call_id is not None:
                self.tool_calls[(_key(step_id), call_id)] = made
            else:
                key = (_key(step_id), _key(payload.get("iteration")), _key(payload.get("tool_name")))
                self.tools.setdefault(key, []).append(made)
            self.open_tools.append(made)
            self._place(made, self._parent_of_step(step_id))
            return
        if kind == ce.TOOL_PROGRESS:
            call_id = _ident(payload.get("tool_call_id"))
            running = (
                self.tool_calls.get((_key(payload.get("step_id")), call_id))
                if call_id is not None
                else self._open_tool(payload.get("tool_name"))
            )
            if running is None:
                return
            running.attrs["progress_events"] = int(running.attrs.get("progress_events", 0)) + 1
            fraction = _number(payload.get("fraction"))
            if fraction is not None:
                running.attrs["progress"] = fraction
            return
        if kind == ce.TOOL_FINISHED:
            step_id = payload.get("step_id")
            call_id = _ident(payload.get("tool_call_id"))
            key = (_key(step_id), _key(payload.get("iteration")), _key(payload.get("tool_name")))
            waiting = self.tools.get(key)
            by_id = (
                self.tool_calls.pop((_key(step_id), call_id), None)
                if call_id is not None
                else None
            )
            if by_id is not None:
                made = by_id
            elif waiting:
                made = waiting.pop(0)
            else:
                source = self._value(payload.get("tool_source"), TOOL_SOURCES)
                made = node(
                    "tool",
                    self._tool_display(payload.get("tool_name"), source),
                    attrs={"iteration": _number(payload.get("iteration")), "source": source},
                    raw=str(payload.get("tool_name")),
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
            content_type = self._value(payload.get("content_type"), CONTENT_TYPES)
            if content_type:
                made.attrs["content_type"] = content_type
            artifacts = payload.get("artifacts")
            if isinstance(artifacts, list) and artifacts:
                made.attrs["artifacts"] = len(artifacts)
            # How the call ran (the tool pipeline): figures, no content.
            retries = _number(payload.get("retries"))
            if retries:
                made.attrs["retries"] = retries
            if payload.get("timed_out") is True:
                made.attrs["timed_out"] = True
            if payload.get("cancelled") is True:
                made.attrs["cancelled"] = True
                made.status = "cancelled"
            result_chars = _number(payload.get("result_chars"))
            if result_chars is not None:
                made.attrs["result_chars"] = result_chars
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
                self._step_name(step_id),
                attrs={"step_type": self._value(payload.get("step_type"), STEP_TYPES)},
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
                made = node("step", self._step_name(step_id))
                if self.with_content and isinstance(payload.get("task"), str):
                    made.label = _preview(payload["task"])
                self.last_step[step_id] = made
                self._place(made, self._executing_phase())
            made.ended_at = at
            status = self._value(payload.get("status"), STEP_STATUSES) or "completed"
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
                self._value(payload.get("event"), VERIFICATION_EVENTS) or "verification",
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
            parent = self._open_tool(payload.get("tool_name"))
            if is_question:
                wait_name = "question"
            elif self.with_content:
                wait_name = _tool_name(payload.get("tool_name"))
            else:
                # Named as the call it holds up is named for this reader.
                wait_name = parent.name if parent is not None else "tool"
            made = node(
                "question" if is_question else "confirmation",
                wait_name,
                status="waiting",
                attrs={
                    "kind": self._value(payload.get("kind"), REQUEST_KINDS),
                    "mode": self._value(payload.get("mode"), REQUEST_MODES),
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
            self._place(made, parent)
            return
        if kind in (ce.CONFIRMATION_RESOLVED, ce.QUESTION_ANSWERED):
            is_question = kind == ce.QUESTION_ANSWERED
            wait_id = str(payload.get("question_id" if is_question else "confirmation_id") or "")
            waited = self.waits.pop(wait_id, None)
            if waited is None:
                return
            waited.ended_at = at
            decision = self._value(payload.get("status"), DECISIONS) or "decided"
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
            code = self._value(payload.get("code"), ERROR_CODES) or self._value(
                payload.get("error_code"), ERROR_CODES
            )
            if code:
                made.attrs["code"] = code
            text = payload.get("detail") or payload.get("error") or payload.get("message")
            self._content(made, error=text if text else None)
            self._place(made, None)
            return
        if kind == ce.TURN_BLOCKED:
            made = node("blocked", "blocked", instant=True, status="error")
            for field_name, allowed in (
                ("kind", GUARDRAIL_KINDS),
                ("guardrail_name", self.guardrails),
            ):
                value = self._value(payload.get(field_name), allowed)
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
            if tool_name is None or tool.raw == tool_name:
                return tool
        return None

    def _last_end(self) -> datetime | None:
        ends = [n.ended_at or n.started_at for n in self.roots]
        return max(ends) if ends else None

    def _phase(self, payload: dict[str, Any], node: Any, at: datetime) -> None:
        raw = _ident(payload.get("name")) or _ident(payload.get("phase")) or "phase"
        name = raw if (self.with_content or raw in PHASE_NAMES) else "phase"
        status = payload.get("status")
        round_num = _number(payload.get("round"))
        key = (raw, round_num)
        if status == "start":
            made = node("phase", name, attrs={"round": round_num}, raw=raw)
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
        made = node("phase", name, instant=True, attrs={"round": round_num}, raw=raw)
        total = _number(payload.get("total_tools"))
        if total is not None:
            made.attrs["total_tools"] = total
        self._place(made, None)


def _agent_id(value: Any, with_content: bool) -> str | None:
    """The agent a turn ran through: for anyone but the owner, only an id the server wrote."""
    found = _ident(value)
    if found is None or with_content or _UUID.fullmatch(found):
        return found
    return None


def _walk(nodes: Iterable[_Node]) -> Iterable[_Node]:
    for node in nodes:
        yield node
        yield from _walk(node.children)


def _union_ms(spans: list[tuple[datetime, datetime]], t0: datetime) -> int:
    """How long at least one of *spans* was running, counted from *t0* on.

    A span that starts before the turn, or ends before it starts (clocks of
    two processes), counts from *t0* and for no less than nothing.
    """
    total = 0
    current: tuple[datetime, datetime] | None = None
    clamped = []
    for start, end in spans:
        start = max(start, t0)
        clamped.append((start, max(end, start)))
    for start, end in sorted(clamped):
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
    org_view: bool = False,
    events_truncated: bool = False,
) -> dict[str, Any]:
    """One turn's events (in ``seq`` order) and ledger rows as a trace.

    *events* are rows of ``conversation_events`` or anything with their
    attributes. ``with_content=False`` leaves out every text the
    conversation produced, and names only what the server itself writes;
    *org_view* (with it) also leaves out the names of MCP tools and
    connector actions. See the module's description.
    """
    ordered = sorted(events, key=lambda e: int(e.seq))
    builder = _Builder(with_content, org_view)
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
        "mode": builder._value(start_payload.get("mode"), TURN_MODES),
        "agent_id": _agent_id(start_payload.get("agent_id"), with_content),
        "started_at": t0.isoformat(),
        "ended_at": t_end.isoformat() if ended is not None else None,
        "duration_ms": max(0, _ms(t_end - t0)),
        "outcome": builder._value(end_payload.get("reason"), OUTCOMES),
        "closed_because": builder._value(end_payload.get("closed_because"), CLOSE_REASONS),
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
            "model_ms": _union_ms(spans("model"), t0),
            "tool_ms": _union_ms(spans("tool"), t0),
            "wait_ms": _union_ms(spans("confirmation", "question"), t0),
            "answer_ms": _union_ms(spans("answer"), t0),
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
    organization (``turn.started`` names it) and the conversation's owner
    is a member of it: an organization does not open a non-member's turns,
    whose list rows carry no conversation to open them by.
    """
    if org_id is not None and not await _owner_is_member(db, conversation_id, org_id):
        return None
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
        org_view=org_id is not None,
        events_truncated=truncated,
    )
    trace["conversation_id"] = conversation_id
    return trace


async def _owner_is_member(db: AsyncSession, conversation_id: str, org_id: str) -> bool:
    found = (
        await db.execute(
            select(Conversation.id)
            .join(
                OrgMembership,
                and_(
                    OrgMembership.user_id == Conversation.user_id,
                    OrgMembership.org_id == org_id,
                ),
            )
            .where(Conversation.id == conversation_id)
        )
    ).first()
    return found is not None


async def turn_of_message(db: AsyncSession, conversation_id: str, message_id: str) -> str | None:
    """The turn that wrote assistant message *message_id* of the conversation."""
    found = (
        await db.execute(
            select(ConversationEvent.turn_id)
            .where(
                ConversationEvent.conversation_id == conversation_id,
                ConversationEvent.type == ce.MESSAGE_ASSISTANT,
                ConversationEvent.payload["message_id"].as_string() == message_id,
                ConversationEvent.turn_id.is_not(None),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    return str(found) if found is not None else None


# ---------------------------------------------------------------------------
# Lists of turns
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TurnFilter:
    """Which turns to list. Every field narrows; an empty one does not."""

    since: datetime | None = None
    until: datetime | None = None
    conversation_id: str | None = None
    turn_id: str | None = None
    # Text in the user's name or address / the name of the agent the turn
    # ran through (``turn.started``, not the conversation's agent).
    user: str | None = None
    agent: str | None = None
    errored: bool | None = None
    min_duration_ms: int | None = None
    # Only turns that ran through this organization; the user filter then
    # matches its members only, the agent filter its agents only.
    org_id: str | None = None


# A list counts its turns up to this many; past it the total says "more".
COUNT_CAP = 10_000


@dataclass
class TurnPage:
    items: list[dict[str, Any]]
    # At most :data:`COUNT_CAP`; ``capped`` says there are more.
    total: int
    capped: bool = False


def _seconds_between(dialect: str, start: Any, end: Any) -> Any:
    if dialect == "sqlite":
        return (func.julianday(end) - func.julianday(start)) * 86400.0
    return func.extract("epoch", end - start)


def _errored_turns(filters: TurnFilter) -> Any:
    """The ids of the turns that reported an error or had a tool call fail.

    A set read once, by the event types' index over the same period (an
    error is logged after its turn started), not a lookup per listed turn:
    PostgreSQL misjudges how many turns such a lookup keeps and runs one
    for every turn of the period before it can pick the newest.
    """
    failed = aliased(ConversationEvent)
    bounds: list[Any] = [failed.turn_id.is_not(None)]
    if filters.since is not None:
        bounds.append(failed.created_at >= filters.since)
    if filters.conversation_id is not None:
        bounds.append(failed.conversation_id == filters.conversation_id)
    return select(failed.turn_id).distinct().where(
        *bounds,
        or_(
            failed.type == ce.TURN_ERROR,
            and_(
                failed.type == ce.TOOL_FINISHED,
                failed.payload["error"].as_string().is_not(None),
                failed.payload["error"].as_string() != "",
            ),
        ),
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
    if filters.turn_id is not None:
        clauses.append(started.turn_id == filters.turn_id)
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
        if filters.org_id is not None:
            agents = agents.where(Agent.org_id == filters.org_id)
        clauses.append(started.payload["agent_id"].as_string().in_(agents))
    if filters.errored is not None:
        # The period's failed turns are read once and handed back as a
        # value: as a subquery or a correlated test, PostgreSQL either looks
        # one up per turn of the period or hashes it against every turn
        # before it can pick the newest. Given an array it walks the turns
        # newest first and stops at the page.
        failed = [str(t) for t in (await db.execute(_errored_turns(filters))).scalars().all()]
        if dialect == "postgresql":
            from sqlalchemy.dialects.postgresql import ARRAY

            array = bindparam("failed_turns", failed, type_=ARRAY(String(36)))
            clauses.append(
                started.turn_id == any_(array) if filters.errored else started.turn_id != all_(array)
            )
        else:
            clauses.append(
                started.turn_id.in_(failed) if filters.errored else started.turn_id.not_in(failed)
            )
    if filters.min_duration_ms:
        clauses.append(
            _seconds_between(dialect, started.created_at, ended.created_at)
            >= filters.min_duration_ms / 1000.0
        )

    # Only plain columns: what the payload says of a turn is read for the
    # page alone, not for every turn of the period the sort has to see.
    base = select(
        started.id,
        started.conversation_id,
        started.turn_id,
        started.created_at,
    )
    # No join to ``conversations`` here: with a period of many turns
    # PostgreSQL misjudges the row count of that join and loops over the
    # whole table. The owners, like the ends of the turns, are read for the
    # page alone; the end is joined only to filter by duration, since
    # joining it for every turn of the period costs one lookup per turn
    # before the newest ones can be picked.
    if filters.min_duration_ms:
        base = base.join(
            ended,
            and_(
                ended.turn_id == started.turn_id,
                ended.conversation_id == started.conversation_id,
                ended.type == ce.TURN_ENDED,
            ),
        )
    base = base.where(*clauses)
    counted_rows = base.with_only_columns(started.id).limit(COUNT_CAP + 1).subquery()
    total = int(
        (await db.execute(select(func.count()).select_from(counted_rows))).scalar_one() or 0
    )
    capped = total > COUNT_CAP
    total = min(total, COUNT_CAP)
    rows = (
        await db.execute(
            base.order_by(started.created_at.desc(), started.seq.desc()).offset(offset).limit(limit)
        )
    ).all()
    if not rows:
        return TurnPage(items=[], total=total, capped=capped)

    turn_ids = [str(r.turn_id) for r in rows]
    heads = {
        str(event_id): (mode, agent_id)
        for event_id, mode, agent_id in (
            await db.execute(
                select(
                    ConversationEvent.id,
                    ConversationEvent.payload["mode"].as_string(),
                    ConversationEvent.payload["agent_id"].as_string(),
                ).where(ConversationEvent.id.in_([str(r.id) for r in rows]))
            )
        ).all()
    }
    ends = {
        str(turn_id): (created_at, reason)
        for turn_id, created_at, reason in (
            await db.execute(
                select(
                    ConversationEvent.turn_id,
                    ConversationEvent.created_at,
                    ConversationEvent.payload["reason"].as_string(),
                ).where(
                    ConversationEvent.turn_id.in_(turn_ids),
                    ConversationEvent.type == ce.TURN_ENDED,
                )
            )
        ).all()
    }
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
        str(conversation_id): user_id
        for conversation_id, user_id in (
            await db.execute(
                select(Conversation.id, Conversation.user_id).where(
                    Conversation.id.in_({str(r.conversation_id) for r in rows})
                )
            )
        ).all()
    }

    items: list[dict[str, Any]] = []
    for r in rows:
        user_id = owners.get(str(r.conversation_id))
        mode, agent_id = heads.get(str(r.id), (None, None))
        turn_id = str(r.turn_id)
        start = _aware(r.created_at)
        ended_at, reason = ends.get(turn_id, (None, None))
        end = _aware(ended_at) if ended_at is not None else None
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
                "mode": mode if mode in TURN_MODES else None,
                "outcome": reason if reason in OUTCOMES else None,
                "user_id": user_id,
                "agent_id": _agent_id(agent_id, False),
                "model_steps": per_turn.get(ce.MODEL_STARTED, 0),
                "plan_steps": per_turn.get(ce.STEP_STARTED, 0),
                "tool_calls": per_turn.get(ce.TOOL_STARTED, 0),
                "tool_errors": tool_errors,
                "errored": bool(errors or tool_errors),
                "total_tokens": tokens.get(turn_id),
            }
        )
    return TurnPage(items=items, total=total, capped=capped)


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
    organization, as the organization's audit records name callers; the
    turn of anyone else carries neither their id nor its conversation's
    (so their turns cannot be told apart as one person's), and cannot be
    opened. An agent is named only when it belongs to the organization.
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
                await db.execute(
                    select(Agent.id, Agent.name).where(
                        Agent.id.in_(agent_ids),
                        *(() if org_id is None else (Agent.org_id == org_id,)),
                    )
                )
            ).all()
        }
    for item in items:
        item["user_label"] = names.get(item.get("user_id") or "")
        if org_id is not None and item["user_label"] is None:
            item["user_id"] = None
            item["conversation_id"] = None
        item["agent_name"] = agents.get(item.get("agent_id") or "")
        if org_id is not None and item["agent_name"] is None:
            item["agent_id"] = None
