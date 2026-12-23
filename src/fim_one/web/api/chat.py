"""SSE chat endpoints for ReAct and DAG agent modes.

Both endpoints stream Server-Sent Events with the following event names:

- ``step``           – ReAct iteration progress (tool calls, thinking).
- ``step_title``     – Async fast-LLM label for a ReAct iteration
  (``{"iteration", "title"}``).  Shown in the live step timeline; arrival
  order is not guaranteed relative to the iteration's own step events.
- ``step_progress``  – DAG per-step progress (started / iteration / completed).
- ``phase``          – Pipeline phase transitions (selecting_tools / planning / executing / analyzing).
- ``compact``        – Context compaction occurred (original_messages, kept_messages).
- ``answer``         – Streamed answer text (start / delta / done) emitted before ``done``.
- ``error``          – Structured terminator (currently only ``code="QUOTA_EXCEEDED"``).
  Emitted mid-stream when the user's monthly token quota runs out
  during answer streaming.  Carries ``tokens_used``, ``quota``,
  ``reset_at`` (ISO-8601), and ``plan_slug`` so the frontend can
  render an upgrade dialog instead of misreading the early stream
  termination as a generic network error.  Always followed by the
  normal ``done`` / ``end`` events with the partial answer persisted.
- ``guardrail_tripwired`` – Content guardrail blocked the turn.  Carries
  ``kind`` (``"input"`` or ``"output"``), ``guardrail_name``, a
  human-readable ``reason``, and arbitrary ``output_info`` debug payload
  from the guardrail.  Always followed by a ``done`` event with
  ``guardrail_tripwired: True`` and the reason as the answer.
- ``done``           – Final result payload (answer complete, emitted immediately).
- ``post_processing`` – Phase marker emitted between ``done`` and ``end`` while
  follow-up suggestions are being generated.  Emitted for plain no-agent
  chats (always on) and for agents with ``suggest_followups=True``
  (opt-in per agent, default off).
- ``suggestions``    – Follow-up question list ``{"items": list[str]}``.
  Same gating as ``post_processing``.
- ``end``            – Stream terminator (emitted right after the optional
  ``suggestions`` event, NOT persisted).  Auto-title generation and
  fast-LLM token accounting run as a background task after ``end``.

A keepalive comment (``": keepalive\\n\\n"``) is emitted every 15 seconds of
inactivity to prevent proxy/browser timeouts during long LLM calls.

A turn that has a conversation runs in a task of its own; the response is
one observer of it (``_drive_turn`` / ``_watch_turn``) and its run record is
kept by :mod:`fim_one.web.services.chat_turns`. When the SSE client
disconnects, the turn is cancelled promptly (checked every 0.5 s) so that
LLM and tool work does not continue in the background, unless the request
asked for ``keep_running``: the turn then runs to its end, its messages and
events are stored as usual, and ``/chat/resume`` (with the turn's id, sent
in the ``X-Turn-Id`` response header) follows it again.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import dataclasses
import json
import logging
import os
import re
import time
import uuid
import weakref
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Coroutine, Sequence
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException, Request

if TYPE_CHECKING:
    from fim_one.core.model.openai_compatible import OpenAICompatibleLLM

from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select as sa_select
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core.audit.events import Actor
from fim_one.core.agent import ReActAgent
from fim_one.core.agent.context.host_page import METADATA_KEY as HOST_PAGE_METADATA_KEY
from fim_one.core.agent.context.host_page import HostPageContext
from fim_one.core.agent.guardrail import (
    InputGuardrailResult,
    InputGuardrailTripwireTriggered,
    OutputGuardrailResult,
    OutputGuardrailTripwireTriggered,
)
from fim_one.core.agent.react import FINISH_SIGNAL_ENABLED
from fim_one.core.agent.tuning import read_kb_top_k, read_tuning
from fim_one.core.agent.workspace import AgentWorkspace
from fim_one.core.assembly.errors import AGENT_UNAVAILABLE, AssemblyRefusal
from fim_one.core.assembly.principal import (
    AuthMethod,
    CallContext,
    Entry,
    HostGrant,
    Principal,
    provisional_principal,
    resolve_principal,
)
from fim_one.core.assembly.quota import QuotaStatus, check_quota, quota_reset_at
from fim_one.core.assembly.sandbox import is_run_sandbox, sandbox_base
from fim_one.core.assembly.sandbox import sandbox_root as run_sandbox_root
from fim_one.core.assembly.toolset import (
    connector_tools,
    database_tools,
    kb_binding,
    mcp_tools,
)
from fim_one.core.assembly.visibility import ResourceKind, authorize_use, list_usable
from fim_one.core.conversation_events import (
    INJECT_RECALLED,
    MESSAGE_USER,
    TURN_STARTED,
    TurnEventRecorder,
    enter_turn,
    inject_is_waiting,
    message_payload,
    record_event,
    tool_source,
)
from fim_one.core.memory.context_guard import ContextGuard
from fim_one.core.model import BaseLLM
from fim_one.core.model.fallback import FallbackLLM
from fim_one.core.model.rate_limit import set_current_user_id as _rl_set_user
from fim_one.core.model.registry import ModelRegistry
from fim_one.core.model.structured import StructuredOutputError
from fim_one.core.model.types import ChatMessage
from fim_one.core.model.usage import UsageSummary, UsageTracker
from fim_one.core.planner import (
    AnalysisResult,
    DAGExecutor,
    DAGPlanner,
    ExecutionPlan,
    PlanAnalyzer,
    PlanStep,
)
from fim_one.core.planner.checkpoint import DAGCheckpoint
from fim_one.core.tool import ToolRegistry
from fim_one.core.usage.meter import OpenMeter, UsageScope, metered, open_meter, scope_from_context
from fim_one.core.utils import (
    extract_json_value,
    get_language_directive,
    spawn_background,
    strip_tool_protocol,
)
from fim_one.db import get_session, release_session
from fim_one.db.models import User
from fim_one.web.auth import get_current_user
from fim_one.web.exceptions import AppError
from fim_one.web.services import agent_runtime, chat_turns

from ..deps import (
    get_dag_max_replan_rounds,
    get_dag_replan_stop_confidence,
    get_dag_step_max_iterations,
    get_dag_step_verification,
    get_dag_tool_cache_enabled,
    get_effective_context_budget,
    get_effective_fast_context_budget,
    get_llm_by_config_id,
    get_llm_from_config,
    get_max_concurrency,
    get_model_registry_with_group,
    get_react_max_iterations,
    get_react_max_turn_seconds,
    get_react_max_turn_tokens,
    get_tools,
    refuse_limited_models,
    resolve_chat_context_budgets,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Sensitive word check helper
# ---------------------------------------------------------------------------


def _build_guardrail_tripwired_payload(
    exc: InputGuardrailTripwireTriggered | OutputGuardrailTripwireTriggered,
) -> dict[str, Any]:
    """Serialise a guardrail tripwire exception for the SSE stream.

    Mirrors the schema the frontend renderer expects::

        {
            "kind": "input" | "output",
            "guardrail_name": str,
            "reason": str,           # human-readable
            "output_info": Any | None,
        }

    Field names are part of the public SSE contract — do not rename.
    """
    if isinstance(exc, InputGuardrailTripwireTriggered):
        result: InputGuardrailResult | OutputGuardrailResult = exc.result
        kind = "input"
        reason = (
            f"Input was blocked by guardrail '{result.guardrail.name}'. "
            "The agent will not run for this request."
        )
    else:
        result = exc.result
        kind = "output"
        reason = (
            f"Agent output was blocked by guardrail '{result.guardrail.name}'. "
            "The original answer has been suppressed."
        )
    return {
        "kind": kind,
        "guardrail_name": result.guardrail.name,
        "reason": reason,
        "output_info": result.output.output_info,
    }


async def _check_sensitive_words(text: str, db: AsyncSession) -> list[str]:
    """Return list of matched blocked words. Empty = clean."""
    from fim_one.db.models import SensitiveWord

    result = await db.execute(
        sa_select(SensitiveWord).where(
            SensitiveWord.is_active == True,  # noqa: E712
        )
    )
    words = result.scalars().all()
    text_lower = text.lower()
    return [w.word for w in words if w.word.lower() in text_lower]


async def _refuse_sensitive_words(text: str) -> None:
    """Refuse a turn whose message holds a blocked word (400
    ``sensitive_word_blocked``). Every entry that admits a user's message
    to a turn calls this before anything is spent: ReAct, plan and Auto,
    and through them the published API and the MCP endpoint."""
    from fim_one.db import create_session as _create_sw_session

    async with _create_sw_session() as _sw_db:
        matched = await _check_sensitive_words(text, _sw_db)
    if matched:
        raise AppError(
            "sensitive_word_blocked",
            status_code=400,
            detail_args={"words": ", ".join(matched)},
        )


# ---------------------------------------------------------------------------
# Interrupt broker
# ---------------------------------------------------------------------------

from fim_one.web.interrupt import (
    InjectedMessage,
    InterruptQueue,
    get_broker,
)

router = APIRouter(prefix="/api")

# ---------------------------------------------------------------------------
# SSE helper
# ---------------------------------------------------------------------------


def _sse(event: str, data: Any) -> str:
    """Format a Server-Sent Event frame."""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _progress_has_room(queue: asyncio.Queue[Any]) -> bool:
    """Whether a tool's progress frame may go on *queue*: only while it is
    less than half full, so progress never takes the room a call's start
    or end needs."""
    return queue.maxsize <= 0 or queue.qsize() < queue.maxsize // 2


class _ProgressFrame(str):
    """The stream frame of a tool's progress report.

    A frame of its own type, so the queues can tell it from the frames
    that say a call started or ended without reading its text (whose
    arguments may hold anything).
    """


def _progress_frame(event: str, data: Any) -> _ProgressFrame:
    """The frame of one progress report."""
    return _ProgressFrame(_sse(event, data))


def _is_progress_frame(item: Any) -> bool:
    """Whether *item* is the stream frame of a tool's progress report."""
    return isinstance(item, _ProgressFrame)


def _next_cursor(sse_events: list[dict[str, Any]]) -> int:
    """Return the next monotonic cursor for the given sse_events list.

    Every persisted event carries a ``"cursor": int`` field so the
    ``/chat/resume`` endpoint can replay everything after a given
    position.  Cursors are assigned in append order, starting at ``0``.
    """
    return len(sse_events)


def _append_event(
    sse_events: list[dict[str, Any]],
    event: str,
    data: Any,
) -> dict[str, Any]:
    """Append an event frame to the persistence list with a cursor.

    Returns the stored dict so callers can still inspect or mutate it.
    Kept as a single entry point so cursor semantics stay monotonic even
    if multiple code paths in the same generator append directly.
    """
    entry = {"event": event, "data": data, "cursor": _next_cursor(sse_events)}
    sse_events.append(entry)
    recorder = _turn_recorder(sse_events)
    if recorder is not None:
        recorder.observe_sse(event, data)
    return entry


class _TurnEvents(list[dict[str, Any]]):
    """A turn's stream events, with the conversation's event log behind them.

    Everything appended through :func:`_append_event` is also offered to
    the recorder, which keeps what belongs in the log.
    """

    recorder: TurnEventRecorder | None = None
    # The write of the turn's user message, while it runs: the turn's close
    # waits for it before it writes the turn's end.
    pending_write: asyncio.Future[None] | None = None


def _open_turn_events(
    conversation_id: str | None,
    mode: str,
    agent_cfg: dict[str, Any] | None,
    turn_id: str | None = None,
) -> _TurnEvents:
    """The event list of a turn that is starting; logged when it has a conversation.

    ``turn.started`` names the organization the turn runs through, as its
    ledger rows and call records do (:func:`_turn_org_id`).
    """
    events = _TurnEvents()
    if conversation_id:
        events.recorder = TurnEventRecorder(conversation_id, turn_id=turn_id)
        events.recorder.record(
            TURN_STARTED,
            {
                "mode": mode,
                "agent_id": (agent_cfg or {}).get("agent_id"),
                "org_id": _turn_org_id(agent_cfg),
            },
        )
        # What the turn's tasks log on their own (a confirmation being
        # requested) names this turn.
        enter_turn(events.recorder.turn_id)
    return events


def _turn_org_id(agent_cfg: dict[str, Any] | None) -> str | None:
    """The organization a turn runs through: its agent binding's, as
    :func:`fim_one.web.services.agent_runtime.call_context` sets it (an agent
    config without an owner binds nothing)."""
    if not agent_cfg or not agent_cfg.get("owner_user_id"):
        return None
    org_id = agent_cfg.get("org_id")
    return str(org_id) if org_id else None


def _name_turn_on_meter(turn_meter: OpenMeter, turn_id: str) -> None:
    """Have the ledger rows of the turn's meter name the turn (``usage_ledger.turn_id``)."""
    scope = turn_meter.scope
    if scope is not None:
        turn_meter.bind(dataclasses.replace(scope, turn_id=turn_id))


def _turn_recorder(sse_events: list[dict[str, Any]]) -> TurnEventRecorder | None:
    return getattr(sse_events, "recorder", None)


def _note_tool_sources(sse_events: list[dict[str, Any]], tools: ToolRegistry) -> None:
    """Have the turn's tool call events say where each tool comes from.

    Looked up when the call is logged: the agent adds tools of its own to
    the same registry once it starts.
    """
    recorder = _turn_recorder(sse_events)
    if recorder is not None:
        recorder.tool_source = lambda name: tool_source(tools.get(name))


def _end_turn_events(sse_events: list[dict[str, Any]]) -> None:
    """Log how the turn ended. Does not wait for the write."""
    recorder = _turn_recorder(sse_events)
    if recorder is not None:
        recorder.end()


async def _flush_turn_events(sse_events: list[dict[str, Any]]) -> None:
    """Wait for the turn's log to be written, at most ``_TURN_STOP_GRACE`` seconds.

    The last step of a turn's clean-up, so that a client reading the log
    when its stream closes finds the turn in it. The write is a task of
    its own: when the database is slow, or the stream's task is being
    cancelled, the wait ends and the write finishes by itself.
    """
    recorder = _turn_recorder(sse_events)
    if recorder is None:
        return
    try:
        if not await recorder.flush(timeout=_TURN_STOP_GRACE):
            logger.info(
                "The event log of conversation %s is still being written; not waiting for it",
                recorder.conversation_id,
            )
    except Exception:
        logger.warning("Failed to flush the event log of a turn", exc_info=True)


async def _logged_turn(
    turn: Callable[[list[dict[str, Any]]], AsyncGenerator[str, None]],
    conversation_id: str | None,
    mode: str,
    agent_cfg: dict[str, Any] | None,
    handle: chat_turns.TurnHandle | None = None,
) -> AsyncGenerator[str, None]:
    """A turn's stream, with the turn's start and end in the conversation's log.

    The turn's own clean-up logs the end. It is logged here when the turn
    never got that far: it failed before its first step (an MCP server
    that could not be reached) or was closed there. Every ``turn.started``
    has its ``turn.ended``. With *handle* the turn's events carry the id
    of its run record, and the handle sees its stream events.
    """
    sse_events = _open_turn_events(
        conversation_id, mode, agent_cfg, turn_id=handle.turn_id if handle else None
    )
    recorder = _turn_recorder(sse_events)
    if handle is not None:
        handle.events = sse_events
        handle.recorder = recorder
        if recorder is not None:
            # The end is written by whoever closes the turn's record.
            recorder.hold_end()
            if handle.closed_elsewhere:
                recorder.close_silently()
    stream = turn(sse_events)
    try:
        async for frame in stream:
            yield frame
    except Exception as exc:
        if recorder is not None and not recorder.ended:
            recorder.error({"code": "turn_failed", "error": f"{type(exc).__name__}: {exc}"})
        raise
    finally:
        try:
            await stream.aclose()
        finally:
            enter_turn(None)
            if recorder is not None and not recorder.ended:
                recorder.end()
                await _flush_turn_events(sse_events)


def _emit(sse_events: list[dict[str, Any]], event: str, data: Any) -> str:
    """Persist an event and return the SSE frame to stream.

    The frame carries its cursor in the same ``{"cursor", "data"}``
    envelope ``/chat/resume`` replays, so a client tracks its position
    identically on both paths.  Emitting the bare payload here left the
    cursor only in the persisted copy: the client never saw one, kept
    ``lastCursor`` at its initial ``-1``, and a resume therefore matched
    every stored event and replayed the whole turn.
    """
    entry = _append_event(sse_events, event, data)
    return _sse(event, {"cursor": entry["cursor"], "data": data})


def _start_confirmation_pump(
    agent_id: str | None,
    conversation_id: str | None,
    user_id: str | None,
    progress_queue: asyncio.Queue[str],
    sse_events: list[dict[str, Any]],
) -> asyncio.Task[None] | None:
    """Start the pump that puts this turn's confirmation and question cards on its stream.

    One entry for the ReAct and the DAG handler, so both listen on the
    scope the bridge files a request under: the agent, or the
    conversation for a chat with no agent. Events already queued for that
    scope were left by an earlier turn and are discarded first; a turn
    shows only the requests it raises. Returns ``None`` when the turn has
    no addressable scope (no agent and no conversation, or no user).
    """
    from fim_one.web.confirmation_sse import discard_pending, scope_for

    scope = scope_for(str(agent_id or ""), str(conversation_id or ""))
    user = str(user_id or "")
    if not scope or not user:
        return None
    stale = discard_pending(scope, user)
    if stale:
        logger.info(
            "Discarded %d confirmation event(s) left over from an earlier turn "
            "(scope=%s user=%s)",
            stale,
            scope,
            user,
        )
    return asyncio.create_task(
        _pump_inline_confirmations(scope, user, progress_queue, sse_events)
    )


async def _pump_inline_confirmations(
    scope: str,
    user_id: str,
    progress_queue: asyncio.Queue[str],
    sse_events: list[dict[str, Any]],
) -> None:
    """Forward confirmation / question events from the in-process queue.

    Runs for the lifetime of a single SSE response.  The bridge
    (``fim_one.web.confirmation_sse``) parks each inline ``ConfirmationRequest``
    on a ``(scope, user_id)`` queue (scope = agent_id, or
    ``conv:<conversation_id>`` for agent-less runs); this coroutine drains
    that queue and pushes frames onto the SSE ``progress_queue`` so the
    frontend sees ``awaiting_confirmation`` / ``awaiting_user_question``
    MID-stream (while the gate hook's or ask_user_question tool's DB poll
    is still blocked).

    Cancelled by the handler when the stream ends; never raises.
    """
    # Imported lazily so the import graph stays acyclic during module
    # initialisation (chat.py is imported by app.py before lifespan runs).
    from fim_one.web.confirmation_sse import queue_for

    if not scope or not user_id:
        return

    q = queue_for(scope, user_id)
    try:
        while True:
            event = await q.get()
            # The payload's ``type`` doubles as the SSE event name so one
            # pump serves both confirmation cards and question cards.
            event_name = str(event.get("type") or "awaiting_confirmation")
            _append_event(sse_events, event_name, event)
            try:
                progress_queue.put_nowait(_sse(event_name, event))
            except asyncio.QueueFull:
                logger.warning(
                    "SSE progress queue full — dropping %s "
                    "event for scope=%s user=%s",
                    event_name,
                    scope,
                    user_id,
                )
    except asyncio.CancelledError:
        # Expected at stream teardown.
        raise
    except Exception:  # pragma: no cover - defensive
        logger.exception(
            "inline-confirmation pump crashed for scope=%s user=%s",
            scope,
            user_id,
        )


def _extract_final_thinking(
    messages: list[Any] | None,
) -> dict[str, Any] | None:
    """Return the final assistant turn's thinking metadata.

    Walks ``messages`` in reverse and returns the first assistant
    ``ChatMessage`` carrying any thinking data.  Used by the ReAct/DAG
    endpoints to persist that metadata so subsequent turns can replay it:
    Anthropic rejects thinking blocks whose ``signature`` is missing or
    altered, and GPT-5.x loses its chain of thought without its reasoning
    items.

    Only the last such turn is stored, which is all the replay contract
    needs and keeps the row from growing with the conversation.

    Returns:
        A dict with ``content`` / ``signature`` keys (either may be an
        empty string when only one side is present), plus
        ``encrypted_items`` when the turn carried Responses-API reasoning
        items.  ``None`` when no assistant message carries thinking data.
    """
    if not messages:
        return None
    for msg in reversed(messages):
        if getattr(msg, "role", None) != "assistant":
            continue
        reasoning = getattr(msg, "reasoning_content", None)
        signature = getattr(msg, "signature", None)
        items = getattr(msg, "reasoning_items", None)
        if reasoning or signature or items:
            thinking: dict[str, Any] = {
                "content": reasoning or "",
                "signature": signature or "",
            }
            if items:
                thinking["encrypted_items"] = items
            return thinking
    return None


def _chunk_answer(text: str, target_size: int = 30) -> list[str]:
    """Split answer text into word-boundary chunks for streaming effect.

    Produces chunks of approximately *target_size* characters, breaking
    at word boundaries to avoid splitting words or markdown tokens. The
    client joins the chunks as they are, so together they are exactly *text*:
    each word keeps the white space after it.
    """
    chunks: list[str] = []
    current = ""
    for word in re.findall(r"\s*\S+\s*|\s+", text):
        if current and len(current) + len(word.rstrip()) > target_size:
            chunks.append(current)
            current = word
        else:
            current += word
    if current:
        chunks.append(current)
    return chunks


# ---------------------------------------------------------------------------
# DAG re-planning helper
# ---------------------------------------------------------------------------

# Chars per step result in the most recent replan round.
_REPLAN_RECENT_TRUNCATION = int(os.getenv("DAG_REPLAN_RECENT_TRUNCATION", "500"))
# Chars per step result in older replan rounds.
_REPLAN_OLDER_TRUNCATION = int(os.getenv("DAG_REPLAN_OLDER_TRUNCATION", "200"))
_SKILL_STUB_DESC_LEN = int(os.getenv("SKILL_STUB_DESC_LENGTH", "120"))


def _should_stop_replanning(
    analysis: AnalysisResult,
    stop_confidence: float,
) -> bool:
    """Decide whether an unachieved goal is worth another autonomous round.

    Stop only when the analyzer judged the goal unreachable and is confident
    about that.  Confidence on its own is the wrong signal: it scores how
    sure the analyzer is of its verdict, so a confident "the deliverable is
    missing" — precisely the case re-planning exists to fix — would end the
    run instead of retrying it.

    Args:
        analysis: The analyzer's verdict for the round that just finished.
        stop_confidence: Minimum certainty required to give up.

    Returns:
        ``True`` when re-planning should stop.
    """
    return analysis.unrecoverable and analysis.confidence >= stop_confidence


def _format_replan_context(
    round_history: list[tuple[ExecutionPlan, AnalysisResult]],
) -> str:
    """Format ALL previous rounds' results as context for re-planning.

    Older rounds are truncated more aggressively to keep prompt size
    manageable while still giving the planner visibility into the full
    trajectory:
    - Most recent round (N-1): ``DAG_REPLAN_RECENT_TRUNCATION`` chars per step
    - Older rounds (N-2 and earlier): ``DAG_REPLAN_OLDER_TRUNCATION`` chars per step
    """
    if not round_history:
        return ""

    lines: list[str] = []
    total_rounds = len(round_history)

    for idx, (plan, analysis) in enumerate(round_history):
        is_latest = idx == total_rounds - 1
        # More generous truncation for the latest round
        truncation_limit = _REPLAN_RECENT_TRUNCATION if is_latest else _REPLAN_OLDER_TRUNCATION

        lines.append(f"--- Round {plan.current_round} ---")
        lines.append(f"Analyzer reasoning: {analysis.reasoning}")
        lines.append(f"Achieved: {analysis.achieved}, Confidence: {analysis.confidence}")
        lines.append("Step results:")
        for step in plan.steps:
            status_info = f"[{step.id}] status={step.status}"
            if step.result:
                result = step.result.summary if step.result else "(no output)"
                if len(result) > truncation_limit:
                    result_preview = result[:truncation_limit] + "... (truncated)"
                else:
                    result_preview = result
                lines.append(f"  {status_info}: {result_preview}")
            else:
                lines.append(f"  {status_info}: (no output)")
        lines.append("")

    lines.append("Please create a revised plan that addresses the gaps identified above.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Suggested follow-ups helper
# ---------------------------------------------------------------------------


def _suggest_followups_enabled(agent_cfg: dict[str, Any] | None) -> bool:
    """Whether this turn should generate follow-up suggestions.

    Plain no-agent chats are exploratory Q&A, so they always get
    suggestions.  Agent-bound chats follow the agent's per-agent
    ``suggest_followups`` toggle (default off — task-style agents skip
    the extra fast-model round-trip).
    """
    if agent_cfg is None:
        return True
    return bool(agent_cfg.get("suggest_followups"))


async def _generate_suggestions(
    fast_llm: BaseLLM,
    query: str,
    answer: str,
    *,
    count: int = 3,
    preferred_language: str | None = None,
    usage_tracker: UsageTracker | None = None,
) -> list[str]:
    """Generate follow-up question suggestions based on query and answer.

    Uses a fast LLM to produce *count* concise follow-up questions that the
    user might ask next.  The result is ephemeral — it is injected into the
    SSE ``done`` payload but **not** persisted to the database.

    On any failure the function silently returns an empty list so that the
    main chat flow is never interrupted.
    """
    try:
        truncated_answer = answer[:1500]

        lang_directive = get_language_directive(preferred_language)
        lang_rule = (
            f"- {lang_directive}\n"
            if lang_directive
            else "- Match the language of the original query (e.g. Chinese query -> Chinese questions).\n"
        )
        # Chips are injected as the user's next message when clicked, so
        # every item must read in the user's voice (requesting the
        # assistant), never as the assistant interviewing the user.
        system_prompt = (
            "You write short follow-up chips a user can click to send as "
            "their next message after reading an answer.\n\n"
            "Voice (critical):\n"
            "- Phrase each chip as something the USER would type to the "
            "assistant — a request or question directed at the assistant.\n"
            "- NEVER reverse roles. Do not write preference surveys, "
            "multi-choice polls, or interviewer questions such as "
            "\"Which do you prefer…?\", \"你更偏好…还是…?\", "
            "\"What are your priorities?\", or \"Would you like A or B?\".\n"
            "- Prefer concrete, self-contained asks (deeper detail on a "
            "named point, alternatives, how/where/when/why about items "
            "already in the answer, practical next steps).\n"
            "- Do not restate the original query without a new angle; "
            "avoid near-duplicates across chips.\n\n"
            "Rules:\n"
            f"- Return AT MOST {count} items; fewer is fine.\n"
            "- If the exchange doesn't invite further discussion "
            "(greetings, thanks, farewells, brief acknowledgements), "
            "return an empty JSON array [].\n"
            "- Each item: single sentence, under 80 characters.\n"
            f"{lang_rule}"
            "- Return ONLY a JSON array of strings, no other text."
        )
        user_content = (
            f"User query: {query}\n\n"
            f"Assistant answer (truncated): {truncated_answer}\n\n"
            "Write chips the user would click to send next "
            "(user → assistant only)."
        )

        # This call sits inline between ``done`` and ``end``, so its latency
        # is directly visible as the chips' load time.  Reasoning-capable
        # fast models (GPT-5.x family) default to a mid reasoning effort on
        # bare requests and can burn 20s+ thinking about three one-liners —
        # pin effort low and cap output.  Non-reasoning models drop the
        # param silently (litellm.drop_params).
        result = await fast_llm.chat(
            [
                ChatMessage(role="system", content=system_prompt),
                ChatMessage(role="user", content=user_content),
            ],
            max_tokens=1000,
            reasoning_effort="low",
        )

        raw = str(result.message.content or "").strip()
        if usage_tracker and result.usage:
            await usage_tracker.record(result.usage)

        suggestions = extract_json_value(raw)
        if isinstance(suggestions, list) and all(isinstance(s, str) for s in suggestions):
            return suggestions[:count]

        logger.debug("_generate_suggestions: unexpected JSON structure: %s", type(suggestions))
        return []
    except Exception:
        logger.debug("_generate_suggestions failed", exc_info=True)
        return []


# ---------------------------------------------------------------------------
# Auto-title helper
# ---------------------------------------------------------------------------


async def _generate_title(
    fast_llm: BaseLLM,
    query: str,
    answer: str,
    *,
    preferred_language: str | None = None,
    usage_tracker: UsageTracker | None = None,
) -> str | None:
    """Generate a concise conversation title from the first Q&A exchange.

    Uses the fast LLM to produce a short descriptive title.  The result is
    persisted to the ``Conversation.title`` column by the caller.

    On any failure the function silently returns ``None`` so that the main
    chat flow is never interrupted.
    """
    try:
        lang_directive = get_language_directive(preferred_language)
        lang_rule = (
            f"- {lang_directive}\n"
            if lang_directive
            else "- Match the language of the user query.\n"
        )
        system_prompt = (
            "Generate a short, descriptive title for a conversation based on "
            "the user's first message and the assistant's response.\n\n"
            "Rules:\n"
            "- The title MUST be under 50 characters.\n"
            "- Capture the core topic or intent.\n"
            "- Do NOT wrap the title in quotes or add punctuation at the edges.\n"
            f"{lang_rule}"
            "- Return ONLY the title text, nothing else."
        )
        user_content = f"User: {query[:500]}\n\nAssistant: {answer[:500]}"

        result = await fast_llm.chat(
            [
                ChatMessage(role="system", content=system_prompt),
                ChatMessage(role="user", content=user_content),
            ]
        )

        raw = str(result.message.content or "").strip().strip("\"'")
        if usage_tracker and result.usage:
            await usage_tracker.record(result.usage)

        if raw and len(raw) <= 100:
            return raw
        return None
    except Exception:
        logger.debug("_generate_title failed", exc_info=True)
        return None


async def _generate_step_title(
    fast_llm: BaseLLM,
    query: str,
    reasoning: str,
    tool_name: str,
    *,
    tool_args: str = "",
    prev_titles: list[str] | None = None,
    preferred_language: str | None = None,
) -> str | None:
    """Generate a one-line label for a ReAct iteration.

    Shown in the step timeline while the agent works (and kept for history),
    e.g. "核实定价数据并准备比较分析". Uses the fast LLM; on any failure
    returns ``None`` so the run is never disturbed.

    ``tool_args`` and ``prev_titles`` exist to keep consecutive labels
    distinct: the arguments (search query, URL, …) are what actually differ
    between look-alike iterations, and earlier labels are provided so the
    model describes what THIS step adds instead of re-paraphrasing the task.
    """
    try:
        lang_directive = get_language_directive(preferred_language)
        lang_rule = (
            f"- {lang_directive}\n"
            if lang_directive
            else "- Match the language of the user query.\n"
        )
        system_prompt = (
            "Label one step of an AI assistant's multi-step work. You get "
            "the assistant's reasoning for this step, the tool it is about "
            "to use with its arguments, and the labels of earlier steps.\n\n"
            "Rules:\n"
            "- One short sentence describing THIS step's specific action — "
            "lean on the tool arguments (what is being searched, fetched, "
            "run), not the overall task.\n"
            "- Do NOT repeat or paraphrase an earlier label. If this step "
            "retries a similar action, say what changed (narrower query, "
            "different source, next data set).\n"
            "- Under 40 characters. No quotes, no markdown, no trailing "
            "period.\n"
            f"{lang_rule}"
            "- Return ONLY the label text, nothing else."
        )
        prev_block = (
            "\n\nEarlier step labels:\n"
            + "\n".join(f"{i + 1}. {t}" for i, t in enumerate(prev_titles))
            if prev_titles
            else ""
        )
        user_content = (
            f"User query: {query[:300]}{prev_block}\n\n"
            f"Step reasoning: {reasoning[:600]}\n\n"
            f"Tool about to run: {tool_name or '(none)'}\n"
            f"Tool arguments: {tool_args[:300] or '(none)'}"
        )
        result = await fast_llm.chat(
            [
                ChatMessage(role="system", content=system_prompt),
                ChatMessage(role="user", content=user_content),
            ]
        )
        # Strip stray wrapping/quote/bracket chars the model sometimes echoes
        # from the reasoning text (e.g. a label ending in ``"】【``).
        raw = (
            str(result.message.content or "")
            .strip()
            .strip("\"'“”‘’「」『』【】()（）[]{}<>《》:：,，。.")
        )
        # A label that ballooned into a paragraph is worse than none.
        if raw and len(raw) <= 80 and "\n" not in raw:
            return raw
        return None
    except Exception:
        logger.debug("_generate_step_title failed", exc_info=True)
        return None


# ---------------------------------------------------------------------------
# Deliverable classification helper
# ---------------------------------------------------------------------------

# Tool default filenames that carry no information about the content.  When a
# content-duplicate exists under a real name, the generic one is the copy to drop.
_GENERIC_ARTIFACT_NAMES = frozenset({"rendered.html"})


def _dedupe_artifacts(artifacts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse content-identical artifacts registered more than once.

    The same output is often registered twice in one run — e.g.
    ``template_render`` registers ``rendered.html`` and the agent then saves
    the identical HTML via file_ops under a real filename.  Group by content
    hash and keep one per group, preferring a specifically named file over a
    tool's generic default.  Artifacts without a hash (pre-upgrade history)
    are always kept.
    """
    kept_index_by_sha: dict[str, int] = {}
    result: list[dict[str, Any]] = []
    for a in artifacts:
        sha = a.get("sha256") or ""
        if not sha or sha not in kept_index_by_sha:
            if sha:
                kept_index_by_sha[sha] = len(result)
            result.append(a)
            continue
        idx = kept_index_by_sha[sha]
        kept = result[idx]
        if (
            kept.get("name") in _GENERIC_ARTIFACT_NAMES
            and a.get("name") not in _GENERIC_ARTIFACT_NAMES
        ):
            result[idx] = a
    return result


def _collect_dag_tools_used(steps: list[PlanStep]) -> list[str]:
    """Return the tools a DAG run actually called, in first-use order.

    The executor records each react step's real tool calls in
    ``result.data["tools_used"]``.  Checkpoints do not persist ``data``, so a
    completed step restored from one falls back to the planner's
    ``tool_hint``; failed and skipped steps without a record contribute
    nothing rather than a guess.
    """
    tools: list[str] = []
    for step in steps:
        data = step.result.data if step.result is not None else None
        if data is not None and "tools_used" in data:
            names = list(data["tools_used"])
        elif data is None and step.status == "completed" and step.tool_hint:
            names = [step.tool_hint]
        else:
            names = []
        for name in names:
            if name and name not in tools:
                tools.append(name)
    return tools


async def _classify_deliverables(
    fast_llm: BaseLLM,
    answer: str,
    artifacts: list[dict[str, Any]],
    *,
    usage_tracker: UsageTracker | None = None,
) -> list[dict[str, Any]]:
    """Classify which artifacts are final deliverables vs intermediate outputs.

    Uses a fast LLM to decide which artifacts from an agent execution are the
    final outputs the user actually wants.  When there is only one artifact it
    is returned directly without an LLM call.

    On any failure the function returns **all** artifacts so that nothing is
    accidentally hidden from the user (graceful degradation).
    """
    if not artifacts:
        return []
    if len(artifacts) == 1:
        return artifacts

    try:
        system_prompt = (
            "You classify which artifacts from an AI agent execution are final "
            "deliverables (outputs the user actually wants) vs intermediate outputs "
            "(search results, intermediate computations, drafts that were superseded).\n\n"
            "Watch for the same deliverable registered twice: a template renderer's "
            "generic output (e.g. 'rendered.html') next to a specifically named file "
            "of the same type and similar size is one deliverable, not two — include "
            "only the specifically named one.\n\n"
            "Return ONLY a JSON array of the artifact indices that are deliverables.\n"
            "Example: [0, 3] means artifacts 0 and 3 are deliverables.\n"
            "If ALL artifacts are deliverables, return all indices.\n"
            "If NONE are clearly deliverables, return all indices."
        )

        artifact_lines: list[str] = []
        for i, a in enumerate(artifacts):
            name = a.get("name", "untitled")
            mime = a.get("mime_type", "unknown")
            tool = a.get("tool_name", "")
            size = a.get("size", 0)
            artifact_lines.append(f"[{i}] {name} ({mime}, {size} bytes, from {tool})")

        truncated_answer = answer[:2000]
        user_content = f"Agent answer (truncated):\n{truncated_answer}\n\nArtifacts:\n" + "\n".join(
            artifact_lines
        )

        result = await fast_llm.chat(
            [
                ChatMessage(role="system", content=system_prompt),
                ChatMessage(role="user", content=user_content),
            ]
        )

        raw = str(result.message.content or "").strip()
        if usage_tracker and result.usage:
            await usage_tracker.record(result.usage)

        indices = extract_json_value(raw)
        if isinstance(indices, list) and all(isinstance(i, int) for i in indices):
            valid = [idx for idx in indices if 0 <= idx < len(artifacts)]
            if valid:
                return [artifacts[idx] for idx in valid]

        logger.debug(
            "_classify_deliverables: unexpected JSON structure: %s",
            type(indices),
        )
        return artifacts
    except Exception:
        logger.debug("_classify_deliverables failed", exc_info=True)
        return artifacts


# ---------------------------------------------------------------------------
# Auth & agent resolution helpers
# ---------------------------------------------------------------------------


async def _resolve_user(
    token: str | None,
    *,
    allow_embed: bool = False,
    allow_ticket: bool = False,
) -> tuple[Principal | None, str | None, str | None, str | None]:
    """Validate a JWT/API-key token and return
    ``(principal, system_instructions, preferred_language, timezone)``.

    Which credentials are accepted is decided here, not by the routes:

    - an access token (a signed-in session) and an API key holding the
      ``chat`` scope: always;
    - a stream ticket (``POST /api/chat/ticket``): only with *allow_ticket*,
      which the chat stream endpoints pass and nothing else does. A ticket
      minted with an API key acts as that key: its scopes as they are now,
      refused once the key is switched off (``web/derived_credentials.py``);
    - an embed token and an organization token: only with *allow_embed*;
    - every other token type: never.

    The principal is who the turn acts as: the account, its organizations,
    how it authenticated and, for an API key, the key's scopes. Decoding
    the token, its type and its revocation are checked here; the principal
    itself is built by the assembly layer.

    Returns ``(None, None, None, None)`` when *token* is not provided, the
    account is switched off, or the token was revoked.
    Raises HTTPException(401) on invalid/expired tokens.

    An embed token (``web/embed.py``) is accepted only with *allow_embed*:
    the ReAct endpoint, the one the embedded chat streams from. Its
    principal carries the host system's grant. So is an organization token
    (``web/org_tokens.py``), whose principal carries the token's grant.
    """
    if not token:
        return None, None, None, None

    # -- Organization token (``web/org_tokens.py``) -------------------------
    from fim_one.web.org_tokens import is_org_token

    if is_org_token(token):
        if not allow_embed:
            # The ReAct endpoint is the one chat stream an organization token runs.
            raise AppError(
                "org_token_route_denied",
                status_code=403,
                detail="An organization token can only call the chat and conversation routes",
            )
        from fim_one.db import create_session as _org_cs
        from fim_one.web.org_tokens import ORG_TOKEN_SCOPES, authenticate_org_token

        async with _org_cs() as session:
            org_user, org_session = await authenticate_org_token(token, session)
            return (
                await resolve_principal(
                    session,
                    user_id=org_user.id,
                    auth=AuthMethod.ORG_TOKEN,
                    scopes=ORG_TOKEN_SCOPES,
                    user=org_user,
                    host_grant=org_session.host_grant(),
                ),
                org_user.system_instructions,
                org_user.preferred_language,
                getattr(org_user, "timezone", None),
            )

    # -- API key authentication (fim_-prefixed tokens) ----------------------
    if token.startswith("fim_"):
        from fim_one.db import create_session
        from fim_one.web.api_key_scopes import enforce_scope
        from fim_one.web.auth import _authenticate_api_key

        async with create_session() as session:
            user, scopes = await _authenticate_api_key(token, session)
            # Every caller of this helper is a chat stream endpoint.
            enforce_scope(scopes, "chat")
            return (
                await resolve_principal(
                    session,
                    user_id=user.id,
                    auth=AuthMethod.API_KEY,
                    scopes=frozenset(scopes) if scopes is not None else None,
                    user=user,
                ),
                user.system_instructions,
                user.preferred_language,
                getattr(user, "timezone", None),
            )

    # -- JWT authentication -------------------------------------------------
    import jwt as pyjwt

    from fim_one.web.auth import ALGORITHM, SECRET_KEY

    # Decode the JWT — works for both SSE tickets and normal access tokens
    try:
        payload = pyjwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except pyjwt.ExpiredSignatureError:
        raise AppError("token_expired", status_code=401)
    except pyjwt.InvalidTokenError:
        raise AppError("invalid_token", status_code=401)

    if allow_embed and payload.get("type") == "embed":
        from fim_one.core.audit.context import request_auth
        from fim_one.db import create_session as _embed_cs
        from fim_one.web.embed import resolve_embed_token

        async with _embed_cs() as session:
            embed_user, embed_session = await resolve_embed_token(session, payload)
            request_auth.set((AuthMethod.EMBED.value, embed_session.embed_key_id))
            return (
                await resolve_principal(
                    session,
                    user_id=embed_user.id,
                    auth=AuthMethod.EMBED,
                    scopes=frozenset({"embed"}),
                    user=embed_user,
                    host_grant=embed_session.host_grant(),
                ),
                embed_user.system_instructions,
                embed_user.preferred_language,
                getattr(embed_user, "timezone", None),
            )

    # Token-type confinement: an access token, or a stream ticket where the
    # caller takes one (the chat stream endpoints). Every other token type
    # (refresh / bind_ticket / oauth_state / 2fa temp token / artifact link)
    # shares the signing key and carries "sub", so without this check it
    # could be replayed here as an access token.
    from fim_one.web.derived_credentials import (
        STREAM_TICKET_TYPE,
        resolve_minting_api_key,
        ticket_api_key_id,
    )

    token_type = payload.get("type")
    if token_type != "access" and not (allow_ticket and token_type == STREAM_TICKET_TYPE):
        raise AppError("invalid_token_type", status_code=401)

    # SSE ticket or normal access token — both have "sub" as user_id
    user_id: str | None = payload.get("sub")
    if not user_id or not isinstance(user_id, str):
        raise AppError("invalid_token_payload", status_code=401)

    ticket_key_id = ticket_api_key_id(payload) if token_type == STREAM_TICKET_TYPE else None
    if ticket_key_id is not None:
        # Minted with an API key: the turn runs as that key, read again now.
        from fim_one.core.audit.context import request_auth as _ticket_auth
        from fim_one.db import create_session as _ticket_cs
        from fim_one.web.api_key_scopes import enforce_scope as _enforce_scope

        async with _ticket_cs() as session:
            key_user, key_scopes = await resolve_minting_api_key(
                session, ticket_key_id, user_id
            )
            _enforce_scope(key_scopes, "chat")
            _ticket_auth.set((AuthMethod.API_KEY.value, ticket_key_id))
            return (
                await resolve_principal(
                    session,
                    user_id=key_user.id,
                    auth=AuthMethod.API_KEY,
                    scopes=frozenset(key_scopes) if key_scopes is not None else None,
                    user=key_user,
                ),
                key_user.system_instructions,
                key_user.preferred_language,
                getattr(key_user, "timezone", None),
            )

    # -- Fetch full user record from DB ------------------------------------
    system_instructions: str | None = None
    preferred_language: str | None = None
    user_timezone: str | None = None
    principal: Principal | None = None
    try:
        from fim_one.db import create_session
        from fim_one.db.models import User

        async with create_session() as session:
            result = await session.execute(sa_select(User).where(User.id == user_id))
            user_maybe = result.scalar_one_or_none()
            if user_maybe is None:
                raise AppError("user_not_found", status_code=401)
            user = user_maybe

            # Fix #11a: reject disabled accounts
            if not user.is_active:
                return None, None, None, None

            # Reject a session signed out by password change, revoke, or force-logout.
            from fim_one.web.auth import session_token_revoked

            if session_token_revoked(user, payload):
                return None, None, None, None

            system_instructions = user.system_instructions
            preferred_language = user.preferred_language
            user_timezone = getattr(user, "timezone", None)
            principal = await resolve_principal(
                session, user_id=user_id, auth=AuthMethod.SESSION, user=user
            )
    except HTTPException:
        raise
    except Exception:
        logger.warning("Failed to load user record", exc_info=True)

    # The record could not be read (the token itself was valid): the turn
    # goes on as that user, with nothing known beyond the id.
    if principal is None:
        principal = provisional_principal(user_id)
    return principal, system_instructions, preferred_language, user_timezone


def _bearer_token(request: Request) -> str | None:
    scheme, _, credential = request.headers.get("authorization", "").partition(" ")
    return credential.strip() or None if scheme.lower() == "bearer" else None


async def _check_embedded_turn(
    principal: Principal, conversation_id: str | None, agent_id: str | None
) -> None:
    """An embedded session's turn: one of its key's agents, in its own conversation.

    The agent is named and is the conversation's: the embedded chat never
    runs without an agent (which would offer every connector the account
    can see) and never switches a conversation to another agent.
    """
    from fim_one.db import create_session
    from fim_one.db.models import Conversation

    grant = principal.host_grant
    assert grant is not None
    if not agent_id or agent_id not in grant.agent_ids:
        raise AppError("resource_not_found", status_code=404, detail="Agent not found")
    if not conversation_id:
        raise AppError("embed_conversation_required", status_code=422)
    async with create_session() as session:
        row = (
            await session.execute(
                sa_select(Conversation.agent_id).where(
                    Conversation.id == conversation_id,
                    Conversation.user_id == principal.user_id,
                )
            )
        ).one_or_none()
    if row is None:
        raise AppError("conversation_not_found", status_code=404)
    if row[0] != agent_id:
        raise AppError("embed_conversation_agent_mismatch", status_code=409)


async def _validate_conversation_ownership(
    conversation_id: str,
    user_id: str,
) -> None:
    """Ensure the conversation belongs to *user_id*.  Raises 404 otherwise."""
    from fim_one.db import create_session
    from fim_one.db.models import Conversation

    async with create_session() as session:
        result = await session.execute(
            sa_select(Conversation.id).where(
                Conversation.id == conversation_id,
                Conversation.user_id == user_id,
            )
        )
        if result.scalar_one_or_none() is None:
            raise AppError("conversation_not_found", status_code=404)


def _build_quota_terminator_payload(
    *,
    monthly_tokens: int,
    user_quota: int,
    reset_at: str,
) -> dict[str, Any]:
    """Construct the ``error`` event payload for mid-stream quota cutoff.

    Schema (matches the structured terminator contract documented in
    the chat module docstring):

    - ``type``: always ``"error"`` — a sentinel for the frontend's
      generic event router so it can branch on the same field other
      events use (compare ``step.type``, ``answer.status``).
    - ``code``: machine-readable reason; ``"QUOTA_EXCEEDED"`` here.
    - ``tokens_used`` / ``quota``: live counters for the dialog.
    - ``reset_at``: ISO-8601 of the next quota reset — billing-aligned
      (subscription anniversary for paid, calendar month for free),
      resolved by the caller via ``core.assembly.quota.quota_reset_at``.
    - ``plan_slug``: reserved for the upcoming Stripe billing
      integration; ``"free"`` for now since plan tiers don't exist yet.
    """
    return {
        "type": "error",
        "code": "QUOTA_EXCEEDED",
        "tokens_used": monthly_tokens,
        "quota": user_quota,
        "reset_at": reset_at,
        "plan_slug": "free",
    }


def _run_failed_payload(exc: BaseException, elapsed: float) -> dict[str, Any]:
    """Construct the ``error`` event payload for a crashed run.

    A crash used to be delivered as a ``done`` event whose ``answer`` read
    ``"Agent error: ..."``.  The frontend renders ``done`` with a green
    check under a "Result" heading, so a failed turn was indistinguishable
    from a successful one and the raw exception text was presented as the
    agent's answer.  Routing it to the typed ``error`` channel instead
    keeps the two apart.

    ``message`` is what the user is shown; ``detail`` carries the
    exception for the developer-facing view.  The traceback stays in the
    server log.
    """
    return {
        "type": "error",
        "code": "AGENT_ERROR",
        "message": "The agent stopped because of an internal error.",
        "detail": f"{type(exc).__name__}: {exc}",
        "elapsed": elapsed,
    }


def _use_context(
    user_id: str | None,
    agent_cfg: dict[str, Any] | None,
    *,
    conversation_id: str | None = None,
    entry: Entry | None = None,
    host_grant: HostGrant | None = None,
) -> CallContext:
    """The assembly-layer context of a resource lookup made for a chat turn.

    The caller is the principal. A resource reached through an agent is
    judged by the agent owner's view (the binding is a delegation); with no
    agent, or an agent config that names no owner, by the caller's own.
    *host_grant* is the embedded session's, which narrows what is usable.
    """
    principal = provisional_principal(user_id or "")
    if host_grant is not None:
        principal = dataclasses.replace(principal, host_grant=host_grant)
    return agent_runtime.call_context(
        principal,
        agent_cfg,
        conversation_id=conversation_id,
        entry=entry,
    )


async def _resolve_agent_config(
    agent_id: str | None,
    conversation_id: str | None,
    user_id: str | None = None,
    *,
    refuse_unavailable: bool = False,
    ctx: CallContext | None = None,
) -> dict[str, Any] | None:
    """Load agent configuration from DB.

    Resolution priority: explicit ``agent_id`` > conversation's bound agent.
    When *user_id* is provided, the agent must be usable by that user: one
    they own or are subscribed to, and switched on. *ctx*, when given, is
    the context the agent is entered under and replaces the plain "this
    user, directly" one built from *user_id*.

    An agent that is not usable is, with ``refuse_unavailable``, a refusal
    (the chat endpoints): ``agent_unavailable`` (409) when the conversation
    is bound to it, so the user is told to start a new conversation;
    ``resource_not_found`` / ``resource_inactive`` for an agent named
    explicitly. Without it, ``None``: the caller carries on with no agent
    (the composer's vision check, the only caller that does not refuse).

    Returns a dict with ``instructions``, ``tool_categories``,
    ``model_config_json``, ``kb_ids``, and ``grounding_config``, or ``None``.
    """
    from fim_one.db import create_session
    from fim_one.db.models import Agent, Conversation

    async def _bound_agent_id() -> str | None:
        if not conversation_id:
            return None
        async with create_session() as session:
            conv_result = await session.execute(
                sa_select(Conversation.agent_id).where(
                    Conversation.id == conversation_id,
                )
            )
            return conv_result.scalar_one_or_none() or None

    resolved_id = agent_id or await _bound_agent_id()
    if not resolved_id:
        return None

    async with create_session() as session:
        if user_id:
            _agent_decision = await authorize_use(
                session,
                ctx or _use_context(user_id, None, entry="chat"),
                ResourceKind.AGENT,
                [resolved_id],
            )
            if not refuse_unavailable:
                # The composer's vision check: a switched-off agent still
                # names the model its conversation would be answered by.
                _agents = _agent_decision.including("resource_inactive")
                agent = _agents[0] if _agents else None
            elif _agent_decision.usable:
                agent = _agent_decision.usable[0]
            else:
                refusal = _agent_decision.refused.get(resolved_id) or AssemblyRefusal(
                    "resource_not_found", 404
                )
                # The explicit agent and the conversation's own are told
                # apart only now, so a turn that goes through costs no
                # extra query. The lookup opens a session of its own: this
                # one gives its connection back first (it is not used again).
                await session.close()
                if not agent_id or await _bound_agent_id() == resolved_id:
                    # The conversation's own agent: nothing the user can do
                    # in this conversation puts it back.
                    raise AssemblyRefusal(
                        AGENT_UNAVAILABLE,
                        409,
                        "The agent this conversation uses is no longer available to you "
                        "(unpublished, unsubscribed or switched off). Start a new "
                        "conversation to continue.",
                        {"agent_id": resolved_id, "reason": refusal.error_code},
                    )
                raise refusal
        else:
            agent_result = await session.execute(sa_select(Agent).where(Agent.id == resolved_id))
            agent = agent_result.scalar_one_or_none()
        if agent is None:
            return None
        return {
            "agent_id": agent.id,
            "name": agent.name,
            "instructions": agent.instructions,
            "tool_categories": agent.tool_categories,
            "model_config_json": agent.model_config_json,
            "kb_ids": agent.kb_ids,
            "connector_ids": agent.connector_ids,
            "mcp_server_ids": agent.mcp_server_ids,
            "grounding_config": agent.grounding_config,
            "sandbox_config": agent.sandbox_config,
            "owner_user_id": agent.user_id,
            "org_id": agent.org_id,
            "compact_instructions": agent.compact_instructions,
            "suggest_followups": bool(getattr(agent, "suggest_followups", False)),
        }


async def _admit_turn(
    principal: Principal, conversation_id: str | None, agent_id: str | None
) -> tuple[dict[str, Any] | None, QuotaStatus]:
    """The checks a chat turn passes before it streams.

    Returns the agent config, and the usage and cap the turn was admitted
    on (what the mid-stream quota guard starts from).

    The conversation is confirmed to be the caller's before its agent is
    looked at: resolving the agent of someone else's conversation would
    answer ``agent_unavailable`` with that agent's id where "not found" is
    due. The quota check and the agent resolution then run together.
    """
    if conversation_id:
        await _validate_conversation_ownership(conversation_id, principal.user_id)
    # A place among the user's turns at once, held from before the turn's
    # first model call until ``_turn_response`` admits it.
    _held_place.set(await chat_turns.reserve_turn(principal.user_id))
    if conversation_id:
        _preparing.set(chat_turns.begin_preparing(conversation_id, principal.user_id))
    try:
        preparing = _preparing.get()
        if preparing is not None:
            await chat_turns.wait_for_stopped_before(preparing)
        quota, agent_cfg = await asyncio.gather(
            check_quota(principal),
            agent_runtime.resolve_agent(
                CallContext(principal=principal, binding=None, entry="chat"),
                agent_id,
                conversation_id=conversation_id,
            ),
        )
    except BaseException:
        _give_up_place()
        _done_preparing()
        raise
    return agent_cfg, quota


# The place among a user's turns at once that this request holds, from
# ``_admit_turn`` until ``_turn_response`` admits the turn or the request
# fails before that (``chat_turns.reserve_turn``).
_held_place: contextvars.ContextVar[chat_turns.ReservedTurn | None] = contextvars.ContextVar(
    "fim_one_chat_held_place", default=None
)


def _give_up_place() -> None:
    """Give back the place this request holds, if it holds one."""
    held = _held_place.get()
    if held is not None:
        _held_place.set(None)
        chat_turns.release_reserved_turn(held)


# This request's turn while it is prepared: from ``_admit_turn`` until the
# turn has its record, or the request fails.
_preparing: contextvars.ContextVar[chat_turns.PreparingTurn | None] = contextvars.ContextVar(
    "fim_one_chat_preparing", default=None
)


def _done_preparing() -> Actor | None:
    """The turn is prepared, or refused; who asked to stop it meanwhile, if anyone."""
    turn = _preparing.get()
    if turn is None:
        return None
    _preparing.set(None)
    chat_turns.end_preparing(turn)
    return turn.stopped_by


def _quota_stopped_analysis() -> AnalysisResult:
    """What stands in for a plan's analysis when the quota ran out before it."""
    return AnalysisResult(
        achieved=False,
        confidence=0.0,
        reasoning="The token quota was used up before the plan could be finished.",
    )


def _used_by_now(quota: QuotaStatus, turn_meter: OpenMeter) -> int:
    """What the user has used at this point of a turn, without asking the database.

    What they had used when the turn was admitted, and what the turn has
    consumed since according to its meter: the calls that have reported,
    and the meter's estimate of the answer being streamed right now (that
    call reports its own count only when its stream ends). Usage of the
    same user's other turns in the meantime is not in it; their next
    turn's admission sees it.
    """
    return quota.used + turn_meter.used_so_far()


async def _quota_stop(
    quota: QuotaStatus, turn_meter: OpenMeter, user_id: str
) -> dict[str, Any] | None:
    """The ``error`` payload that ends a turn whose user has reached their
    cap by now, or ``None`` while they have not.

    Asked between the parts of a turn that call a model (the tool loop and
    the answer; a plan's planning, execution and analysis): once the cap is
    reached the next part is not started, and the turn ends the way the
    answer stream's guard ends it, with this payload before ``done``.
    """
    if quota.unlimited:
        return None
    used = _used_by_now(quota, turn_meter)
    if used < quota.cap:
        return None
    logger.info(
        "Token quota exhausted during the turn for user=%s (used=%s, quota=%s)",
        user_id,
        used,
        quota.cap,
    )
    return _build_quota_terminator_payload(
        monthly_tokens=used,
        user_quota=quota.cap,
        reset_at=(await quota_reset_at(user_id)).isoformat(),
    )


@dataclasses.dataclass(frozen=True)
class _AdmittedTurn:
    """A chat turn that passed :func:`_admit_turn`, and who it acts as.

    Auto mode admits the turn before it asks a model how to route, then
    hands this to the endpoint it routes to, so the user is resolved and
    the turn admitted once.
    """

    principal: Principal
    system_instructions: str | None
    preferred_language: str | None
    timezone: str | None
    agent_cfg: dict[str, Any] | None
    # The usage and cap the turn was admitted on.
    quota: QuotaStatus
    # The turn's usage meter, opened before the routing model was asked.
    meter: OpenMeter


def _turn_scope(ctx: CallContext, conversation_id: str | None, entry: str) -> UsageScope:
    """Whose usage a chat turn is: the caller's, recorded on the conversation.

    A turn without a conversation (an API call that passes none) is
    recorded all the same, as a use of the endpoint.
    """
    return scope_from_context(
        ctx,
        source_type="conversation" if conversation_id else "endpoint",
        source_id=conversation_id,
        entry=entry,
    )


async def _in_background_scope(turn_meter: OpenMeter, work: Coroutine[Any, Any, None]) -> None:
    """Run a turn's after-work (the title) in a metering scope of its own.

    It outlives the response, so it is recorded apart from the turn, as
    ``background`` usage of the same user and conversation.
    """
    scope = turn_meter.scope
    if scope is None:
        await work
        return
    async with metered(dataclasses.replace(scope, entry="background")):
        await work


# Seconds a cancelled turn is given to wind down before the stream's
# clean-up goes on without it.
_TURN_STOP_GRACE = 5.0


def _log_turn_task_outcome(task: asyncio.Task[Any], what: str) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning("The %s failed while it was being stopped: %r", what, exc)


async def _stop_turn_task(task: asyncio.Task[Any] | None, what: str) -> None:
    """Cancel the task that runs the turn when its stream ends before it does.

    A client that goes away ends the stream wherever it is waiting, not
    necessarily where it polls ``request.is_disconnected()``. Left running,
    the task keeps calling the model and tools for a turn nobody reads, on
    connections the clean-up below has closed, after the meter has closed.

    Cancelled once, then given ``_TURN_STOP_GRACE`` to wind down. A task
    that takes longer is left to finish on its own: the clean-up that
    follows does not wait on it.
    """
    if task is None or task.done():
        return
    logger.info("Stream ended before the %s finished — cancelling it", what)
    # The wait below is cut short when the stream's own task is being
    # cancelled, and gives up on a task that is slow to stop: either way
    # the task's outcome is read here, so a failure is not lost.
    task.add_done_callback(lambda t: _log_turn_task_outcome(t, what))
    task.cancel()
    # ``asyncio.wait`` rather than ``wait_for``: on a timeout ``wait_for``
    # cancels a second time, which interrupts the task's own clean-up, and
    # then waits for the task without limit.
    try:
        await asyncio.wait({task}, timeout=_TURN_STOP_GRACE)
    except asyncio.CancelledError:
        # The stream's own task is being cancelled: the task was not given
        # its grace period, so that it is still running says nothing yet.
        return
    if not task.done():
        logger.warning("The %s is still running after it was cancelled", what)


async def _metered_body(
    body: AsyncGenerator[str, None], turn_meter: OpenMeter
) -> AsyncGenerator[str, None]:
    """A turn's event stream; what the turn consumed is recorded when it ends.

    However it ends: finished, failed, or abandoned by a client that went
    away. The stream's own clean-up runs first (it cancels the agent, whose
    interrupted model call then reports), the ledger write after.
    """
    # Here as well as in the handler: the response is not necessarily
    # produced in the context the handler ran in.
    turn_meter.enter()
    try:
        async for chunk in body:
            yield chunk
    finally:
        try:
            await body.aclose()
        finally:
            await turn_meter.close()


async def _released_after(
    body: AsyncGenerator[str, None], release: Callable[[], None]
) -> AsyncGenerator[str, None]:
    """*body*, then *release*, however the stream ends."""
    try:
        async for chunk in body:
            yield chunk
    finally:
        try:
            await body.aclose()
        finally:
            release()


def _apply_agent_tuning(llm: BaseLLM, agent_cfg: dict[str, Any] | None) -> BaseLLM:
    """*llm* with the agent's model parameters as its defaults.

    Sampling (``temperature``, ``top_p``), the output cap and the reasoning
    effort an agent's owner set; unset ones keep the model's own. The
    shared instance is not changed. Parameters a model does not take are
    dropped when its request is built.
    """
    from fim_one.core.model.base import REASONING_INHERIT
    from fim_one.core.model.openai_compatible import OpenAICompatibleLLM

    if not agent_cfg or not isinstance(llm, OpenAICompatibleLLM):
        return llm
    tuning = read_tuning(agent_cfg.get("model_config_json"))
    effort: str | object | None = REASONING_INHERIT
    if tuning.reasoning_effort == "off":
        effort = None
    elif tuning.reasoning_effort is not None:
        effort = tuning.reasoning_effort
    if (
        tuning.temperature is None
        and tuning.top_p is None
        and tuning.max_output_tokens is None
        and effort is REASONING_INHERIT
    ):
        return llm
    # The agent may lower the model's output cap, not raise it: the
    # context budget is computed from the model's own cap.
    max_tokens = tuning.max_output_tokens
    if max_tokens is not None and llm.max_output_tokens:
        max_tokens = min(max_tokens, llm.max_output_tokens)
    return llm.with_tuning(
        temperature=tuning.temperature,
        top_p=tuning.top_p,
        max_tokens=max_tokens,
        reasoning_effort=effort,
    )


_STREAM_HEADERS = {
    "X-Accel-Buffering": "no",
    "Cache-Control": "no-cache, no-store",
}


class _TurnClient:
    """What a turn's stream asks whether its client is still there.

    Asked before each model step and between the frames the turn sends.
    A turn that keeps running does not care; any turn stops when it was
    asked to stop (its user, the platform, a record closed elsewhere) and
    when the server is stopping. Otherwise the request is asked, as before
    turns had records.
    """

    def __init__(self, request: Request) -> None:
        self._request = request
        self.handle: chat_turns.TurnHandle | None = None

    @property
    def record_only(self) -> bool:
        """Whether the turn was stopped before it started: it only stores the message."""
        return self.handle is not None and self.handle.record_only

    async def request_gone(self) -> bool:
        """Whether the request's client went away (the request alone is asked)."""
        return await self._request.is_disconnected()

    async def is_disconnected(self) -> bool:
        handle = self.handle
        if handle is not None:
            if handle.stop_requested or chat_turns.process_stopping():
                return True
            if handle.keep_running:
                return False
        return await self._request.is_disconnected()


@dataclasses.dataclass(frozen=True)
class _TurnEnd:
    """The last item a turn's task puts on its response's queue."""

    failure: BaseException | None = None


@dataclasses.dataclass(frozen=True)
class _Overflow:
    """The response read too slowly: its stream ends, the turn goes on."""


# Frames waiting for the response that started a turn. A turn tied to its
# client waits for the client to read (as when the response pulled the
# stream itself); a turn that keeps running does not wait: when its client
# falls this far behind, the response ends and the client follows the
# turn again through ``/chat/resume``.
_OUTBOX_FRAMES = 2000

_OutboxItem = str | _TurnEnd | _Overflow


async def _drive_turn(
    handle: chat_turns.TurnHandle,
    stream: AsyncGenerator[str, None],
    outbox: asyncio.Queue[_OutboxItem],
    turn_meter: OpenMeter,
) -> None:
    """Run a turn to its end, whoever is watching; close its record.

    The frames go to the response that started the turn for as long as it
    reads them. Cancelled (its client went away from a turn that does not
    keep running, its user stopped it, the server is stopping), the turn's
    own clean-up runs and its record says how it ended.
    """
    handle.started = True
    failure: BaseException | None = None
    # Stopped, or left by its client, before this task got to run.
    gone = not handle.keep_running and handle.observer_started and not handle.watched
    try:
        if handle.record_only or (not handle.stop_requested and not gone):
            async for frame in stream:
                if handle.record_only:
                    # Nobody waits for the frames of a turn that was stopped.
                    continue
                if handle.watched:
                    await _hand_over(handle, outbox, frame)
                elif not handle.keep_running:
                    # Its client went away. The cancel that says so can be
                    # lost (``asyncio.wait_for`` drops one that races its
                    # own result), so the turn is also ended here, at its
                    # next frame: closing the stream runs its clean-up.
                    break
    except asyncio.CancelledError:
        # Asked to stop: the stream has run its clean-up. What follows (the
        # record, the meter) must still be written.
        task = asyncio.current_task()
        if task is not None:
            task.uncancel()
    except Exception as exc:
        failure = exc
        logger.warning("Turn %s failed", handle.turn_id, exc_info=not handle.watched)
    finally:
        handle.finishing = True
        try:
            await stream.aclose()
        except Exception:
            logger.debug("Closing the stream of turn %s failed", handle.turn_id, exc_info=True)
        try:
            # A stream that never started has not closed its meter.
            await turn_meter.close()
        finally:
            await asyncio.shield(chat_turns.close_turn(handle))
            if handle.watched:
                # The last item: nothing follows it to wait for a read.
                try:
                    outbox.put_nowait(_TurnEnd(failure))
                except asyncio.QueueFull:
                    await _hand_over(handle, outbox, _TurnEnd(failure))


async def _hand_over(
    handle: chat_turns.TurnHandle, outbox: asyncio.Queue[_OutboxItem], item: _OutboxItem
) -> None:
    """Put *item* on the queue of the response that started the turn.

    A turn tied to its client goes on only once the client asked for the
    next frame, as when the response pulled the stream itself: a client
    that leaves stops the turn where it is, not some steps further on.
    """
    if not handle.keep_running:
        handle.taken.clear()
        await outbox.put(item)
        handle.waiting_since = time.monotonic()
        try:
            await _wait_for_read(handle)
        finally:
            handle.waiting_since = None
        return
    if _is_progress_frame(item) and not _progress_has_room(outbox):
        # Progress is dropped first: a slow reader keeps the frames that
        # say a call started and ended.
        return
    try:
        outbox.put_nowait(item)
    except asyncio.QueueFull:
        logger.info("The client of turn %s reads too slowly; ending its stream", handle.turn_id)
        handle.watched = False
        while not outbox.empty():
            outbox.get_nowait()
        outbox.put_nowait(_Overflow())


async def _wait_for_read(handle: chat_turns.TurnHandle) -> None:
    """Until the client of a turn tied to it read the frame handed over, or left."""
    while handle.watched and not handle.record_only and not handle.taken.is_set():
        waiter = asyncio.ensure_future(handle.taken.wait())
        try:
            await asyncio.wait({waiter}, timeout=1.0)
        finally:
            waiter.cancel()
        # A response abandoned while it waited to send (Auto mode's stream
        # wrapping this one) is not closed until it is garbage collected:
        # the request says whether its client is gone.
        if (
            not handle.taken.is_set()
            and handle.client_gone is not None
            and await handle.client_gone()
        ):
            handle.watched = False


async def _watch_turn(
    handle: chat_turns.TurnHandle,
    outbox: asyncio.Queue[_OutboxItem],
    start: Callable[[], None] | None = None,
) -> AsyncGenerator[str, None]:
    """The response of the request that started a turn: the turn's frames as they come.

    When the client goes away from a turn that does not keep running, the
    turn is cancelled and given ``_TURN_STOP_GRACE`` to wind down; one that
    keeps running is left to finish on its own.
    """
    handle.observer_started = True
    if start is not None:
        start()
    try:
        if handle.task is None:
            # Closed before its response began to be read: nothing to show.
            return
        while True:
            item = await outbox.get()
            if isinstance(item, _Overflow):
                return
            if isinstance(item, _TurnEnd):
                if item.failure is not None:
                    raise item.failure
                return
            yield item
            # The client asked for the next frame.
            handle.taken.set()
    finally:
        handle.watched = False
        # Whatever waits for a read waits no longer.
        handle.taken.set()
        if not handle.keep_running and handle.cancel_task():
            logger.info("Stream ended before turn %s finished — cancelling it", handle.turn_id)
            task = handle.task
            if task is not None:
                try:
                    await asyncio.wait({task}, timeout=_TURN_STOP_GRACE)
                except asyncio.CancelledError:
                    # This response's own task is being cancelled: the turn
                    # winds down on its own.
                    pass


# The entries a turn's record names (the portal's own leave it empty).
_RECORDED_ENTRIES = frozenset({"api", "mcp"})


def _record_entry(turn_meter: OpenMeter) -> str | None:
    """Where the turn was asked for, for its run record, when not the portal's chat."""
    scope = turn_meter.scope
    entry = scope.entry if scope is not None else None
    return entry if entry in _RECORDED_ENTRIES else None


async def _turn_response(
    generate: Callable[[list[dict[str, Any]]], AsyncGenerator[str, None]],
    client: _TurnClient,
    *,
    conversation_id: str | None,
    user_id: str,
    mode: str,
    agent_cfg: dict[str, Any] | None,
    turn_meter: OpenMeter,
    keep_running: bool,
    stores_message: bool = False,
) -> StreamingResponse:
    """The response of a ReAct or DAG turn, with the turn admitted and recorded.

    A turn without a conversation has no record and streams from the
    response itself, as before. One with a conversation gets its run
    record (refused when the conversation already has a running turn) and
    runs in a task of its own; the response watches it. *stores_message*:
    the stream stores the user's message, and says so on the handle.
    """
    handle: chat_turns.TurnHandle | None = None
    # The place held since ``_admit_turn`` becomes the turn's own count.
    _give_up_place()
    if conversation_id:
        handle = await chat_turns.open_turn(
            conversation_id=conversation_id,
            user_id=user_id,
            mode=mode,
            keep_running=keep_running,
            turn_id=str(uuid.uuid4()),
            agent_id=(agent_cfg or {}).get("agent_id"),
            entry=_record_entry(turn_meter),
            message_pending=stores_message,
        )
    if (preparing := _preparing.get()) is not None:
        preparing.handle = handle
    # No wait since the record exists: a stop finds the turn one way or the other.
    stopped_by = _done_preparing()
    if handle is None:
        # No record: counted in this process against the same limit.
        release = await chat_turns.claim_unrecorded_turn(user_id)
        response = StreamingResponse(
            _released_after(
                _metered_body(
                    _logged_turn(generate, conversation_id, mode, agent_cfg), turn_meter
                ),
                release,
            ),
            media_type="text/event-stream",
            headers=_STREAM_HEADERS,
        )
        # A response that is never read (its client went away before the
        # first byte) never runs its stream: the claim goes back with it.
        weakref.finalize(response, release)
        return response
    client.handle = handle
    _name_turn_on_meter(turn_meter, handle.turn_id)
    if not keep_running:
        handle.client_gone = client.request_gone
    outbox: asyncio.Queue[_OutboxItem] = asyncio.Queue(maxsize=_OUTBOX_FRAMES)
    stream = _metered_body(
        _logged_turn(generate, conversation_id, mode, agent_cfg, handle=handle), turn_meter
    )

    def start() -> None:
        # Not once the turn was stopped or closed before its response was read.
        if handle.task is None and not handle.finished.is_set():
            handle.task = spawn_background(
                _drive_turn(handle, stream, outbox, turn_meter),
                name=f"chat-turn-{handle.turn_id}",
            )

    handle.start = start
    if stopped_by is None and handle.stop_requested:
        # Stopped by its id, or between its record and here.
        start()
    if stopped_by is not None:
        # Its client may have left already: the message is stored all the same.
        handle.record_only = True
        handle.request_stop(actor=stopped_by)
        start()

    # A turn that keeps running starts now, whoever reads it. One tied to
    # its client starts when its response begins to be read, as when the
    # response ran the turn itself: a client gone before that costs nothing.
    if keep_running:
        start()
    return StreamingResponse(
        _watch_turn(handle, outbox, None if keep_running else start),
        media_type="text/event-stream",
        headers={**_STREAM_HEADERS, "X-Turn-Id": handle.turn_id},
    )


async def _resolve_llm(
    agent_cfg: dict[str, Any] | None,
    db: AsyncSession,
) -> BaseLLM:
    """Build an LLM with priority: agent config id > inline config > system default > ENV.

    The agent's model parameters are applied to whichever is chosen.
    """
    return _apply_agent_tuning(await _resolve_untuned_llm(agent_cfg, db), agent_cfg)


async def _resolve_untuned_llm(
    agent_cfg: dict[str, Any] | None,
    db: AsyncSession,
) -> BaseLLM:
    """The model an agent runs on, before its parameters are applied."""
    if agent_cfg:
        cfg = agent_cfg.get("model_config_json") or {}
        model_config_id = cfg.get("model_config_id") if isinstance(cfg, dict) else None
        if model_config_id:
            llm = await get_llm_by_config_id(
                db, model_config_id, owner_id=agent_cfg.get("owner_user_id")
            )
            if llm is not None:
                return llm
        # Inline custom parameters (legacy path, kept for compatibility)
        if cfg and isinstance(cfg, dict):
            llm = get_llm_from_config(cfg)
            if llm is not None:
                return llm
    # Model Group -> ENV fallback (Group-aware registry)
    registry = await get_model_registry_with_group(db)
    default_llm = registry.get_default()
    if not getattr(default_llm, "api_key", None):
        raise ValueError(
            "No LLM API key configured. "
            "Go to Admin → Models to add a model provider, "
            "or set LLM_API_KEY in your environment."
        )
    return default_llm


async def _resolve_fast_llm(
    agent_cfg: dict[str, Any] | None,
    db: AsyncSession,
) -> BaseLLM:
    """Fast LLM: agent fast_model_config_id > DB role='fast' > DB role='general' > ENV."""
    if agent_cfg:
        cfg = agent_cfg.get("model_config_json") or {}
        fast_id = cfg.get("fast_model_config_id") if isinstance(cfg, dict) else None
        if fast_id:
            llm = await get_llm_by_config_id(
                db, fast_id, owner_id=agent_cfg.get("owner_user_id")
            )
            if llm is not None:
                return llm
    # Model Group -> ENV fallback (Group-aware registry)
    registry = await get_model_registry_with_group(db)
    try:
        return registry.get_by_role("fast")
    except KeyError:
        return registry.get_default()


def _step_models(
    platform: ModelRegistry,
    agent_cfg: dict[str, Any] | None,
    llm: BaseLLM,
    fast_llm: BaseLLM,
) -> ModelRegistry:
    """The models a plan's steps choose from.

    The platform's, unless the agent names its own: then a step runs on the
    agent's fast model when it has one (what the form says it is for),
    otherwise on its main model; a step planned as ``fast`` or ``reasoning``
    gets the agent's fast or main model, where it names one.
    """
    cfg = (agent_cfg or {}).get("model_config_json") or {}
    if not isinstance(cfg, dict):
        return platform
    own_fast = bool(cfg.get("fast_model_config_id"))
    own_main = any(cfg.get(key) for key in ("model_config_id", "model_name", "model"))
    if not own_fast and not own_main:
        return platform
    models = ModelRegistry()
    reasoning = llm
    if not own_main:
        with contextlib.suppress(KeyError):
            reasoning = platform.get_by_role("reasoning")
    models.register("agent-main", llm, [] if own_fast else ["general"])
    models.register("agent-reasoning", reasoning, ["reasoning"])
    models.register("agent-fast", fast_llm, ["general", "fast"] if own_fast else ["fast"])
    return models


async def _resolve_model_supports_vision(
    agent_cfg: dict[str, Any] | None,
    db: AsyncSession,
) -> bool:
    """Check whether the resolved model config has vision support enabled.

    Mirrors :func:`_resolve_llm` resolution priority: agent config id >
    DB default model group > ``False`` fallback.
    """
    from fim_one.db.models.model_config import ModelConfig as ModelConfigORM

    if agent_cfg:
        cfg = agent_cfg.get("model_config_json") or {}
        model_config_id = cfg.get("model_config_id") if isinstance(cfg, dict) else None
        if model_config_id:
            owner_id = agent_cfg.get("owner_user_id")
            stmt = sa_select(ModelConfigORM.supports_vision).where(
                ModelConfigORM.id == model_config_id,
                ModelConfigORM.is_active == True,  # noqa: E712
                (ModelConfigORM.user_id.is_(None) | (ModelConfigORM.user_id == owner_id))
                if owner_id
                else ModelConfigORM.user_id.is_(None),
            )
            result = await db.execute(stmt)
            val = result.scalar_one_or_none()
            if val is not None:
                return bool(val)

    # Model Group fallback: check the active group's general model
    from fim_one.db.models.model_provider import ModelGroup

    group_stmt = (
        sa_select(ModelGroup)
        .where(
            ModelGroup.is_active == True  # noqa: E712
        )
        .limit(1)
    )
    group_result = await db.execute(group_stmt)
    group = group_result.scalar_one_or_none()
    if group is not None and group.general_model:
        return bool(group.general_model.supports_vision)

    # System default model: check is_default=True system config
    default_stmt = (
        sa_select(ModelConfigORM.supports_vision)
        .where(
            ModelConfigORM.user_id == None,  # noqa: E711
            ModelConfigORM.category == "llm",
            ModelConfigORM.is_default == True,  # noqa: E712
            ModelConfigORM.is_active == True,  # noqa: E712
        )
        .limit(1)
    )
    default_result = await db.execute(default_stmt)
    val = default_result.scalar_one_or_none()
    if val is not None:
        return bool(val)

    return False


async def _resolve_vision_llm(
    agent_cfg: dict[str, Any] | None,
    db: AsyncSession,
) -> BaseLLM | None:
    """Find the best vision-capable LLM for OCR / image description.

    Used by :class:`MarkItDownTool` and the RAG ingestion pipeline
    (:mod:`fim_one.web.api.knowledge_bases._ingest_document`) to power
    ``markitdown-ocr``. Returns ``None`` when no vision-capable model
    is available — callers MUST gracefully fall back to text-only
    extraction in that case (no regression vs. the pre-OCR behavior).

    Resolution order (first hit wins):

    1. **Primary LLM (consistency)** — if the agent's configured model
       (via ``model_config_id`` or the active ModelGroup's general
       model) has ``supports_vision=True``, reuse it. Same API key,
       same billing, same rate-limit bucket as the agent's main
       conversation. This is the happy path for the common
       ``gpt-4o / claude-3-5-sonnet / gemini-1.5-pro`` deployments.
    2. **Active ModelGroup's fast model** — if the primary cannot do
       vision, prefer the group's fast model next. Fast models
       (``gpt-4o-mini``, ``claude-haiku``, ``gemini-1.5-flash``) are
       the ideal OCR workhorse: cheap, low-latency, and usually
       multimodal.
    3. **Active ModelGroup's general model** — quality fallback.
       Usually redundant with step 1 but caught as a separate step
       for tenants whose ``agent_cfg`` points to a non-group model.
    4. **ENV fallback (optimistic)** — when NO active ModelGroup is
       configured (pure ENV mode), return the primary ENV LLM on the
       assumption that the user's ``LLM_MODEL`` supports vision.
       Bypassed when ``LLM_SUPPORTS_VISION=false`` is set — use that
       flag to opt out when the ENV-configured model does not support
       vision (e.g. DeepSeek-V3, Qwen-chat) to avoid a failing
       ``chat.completions.create`` call on every document upload.

    Reasoning models are intentionally **never** preferred. Reasoning
    tiers (o1, o3-mini, DeepSeek-R1) historically lack vision support
    and are the wrong tool for OCR (perception ≠ deliberation). If a
    workspace has only a reasoning model with ``supports_vision=True``
    it will still be picked up via the primary-LLM path, but this
    resolver does not actively rank it above fast/general.
    """
    from fim_one.db.models.model_provider import ModelGroup
    from fim_one.web.deps import _build_llm_from_group_model

    # Step 1 — Primary LLM if it advertises vision support.
    if await _resolve_model_supports_vision(agent_cfg, db):
        try:
            return await _resolve_llm(agent_cfg, db)
        except Exception:
            logger.warning(
                "Primary LLM marked supports_vision=True but resolution failed",
                exc_info=True,
            )

    # Step 2/3 — Walk the active ModelGroup. When a group is active,
    # it is the single source of truth — do NOT fall through to ENV
    # below, because the admin has explicitly curated the pool.
    group_stmt = (
        sa_select(ModelGroup)
        .where(
            ModelGroup.is_active == True  # noqa: E712
        )
        .limit(1)
    )
    group_result = await db.execute(group_stmt)
    group = group_result.scalar_one_or_none()

    if group is not None:
        # Priority order: fast (cost-optimal for OCR batching) →
        # general (quality fallback). Reasoning intentionally omitted.
        for candidate in (group.fast_model, group.general_model):
            if candidate is None or not candidate.supports_vision:
                continue
            built = _build_llm_from_group_model(candidate)
            if built is not None:
                return built
        # No model explicitly flagged as vision-capable. Rather than
        # disabling OCR entirely, try the general model as best-effort —
        # markitdown_core's try/except will fall back to text-only if
        # the model truly cannot handle vision at the wire level.
        if group.general_model is not None:
            logger.info(
                "No model in active ModelGroup has supports_vision=True; "
                "trying general model '%s' as best-effort OCR backend. "
                "To guarantee OCR: set supports_vision=True on a "
                "vision-capable model in Admin → Models.",
                group.general_model.name,
            )
            built = _build_llm_from_group_model(group.general_model)
            if built is not None:
                return built
        return None

    # Step 4 — ENV mode fallback (no active ModelGroup curated by admin).
    # Default is optimistic: assume LLM_MODEL supports vision (covers
    # gpt-4o, claude-3-5-sonnet, gemini-1.5-pro — the usual suspects).
    # Users whose ENV model can't do vision set LLM_SUPPORTS_VISION=false
    # to skip the optimistic attempt and avoid per-upload failure noise.
    if (os.getenv("LLM_SUPPORTS_VISION") or "").strip().lower() == "false":
        return None
    try:
        return await _resolve_llm(agent_cfg, db)
    except Exception:
        logger.warning("ENV vision fallback resolution failed", exc_info=True)
        return None


async def _build_markitdown_vision_deps(
    agent_cfg: dict[str, Any] | None,
    db: AsyncSession,
) -> OpenAICompatibleLLM | None:
    """Narrow the resolver's return to ``OpenAICompatibleLLM | None``.

    :class:`MarkItDownTool` and the RAG pipeline both need an
    ``OpenAICompatibleLLM`` (the concrete type that can be adapted by
    :class:`LiteLLMOpenAIShim`). :func:`_resolve_vision_llm` returns the
    wider ``BaseLLM`` type for orthogonality with the rest of the chat
    resolvers. This helper is the one place both callers reach for when
    they want MarkItDown-ready vision deps, so a future priority-rule
    change only happens here.
    """
    from fim_one.core.model.openai_compatible import OpenAICompatibleLLM

    llm = await _resolve_vision_llm(agent_cfg, db)
    if llm is None:
        logger.debug("Vision LLM resolver returned None — OCR disabled")
        return None

    if isinstance(llm, OpenAICompatibleLLM):
        logger.debug(
            "Vision LLM resolved: %s (model_id=%s)",
            type(llm).__name__,
            getattr(llm, "model_id", "unknown"),
        )
        return llm

    # Handle FallbackLLM: unwrap to primary if it's OpenAI-compatible
    from fim_one.core.model.fallback import FallbackLLM

    if isinstance(llm, FallbackLLM) and isinstance(llm.primary, OpenAICompatibleLLM):
        logger.debug(
            "Unwrapping FallbackLLM → primary %s for OCR",
            type(llm.primary).__name__,
        )
        return llm.primary

    logger.warning(
        "Vision LLM resolver returned %s (not OpenAICompatibleLLM) — "
        "OCR disabled for this conversation. Model: %s",
        type(llm).__name__,
        getattr(llm, "model_id", "unknown"),
    )
    return None


_PROJECT_ROOT = Path(__file__).resolve().parents[3]


def _conversation_sandbox_root(conversation_id: str | None) -> Path | None:
    """Compute the sandbox root for a conversation.

    Returns ``{data_dir}/sandbox/{conversation_id}`` when a conversation ID
    is provided, or ``None`` for anonymous sessions (which fall back to the
    global sandbox directories).

    The path lives under ``data/`` so that DooD (Docker-outside-of-Docker)
    volume mounts work correctly — ``./data:/app/data`` is already mounted
    in docker-compose.yml.

    Note: ``_PROJECT_ROOT`` is ``src/`` (parents[3] from chat.py), so we go
    one level up to reach the actual project root where ``data/`` lives.
    """
    if not conversation_id:
        return None
    return sandbox_base() / conversation_id


def _conversation_workspace(conversation_id: str | None) -> AgentWorkspace | None:
    """Build the conversation's AgentWorkspace on the SHARED sandbox directory.

    The sandboxed tools (file_ops, shell_exec, python_exec, node_exec) all
    operate on ``{sandbox_root}/workspace`` — see ``discover_builtin_tools``.
    The workspace must sit on the same directory: it is where large tool
    outputs get offloaded, and a file the model was just told about must be
    visible to every tool that could read it (including inside exec
    containers, which mount this directory as ``/workspace``).  Splitting
    the two produced "list shows it, file_ops can't find it" dead ends.
    """
    if not conversation_id:
        return None
    sandbox_root = _conversation_sandbox_root(conversation_id)
    assert sandbox_root is not None  # conversation_id was checked above
    return AgentWorkspace(conversation_id, directory=sandbox_root / "workspace")


async def _resolve_bound_kb_owner_map(
    kb_ids: list[str], agent_owner_id: str | None
) -> dict[str, str]:
    """Map bound KB ids to their owners, gated by agent-owner visibility.

    A bound KB delegates its content to whoever runs the agent, but the
    delegation is only valid while the AGENT OWNER can currently see the KB
    (own + subscribed). Bindings are validated at bind time, but
    subscriptions can be reclaimed later (org exit), so the reference must
    be re-checked at use time. KBs that fail the check, or that their owner
    has disabled, are simply absent from the returned map.
    """
    from fim_one.db import create_session as _kb_cs
    from fim_one.db.models.knowledge_base import KnowledgeBase as _KBModel

    async with _kb_cs() as _kb_db:
        if agent_owner_id:
            # The agent owner is the subject; the KB rule reads nothing of
            # the caller. A disabled KB is out of service for every agent
            # bound to it.
            return await kb_binding(
                _kb_db, _use_context(agent_owner_id, None, entry="chat"), kb_ids
            )
        kb_owner_map: dict[str, str] = {}
        _kb_result = await _kb_db.execute(
            sa_select(_KBModel.id, _KBModel.user_id).where(
                _KBModel.id.in_(kb_ids),
                _KBModel.is_active == True,  # noqa: E712
            )
        )
        for row in _kb_result.all():
            kb_owner_map[row[0]] = row[1]
    return kb_owner_map


async def _resolve_tools(
    agent_cfg: dict[str, Any] | None,
    conversation_id: str | None = None,
    user_id: str | None = None,
    *,
    entry: Entry | None = None,
    ctx: CallContext | None = None,
    sandbox_id: str | None = None,
) -> ToolRegistry:
    """Build tool registry, optionally scoped to a per-conversation sandbox.

    *entry* names where the tools will be used when that is not a chat turn
    (a ``call_agent`` delegate); it is what their call records carry. *ctx*,
    when the caller already holds the run's call context, is used as it is.

    *sandbox_id* names the directory the shell, code-execution and file
    tools work in when that is not *conversation_id*'s: a run's own
    directory (``core.assembly.sandbox``), or the conversation a delegate
    was called from. With neither, the registry has none of those tools.
    """
    # The context connector and MCP tools are built and recorded under.
    _tool_ctx = ctx or _use_context(
        user_id, agent_cfg, conversation_id=conversation_id, entry=entry
    )
    # An embedded session's host system narrows every lookup below.
    _grant = _tool_ctx.principal.host_grant
    sandbox_config = agent_cfg.get("sandbox_config") if agent_cfg else None
    sandbox_root: Path | None
    uploads_root: Path | None = None
    if is_run_sandbox(sandbox_id):
        # A run's own directory: everything the run writes is under it, so
        # removing it when the run ends removes all of it.
        assert sandbox_id is not None
        sandbox_root = run_sandbox_root(sandbox_id)
        uploads_root = sandbox_root / "uploads"
    else:
        _files_of = sandbox_id or conversation_id
        sandbox_root = _conversation_sandbox_root(_files_of)
        # Per-conversation uploads dir so generated images are isolated and
        # cleaned up when the conversation is deleted.
        if _files_of:
            uploads_base = Path(os.environ.get("UPLOADS_DIR", "uploads"))
            uploads_root = uploads_base / "conversations" / _files_of
    tools = get_tools(
        sandbox_root=sandbox_root,
        sandbox_config=sandbox_config,
        uploads_root=uploads_root,
    )
    if agent_cfg:
        cats = agent_cfg.get("tool_categories") or []
        tools = tools.filter_by_category(*cats)

    # ``send_notification`` acts for the caller, whichever agent it is used
    # through: it reaches the channels of the caller's organizations.
    tools = agent_runtime.bind_send_notification(tools, user_id)

    # Register the MarkItDown built-in tool with an injected vision LLM
    # resolved from the active workspace. Always registered (not gated by
    # category filter) because `convert_to_markdown` is a general-purpose
    # "read any file / URL" capability — the same tier as web_fetch.
    #
    # Resolved inside a local DB session (matches the GroundedRetrieveTool
    # pattern below). When no vision-capable model is available the tool
    # is still registered but runs in text-only mode, so agents never
    # lose the conversion capability on vision-less deployments.
    try:
        from fim_one.core.tool.builtin.markitdown_tool import MarkItDownTool
        from fim_one.db import create_session as _md_cs

        async with _md_cs() as _md_db:
            _md_vision_llm = await _build_markitdown_vision_deps(agent_cfg, _md_db)
        tools = tools.exclude_by_name("convert_to_markdown")
        tools.register(MarkItDownTool(vision_llm=_md_vision_llm, user_id=user_id))  # type: ignore[arg-type]
    except Exception:
        logger.warning(
            "Failed to register MarkItDownTool — Agent will not be able to "
            "call convert_to_markdown in this conversation",
            exc_info=True,
        )

    # When the agent is bound to knowledge bases, choose retrieval tool based on
    # RETRIEVAL_MODE: "grounding" → full pipeline, "simple" → basic RAG.
    # Priority: agent grounding_config.retrieval_mode > RETRIEVAL_MODE env > "grounding"
    kb_ids = agent_cfg.get("kb_ids") if agent_cfg else None
    if kb_ids:
        retrieval_mode = _get_retrieval_mode(agent_cfg)
        tools = tools.exclude_by_name("kb_retrieve", "grounded_retrieve")

        # Resolve per-KB owner for vector store path lookup.
        # Each KB's data lives under user_{owner}/kb_{id}/, so we need
        # the actual KB owner, not the agent owner or current user.
        # The map is visibility-gated against the agent owner (see
        # _resolve_bound_kb_owner_map); KBs that fail the check are dropped
        # from kb_ids too — retrieval must not fall back to resolving them
        # under the caller's namespace.
        kb_owner_map: dict[str, str] = {}
        try:
            _kb_owner_user = (
                (agent_cfg.get("owner_user_id") or user_id) if agent_cfg else user_id
            )
            kb_owner_map = await _resolve_bound_kb_owner_map(
                kb_ids, _kb_owner_user
            )
            _dropped_kbs = [k for k in kb_ids if k not in kb_owner_map]
            if _dropped_kbs:
                logger.info(
                    "Dropping %d bound KB(s) no longer visible to agent "
                    "owner %s: %s",
                    len(_dropped_kbs),
                    _kb_owner_user,
                    _dropped_kbs,
                )
                kb_ids = [k for k in kb_ids if k in kb_owner_map]
        except Exception:
            logger.warning("Failed to resolve KB owners", exc_info=True)

        if retrieval_mode == "simple":
            from fim_one.core.tool.builtin.kb_retrieve import KBRetrieveTool

            tools.register(
                KBRetrieveTool(
                    user_id=user_id,
                    kb_ids=kb_ids,
                    kb_owner_map=kb_owner_map,
                    top_k=read_kb_top_k((agent_cfg or {}).get("grounding_config")),
                )
            )
        else:
            from fim_one.core.tool.builtin.grounded_retrieve import GroundedRetrieveTool

            grounding_config: dict[str, Any] = (agent_cfg or {}).get("grounding_config") or {}
            confidence_threshold = grounding_config.get("confidence_threshold")
            tools.register(
                GroundedRetrieveTool(
                    kb_ids=kb_ids,
                    user_id=user_id,
                    kb_owner_map=kb_owner_map,
                    confidence_threshold=confidence_threshold,
                    top_k=read_kb_top_k(grounding_config),
                )
            )
    elif user_id:
        # No bound KBs — keep basic kb_retrieve with user scope: the model
        # names a knowledge base per call, and the caller may read the ones
        # they own that are switched on.
        from fim_one.core.tool.builtin.kb_retrieve import KBRetrieveTool

        async def _own_kbs(named_kb_ids: Sequence[str]) -> dict[str, str]:
            from fim_one.db import create_session as _own_kb_cs

            async with _own_kb_cs() as _own_kb_db:
                return await kb_binding(
                    _own_kb_db,
                    _use_context(
                        user_id, None, conversation_id=conversation_id, host_grant=_grant
                    ),
                    named_kb_ids,
                )

        tools = tools.exclude_by_name("kb_retrieve")
        tools.register(KBRetrieveTool(user_id=user_id, kb_resolver=_own_kbs))

    # Load connector tools when the agent has bound connectors.
    connector_ids = agent_cfg.get("connector_ids") if agent_cfg else None
    if connector_ids:
        from sqlalchemy import select
        from sqlalchemy.orm import selectinload

        from fim_one.core.tool.connector import get_connector_tool_mode
        from fim_one.core.tool.connector.database.meta_tool import get_database_tool_mode
        from fim_one.db import create_session
        from fim_one.db.models.connector import Connector as ConnectorModel

        try:
            async with create_session() as session:
                from fim_one.db.models.database_schema import (
                    DatabaseSchema as DatabaseSchemaModel,
                )

                # Judged by the agent owner's view (own + subscribed), so
                # org-shared and Market-installed connectors are accessible,
                # not just owner-owned ones. A connector its owner switched
                # off must not stay callable through agents that still
                # reference it.
                _conn_user_id = (
                    (agent_cfg.get("owner_user_id") or user_id) if agent_cfg else user_id
                )
                _conn_options = (
                    selectinload(ConnectorModel.actions),
                    selectinload(ConnectorModel.database_schemas).selectinload(
                        DatabaseSchemaModel.columns
                    ),
                )
                connectors: Sequence[Any]
                if _conn_user_id:
                    _conn_decision = await authorize_use(
                        session,
                        _use_context(user_id, agent_cfg, conversation_id=conversation_id, host_grant=_grant),
                        ResourceKind.CONNECTOR,
                        connector_ids,
                        options=_conn_options,
                    )
                    # ``owner_only`` is applied by database_tools() below.
                    connectors = _conn_decision.including("owner_only")
                else:
                    result = await session.execute(
                        select(ConnectorModel)
                        .options(*_conn_options)
                        .where(
                            ConnectorModel.id.in_(connector_ids),
                            ConnectorModel.user_id == user_id,
                            ConnectorModel.is_active == True,  # noqa: E712
                        )
                    )
                    connectors = result.scalars().all()

                # The caller's credential decides whether each connector is
                # offered, and every call is recorded (core/assembly/toolset).
                for _conn_tool in await connector_tools(
                    session,
                    _tool_ctx,
                    [c for c in connectors if c.type != "database"],
                    mode=get_connector_tool_mode(agent_cfg),
                ):
                    tools.register(_conn_tool)
                for _db_tool in await database_tools(
                    session,
                    _tool_ctx,
                    [c for c in connectors if c.type == "database"],
                    mode=get_database_tool_mode(agent_cfg),
                ):
                    tools.register(_db_tool)
        except Exception:
            logger.warning("Failed to load connector tools", exc_info=True)

    elif user_id and not agent_cfg:
        # No-agent mode: auto-discover every connector the caller can use
        # (progressive mode). Credentials, the fallback gate and the call
        # record are the same as in a chat with an agent.
        try:
            from sqlalchemy.orm import selectinload

            from fim_one.db import create_session
            from fim_one.db.models.connector import Connector as ConnectorModel
            from fim_one.db.models.database_schema import (
                DatabaseSchema as DatabaseSchemaModel,
            )

            async with create_session() as _ad_session:
                _ad_connectors = await list_usable(
                    _ad_session,
                    _use_context(
                        user_id, None, conversation_id=conversation_id, host_grant=_grant
                    ),
                    ResourceKind.CONNECTOR,
                    options=(
                        selectinload(ConnectorModel.actions),
                        selectinload(ConnectorModel.database_schemas).selectinload(
                            DatabaseSchemaModel.columns
                        ),
                    ),
                )
                for _ad_tool in await connector_tools(
                    _ad_session,
                    _tool_ctx,
                    [c for c in _ad_connectors if c.type != "database"],
                    mode="progressive",
                ):
                    tools.register(_ad_tool)
                for _ad_db_tool in await database_tools(
                    _ad_session,
                    _tool_ctx,
                    [c for c in _ad_connectors if c.type == "database"],
                    mode="progressive",
                ):
                    tools.register(_ad_db_tool)
        except Exception:
            logger.warning("Failed to auto-discover connectors", exc_info=True)

    # Skills are global SOPs — always loaded regardless of agent selection.
    # Skipped entirely when the Skills module is soft-shelved (off by default).
    if user_id:
        from fim_one.db import create_session as _feat_cs
        from fim_one.web.services.feature_flags import (
            SETTING_FEATURE_SKILLS as _SK,
        )
        from fim_one.web.services.feature_flags import (
            SETTING_FEATURE_WORKFLOWS as _WF,
        )
        from fim_one.web.services.feature_flags import (
            is_feature_enabled as _is_feat,
        )

        async with _feat_cs() as _feat_db:
            _skills_on = await _is_feat(_feat_db, _SK)
            _workflows_on = await _is_feat(_feat_db, _WF)

        if _skills_on:
            _all_skill_ids = await _resolve_user_skill_ids(user_id)
            # Registered in inline mode too: inline content is capped, and
            # read_skill serves the rest and the attached files.
            if _all_skill_ids:
                from fim_one.core.tool.builtin.read_skill import ReadSkillTool

                tools.register(
                    ReadSkillTool(
                        skill_ids=_all_skill_ids,
                        user_id=user_id,
                    )
                )

        # Workflows are static recipes — the deterministic twin of skills.
        # Exposed the same way (global, pull-on-demand via run_workflow),
        # regardless of agent selection. Skipped when the module is shelved.
        if _workflows_on:
            _all_workflow_ids = await _resolve_user_workflow_ids(user_id)
            if _all_workflow_ids:
                from fim_one.core.tool.builtin.run_workflow import RunWorkflowTool

                tools.register(
                    RunWorkflowTool(
                        workflow_ids=_all_workflow_ids,
                        user_id=user_id,
                    )
                )

    # File tools — always register when user is authenticated
    if user_id:
        from fim_one.core.tool.builtin.list_uploaded_files import ListUploadedFilesTool
        from fim_one.core.tool.builtin.read_uploaded_file import ReadUploadedFileTool

        tools.register(ListUploadedFilesTool(user_id=user_id))
        tools.register(ReadUploadedFileTool(user_id=user_id))

    # Inject Connector Builder tools when this is a Builder Agent.
    if agent_cfg and "builder" in (agent_cfg.get("tool_categories") or []):
        import re as _re

        _instructions = agent_cfg.get("instructions") or ""
        _m = _re.search(r"connector_id=([a-f0-9-]{36})", _instructions)
        if _m:
            _builder_cid = _m.group(1)
            from fim_one.core.tool.builtin.connector_builder import (
                ConnectorCreateActionTool,
                ConnectorDeleteActionTool,
                ConnectorGetSettingsTool,
                ConnectorImportOpenAPITool,
                ConnectorListActionsTool,
                ConnectorTestActionTool,
                ConnectorTestConnectionTool,
                ConnectorUpdateActionTool,
                ConnectorUpdateSettingsTool,
            )

            for _BCls in [
                ConnectorListActionsTool,
                ConnectorCreateActionTool,
                ConnectorUpdateActionTool,
                ConnectorDeleteActionTool,
                ConnectorUpdateSettingsTool,
                ConnectorTestActionTool,
                ConnectorGetSettingsTool,
                ConnectorTestConnectionTool,
                ConnectorImportOpenAPITool,
            ]:
                tools.register(_BCls(connector_id=_builder_cid, user_id=user_id or ""))  # type: ignore[abstract]
            logger.info("Injected connector builder tools for connector_id=%s", _builder_cid)

    # Inject Agent Builder tools when this is an Agent Builder Agent.
    if agent_cfg and "agent_builder" in (agent_cfg.get("tool_categories") or []):
        import re as _re2

        _instructions2 = agent_cfg.get("instructions") or ""
        _m2 = _re2.search(r"target_agent_id=([a-f0-9-]{36})", _instructions2)
        if _m2:
            _builder_aid = _m2.group(1)
            from fim_one.core.tool.builtin.agent_builder import (
                AgentAddConnectorTool,
                AgentGetSettingsTool,
                AgentListConnectorsTool,
                AgentRemoveConnectorTool,
                AgentSetModelTool,
                AgentUpdateSettingsTool,
            )

            for _BCls2 in [
                AgentGetSettingsTool,
                AgentUpdateSettingsTool,
                AgentListConnectorsTool,
                AgentAddConnectorTool,
                AgentRemoveConnectorTool,
                AgentSetModelTool,
            ]:
                tools.register(_BCls2(agent_id=_builder_aid, user_id=user_id or ""))  # type: ignore[abstract]
            logger.info("Injected agent builder tools for agent_id=%s", _builder_aid)

    # Inject DB Builder tools when this is a DB Builder Agent.
    if agent_cfg and "db_builder" in (agent_cfg.get("tool_categories") or []):
        import re as _re3

        _instructions3 = agent_cfg.get("instructions") or ""
        _m3 = _re3.search(r"connector_id=([a-f0-9-]{36})", _instructions3)
        if _m3:
            _builder_dbid = _m3.group(1)
            from fim_one.core.tool.builtin.db_builder import (
                DbAnnotateColumnTool,
                DbAnnotateTableTool,
                DbBatchSetVisibilityTool,
                DbGetConnectorSettingsTool,
                DbGetTableDetailTool,
                DbListTablesTool,
                DbRunSampleQueryTool,
                DbSetTableVisibilityTool,
                DbTestConnectionTool,
                DbUpdateConnectorSettingsTool,
            )

            for _BCls3 in [
                DbGetConnectorSettingsTool,
                DbUpdateConnectorSettingsTool,
                DbTestConnectionTool,
                DbListTablesTool,
                DbGetTableDetailTool,
                DbAnnotateTableTool,
                DbAnnotateColumnTool,
                DbSetTableVisibilityTool,
                DbBatchSetVisibilityTool,
                DbRunSampleQueryTool,
            ]:
                tools.register(_BCls3(connector_id=_builder_dbid, user_id=user_id or ""))  # type: ignore[abstract]
            logger.info("Injected db builder tools for connector_id=%s", _builder_dbid)

    # Filter out globally disabled built-in tools (admin setting).
    try:
        from fim_one.db import create_session as _cs_disabled
        from fim_one.web.api.admin import SETTING_DISABLED_BUILTIN_TOOLS as _SDBT
        from fim_one.web.api.admin_utils import get_setting as _get_setting

        async with _cs_disabled() as _disabled_db:
            _disabled_raw = await _get_setting(_disabled_db, _SDBT, default="[]")
        import json as _json

        _disabled_names = _json.loads(_disabled_raw)
        if isinstance(_disabled_names, list) and _disabled_names:
            tools = tools.exclude_by_name(*_disabled_names)
    except Exception:
        logger.warning("Failed to load disabled builtin tools setting", exc_info=True)

    # Load user-defined MCP servers — only fetch configs here; actual connection
    # happens inside the SSE generator (same coroutine) to avoid the anyio
    # cancel-scope cross-task RuntimeError on disconnect_all().
    try:
        from fim_one.db import create_session as _create_session

        # Determine which MCP servers to load based on agent config
        _agent_mcp_ids = agent_cfg.get("mcp_server_ids") if agent_cfg else None
        _user_servers: Sequence[Any] = ()

        if agent_cfg and not _agent_mcp_ids:
            # Agent exists but has no MCP servers selected — skip
            pass
        else:
            async with _create_session() as _mcp_db:
                if _agent_mcp_ids:
                    # Agent mode: load only the specified MCP servers, and
                    # only those the AGENT OWNER can currently see (own +
                    # subscribed) — mirrors the connector path's
                    # _conn_user_id. Binding is validated at bind time, but
                    # subscriptions can be reclaimed later (org exit), so the
                    # reference must be re-checked at use time. Credentials
                    # still resolve against the CALLER when the servers are
                    # connected (core/assembly/credentials).
                    _mcp_owner_id = (
                        agent_cfg.get("owner_user_id") or user_id
                        if agent_cfg
                        else user_id
                    )
                    if _mcp_owner_id:
                        _mcp_decision = await authorize_use(
                            _mcp_db,
                            _use_context(user_id, agent_cfg, conversation_id=conversation_id, host_grant=_grant),
                            ResourceKind.MCP_SERVER,
                            _agent_mcp_ids,
                        )
                        _user_servers = _mcp_decision.usable
                elif user_id:
                    # No-agent mode: load all visible active MCP servers
                    _user_servers = await list_usable(
                        _mcp_db,
                        _use_context(
                        user_id, None, conversation_id=conversation_id, host_grant=_grant
                    ),
                        ResourceKind.MCP_SERVER,
                    )

            if _user_servers:
                tools._pending_mcp_servers = list(_user_servers)  # type: ignore[attr-defined]
                tools._mcp_call_context = _tool_ctx  # type: ignore[attr-defined]
    except Exception:
        logger.warning("Failed to load MCP server configs", exc_info=True)

    # ------------------------------------------------------------------
    # Register CallAgentTool with all visible agents for multi-agent
    # delegation.
    # Only available when no specific agent is selected — prevents
    # marketplace agents from accessing other agents' private prompts.
    # ------------------------------------------------------------------
    if user_id and not agent_cfg:
        try:
            from fim_one.db import create_session as _cs_agents
            from fim_one.db.models.agent import Agent as AgentModel

            async with _cs_agents() as _cat_db:
                _visible_agents = await list_usable(
                    _cat_db,
                    _use_context(
                        user_id, None, conversation_id=conversation_id, host_grant=_grant
                    ),
                    ResourceKind.AGENT,
                    where=(AgentModel.is_builder == False,),  # noqa: E712
                )

            if _visible_agents:
                from fim_one.core.tool.builtin.call_agent import CallAgentTool

                # A catalogue of names. The delegate's configuration, tools
                # (its MCP servers included) and hooks are assembled by the
                # agent runtime when it is called, as for a chat with it.
                tools.register(
                    CallAgentTool(
                        available_agents=[
                            {"id": a.id, "name": a.name, "description": a.description or ""}
                            for a in _visible_agents
                        ],
                        # The delegate's calls are recorded as its own,
                        # not as the conversation's.
                        call_context=dataclasses.replace(
                            _tool_ctx,
                            binding=None,
                            entry="sub_agent",
                            conversation_id=None,
                            agent_id=None,
                        ),
                        # Its files are the conversation's, as in a chat
                        # with that agent in this conversation.
                        sandbox_id=conversation_id,
                    )
                )
        except Exception:
            logger.warning("Failed to build agent catalog", exc_info=True)

    return tools


async def _connect_pending_mcp_servers(
    tools: ToolRegistry,
    agent_cfg: dict[str, Any] | None = None,
) -> Any:
    """Connect to pending MCP servers and register their tools.

    Must be called from inside the SSE generator so that the anyio cancel
    scope created by stdio_client is entered and exited in the same coroutine.
    Returns the MCPClient (caller must call disconnect_all() in finally).

    When ``MCP_TOOL_MODE=progressive`` (the default), all MCP tools are
    consolidated into a single :class:`MCPServerMetaTool` with ``discover``
    and ``call`` subcommands instead of registering each tool individually.
    """

    pending = getattr(tools, "_pending_mcp_servers", None)
    if not pending:
        return None

    from fim_one.core.mcp import get_mcp_tool_mode

    # Whose credential each server is opened with, and which servers the
    # caller may not open at all, is decided in core/assembly.
    # A tool whose name is already registered is left out there, so that one
    # clashing name does not cost the turn.
    _mcp_tools, _mcp_client = await mcp_tools(
        getattr(tools, "_mcp_call_context", None) or _use_context(None, None),
        pending,
        mode=get_mcp_tool_mode(agent_cfg),
        taken=[_t.name for _t in tools.list_tools()],
    )
    for _mcp_tool in _mcp_tools:
        try:
            tools.register(_mcp_tool)
        except Exception:
            # From here the client is ours to hand back: nothing may raise
            # before the caller holds it and can disconnect it.
            logger.warning("Failed to register MCP tool %r", _mcp_tool.name, exc_info=True)
    return _mcp_client


# ---------------------------------------------------------------------------
# Image loading helper
# ---------------------------------------------------------------------------


def _get_retrieval_mode(agent_cfg: dict[str, Any] | None) -> str:
    """Resolve retrieval mode: agent grounding_config > RETRIEVAL_MODE env > 'grounding'."""
    grounding_config = (agent_cfg.get("grounding_config") or {}) if agent_cfg else {}
    return grounding_config.get("retrieval_mode") or os.environ.get("RETRIEVAL_MODE", "grounding")


def _kb_system_hint(agent_cfg: dict[str, Any]) -> str:
    """Return the system-prompt hint for KB retrieval based on RETRIEVAL_MODE."""
    retrieval_mode = _get_retrieval_mode(agent_cfg)
    tool_name = "kb_retrieve" if retrieval_mode == "simple" else "grounded_retrieve"

    # Common citation instructions shared by both modes
    hint = (
        f"\n\nYou have access to knowledge bases. When answering questions that "
        f"can be found in the knowledge bases, use the {tool_name} tool. "
        "Place citation markers [N] at the END of the sentence or claim they support, "
        "not at the beginning. Example: '\u6536\u8d2d\u4ef7\u683c\u4e3a\u6bcf\u80a13.70\u7f8e\u5143 [1]\u3002'\n"
        f"If you call {tool_name} multiple times, use the exact [N] numbers "
        "from each result block."
    )

    # Grounding-specific instructions
    if retrieval_mode != "simple":
        hint += (
            "\nThe confidence score indicates evidence quality \u2014 mention it for important claims. "
            "Source numbers are cumulative across calls "
            "(e.g., first call [1]-[5], second call [6]-[10])."
        )

    return hint


async def _resolve_skill_stubs(skill_ids: list[str], user_id: str) -> str:
    """Return a compact stub block for the skills *user_id* gets."""
    from fim_one.core.agent.context import SkillCatalog
    from fim_one.core.skills.runtime import skill_views
    from fim_one.db import create_session

    try:
        async with create_session() as session:
            views = await skill_views(session, skill_ids, user_id)
        return SkillCatalog(views, desc_chars=_SKILL_STUB_DESC_LEN).render()
    except Exception:
        logger.warning("Failed to resolve skill stubs", exc_info=True)
        return ""


async def _resolve_skill_descriptors(
    skill_ids: list[str],
    user_id: str,
) -> list[dict[str, str]]:
    """Return ``[{"name": ..., "description": ...}]`` for planner skill discovery.

    Capped like the skill catalog: at most ``CATALOG_MAX_SKILLS`` skills and
    ``CATALOG_TOTAL_CHARS`` characters, descriptions cut to ``CATALOG_DESC_CHARS``.
    """
    from fim_one.core.agent.context.skills import (
        CATALOG_DESC_CHARS,
        CATALOG_MAX_SKILLS,
        CATALOG_TOTAL_CHARS,
    )
    from fim_one.core.skills.runtime import skill_views
    from fim_one.db import create_session

    try:
        async with create_session() as session:
            views = await skill_views(session, skill_ids, user_id)
        out: list[dict[str, str]] = []
        used = 0
        for v in views[:CATALOG_MAX_SKILLS]:
            item = {"name": v.name[:200], "description": (v.description or "")[:CATALOG_DESC_CHARS]}
            used += len(item["name"]) + len(item["description"]) + 8
            if used > CATALOG_TOTAL_CHARS:
                break
            out.append(item)
        return out
    except Exception:
        logger.warning("Failed to resolve skill descriptors", exc_info=True)
        return []


async def _resolve_user_skill_ids(user_id: str) -> list[str]:
    """Fetch the skill IDs a user may use (own + org + subscribed, every switch on).

    Returns ``[]`` while the Skills module is shelved, so no caller can
    advertise skills (prompt stubs or inline content) that the disabled
    module's ``read_skill`` tool is not there to serve. The platform,
    organization and personal switches are decided in
    :mod:`fim_one.core.skills.runtime`.
    """
    from fim_one.core.skills.runtime import usable_skill_ids
    from fim_one.db import create_session
    from fim_one.web.services.feature_flags import (
        SETTING_FEATURE_SKILLS,
        is_feature_enabled,
    )

    try:
        async with create_session() as session:
            if not await is_feature_enabled(session, SETTING_FEATURE_SKILLS):
                return []
            return await usable_skill_ids(session, _use_context(user_id, None))
    except Exception:
        logger.warning("Failed to resolve user skill IDs", exc_info=True)
        return []


async def _resolve_user_workflow_ids(user_id: str) -> list[str]:
    """Fetch active, visible, inline-runnable workflow IDs for a user.

    Workflows are the *static recipe* twin of skills.  Excludes workflows
    carrying a ``HUMAN_INTERVENTION`` node — those block on approval and so are
    only triggerable from the Workflows page, never inline from an agent loop.
    Returns ``[]`` while the Workflows module is shelved.
    """
    from fim_one.core.workflow.blueprint_v2 import node_type_of
    from fim_one.core.workflow.types import NodeType
    from fim_one.db import create_session
    from fim_one.db.models.workflow import Workflow
    from fim_one.web.services.feature_flags import (
        SETTING_FEATURE_WORKFLOWS,
        is_feature_enabled,
    )

    try:
        async with create_session() as session:
            if not await is_feature_enabled(session, SETTING_FEATURE_WORKFLOWS):
                return []
            rows = await list_usable(
                session,
                _use_context(user_id, None),
                ResourceKind.WORKFLOW,
                columns=(Workflow.id, Workflow.blueprint),
                where=(Workflow.status == "active",),
            )
            ids: list[str] = []
            for wid, blueprint in rows:
                nodes = (blueprint or {}).get("nodes") or []
                if any(
                    node_type_of(n or {}) == NodeType.HUMAN_INTERVENTION
                    for n in nodes
                ):
                    continue
                ids.append(wid)
            return ids
    except Exception:
        logger.warning("Failed to resolve user workflow IDs", exc_info=True)
        return []


def _format_workflow_inputs(input_schema: Any) -> str:
    """Render a workflow's input schema as a compact ``name?:type`` field list."""
    if not isinstance(input_schema, dict):
        return ""
    props = input_schema.get("properties")
    if not isinstance(props, dict) or not props:
        return ""
    required = set(input_schema.get("required") or [])
    parts: list[str] = []
    for key, spec in props.items():
        typ = spec.get("type", "any") if isinstance(spec, dict) else "any"
        mark = "" if key in required else "?"
        parts.append(f"{key}{mark}:{typ}")
    return ", ".join(parts)


async def _resolve_workflow_stubs(workflow_ids: list[str]) -> str:
    """Return a compact stub block advertising runnable workflows."""
    from fim_one.db import create_session
    from fim_one.db.models.workflow import Workflow

    try:
        async with create_session() as session:
            result = await session.execute(
                sa_select(
                    Workflow.name, Workflow.description, Workflow.input_schema
                ).where(Workflow.id.in_(workflow_ids))
            )
            rows = result.all()
        if not rows:
            return ""
        lines = [
            "\n\n## Available Workflows",
            "Call run_workflow(name, inputs) to execute one of these "
            "deterministic automations:",
        ]
        for name, desc, input_schema in rows:
            if desc and len(desc) > _SKILL_STUB_DESC_LEN:
                desc = desc[: _SKILL_STUB_DESC_LEN - 3] + "..."
            stub = f"- **{name}**" + (f": {desc}" if desc else "")
            fields = _format_workflow_inputs(input_schema)
            if fields:
                stub += f" (inputs: {fields})"
            lines.append(stub)
        return "\n".join(lines)
    except Exception:
        return ""


def get_skill_tool_mode(agent_cfg: dict[str, Any] | None = None) -> str:
    """Determine skill tool mode from agent config or environment.

    Priority:
        1. Agent-level ``model_config_json.skill_tool_mode``
        2. Environment variable ``SKILL_TOOL_MODE``
        3. Default: ``"progressive"``
    """
    if agent_cfg:
        model_cfg = agent_cfg.get("model_config_json") or {}
        if isinstance(model_cfg, dict):
            mode = model_cfg.get("skill_tool_mode")
            if mode in ("progressive", "inline"):
                return str(mode)
    env_mode = os.environ.get("SKILL_TOOL_MODE", "progressive").lower()
    if env_mode in ("progressive", "inline"):
        return env_mode
    return "progressive"


async def _resolve_skill_inline(skill_ids: list[str], user_id: str) -> str:
    """Return the skills' content for inline injection into the system prompt (capped)."""
    from fim_one.core.agent.context import SkillInline
    from fim_one.core.skills.runtime import skill_views
    from fim_one.db import create_session

    try:
        async with create_session() as session:
            views = await skill_views(session, skill_ids, user_id)
        return SkillInline(views).render()
    except Exception:
        logger.warning("Failed to resolve inline skills", exc_info=True)
        return ""


async def _load_image_data_urls(
    image_ids: str,
    user_id: str | None,
) -> list[tuple[str, str, str]]:
    """Load images from disk and return list of ``(file_id, filename, data_url)``.

    File reads are offloaded to a thread so the event loop stays unblocked.

    Returns an empty list if *user_id* is ``None`` or no valid images are
    found.
    """
    if not user_id or not image_ids:
        return []

    from fim_one.web.api.files import UPLOAD_ROOT, _is_image, _load_index

    index = _load_index(user_id)
    results: list[tuple[str, str, str]] = []

    for fid in image_ids.split(","):
        fid = fid.strip()
        if not fid:
            continue
        meta = index.get(fid)
        if not meta:
            continue
        suffix = Path(str(meta["filename"])).suffix.lower()
        if not _is_image(suffix):
            continue
        file_path = UPLOAD_ROOT / f"user_{user_id}" / str(meta["stored_name"])
        if not file_path.exists():
            continue
        mime = meta.get("mime_type", "image/png")
        raw = await asyncio.to_thread(file_path.read_bytes)
        b64 = await asyncio.to_thread(base64.b64encode, raw)
        data_url = f"data:{mime};base64,{b64.decode('ascii')}"
        results.append((fid, str(meta["filename"]), data_url))

    return results


_VISION_ERROR_KEYWORDS = (
    "image",
    "vision",
    "image_url",
    "content_type",
    "multimodal",
    "not supported",
    "invalid content",
)


def _is_vision_error(exc: Exception) -> bool:
    """Check if an exception is likely caused by unsupported vision content."""
    msg = str(exc).lower()
    return any(kw in msg for kw in _VISION_ERROR_KEYWORDS)


async def _load_document_vision_urls(
    image_ids: str,
    user_id: str | None,
    doc_mode: str | None,
    model_supports_vision: bool = False,
) -> list[str]:
    """Load rendered PDF page images for vision-capable models.

    Scans the file IDs in *image_ids* for PDF documents and, when the active
    model supports vision (via Admin toggle), returns their pages as base64
    data URLs.

    Args:
        image_ids: Comma-separated file IDs from the chat request.
        user_id: Current user ID for file lookup.
        doc_mode: Explicit document processing mode (``"vision"`` / ``"text"``
            / ``None`` for auto).
        model_supports_vision: Whether the DB model config has vision enabled.

    Returns:
        List of base64 data URLs for rendered document pages / embedded images.
    """
    if not user_id or not image_ids:
        return []

    from fim_one.core.document.processor import _get_doc_processing_mode
    from fim_one.web.api.files import UPLOAD_ROOT, _load_index

    VISION_DOC_EXTENSIONS = {".pdf", ".docx", ".doc", ".pptx", ".ppt"}

    # Determine effective mode
    effective_mode = doc_mode or _get_doc_processing_mode()

    # Vision is only available when explicitly enabled in Admin → Models
    vision_available = model_supports_vision

    if effective_mode == "text" or (effective_mode == "auto" and not vision_available):
        return []

    index = _load_index(user_id)
    all_page_urls: list[str] = []

    for fid in image_ids.split(","):
        fid = fid.strip()
        if not fid:
            continue
        meta = index.get(fid)
        if not meta:
            continue
        suffix = Path(str(meta["filename"])).suffix.lower()
        if suffix not in VISION_DOC_EXTENSIONS:
            continue
        file_path = UPLOAD_ROOT / f"user_{user_id}" / str(meta["stored_name"])
        if not file_path.exists():
            continue

        from fim_one.core.document import DocumentProcessor

        if suffix == ".pdf":
            # Smart extraction: embedded images only for text-heavy pages,
            # full-page PNG only for scanned pages (no text layer).
            try:
                raw_images = await DocumentProcessor.extract_pdf_images(file_path)
                for img_bytes in raw_images:
                    if img_bytes[:2] == b"\xff\xd8":
                        mime = "image/jpeg"
                    elif img_bytes[:4] == b"\x89PNG":
                        mime = "image/png"
                    else:
                        mime = "image/png"
                    b64 = base64.b64encode(img_bytes).decode("ascii")
                    all_page_urls.append(f"data:{mime};base64,{b64}")
            except ImportError:
                logger.warning("PyMuPDF not installed, cannot extract PDF images")
            except Exception:
                logger.warning("PDF smart image extraction failed", exc_info=True)
        else:
            # DOCX/PPTX: extract embedded images
            _, image_bytes_list = await DocumentProcessor.extract_with_images(file_path)
            for img_bytes in image_bytes_list:
                # Detect MIME type from magic bytes
                if img_bytes[:2] == b"\xff\xd8":
                    mime = "image/jpeg"
                elif img_bytes[:4] == b"\x89PNG":
                    mime = "image/png"
                else:
                    mime = "image/png"
                b64 = base64.b64encode(img_bytes).decode("ascii")
                all_page_urls.append(f"data:{mime};base64,{b64}")

    return all_page_urls


# ---------------------------------------------------------------------------
# SSE ticket endpoint — issue a short-lived one-time token for SSE auth
# ---------------------------------------------------------------------------


@router.post("/chat/ticket")
async def issue_sse_ticket(
    current_user: User = Depends(get_current_user),  # noqa: B008
) -> dict[str, str]:
    """Generate a short-lived JWT ticket for SSE authentication.

    The ticket is valid for 60 seconds and can be passed as the ``token``
    field in the JSON body of ``POST /api/react``, ``POST /api/dag`` or
    ``POST /api/auto``; nothing else accepts it. Asked for with an API key,
    it acts as that key and stops working when the key does.
    """
    from fim_one.web.derived_credentials import create_stream_ticket, minting_credential

    _, api_key_id = minting_credential()
    return {
        "ticket": create_stream_ticket(
            str(current_user.id),
            api_key_id=api_key_id,
            session_generation=int(current_user.session_generation or 0),
        )
    }


# ---------------------------------------------------------------------------
# Inject endpoint — mid-stream message injection
# ---------------------------------------------------------------------------


class PageContextIn(BaseModel):
    """What a host page shows, sent with a message (ReAct only).

    Plain fields and one text, nothing else: the server reads none of it,
    and :class:`~fim_one.core.agent.context.HostPageContext` caps what the
    model is shown. The bounds here only stop an oversized request.
    """

    model_config = ConfigDict(extra="forbid")

    fields: dict[str, str | int | float | bool] | None = Field(default=None, max_length=200)
    text: str | None = Field(default=None, max_length=20000)

    @field_validator("fields")
    @classmethod
    def _bounded_fields(
        cls, value: dict[str, str | int | float | bool] | None
    ) -> dict[str, str | int | float | bool] | None:
        for key, item in (value or {}).items():
            if len(key) > 200:
                raise ValueError("a page field name is longer than 200 characters")
            if isinstance(item, str) and len(item) > 5000:
                raise ValueError("a page field value is longer than 5000 characters")
            if isinstance(item, int) and not isinstance(item, bool) and abs(item) >= 10**18:
                raise ValueError("a page field number is too large")
        return value


class ChatStreamRequest(BaseModel):
    """Request body for ReAct/DAG streaming endpoints."""

    q: str
    conversation_id: str | None = None
    agent_id: str | None = None
    token: str | None = None
    image_ids: str | None = None
    user_metadata: str | None = None
    doc_mode: str | None = None  # "vision" | "text" | None (auto)
    page_context: PageContextIn | None = None
    # The turn goes on when the client disconnects (stopped only through
    # ``/chat/stop``). Off: a disconnect cancels the turn.
    keep_running: bool = False

    @model_validator(mode="after")
    def _keep_running_needs_a_conversation(self) -> ChatStreamRequest:
        if self.keep_running and not self.conversation_id:
            raise ValueError("keep_running needs a conversation_id: the turn's results are kept there")
        return self


class InjectMessageRequest(BaseModel):
    """Request body for injecting a message into an active agent execution."""

    conversation_id: str
    content: str


@router.post("/chat/inject")
async def inject_message(
    body: InjectMessageRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> dict[str, Any]:
    """Inject a user message into a running agent execution.

    The message is queued for the agent to absorb at its next natural
    breakpoint (between iterations).  It is also persisted immediately
    to the conversation history.

    Returns 409 if no active execution exists for the conversation.
    """
    # Ownership check: verify the conversation belongs to the authenticated user.
    from fim_one.db.models import Conversation as _ConvModel

    _conv_result = await db.execute(
        sa_select(_ConvModel.user_id).where(_ConvModel.id == body.conversation_id)
    )
    _conv_owner = _conv_result.scalar_one_or_none()
    if _conv_owner is None or str(_conv_owner) != str(current_user.id):
        raise AppError("forbidden", status_code=403)

    # Sensitive word check — block before persisting or queuing
    matched = await _check_sensitive_words(body.content, db)
    if matched:
        raise AppError(
            "sensitive_word_blocked",
            status_code=400,
            detail_args={"words": ", ".join(matched)},
        )

    # A turn that was asked to stop reads no further message.
    here = chat_turns.local_turns_of([body.conversation_id])
    if here and all(turn.stop_requested for turn in here):
        raise AppError("no_active_execution", status_code=404)

    msg_id = uuid.uuid4().hex[:12]
    broker = get_broker()
    delivered = await broker.inject(
        body.conversation_id,
        InjectedMessage(id=msg_id, content=body.content),
    )
    if not delivered:
        raise AppError("no_active_execution", status_code=404)

    # Persist the injected message to DB immediately.
    try:
        from fim_one.db.models import Message as MessageModel

        inject_row_id = str(uuid.uuid4())
        msg = MessageModel(
            id=inject_row_id,
            conversation_id=body.conversation_id,
            role="user",
            content=body.content,
            message_type="inject",
        )
        db.add(msg)
        await db.commit()
        await record_event(
            body.conversation_id,
            MESSAGE_USER,
            {
                # The row's metadata is empty; the id the broker and
                # ``inject.absorbed`` / ``inject.recalled`` know the
                # message by sits beside it.
                **message_payload(
                    message_id=inject_row_id, content=body.content, message_type="inject"
                ),
                "inject_id": msg_id,
            },
        )
    except Exception:
        logger.warning(
            "Failed to persist injected message for conversation %s",
            body.conversation_id,
            exc_info=True,
        )

    return {"success": True, "id": msg_id}


class RecallInjectRequest(BaseModel):
    """Request body for recalling a queued inject message."""

    conversation_id: str
    inject_id: str


@router.post("/chat/inject/recall")
async def recall_inject(
    body: RecallInjectRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> dict[str, bool]:
    """Recall (cancel) a queued inject message before the agent consumes it."""
    # Ownership check: verify the conversation belongs to the authenticated user.
    from fim_one.db.models import Conversation as _ConvModel

    _conv_result = await db.execute(
        sa_select(_ConvModel.user_id).where(_ConvModel.id == body.conversation_id)
    )
    _conv_owner = _conv_result.scalar_one_or_none()
    if _conv_owner is None or str(_conv_owner) != str(current_user.id):
        raise AppError("forbidden", status_code=403)

    recalled = await get_broker().recall(body.conversation_id, body.inject_id)
    # A broker that passes the recall to another process cannot say whether
    # the message was still waiting there; the log can.
    if recalled and await inject_is_waiting(db, body.conversation_id, body.inject_id):
        # The row of ``messages`` stays; the log says it never reached the agent.
        await record_event(body.conversation_id, INJECT_RECALLED, {"inject_id": body.inject_id})
    return {"success": recalled}


class StopTurnRequest(BaseModel):
    """Request body for ``POST /chat/stop``."""

    conversation_id: str
    # The turn to stop. Without it, every running turn of the conversation.
    turn_id: str | None = None


@router.post("/chat/stop")
async def stop_turn(
    body: StopTurnRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> dict[str, Any]:
    """Stop a running turn of a conversation, whichever server process runs it.

    ``turn_id`` names the turn; without it every running turn of the
    conversation is stopped (two turns tied to their clients can run side
    by side). Returns the ids of the turns this request stopped: their
    records say ``cancelled``, their logs end with ``turn.ended``
    ``cancelled`` and each has a ``chat.turn_cancelled`` record. A turn run
    by another process stops at that process's next heartbeat. What a turn
    had produced stays in the conversation's event log. 404
    ``conversation_not_found`` for someone else's conversation, 404
    ``no_active_execution`` when nothing was stopped (nothing was running,
    or it ended before the stop reached it). Without ``turn_id`` a turn this
    process is still preparing is stopped too; it has no id to return yet.
    """
    from fim_one.core.audit import writer as audit_writer
    from fim_one.db.models import Conversation as _ConvModel

    owner = (
        await db.execute(sa_select(_ConvModel.user_id).where(_ConvModel.id == body.conversation_id))
    ).scalar_one_or_none()
    if owner is None or str(owner) != str(current_user.id):
        raise AppError("conversation_not_found", status_code=404)
    actor = audit_writer.actor_of(current_user)
    user_id = str(current_user.id)
    # The stop can wait for the turn to wind down; it holds no connection.
    await release_session(db)
    turn_ids = await chat_turns.stop_turn(
        body.conversation_id, user_id, actor, turn_id=body.turn_id
    )
    return {"stopped": True, "turn_ids": turn_ids}


# ---------------------------------------------------------------------------
# Resume endpoint (Conversation Recovery MVP)
# ---------------------------------------------------------------------------


class ResumeStreamRequest(BaseModel):
    """Request body for ``POST /chat/resume``.

    Clients pass the last-seen monotonic cursor; the server replays every
    persisted SSE event with ``cursor > request.cursor`` from the most
    recent assistant message on the conversation, followed by a final
    ``resume_done`` frame.
    """

    conversation_id: str
    cursor: int = -1  # -1 replays the full event log
    # The turn to follow. Without it, the conversation's running turn if it
    # has one, else the most recent assistant message (as before turns had
    # records).
    turn_id: str | None = None


# Following a turn this process runs: how often its new frames are looked for.
FOLLOW_POLL_SECONDS = 0.25
# Following a turn another process runs: how often its record is read, at
# first and at most (the wait grows by half each time).
REMOTE_POLL_SECONDS = 2.0
REMOTE_POLL_MAX_SECONDS = 10.0
# A comment line on a follow stream that has been quiet this long.
_KEEPALIVE_SECONDS = 15.0


def _replay_frame(evt: dict[str, Any]) -> str:
    return _sse(str(evt.get("event", "message")), {"cursor": evt.get("cursor"), "data": evt.get("data")})


async def _stored_turn_events(conversation_id: str, turn_id: str) -> list[dict[str, Any]]:
    """The stream events stored with the assistant message of *turn_id* (none: ``[]``)."""
    from fim_one.db import create_session
    from fim_one.db.models import ConversationEvent
    from fim_one.db.models import Message as MessageModel

    async with create_session() as db:
        payload = (
            await db.execute(
                sa_select(ConversationEvent.payload)
                .where(
                    ConversationEvent.conversation_id == conversation_id,
                    ConversationEvent.turn_id == turn_id,
                    ConversationEvent.type == "message.assistant",
                )
                .order_by(ConversationEvent.seq.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        message_id = payload.get("message_id") if isinstance(payload, dict) else None
        if not message_id:
            return []
        message = (
            await db.execute(
                sa_select(MessageModel).where(
                    MessageModel.id == message_id,
                    MessageModel.conversation_id == conversation_id,
                )
            )
        ).scalar_one_or_none()
    meta = message.metadata_ if message is not None and isinstance(message.metadata_, dict) else {}
    stored = meta.get("sse_events") if meta else None
    return [evt for evt in stored if isinstance(evt, dict)] if isinstance(stored, list) else []


async def _follow_turn(
    record: chat_turns.TurnRecord, cursor: int, user_id: str
) -> AsyncGenerator[str, None]:
    """A turn's frames after *cursor*: what it has produced, then what it produces.

    A turn this process runs is read from its frames in memory as they are
    added. A turn another process runs is waited for (its record is read
    every few seconds) and its frames are sent when it has ended, from its
    stored assistant message. ``resume_caught_up`` separates what was there
    when the follow began from what came after it; ``end`` closes a turn
    that finished or failed; ``resume_done`` closes the stream.
    """
    turn_id = record.turn_id
    replayed = 0
    last = cursor
    caught_up = False
    quiet_since = time.monotonic()

    def caught_up_frame(live: bool) -> str:
        return _sse("resume_caught_up", {"turn_id": turn_id, "replayed": replayed, "live": live})

    handle = chat_turns.local_turn(turn_id)
    status = record.status
    if handle is not None:
        index = 0
        # Held here: the handle lets go of the turn's frames when it ends.
        events: list[dict[str, Any]] = []
        while True:
            frames: list[str] = []
            if not events and handle.events is not None:
                events = handle.events
            while index < len(events):
                evt = events[index]
                index += 1
                position = evt.get("cursor")
                if isinstance(position, int) and position > cursor:
                    frames.append(_replay_frame(evt))
                    last = position
            replayed += len(frames)
            for frame in frames:
                yield frame
            if frames:
                quiet_since = time.monotonic()
            if not caught_up:
                caught_up = True
                yield caught_up_frame(True)
            if handle.finished.is_set() and index >= len(events):
                break
            if time.monotonic() - quiet_since >= _KEEPALIVE_SECONDS:
                quiet_since = time.monotonic()
                yield ": keepalive\n\n"
            waiter = asyncio.ensure_future(handle.finished.wait())
            try:
                await asyncio.wait({waiter}, timeout=FOLLOW_POLL_SECONDS)
            finally:
                waiter.cancel()
        status = handle.status
    else:
        delay = REMOTE_POLL_SECONDS
        current: chat_turns.TurnRecord | None = record
        while current is not None and current.status == chat_turns.STATUS_RUNNING:
            await asyncio.sleep(delay)
            delay = min(delay * 1.5, REMOTE_POLL_MAX_SECONDS)
            if time.monotonic() - quiet_since >= _KEEPALIVE_SECONDS:
                quiet_since = time.monotonic()
                yield ": keepalive\n\n"
            current = await chat_turns.turn_record(turn_id, record.conversation_id, user_id)
        status = current.status if current is not None else chat_turns.STATUS_INTERRUPTED
        for evt in await _stored_turn_events(record.conversation_id, turn_id):
            position = evt.get("cursor")
            if isinstance(position, int) and position > cursor:
                replayed += 1
                last = position
                yield _replay_frame(evt)
        yield caught_up_frame(False)
    if status in (chat_turns.STATUS_COMPLETED, chat_turns.STATUS_FAILED):
        yield _sse("end", {})
    yield _sse(
        "resume_done",
        {"replayed": replayed, "last_cursor": last, "turn_id": turn_id, "status": status},
    )


@router.post("/chat/resume")
async def resume_stream(
    body: ResumeStreamRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> StreamingResponse:
    """Replay cached SSE events for a disconnected stream.

    The ReAct / DAG endpoints persist every SSE frame to the assistant
    message's ``metadata_["sse_events"]`` with a monotonic ``cursor``.
    When a client's EventSource drops mid-turn, it can call this endpoint
    with the last cursor it successfully consumed and receive every event
    that landed afterwards — no agent work is re-run.

    Errors:
        - 404 ``conversation_not_found`` — conversation does not exist or
          is owned by a different user.
        - 404 ``no_recent_assistant_message`` — conversation has no
          assistant reply to resume from (e.g. the turn never completed).
    """
    from fim_one.db.models import (
        Conversation as _ConvModel,
    )
    from fim_one.db.models import (
        Message as MessageModel,
    )

    # -- Ownership check (never trust user_id from request body) -----------
    _owner = (
        await db.execute(sa_select(_ConvModel.user_id).where(_ConvModel.id == body.conversation_id))
    ).scalar_one_or_none()
    if _owner is None or str(_owner) != str(current_user.id):
        raise AppError("conversation_not_found", status_code=404)
    user_id = str(current_user.id)
    # The turn's record is read on a session of its own: this request's
    # gives its connection back first. A request that held one while it
    # waited for a second would, with a pool's worth arriving together,
    # wait for connections only those same requests could return.
    await release_session(db)

    # -- A turn with a run record: followed while it runs -----------------
    record: chat_turns.TurnRecord | None
    if body.turn_id:
        record = await chat_turns.turn_record(
            body.turn_id, body.conversation_id, user_id
        )
        if record is None:
            raise AppError("turn_not_found", status_code=404)
    else:
        record = await chat_turns.active_turn(body.conversation_id, user_id)
    if record is not None:
        # Following lasts as long as the turn does; the request's session
        # was released above and holds no connection meanwhile.
        return StreamingResponse(
            _follow_turn(record, body.cursor, user_id),
            media_type="text/event-stream",
            headers=_STREAM_HEADERS,
        )

    # -- Load the most recent assistant message with persisted events ------
    stmt = (
        sa_select(MessageModel)
        .where(
            MessageModel.conversation_id == body.conversation_id,
            MessageModel.role == "assistant",
        )
        .order_by(MessageModel.created_at.desc())
        .limit(1)
    )
    last_assistant = (await db.execute(stmt)).scalar_one_or_none()
    if last_assistant is None:
        raise AppError("no_recent_assistant_message", status_code=404)

    meta = last_assistant.metadata_ if isinstance(last_assistant.metadata_, dict) else {}
    cached_events: list[dict[str, Any]] = meta.get("sse_events", []) if meta else []
    if not isinstance(cached_events, list):
        cached_events = []

    # Filter by cursor.  Legacy events (persisted before this feature
    # shipped) may lack a cursor field — fall back to positional index so
    # resume still works on historical conversations.
    filtered: list[dict[str, Any]] = []
    for idx, evt in enumerate(cached_events):
        if not isinstance(evt, dict):
            continue
        raw_cursor = evt.get("cursor")
        cursor_val = raw_cursor if isinstance(raw_cursor, int) else idx
        if cursor_val > body.cursor:
            filtered.append({**evt, "cursor": cursor_val})
    # Everything to replay is in memory: the stream holds no connection.
    await release_session(db)

    async def _replay() -> AsyncGenerator[str, None]:
        for evt in filtered:
            event_name = str(evt.get("event", "message"))
            payload = {
                "cursor": evt.get("cursor"),
                "data": evt.get("data"),
            }
            yield _sse(event_name, payload)
        yield _sse(
            "resume_done",
            {
                "replayed": len(filtered),
                "last_cursor": filtered[-1]["cursor"] if filtered else body.cursor,
            },
        )

    return StreamingResponse(
        _replay(),
        media_type="text/event-stream",
        headers={
            "X-Accel-Buffering": "no",
            "Cache-Control": "no-cache, no-store",
        },
    )


# ---------------------------------------------------------------------------
# ReAct endpoint
# ---------------------------------------------------------------------------


@router.post("/react")
async def react_endpoint(
    request: Request,
    body: ChatStreamRequest,
) -> StreamingResponse:
    """Run a ReAct agent query with SSE progress updates.

    Parameters
    ----------
    request : Request
        The incoming HTTP request; used to detect client disconnects.
    body : ChatStreamRequest
        JSON request body containing the query and optional parameters.
    """
    return await _react_turn(request, body, None)


async def _react_turn(
    request: Request,
    body: ChatStreamRequest,
    admitted: _AdmittedTurn | None,
) -> StreamingResponse:
    """A ReAct turn. *admitted* is set when Auto mode already admitted it."""
    # Open from the first line: models are called before the response
    # starts (the domain is classified), and a turn refused or failed
    # before it streams has still consumed what it consumed.
    turn_meter = admitted.meter if admitted is not None else open_meter()
    try:
        return await _react_turn_metered(request, body, admitted, turn_meter)
    except BaseException:
        _give_up_place()
        _done_preparing()
        await turn_meter.close()
        raise


async def _react_turn_metered(
    request: Request,
    body: ChatStreamRequest,
    admitted: _AdmittedTurn | None,
    turn_meter: OpenMeter,
) -> StreamingResponse:
    q = body.q
    conversation_id = body.conversation_id
    agent_id = body.agent_id
    # The token in the body (an SSE ticket, an API key) or, for a caller
    # that sends it as a header (the embedded chat), the bearer token.
    token = body.token or _bearer_token(request)
    image_ids = body.image_ids
    user_metadata_str = body.user_metadata
    doc_mode = body.doc_mode

    from fim_one.db import create_session as _create_sw_session

    # -- Pre-stream resolution (before StreamingResponse) -------------------
    principal: Principal | None
    if admitted is not None:
        principal = admitted.principal
        user_system_instructions = admitted.system_instructions
        preferred_language = admitted.preferred_language
        user_timezone = admitted.timezone
    else:
        (
            principal,
            user_system_instructions,
            preferred_language,
            user_timezone,
        ) = await _resolve_user(token, allow_embed=True, allow_ticket=True)
    if principal is None:
        raise AppError("authentication_required", status_code=401)
    # Sensitive word check: block before starting the agent, and only once
    # the caller is known. Asked before, the answer would tell anyone
    # whether a word is on the administrator's list.
    await _refuse_sensitive_words(q)
    current_user_id: str = principal.user_id
    if principal.auth is AuthMethod.ORG_TOKEN and body.keep_running:
        # A turn that outlives its request would outlive the token's slot
        # among its requests at once (``web/org_tokens.py``).
        raise AppError(
            "org_token_keep_running_unsupported",
            status_code=422,
            detail="An organization token's turn ends with its request; keep_running is not available",
        )
    if body.keep_running and principal.auth not in (AuthMethod.SESSION, AuthMethod.API_KEY):
        # Only an account's own credentials start a turn that goes on
        # without its connection. An embedded session's turn ends when the
        # host page leaves: it would otherwise run on after the embed key
        # is switched off, with nobody able to stop it.
        raise AppError(
            "embed_keep_running_unsupported",
            status_code=422,
            detail="An embedded chat's turn ends with its connection; keep_running is not available",
        )
    if principal.host_grant is not None:
        await _check_embedded_turn(principal, conversation_id, agent_id)

    # What the host page showed, for the model: capped and labelled here,
    # appended to this turn's message, stored with it for later turns.
    _page_fragment: str | None = None
    if body.page_context is not None:
        if principal.host_grant is None:
            # Page content comes from a host page: the embedded chat only.
            raise AppError("page_context_embed_only", status_code=422)
        _page_ctx = HostPageContext.from_payload(
            body.page_context.fields, body.page_context.text
        )
        _page_fragment = _page_ctx.render() if _page_ctx is not None else None
        if _page_fragment:
            # The same word list as the message itself.
            async with _create_sw_session() as _pc_sw_db:
                _page_matched = await _check_sensitive_words(_page_fragment, _pc_sw_db)
            if _page_matched:
                raise AppError(
                    "sensitive_word_blocked",
                    status_code=400,
                    detail_args={"words": ", ".join(_page_matched)},
                )

    # Bind the user id to the rate-limiter contextvar so per-user token
    # buckets can partition state without threading user_id through every
    # BaseLLM wrapper.  Scoped to this task; released automatically when
    # the handler returns because StreamingResponse runs us in a fresh
    # asyncio task copy of the context.
    _rl_set_user(str(current_user_id))

    # Timezone: user profile → X-Timezone header → UTC fallback
    if not user_timezone:
        user_timezone = request.headers.get("X-Timezone") or None

    # Auto mode admitted the turn before routing it here; once is enough.
    if admitted is not None:
        agent_cfg, quota_at_start = admitted.agent_cfg, admitted.quota
    else:
        agent_cfg, quota_at_start = await _admit_turn(principal, conversation_id, agent_id)
    # The turn may consume what was left of the quota when it was admitted:
    # its agents stop starting model calls once that is used up.
    turn_meter.limit(quota_at_start.remaining)
    # The context this turn's resources are used and recorded under.
    turn_ctx = agent_runtime.call_context(
        principal, agent_cfg, conversation_id=conversation_id
    )
    if turn_meter.scope is None:
        # Not routed here by Auto mode, which names the turn its own.
        turn_meter.bind(_turn_scope(turn_ctx, conversation_id, "chat"))

    from fim_one.db import create_session as _create_session

    try:
        async with _create_session() as _llm_db:
            # One after another: an AsyncSession runs one statement at a
            # time, and concurrent use of it fails or leaks its connection.
            llm, fast_llm = await agent_runtime.resolve_models(
                agent_cfg, _llm_db, acting_user_id=principal.user_id
            )
            _context_budget = await get_effective_context_budget(_llm_db)
            model_supports_vision = await _resolve_model_supports_vision(agent_cfg, _llm_db)
            # Budget against the models this turn resolved, not the system
            # default.  The loop sends one message list to both, so it must
            # fit the smaller window.
            _budgets = await resolve_chat_context_budgets(
                llm, fast_llm, _llm_db, general_default=_context_budget
            )
            _context_budget = _budgets.shared
    except ValueError as exc:
        raise AppError(
            "agent_config_error",
            status_code=500,
            detail=str(exc),
            detail_args={"reason": str(exc)},
        ) from exc

    # -- Wrap primary LLM with fallback for availability resilience ----------
    if fast_llm and fast_llm is not llm:
        llm = FallbackLLM(primary=llm, fallback=fast_llm)

    # -- Run tool resolution and domain classification in parallel ----------
    # Both are independent: _resolve_tools hits DB/registry, classify_domain
    # calls the fast LLM.  Running concurrently saves ~1 RTT.
    from fim_one.core.planner.domain import classify_domain

    tools, _react_domain_hint = await asyncio.gather(
        agent_runtime.resolve_toolset(turn_ctx, agent_cfg),
        classify_domain(q, fast_llm),
    )

    # ask_user_question — ReAct-only human-in-the-loop clarification tool.
    # Registered here (not in _resolve_tools) so the DAG executor never
    # sees it: mid-plan questions don't fit a precomputed DAG.  Needs a
    # session factory independent of the request session because it polls
    # the confirmation_requests table while the response is streaming.
    # The embedded chat has no question cards to answer it with.
    try:
        from fim_one.core.tool.builtin.ask_user_question import AskUserQuestionTool
        from fim_one.db import create_session as _auq_create_session

        if principal.host_grant is None:
            tools.register(
                AskUserQuestionTool(
                    session_factory=_auq_create_session,
                    user_id=str(current_user_id),
                    agent_id=(agent_cfg or {}).get("agent_id"),
                    org_id=(agent_cfg or {}).get("org_id"),
                    conversation_id=conversation_id,
                )
            )
    except Exception:
        logger.warning(
            "Failed to register AskUserQuestionTool — agent cannot ask "
            "clarifying questions in this conversation",
            exc_info=True,
        )

    agent_instructions = agent_cfg["instructions"] if agent_cfg else None
    lang_directive = get_language_directive(preferred_language)

    # -- Layered extra_instructions assembly --------------------------------
    # Priority (high → low):
    #   1. Agent Directive   — the agent's core purpose / identity
    #   2. User Preferences  — language preference + personal instructions
    #   3. Capabilities      — KB hints, skills (additive)
    parts: list[str] = []
    if agent_instructions:
        parts.append(f"## Agent Directive\n{agent_instructions}")
    pref_parts: list[str] = []
    if lang_directive:
        pref_parts.append(lang_directive)
    if user_system_instructions:
        pref_parts.append(f"User's personal instructions:\n{user_system_instructions}")
    if pref_parts:
        parts.append("## User Preferences\n" + "\n\n".join(pref_parts))
    extra_instructions = "\n\n".join(parts) if parts else None

    if agent_cfg and agent_cfg.get("kb_ids"):
        grounding_hint = _kb_system_hint(agent_cfg)
        extra_instructions = (extra_instructions or "") + grounding_hint

    # Inject skill stubs — skills are global SOPs
    _react_skill_ids = await _resolve_user_skill_ids(current_user_id) if current_user_id else None
    if _react_skill_ids:
        _skill_mode = get_skill_tool_mode(agent_cfg)
        if _skill_mode == "inline":
            _skill_block = await _resolve_skill_inline(_react_skill_ids, current_user_id)
        else:
            _skill_block = await _resolve_skill_stubs(_react_skill_ids, current_user_id)
        if _skill_block:
            extra_instructions = (extra_instructions or "") + _skill_block

    # Inject workflow stubs — static recipes, the deterministic twin of skills
    _react_workflow_ids = (
        await _resolve_user_workflow_ids(current_user_id) if current_user_id else None
    )
    if _react_workflow_ids:
        _wf_block = await _resolve_workflow_stubs(_react_workflow_ids)
        if _wf_block:
            extra_instructions = (extra_instructions or "") + _wf_block
    if _react_domain_hint:
        _domain_instructions = (
            f"\n\n## Domain: {_react_domain_hint}\n"
            f"This is a {_react_domain_hint}-domain task requiring high accuracy.\n"
            f"Guidelines for {_react_domain_hint} tasks:\n"
            f"1. If the task requires citing laws, regulations, or precedents, "
            f"use web_search to verify them BEFORE writing. Do NOT guess article "
            f"numbers or fabricate case references from training data.\n"
            f"2. If the user's query and provided context already contain all "
            f"necessary information (e.g. a yes/no question, analysis of attached "
            f"documents), answer directly — do not force unnecessary searches.\n"
            f"3. If a matching skill is available (e.g. a {_react_domain_hint}-"
            f"advisor skill), call read_skill(name) to load the SOP.\n"
            f"4. When external research IS needed, conduct targeted searches "
            f"and cite only verified sources."
        )
        extra_instructions = (extra_instructions or "") + _domain_instructions

        # Escalate to reasoning model for domain tasks — Sonnet-class models
        # produce citation-level errors (wrong article numbers) in legal/medical
        # analysis.  Opus-class reasoning models have significantly higher
        # factual accuracy for domain-specific content.
        from fim_one.web.deps import get_model_registry_with_group

        try:
            async with _create_session() as _esc_db:
                _esc_registry = await get_model_registry_with_group(_esc_db)
            _reasoning_llm = _esc_registry.get_by_role("reasoning")
            if _reasoning_llm is not llm:
                logger.info(
                    "Domain escalation: upgrading ReAct model from %s to %s for %s-domain task",
                    getattr(llm, "model_id", "unknown"),
                    getattr(_reasoning_llm, "model_id", "unknown"),
                    _react_domain_hint,
                )
                llm = _reasoning_llm
                # The escalated model reads the same message list.
                _budgets = _budgets.with_main_model(llm)
                _context_budget = _budgets.shared
        except (KeyError, Exception) as exc:
            logger.debug(
                "Domain escalation: no reasoning model available (%s), "
                "continuing with general model",
                exc,
            )

    # Load attached images (async to avoid blocking the event loop)
    image_data: list[tuple[str, str, str]] = []
    if image_ids:
        image_data = await _load_image_data_urls(image_ids, current_user_id)

    # Gate user-uploaded images: only send as vision content when model supports it
    if image_data and not model_supports_vision:
        # Model doesn't support vision -- annotate query with file_ids + filenames
        img_refs = ", ".join(f"{fname} (file_id: {fid})" for fid, fname, _ in image_data)
        q = f"{q}\n\n[Attached images (text-only model, not displayed): {img_refs}]"

    # Load document vision pages (PDF/DOCX/PPTX rendered as images for vision models)
    doc_vision_urls: list[str] = []
    if image_ids:
        doc_vision_urls = await _load_document_vision_urls(
            image_ids=image_ids,
            user_id=current_user_id,
            doc_mode=doc_mode,
            model_supports_vision=model_supports_vision,
        )

    # Annotate query with file_ids for ALL attached files so the agent
    # knows the correct UUID to use with read_uploaded_file — regardless
    # of whether vision processed them.
    if image_ids and current_user_id:
        from fim_one.web.api.files import _load_index

        _attach_index = _load_index(current_user_id)
        handled_fids = {fid for fid, _, _ in image_data}
        unhandled: list[str] = []
        for _fid in image_ids.split(","):
            _fid = _fid.strip()
            if not _fid or _fid in handled_fids:
                continue
            _meta = _attach_index.get(_fid)
            if _meta:
                unhandled.append(f"  - {_meta.get('filename', 'unknown')} (file_id: {_fid})")
        if unhandled:
            q += (
                "\n\n[Attached files — use these file_ids with "
                "read_uploaded_file to access content:\n" + "\n".join(unhandled) + "]"
            )

    # The message the model reads this turn: the query, then the page.
    # With page content, the message is prepared once (it cannot carry a
    # fragment of its own) and stored that way, so history replays it as sent.
    if _page_fragment:
        q = HostPageContext.prepare(q)
    model_q = HostPageContext.join(q, _page_fragment)

    # What the stream asks whether to go on; told about the turn's record below.
    client = _TurnClient(request)

    async def generate(sse_events: list[dict[str, Any]]) -> AsyncGenerator[str, None]:
        t0 = time.time()
        _note_tool_sources(sse_events, tools)
        yield _emit(sse_events, "step", {"type": "thinking", "status": "start", "iteration": 1})

        # -- Optional persistence setup ------------------------------------
        db_session = None

        async def _persist_user_message() -> None:
            nonlocal db_session
            if conversation_id:
                try:
                    from fim_one.db import create_session
                    from fim_one.db.models import Message as MessageModel

                    db_session = create_session()
                    # Build final metadata by merging image info and caller-provided user_metadata
                    extra_meta: dict[str, Any] = {}
                    if user_metadata_str:
                        try:
                            parsed = json.loads(user_metadata_str)
                            if isinstance(parsed, dict):
                                extra_meta = parsed
                        except json.JSONDecodeError:
                            pass
                    # Only the server writes what history replays to the model.
                    extra_meta.pop(HOST_PAGE_METADATA_KEY, None)
                    final_metadata: dict[str, Any] = {}
                    all_images: list[dict[str, str]] = []
                    if image_data:
                        all_images.extend(
                            {
                                "file_id": fid,
                                "filename": fname,
                                "mime_type": durl.split(";")[0].split(":", 1)[1] if ":" in durl else "application/octet-stream",
                                "source": "upload",
                            }
                            for fid, fname, durl in image_data
                        )
                    # Include document files that contributed vision content
                    # so embedded images can be reconstructed in later turns.
                    if doc_vision_urls and image_ids and current_user_id:
                        from fim_one.web.api.files import _load_index as _dv_load_index

                        _dv_index = _dv_load_index(current_user_id)
                        _DOC_EXTS = {".pdf", ".docx", ".doc", ".pptx", ".ppt"}
                        for _dfid in image_ids.split(","):
                            _dfid = _dfid.strip()
                            _dmeta = _dv_index.get(_dfid)
                            if _dmeta:
                                _dname = str(_dmeta.get("filename", ""))
                                if Path(_dname).suffix.lower() in _DOC_EXTS:
                                    all_images.append(
                                        {
                                            "file_id": _dfid,
                                            "filename": _dname,
                                            "mime_type": str(_dmeta.get("mime_type", "")),
                                            "source": "document",
                                        }
                                    )
                    if all_images:
                        final_metadata["images"] = all_images
                    if extra_meta:
                        final_metadata.update(extra_meta)
                    if _page_fragment:
                        final_metadata[HOST_PAGE_METADATA_KEY] = _page_fragment
                    user_msg_id = str(uuid.uuid4())
                    user_msg = MessageModel(
                        id=user_msg_id,
                        conversation_id=conversation_id,
                        role="user",
                        content=q,
                        message_type="text",
                        metadata_=final_metadata if final_metadata else None,
                    )
                    db_session.add(user_msg)
                    await db_session.commit()
                    _recorder = _turn_recorder(sse_events)
                    if _recorder is not None:
                        _recorder.message(
                            "user",
                            message_id=user_msg_id,
                            content=q,
                            message_type="text",
                            metadata=final_metadata or None,
                        )
                    # Release connection back to pool immediately — the session
                    # is not needed during the long-running LLM execution phase.
                    await db_session.close()
                    db_session = None
                except Exception:
                    logger.warning(
                        "Failed to persist user message for conversation %s",
                        conversation_id,
                        exc_info=True,
                    )
                    if db_session:
                        await db_session.close()
                    db_session = None
                except BaseException:
                    # Cancelled on the way (its client went away before the
                    # first frame): the session is closed, not left holding
                    # the database's write lock with its transaction open.
                    if db_session:
                        await asyncio.shield(db_session.close())
                    db_session = None
                    raise

        # Shielded: a cancel that lands on the write (the client went away
        # before the first frame) does not interrupt it. An interrupted
        # commit can leave the connection checked out with its transaction
        # open, holding SQLite's write lock. The write goes on; the turn's
        # close waits for it (``chat_turns.close_turn``), so that the message
        # is in the turn's log before the turn's end.
        _persist = asyncio.ensure_future(_persist_user_message())
        if client.handle is not None:
            client.handle.message_pending = False
        if isinstance(sse_events, _TurnEvents):
            sse_events.pending_write = _persist
        await asyncio.shield(_persist)
        if client.record_only:
            if db_session:
                await db_session.close()
            raise asyncio.CancelledError

        # -- MCP connection (must happen inside generator for anyio cancel scope) --
        user_mcp_client = await agent_runtime.connect_mcp(tools, agent_cfg)

        # Register interrupt queue for mid-stream injection.
        interrupt_queue: InterruptQueue | None = None
        if conversation_id:
            interrupt_queue = await get_broker().register(conversation_id)

        progress_queue: asyncio.Queue[str] = asyncio.Queue(maxsize=1000)
        done_event = asyncio.Event()

        # Fan pending inline confirmations / user questions into the SSE
        # stream mid-turn.  The hook (or the ask_user_question tool) inside
        # the agent task commits a ConfirmationRequest row and fires the
        # bridge listener; this pump turns those rows into
        # ``awaiting_confirmation`` / ``awaiting_user_question`` SSE frames
        # while the DB poll is still blocked.  Scope falls back to the
        # conversation for agent-less playground runs so question cards
        # work without an agent binding.  Cancelled below at teardown.
        run_task: asyncio.Task[Any] | None = None
        _confirmation_pump_task = _start_confirmation_pump(
            (agent_cfg or {}).get("agent_id"),
            conversation_id,
            current_user_id,
            progress_queue,
            sse_events,
        )
        iter_start = time.time()
        thinking_done_iter = 0  # track which iteration's thinking-done was emitted
        current_iteration = 1  # track the current iteration for _on_answer_token
        answer_started = False
        # Fire-and-forget fast-LLM labels for the step timeline. Awaited (with
        # a short timeout) before ``sse_events`` is persisted so a late task
        # can't mutate the list mid-serialization.
        step_title_tasks: set[asyncio.Task[None]] = set()
        # Labels already produced, oldest first — fed back into the prompt so
        # consecutive look-alike iterations get distinct labels.
        step_title_history: list[str] = []
        # Two-phase labeling. An EARLY label fires mid-thinking (as soon as
        # enough reasoning has streamed) so the header updates before the
        # iteration's tool even starts; the DEFINITIVE label fires at tool
        # start with full context (tool + arguments) and overwrites it.
        early_title_spawned: set[int] = set()
        definitive_title_done: set[int] = set()

        async def _emit_step_title(
            iteration_no: int,
            reasoning: str,
            tool_name: str,
            tool_args: str,
            *,
            definitive: bool,
        ) -> None:
            title = await _generate_step_title(
                fast_llm,
                q,
                reasoning,
                tool_name,
                tool_args=tool_args,
                prev_titles=list(step_title_history[-5:]),
                preferred_language=preferred_language,
            )
            if not title:
                return
            # An early label must never clobber a definitive one that won the
            # race (fast thinking → both tasks in flight simultaneously).
            if not definitive and iteration_no in definitive_title_done:
                return
            if definitive:
                definitive_title_done.add(iteration_no)
            step_title_history.append(title)
            payload = {"iteration": iteration_no, "title": title}
            _append_event(sse_events, "step_title", payload)
            try:
                progress_queue.put_nowait(_sse("step_title", payload))
            except asyncio.QueueFull:
                logger.warning("SSE progress queue full, dropping step_title")

        def _spawn_step_title(
            iteration_no: int,
            reasoning: str,
            tool_name: str,
            tool_args: dict[str, Any] | None = None,
            *,
            definitive: bool = True,
        ) -> None:
            if fast_llm is None:
                return
            args_snip = ""
            if tool_args:
                try:
                    args_snip = json.dumps(tool_args, ensure_ascii=False, default=str)
                except (TypeError, ValueError):
                    args_snip = str(tool_args)
            task = asyncio.create_task(
                _emit_step_title(
                    iteration_no, reasoning, tool_name, args_snip,
                    definitive=definitive,
                )
            )
            step_title_tasks.add(task)
            task.add_done_callback(step_title_tasks.discard)
        # Track unique tool names invoked this run — surfaced in the
        # per-agent completion notification (see
        # ``fim_one.web.notifications.notify_agent_completion``).
        tools_used_in_run: list[str] = []

        def _emit_step(payload: dict[str, Any]) -> None:
            """Emit a step SSE event to both persistence list and queue."""
            _append_event(sse_events, "step", payload)
            try:
                progress_queue.put_nowait(_sse("step", payload))
            except asyncio.QueueFull:
                logger.warning("SSE progress queue full, dropping event")

        def on_iteration(
            iteration: int,
            action: Any,
            observation: str | None,
            error: str | None,
            step_result: Any = None,
        ) -> None:
            nonlocal iter_start, thinking_done_iter, current_iteration, answer_started

            # Handle injected user messages as a special SSE event.
            if getattr(action, "tool_name", None) == "__inject__":
                inject_payload: dict[str, Any] = {
                    "type": "inject",
                    "content": action.tool_args.get("content", ""),
                }
                if action.tool_args.get("id"):
                    inject_payload["id"] = action.tool_args["id"]
                _append_event(sse_events, "inject", inject_payload)
                try:
                    progress_queue.put_nowait(_sse("inject", inject_payload))
                except asyncio.QueueFull:
                    logger.warning("SSE progress queue full, dropping event")
                return

            # Handle tool selection phase indicator.
            if getattr(action, "tool_name", None) == "__selecting_tools__":
                phase_payload: dict[str, Any] = {
                    "phase": "selecting_tools",
                    "total_tools": action.tool_args.get("total", 0),
                }
                _append_event(sse_events, "phase", phase_payload)
                try:
                    progress_queue.put_nowait(_sse("phase", phase_payload))
                except asyncio.QueueFull:
                    logger.warning("SSE progress queue full, dropping event")
                return

            # -- Thinking start signal (emitted by agent before LLM call) --
            if action.type == "thinking":
                current_iteration = iteration
                # Iteration 1 already emitted as the initial event above.
                if iteration > 1:
                    _emit_step(
                        {
                            "type": "thinking",
                            "status": "start",
                            "iteration": iteration,
                        }
                    )
                return

            # -- Progress a running tool call reported --
            # Streamed and logged (``tool.progress``), not kept with the
            # message: a replay shows the finished call, not its progress.
            if action.type == "tool_progress":
                progress_payload: dict[str, Any] = {
                    "type": "iteration",
                    "status": "progress",
                    "iteration": iteration,
                    "tool_name": action.tool_name,
                    "tool_call_id": action.tool_call_id,
                    **(action.progress or {}),
                }
                progress_recorder = _turn_recorder(sse_events)
                if progress_recorder is not None:
                    progress_recorder.observe_sse("step", progress_payload)
                if _progress_has_room(progress_queue):
                    progress_queue.put_nowait(_progress_frame("step", progress_payload))
                return

            # -- Tool call lifecycle --
            if action.type == "tool_call":
                is_starting = observation is None and error is None

                if is_starting:
                    # Emit thinking done (once per iteration, before first tool)
                    if thinking_done_iter < iteration:
                        _emit_step(
                            {
                                "type": "thinking",
                                "status": "done",
                                "iteration": iteration,
                                "reasoning": action.reasoning,
                            }
                        )
                        thinking_done_iter = iteration
                        # Label the step off the loop's critical path.
                        _spawn_step_title(
                            iteration,
                            action.reasoning or "",
                            action.tool_name or "",
                            action.tool_args,
                        )

                    # Emit iteration start
                    iter_start = time.time()
                    # Record the tool for the completion notification.
                    # Deduplication happens inside the notifier — we
                    # record every call so order-of-first-use is stable.
                    if action.tool_name and action.tool_name not in tools_used_in_run:
                        tools_used_in_run.append(action.tool_name)
                    start_payload: dict[str, Any] = {
                        "type": "iteration",
                        "status": "start",
                        "iteration": iteration,
                        "tool_name": action.tool_name,
                        "tool_args": action.tool_args,
                        "reasoning": action.reasoning,
                    }
                    if getattr(action, "tool_call_id", None):
                        start_payload["tool_call_id"] = action.tool_call_id
                    _emit_step(start_payload)
                else:
                    # Emit iteration done. Calls of one step can overlap, so
                    # the call's own time is used when the loop measured it.
                    own_elapsed = getattr(step_result, "elapsed", None)
                    iter_elapsed = (
                        round(own_elapsed, 2)
                        if isinstance(own_elapsed, (int, float))
                        else round(time.time() - iter_start, 2)
                    )
                    payload: dict[str, Any] = {
                        "type": "iteration",
                        "status": "done",
                        "iteration": iteration,
                        "tool_name": action.tool_name,
                        "tool_args": action.tool_args,
                        "reasoning": action.reasoning,
                        "observation": observation,
                        "error": error,
                        "iter_elapsed": iter_elapsed,
                    }
                    if step_result is not None and hasattr(step_result, "run_fields"):
                        payload.update(step_result.run_fields())
                    if step_result is not None:
                        if getattr(step_result, "content_type", None):
                            payload["content_type"] = step_result.content_type
                        if getattr(step_result, "artifacts", None):
                            payload["artifacts"] = (
                                [
                                    {
                                        "name": a["name"],
                                        "url": f"/api/conversations/{conversation_id}/artifacts/{a['path'].split('/')[-1].split('_', 1)[0]}",
                                        "mime_type": a["mime_type"],
                                        "size": a["size"],
                                        "sha256": a.get("sha256", ""),
                                    }
                                    for a in step_result.artifacts
                                ]
                                if conversation_id
                                else step_result.artifacts
                            )
                    _emit_step(payload)
                return

            # -- Final answer --
            if action.type == "final_answer":
                if thinking_done_iter < iteration:
                    _emit_step(
                        {
                            "type": "thinking",
                            "status": "done",
                            "iteration": iteration,
                            "reasoning": action.reasoning,
                        }
                    )
                    thinking_done_iter = iteration
                    # Label the concluding iteration too — without this the
                    # final timeline node falls back to a raw reasoning
                    # excerpt while every tool iteration shows a clean title.
                    if iteration > 1 and action.reasoning:
                        _spawn_step_title(
                            iteration,
                            action.reasoning,
                            "final_answer",
                        )

                iter_start = time.time()
                _emit_step({"type": "answer", "status": "start"})
                answer_started = True
                return

        try:
            fast_usage_tracker = UsageTracker()
            memory = None
            if conversation_id:
                from fim_one.core.memory import DbMemory

                memory = DbMemory(
                    conversation_id=conversation_id,
                    max_tokens=_context_budget,
                    compact_llm=fast_llm,
                    user_id=current_user_id,
                    usage_tracker=fast_usage_tracker,
                    compact_input_budget=_budgets.fast,
                )
            context_guard = ContextGuard(
                compact_llm=fast_llm,
                default_budget=_context_budget,
                usage_tracker=fast_usage_tracker,
                custom_compact_prompt=agent_cfg.get("compact_instructions") if agent_cfg else None,
                compact_input_budget=_budgets.fast,
            )

            # Inject fast usage tracker into grounded retrieve tool
            from fim_one.core.tool.builtin.grounded_retrieve import GroundedRetrieveTool

            for tool in tools._tools.values():
                if isinstance(tool, GroundedRetrieveTool):
                    tool.set_usage_tracker(fast_usage_tracker)

            # Always pin web_search — it's a fundamental capability that
            # tool selection should never drop, regardless of domain.
            # ask_user_question likewise: clarification must stay available
            # no matter which domain the tool selector picks.
            _pinned: list[str] = ["web_search", "ask_user_question"]

            # --- Hook System bootstrap ---
            # Load any class_hooks declared on this agent's ``model_config_json``
            # and hand the resulting HookRegistry to ReAct.  The session factory
            # (``create_session``) is independent of the per-request session
            # so hooks can open/commit their own transactions (ApprovalGateHook
            # polls the ``confirmation_requests`` table from a background
            # task while the request is still streaming).
            _hook_registry = await agent_runtime.build_hooks(
                agent_cfg, conversation_id=conversation_id
            )

            agent = ReActAgent(
                llm=llm,
                tools=tools,
                extra_instructions=extra_instructions,
                max_iterations=min(
                    read_tuning((agent_cfg or {}).get("model_config_json")).max_iterations
                    or get_react_max_iterations(),
                    get_react_max_iterations(),
                ),
                memory=memory,
                context_guard=context_guard,
                fast_llm=fast_llm,
                user_timezone=user_timezone,
                agent_directive=agent_instructions,
                pinned_tools=_pinned,
                max_turn_tokens=get_react_max_turn_tokens(),
                max_turn_seconds=get_react_max_turn_seconds(),
                hook_registry=_hook_registry,
                agent_id=(agent_cfg or {}).get("agent_id"),
                org_id=(agent_cfg or {}).get("org_id"),
                user_id=current_user_id,
                # Per-conversation workspace: enables large-output offload,
                # budget-truncation rescue (workspace:// pointer) and the
                # pre-compaction transcript snapshot.  Without it those
                # recovery paths silently degrade to permanent data loss.
                workspace=_conversation_workspace(conversation_id),
                # FINAL-first answering: the loop ends on a finish signal
                # and stream_answer generates the answer as a genuinely
                # streamed turn.  Safe here because this path ALWAYS calls
                # stream_answer after run(); kill switch REACT_FINISH_SIGNAL=0.
                finish_signal=FINISH_SIGNAL_ENABLED,
                tool_error_policy=read_tuning(
                    (agent_cfg or {}).get("model_config_json")
                ).tool_error_policy,
            )

            # Only send images as vision content when model supports it
            if image_data and model_supports_vision:
                image_urls: list[str] | None = [url for _, _, url in image_data]
            else:
                image_urls = None
            # Append document vision page images (rendered PDF/DOCX/PPTX pages)
            if doc_vision_urls:
                image_urls = (image_urls or []) + doc_vision_urls

            # Rolling buffer of the CURRENT iteration's thinking tokens,
            # feeding the early (mid-thinking) step label. Fires on the FIRST
            # complete sentence — tool-decision reasoning is often a single
            # short CJK sentence, so a large char threshold would never
            # trigger and the label would always wait for the tool boundary.
            _think_buf: dict[str, Any] = {"iter": 0, "chars": 0, "parts": []}
            _EARLY_TITLE_MIN_CHARS = 12
            _EARLY_TITLE_MAX_CHARS = 80
            _SENTENCE_ENDS = ("。", "！", "？", "．", ".", "!", "?", "\n")

            def on_thinking_delta(token: str) -> None:
                """Push reasoning/thinking tokens to the SSE stream."""
                _emit_step({"type": "thinking", "status": "delta", "content": token})
                # Early label: as soon as this iteration's reasoning yields a
                # first sentence, label the step — BEFORE its tool starts.
                # The definitive label (tool + args context) overwrites it.
                if _think_buf["iter"] != current_iteration:
                    _think_buf["iter"] = current_iteration
                    _think_buf["chars"] = 0
                    _think_buf["parts"] = []
                if (
                    current_iteration in early_title_spawned
                    or current_iteration in definitive_title_done
                ):
                    return
                _think_buf["parts"].append(token)
                _think_buf["chars"] += len(token)
                sentence_done = _think_buf["chars"] >= _EARLY_TITLE_MIN_CHARS and any(
                    p in token for p in _SENTENCE_ENDS
                )
                if sentence_done or _think_buf["chars"] >= _EARLY_TITLE_MAX_CHARS:
                    early_title_spawned.add(current_iteration)
                    _spawn_step_title(
                        current_iteration,
                        "".join(_think_buf["parts"]),
                        "",
                        None,
                        definitive=False,
                    )

            async def _run() -> Any:
                nonlocal image_urls
                try:
                    return await agent.run(
                        model_q,
                        on_iteration=on_iteration,
                        image_urls=image_urls,
                        interrupt_queue=interrupt_queue,
                        on_thinking_delta=on_thinking_delta,
                    )
                except Exception as exc:
                    # Vision fallback: if document pages caused the error,
                    # strip them and retry with text-only mode.
                    if doc_vision_urls and _is_vision_error(exc):
                        logger.warning(
                            "Vision content rejected by model, retrying without "
                            "document page images: %s",
                            exc,
                        )
                        # Keep user-uploaded images, only remove doc pages
                        if image_data and model_supports_vision:
                            image_urls = [url for _, _, url in image_data]
                        else:
                            image_urls = None
                        return await agent.run(
                            model_q,
                            on_iteration=on_iteration,
                            image_urls=image_urls,
                            interrupt_queue=interrupt_queue,
                            on_thinking_delta=on_thinking_delta,
                        )
                    raise
                finally:
                    done_event.set()

            run_task = asyncio.create_task(_run())

            last_keepalive = time.time()
            while not done_event.is_set():
                try:
                    item = await asyncio.wait_for(progress_queue.get(), timeout=0.5)
                except TimeoutError:
                    if await client.is_disconnected():
                        logger.info("Client disconnected")
                        # The turn's task and the pump are cancelled in the
                        # outer ``finally``.
                        return
                    now = time.time()
                    if now - last_keepalive >= 15.0:
                        yield ": keepalive\n\n"
                        last_keepalive = now
                    continue
                last_keepalive = time.time()
                yield item

            while not progress_queue.empty():
                yield progress_queue.get_nowait()

            if run_task.cancelled():
                return

            result = run_task.result()

            # Emit answer start step event if the on_iteration callback
            # didn't (e.g. max iterations exceeded, no final_answer action).
            if not answer_started:
                yield _emit(sse_events, "step", {"type": "answer", "status": "start"})
            iter_start = time.time()

            # Notify frontend if context was compacted
            if memory and memory.was_compacted:
                compact_payload = {
                    "original_messages": memory._original_count,
                    "kept_messages": memory._compacted_count,
                }
                yield _emit(sse_events, "compact", compact_payload)

            # -- Stream answer to client (DAG-style) -----------------------
            yield _emit(sse_events, "answer", {"status": "start"})
            answer_chunks: list[str] = []
            # The tool loop may have used up the quota: the answer is then
            # not asked of a model, the turn ends on what the loop returned.
            quota_terminator_payload: dict[str, Any] | None = await _quota_stop(
                quota_at_start, turn_meter, current_user_id
            )
            quota_exceeded_mid_stream = quota_terminator_payload is not None
            _stopped_by_loop = quota_exceeded_mid_stream
            _streamed_chars_since_check = 0

            async def _answer_tokens() -> AsyncIterator[str]:
                if _stopped_by_loop:
                    for _chunk in _chunk_answer(strip_tool_protocol(result.answer or "")):
                        yield _chunk
                    return
                async for _piece in agent.stream_answer(
                    model_q,
                    result,
                    language_directive=lang_directive,
                ):
                    yield _piece

            try:
                async for _token in _answer_tokens():
                    answer_chunks.append(_token)
                    yield _emit(
                        sse_events,
                        "answer",
                        {"status": "delta", "content": _token},
                    )
                    # -- Mid-stream quota guard --------------------------
                    # About every 200 characters, compare what the user
                    # has used by now with their cap: what they had used
                    # when the turn was admitted plus what the turn's
                    # meter has counted since, with no database query.
                    # When the quota is exhausted we emit a structured
                    # terminator instead of letting the connection drop
                    # into a generic network error on the client.
                    if not quota_at_start.unlimited and not _stopped_by_loop:
                        _streamed_chars_since_check += len(_token)
                        if _streamed_chars_since_check >= 200:
                            _streamed_chars_since_check = 0
                            _used_now = _used_by_now(quota_at_start, turn_meter)
                            if _used_now >= quota_at_start.cap:
                                quota_exceeded_mid_stream = True
                                quota_terminator_payload = (
                                    _build_quota_terminator_payload(
                                        monthly_tokens=_used_now,
                                        user_quota=quota_at_start.cap,
                                        reset_at=(
                                            await quota_reset_at(current_user_id)
                                        ).isoformat(),
                                    )
                                )
                                logger.info(
                                    "Token quota exhausted mid-stream for user=%s "
                                    "(used=%s, quota=%s) — emitting "
                                    "structured terminator",
                                    current_user_id,
                                    _used_now,
                                    quota_at_start.cap,
                                )
                                break
                answer = "".join(answer_chunks)
            except Exception:
                logger.warning(
                    "stream_answer failed, falling back to result.answer",
                    exc_info=True,
                )
                answer = strip_tool_protocol(result.answer or "")
                for _ans_chunk in _chunk_answer(answer):
                    yield _emit(
                        sse_events,
                        "answer",
                        {"status": "delta", "content": _ans_chunk},
                    )
            yield _emit(sse_events, "answer", {"status": "done"})

            # -- Mid-stream quota terminator (clean close) ----------------
            # Emit the structured ``error`` event BEFORE ``done`` so the
            # frontend dialog reads the latest counters.  We still proceed
            # through the normal done/end path so the partial answer and
            # consumed tokens are persisted, mirroring how a successful
            # turn terminates.
            if quota_exceeded_mid_stream and quota_terminator_payload is not None:
                yield _emit(sse_events, "error", quota_terminator_payload)

            # -- Classify deliverables from all artifacts --
            all_artifacts_with_context: list[dict[str, Any]] = []
            for evt in sse_events:
                if evt["event"] == "step":
                    step_data = evt["data"]
                    if step_data.get("status") == "done" and step_data.get("artifacts"):
                        for a in step_data["artifacts"]:
                            all_artifacts_with_context.append(
                                {
                                    **a,
                                    "tool_name": step_data.get("tool_name", ""),
                                }
                            )

            all_artifacts_with_context = _dedupe_artifacts(all_artifacts_with_context)

            deliverables: list[dict[str, Any]] = []
            # Not after a quota stop: classifying is a further model call.
            if all_artifacts_with_context and fast_llm and not quota_exceeded_mid_stream:
                deliverables = await _classify_deliverables(
                    fast_llm,
                    answer,
                    all_artifacts_with_context,
                    usage_tracker=fast_usage_tracker,
                )

            elapsed = round(time.time() - t0, 2)
            last_iter_elapsed = round(time.time() - iter_start, 2)
            done_payload: dict[str, Any] = {
                "answer": answer,
                "iterations": result.iterations,
                "elapsed": elapsed,
                "iter_elapsed": last_iter_elapsed,
            }
            if deliverables:
                # Strip tool_name from deliverable dicts before sending to client
                done_payload["deliverables"] = [
                    {k: v for k, v in d.items() if k != "tool_name"} for d in deliverables
                ]
            if result.usage is not None:
                done_payload["usage"] = {
                    "prompt_tokens": result.usage.prompt_tokens,
                    "completion_tokens": result.usage.completion_tokens,
                    "total_tokens": result.usage.total_tokens,
                }
                # Prompt-cache observability: surface Anthropic-style
                # cache counters to the client so it can eventually
                # render cost savings.  Always present (zeros when the
                # provider doesn't report caching) so the frontend can
                # treat the field as non-optional.
                done_payload["cache"] = {
                    "read_tokens": result.usage.cache_read_input_tokens,
                    "creation_tokens": result.usage.cache_creation_input_tokens,
                }
            # Final drain of any remaining injected messages.
            if interrupt_queue is not None:
                remaining = await interrupt_queue.drain()
                if remaining:
                    done_payload["pending_injections"] = [m.content for m in remaining]

            # Settle outstanding step-title tasks before ``sse_events`` is
            # serialized below; anything still running after the grace period
            # is cancelled (a late label is decoration, not data).
            if step_title_tasks:
                _, _pending_titles = await asyncio.wait(
                    step_title_tasks, timeout=2.0
                )
                for _pt in _pending_titles:
                    _pt.cancel()
                while not progress_queue.empty():
                    yield progress_queue.get_nowait()

            # Appended here rather than at the yield below because the
            # assistant row (which stores ``sse_events``) is written in
            # between.  The cursor is kept so the wire frame can carry the
            # same one the persisted copy got.
            _done_entry = _append_event(sse_events, "done", done_payload)

            # -- Re-open a fresh DB session for persistence ----------------
            # The original session was closed right after saving the user
            # message to avoid holding a connection during LLM execution.
            if conversation_id:
                from fim_one.db import create_session

                db_session = create_session()

            # -- Persist assistant message BEFORE yielding done -----------
            if db_session and conversation_id:
                try:
                    from fim_one.db.models import (
                        Conversation,
                    )
                    from fim_one.db.models import (
                        Message as MessageModel,
                    )

                    react_thinking = _extract_final_thinking(result.messages)
                    react_metadata: dict[str, Any] = {
                        **done_payload,
                        "sse_events": sse_events,
                        "mode": "react",
                    }
                    if react_thinking is not None:
                        react_metadata["thinking"] = react_thinking
                    assistant_msg_id = str(uuid.uuid4())
                    assistant_msg = MessageModel(
                        id=assistant_msg_id,
                        conversation_id=conversation_id,
                        role="assistant",
                        content=answer,
                        message_type="done",
                        metadata_=react_metadata,
                    )
                    db_session.add(assistant_msg)
                    if "usage" in done_payload:
                        stmt = sa_select(Conversation).where(Conversation.id == conversation_id)
                        conv = (await db_session.execute(stmt)).scalar_one_or_none()
                        if conv:
                            conv.total_tokens = (conv.total_tokens or 0) + done_payload[
                                "usage"
                            ].get("total_tokens", 0)
                            if conv.model_name is None and llm.model_id:
                                conv.model_name = llm.model_id
                    await db_session.commit()
                    _recorder = _turn_recorder(sse_events)
                    if _recorder is not None:
                        _recorder.message(
                            "assistant",
                            message_id=assistant_msg_id,
                            content=answer,
                            message_type="done",
                            metadata=react_metadata,
                        )
                except Exception:
                    logger.warning(
                        "Failed to persist assistant message for conversation %s",
                        conversation_id,
                        exc_info=True,
                    )

            # What the turn consumed is on its way to the ledger by the time
            # the client hears "done" (written in the background).
            turn_meter.flush_soon()

            # -- Yield done IMMEDIATELY (no suggestions/title yet) ------
            yield _sse(
                "done",
                {"cursor": _done_entry["cursor"], "data": done_payload},
            )

            # -- Fire per-agent completion notification (if configured) ----
            # Fire-and-forget: the notifier ALWAYS catches its own errors
            # and never raises, so we don't need to guard it here.  It is
            # posted AFTER the ``done`` event reaches the client, so the
            # user never waits on outbound IM calls.
            try:
                from fim_one.db import create_session as _notify_create_session
                from fim_one.web.notifications import notify_agent_completion

                _agent_notify_shim = SimpleNamespace(
                    id=(agent_cfg or {}).get("agent_id"),
                    name=(agent_cfg or {}).get("name") or "Agent",
                    org_id=(agent_cfg or {}).get("org_id"),
                    user_id=(agent_cfg or {}).get("owner_user_id"),
                    model_config_json=(agent_cfg or {}).get("model_config_json"),
                )
                spawn_background(
                    notify_agent_completion(
                        agent=_agent_notify_shim,
                        conversation_id=conversation_id,
                        user_message=q,
                        final_answer=answer,
                        tools_used=list(tools_used_in_run),
                        duration_seconds=float(elapsed),
                        session_factory=_notify_create_session,
                    )
                )
            except Exception:
                # Scheduling itself should never fail, but do not let an
                # import/construction error tank the chat response.
                logger.debug(
                    "Failed to schedule completion notification task",
                    exc_info=True,
                )

            # -- Unregister interrupt queue immediately after done ------
            # No agent loop is consuming injected messages anymore.
            # Unregistering causes inject API to return 404, signaling
            # the frontend to queue messages for the next turn instead.
            if interrupt_queue is not None and conversation_id:
                await get_broker().unregister(conversation_id)
                interrupt_queue = None  # prevent double-unregister in finally

            # -- Inline suggestions (no-agent always on; agents opt in) -----
            # Generated synchronously between ``done`` and ``end`` so the
            # frontend can render them without a refetch round-trip.  Skipped
            # when the agent toggle is off or the answer is empty — both
            # eliminate the extra LLM call.
            _suggest_usage_tracker = UsageTracker()
            _suggest_followups_on = _suggest_followups_enabled(agent_cfg)
            _react_suggestions: list[str] = []
            if (
                _suggest_followups_on
                and (result.answer or "").strip()
                and not quota_exceeded_mid_stream
            ):
                yield _emit(sse_events, "post_processing", {})
                try:
                    _react_suggestions = await _generate_suggestions(
                        fast_llm,
                        q,
                        result.answer,
                        preferred_language=preferred_language,
                        usage_tracker=_suggest_usage_tracker,
                    )
                except Exception:
                    logger.debug(
                        "Inline suggestions generation failed", exc_info=True
                    )
                yield _emit(
                    sse_events, "suggestions", {"items": _react_suggestions}
                )
                # -- Persist suggestions into the assistant message metadata.
                # Refresh ``sse_events`` on disk so stored-conversation replay
                # surfaces both events on the next page-load.
                if conversation_id and _react_suggestions:
                    try:
                        from fim_one.db import create_session as _persist_create_session
                        from fim_one.db.models import Message as _MsgModel

                        async with _persist_create_session() as _persist_db:
                            _last_msg = (
                                await _persist_db.execute(
                                    sa_select(_MsgModel)
                                    .where(
                                        _MsgModel.conversation_id == conversation_id,
                                        _MsgModel.role == "assistant",
                                    )
                                    .order_by(_MsgModel.created_at.desc())
                                    .limit(1)
                                )
                            ).scalar_one_or_none()
                            if _last_msg is not None:
                                _md = dict(_last_msg.metadata_ or {})
                                _md["suggestions"] = _react_suggestions
                                _md["sse_events"] = sse_events
                                _last_msg.metadata_ = _md
                                await _persist_db.commit()
                    except Exception:
                        logger.debug(
                            "Failed to persist inline suggestions", exc_info=True
                        )

            # -- Send end after optional suggestions ------------------------
            yield _sse("end", {})

            # -- Background: title generation + fast-LLM token accounting --
            # These don't need to stream to the user; the conversation list
            # refetches title and tokens are observability only.
            _bg_conversation_id = conversation_id
            _bg_fast_llm = fast_llm
            _bg_query = q
            _bg_answer = result.answer
            _bg_preferred_language = preferred_language
            _bg_inline_summary = _suggest_usage_tracker.get_summary()

            async def _react_post_processing() -> None:
                """Background task for title + fast-LLM token tracking."""
                from fim_one.db import create_session as _bg_create_session

                _bg_db: AsyncSession | None = None
                try:
                    _bg_usage_tracker = UsageTracker()

                    if not _bg_conversation_id:
                        return

                    gen_title: str | None = None
                    try:
                        from sqlalchemy import func as _sa_func

                        from fim_one.db.models import (
                            Message as _MsgModel,
                        )

                        async with _bg_create_session() as _cnt_db:
                            msg_count = (
                                await _cnt_db.execute(
                                    sa_select(_sa_func.count())
                                    .select_from(_MsgModel)
                                    .where(_MsgModel.conversation_id == _bg_conversation_id)
                                )
                            ).scalar() or 0
                        if msg_count <= 2:
                            gen_title = await _generate_title(
                                _bg_fast_llm,
                                _bg_query,
                                _bg_answer,
                                preferred_language=_bg_preferred_language,
                                usage_tracker=_bg_usage_tracker,
                            )
                    except Exception:
                        logger.debug("Auto-title generation failed", exc_info=True)

                    _bg_db = _bg_create_session()
                    if gen_title:
                        try:
                            from sqlalchemy import update as _sa_update

                            from fim_one.db.models import Conversation

                            await _bg_db.execute(
                                _sa_update(Conversation)
                                .where(Conversation.id == _bg_conversation_id)
                                .values(title=gen_title)
                            )
                            await _bg_db.commit()
                        except Exception:
                            logger.debug("Failed to persist title", exc_info=True)

                    # Capture fast LLM token usage (combined inline + bg).
                    bg_fast_summary = _bg_usage_tracker.get_summary()
                    combined_tokens = (
                        bg_fast_summary.total_tokens
                        + _bg_inline_summary.total_tokens
                    )
                    if combined_tokens > 0:
                        try:
                            from sqlalchemy import func as _sa_func
                            from sqlalchemy import update as _sa_update

                            from fim_one.db.models import Conversation

                            await _bg_db.execute(
                                _sa_update(Conversation)
                                .where(Conversation.id == _bg_conversation_id)
                                .values(
                                    total_tokens=_sa_func.coalesce(Conversation.total_tokens, 0)
                                    + combined_tokens,
                                    fast_llm_tokens=_sa_func.coalesce(
                                        Conversation.fast_llm_tokens, 0
                                    )
                                    + combined_tokens,
                                )
                            )
                            await _bg_db.commit()
                        except Exception:
                            logger.warning("Failed to persist fast LLM tokens", exc_info=True)
                except Exception:
                    logger.warning("ReAct post-processing background task failed", exc_info=True)
                finally:
                    if _bg_db:
                        await _bg_db.close()

            spawn_background(_in_background_scope(turn_meter, _react_post_processing()))
        except (
            InputGuardrailTripwireTriggered,
            OutputGuardrailTripwireTriggered,
        ) as exc:
            # Content guardrail aborted the turn.  Emit a structured
            # ``guardrail_tripwired`` event the frontend renders as a
            # "blocked" notice, then close the stream cleanly so the
            # response never falls through to a 500.
            logger.info(
                "Guardrail tripwired (%s) — aborting ReAct turn",
                type(exc).__name__,
            )
            payload = _build_guardrail_tripwired_payload(exc)
            yield _emit(sse_events, "guardrail_tripwired", payload)
            elapsed = round(time.time() - t0, 2)
            yield _sse(
                "done",
                {
                    "answer": payload["reason"],
                    "iterations": 0,
                    "elapsed": elapsed,
                    "guardrail_tripwired": True,
                },
            )
            yield _sse("end", {})
        except Exception as exc:
            logger.exception("ReAct agent failed")
            elapsed = round(time.time() - t0, 2)
            yield _emit(sse_events, "error", _run_failed_payload(exc, elapsed))
            yield _sse("end", {})
        finally:
            await _stop_turn_task(run_task, "ReAct task")
            # Step titles still being written are decoration for a stream
            # that has ended.
            for _title_task in list(step_title_tasks):
                _title_task.cancel()
            if _confirmation_pump_task is not None:
                _confirmation_pump_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await _confirmation_pump_task
            _end_turn_events(sse_events)
            # Each step runs whatever the one before it raised: closing the
            # connections of a turn that is being cancelled raises.
            try:
                if user_mcp_client:
                    await user_mcp_client.disconnect_all()
            finally:
                try:
                    if conversation_id:
                        await get_broker().unregister(conversation_id)
                finally:
                    try:
                        if db_session:
                            await db_session.close()
                    finally:
                        await _flush_turn_events(sse_events)

    return await _turn_response(
        generate,
        client,
        conversation_id=conversation_id,
        user_id=current_user_id,
        mode="react",
        agent_cfg=agent_cfg,
        turn_meter=turn_meter,
        keep_running=body.keep_running,
        stores_message=True,
    )


# ---------------------------------------------------------------------------
# DAG endpoint
# ---------------------------------------------------------------------------


@router.post("/dag")
async def dag_endpoint(
    request: Request,
    body: ChatStreamRequest,
) -> StreamingResponse:
    """Run a DAG planner pipeline with SSE progress updates.

    Parameters
    ----------
    request : Request
        The incoming HTTP request; used to detect client disconnects.
    body : ChatStreamRequest
        JSON request body containing the query and optional parameters.
    """
    return await _dag_turn(request, body, None)


async def _dag_turn(
    request: Request,
    body: ChatStreamRequest,
    admitted: _AdmittedTurn | None,
) -> StreamingResponse:
    """A plan (DAG) turn. *admitted* is set when Auto mode already admitted it."""
    # See _react_turn: the meter is open before the first model call.
    turn_meter = admitted.meter if admitted is not None else open_meter()
    try:
        return await _dag_turn_metered(request, body, admitted, turn_meter)
    except BaseException:
        _give_up_place()
        _done_preparing()
        await turn_meter.close()
        raise


async def _dag_turn_metered(
    request: Request,
    body: ChatStreamRequest,
    admitted: _AdmittedTurn | None,
    turn_meter: OpenMeter,
) -> StreamingResponse:
    q = body.q
    conversation_id = body.conversation_id
    agent_id = body.agent_id
    token = body.token or _bearer_token(request)
    image_ids = body.image_ids
    dag_user_metadata_str = body.user_metadata
    dag_doc_mode = body.doc_mode
    if body.page_context is not None and admitted is None:
        # Page content reaches the model through the ReAct turn only.
        raise AppError("page_context_unsupported", status_code=422)

    # -- Pre-stream resolution ----------------------------------------------
    principal: Principal | None
    if admitted is not None:
        principal = admitted.principal
        user_system_instructions = admitted.system_instructions
        preferred_language = admitted.preferred_language
        user_timezone = admitted.timezone
    else:
        (
            principal,
            user_system_instructions,
            preferred_language,
            user_timezone,
        ) = await _resolve_user(token, allow_ticket=True)
    if principal is None:
        raise AppError("authentication_required", status_code=401)
    # The same word list as a ReAct turn, before the planner is asked and
    # after the caller is known.
    await _refuse_sensitive_words(q)
    current_user_id: str = principal.user_id

    # Bind the user id to the rate-limiter contextvar (see ReAct handler
    # above for the rationale).
    _rl_set_user(str(current_user_id))

    # Timezone: user profile → X-Timezone header → UTC fallback
    if not user_timezone:
        user_timezone = request.headers.get("X-Timezone") or None

    # Auto mode admitted the turn before routing it here; once is enough.
    if admitted is not None:
        agent_cfg, quota_at_start = admitted.agent_cfg, admitted.quota
    else:
        agent_cfg, quota_at_start = await _admit_turn(principal, conversation_id, agent_id)
    # The turn may consume what was left of the quota when it was admitted:
    # its agents stop starting model calls once that is used up.
    turn_meter.limit(quota_at_start.remaining)
    # The context this turn's resources are used and recorded under.
    turn_ctx = agent_runtime.call_context(
        principal, agent_cfg, conversation_id=conversation_id
    )
    if turn_meter.scope is None:
        # Not routed here by Auto mode, which names the turn its own.
        turn_meter.bind(_turn_scope(turn_ctx, conversation_id, "dag"))

    from fim_one.db import create_session as _create_session

    try:
        async with _create_session() as _llm_db:
            # One after another: an AsyncSession runs one statement at a
            # time, and concurrent use of it fails or leaks its connection.
            llm, fast_llm = await agent_runtime.resolve_models(
                agent_cfg, _llm_db, acting_user_id=principal.user_id
            )
            _fast_context_budget = await get_effective_fast_context_budget(_llm_db)
            _context_budget = await get_effective_context_budget(_llm_db)
            dag_model_supports_vision = await _resolve_model_supports_vision(
                agent_cfg, _llm_db
            )
            # Budget against the models this turn resolved, not the system
            # defaults: history and planning on the main model, steps and
            # compaction on the fast one.
            _budgets = await resolve_chat_context_budgets(
                llm,
                fast_llm,
                _llm_db,
                general_default=_context_budget,
                fast_default=_fast_context_budget,
            )
            _context_budget, _fast_context_budget = _budgets.main, _budgets.fast
    except ValueError as exc:
        raise AppError(
            "agent_config_error",
            status_code=500,
            detail=str(exc),
            detail_args={"reason": str(exc)},
        ) from exc

    # -- Wrap primary LLM with fallback for availability resilience ----------
    if fast_llm and fast_llm is not llm:
        llm = FallbackLLM(primary=llm, fallback=fast_llm)

    tools = await agent_runtime.resolve_toolset(turn_ctx, agent_cfg)
    agent_instructions = agent_cfg["instructions"] if agent_cfg else None
    lang_directive = get_language_directive(preferred_language)

    # -- Layered extra_instructions assembly (mirrors ReAct path) -----------
    parts: list[str] = []
    if agent_instructions:
        parts.append(f"## Agent Directive\n{agent_instructions}")
    pref_parts: list[str] = []
    if lang_directive:
        pref_parts.append(lang_directive)
    if user_system_instructions:
        pref_parts.append(f"User's personal instructions:\n{user_system_instructions}")
    if pref_parts:
        parts.append("## User Preferences\n" + "\n\n".join(pref_parts))
    extra_instructions = "\n\n".join(parts) if parts else None

    if agent_cfg and agent_cfg.get("kb_ids"):
        grounding_hint = _kb_system_hint(agent_cfg)
        extra_instructions = (extra_instructions or "") + grounding_hint

    # Inject skill stubs — skills are global SOPs
    _dag_skill_ids = await _resolve_user_skill_ids(current_user_id) if current_user_id else None
    _dag_skill_descs: list[dict[str, str]] = []
    if _dag_skill_ids:
        _skill_mode = get_skill_tool_mode(agent_cfg)
        if _skill_mode == "inline":
            _skill_block = await _resolve_skill_inline(_dag_skill_ids, current_user_id)
        else:
            _skill_block = await _resolve_skill_stubs(_dag_skill_ids, current_user_id)
        if _skill_block:
            extra_instructions = (extra_instructions or "") + _skill_block
        # Also resolve compact descriptors for planner skill discovery.
        _dag_skill_descs = await _resolve_skill_descriptors(_dag_skill_ids, current_user_id)

    # Inject workflow stubs — static recipes, the deterministic twin of skills
    _dag_workflow_ids = (
        await _resolve_user_workflow_ids(current_user_id) if current_user_id else None
    )
    if _dag_workflow_ids:
        _wf_block = await _resolve_workflow_stubs(_dag_workflow_ids)
        if _wf_block:
            extra_instructions = (extra_instructions or "") + _wf_block

    # Load attached images (async to avoid blocking the event loop)
    dag_image_data: list[tuple[str, str, str]] = []
    if image_ids:
        dag_image_data = await _load_image_data_urls(image_ids, current_user_id)

    # Gate user-uploaded images: only send as vision content when model supports it
    if dag_image_data and not dag_model_supports_vision:
        img_refs = ", ".join(f"{fname} (file_id: {fid})" for fid, fname, _ in dag_image_data)
        q = f"{q}\n\n[Attached images (text-only model, not displayed): {img_refs}]"

    # Load document vision pages (PDF/DOCX/PPTX rendered as images for vision models)
    dag_doc_vision_urls: list[str] = []
    if image_ids:
        dag_doc_vision_urls = await _load_document_vision_urls(
            image_ids=image_ids,
            user_id=current_user_id,
            doc_mode=dag_doc_mode,
            model_supports_vision=dag_model_supports_vision,
        )

    # What the stream asks whether to go on; told about the turn's record below.
    client = _TurnClient(request)

    async def generate(sse_events: list[dict[str, Any]]) -> AsyncGenerator[str, None]:
        t0 = time.time()
        _note_tool_sources(sse_events, tools)

        # -- Optional persistence setup ------------------------------------
        db_session = None

        async def _persist_user_message() -> None:
            nonlocal db_session
            if conversation_id:
                try:
                    from fim_one.db import create_session
                    from fim_one.db.models import Message as MessageModel

                    db_session = create_session()
                    # Build final metadata by merging image info and caller-provided user_metadata
                    dag_extra_meta: dict[str, Any] = {}
                    if dag_user_metadata_str:
                        try:
                            parsed = json.loads(dag_user_metadata_str)
                            if isinstance(parsed, dict):
                                dag_extra_meta = parsed
                        except json.JSONDecodeError:
                            pass
                    # Only the server writes what history replays to the model.
                    dag_extra_meta.pop(HOST_PAGE_METADATA_KEY, None)
                    dag_final_metadata: dict[str, Any] = {}
                    dag_all_images: list[dict[str, str]] = []
                    if dag_image_data:
                        dag_all_images.extend(
                            {
                                "file_id": fid,
                                "filename": fname,
                                "mime_type": durl.split(";")[0].split(":", 1)[1] if ":" in durl else "application/octet-stream",
                                "source": "upload",
                            }
                            for fid, fname, durl in dag_image_data
                        )
                    if dag_doc_vision_urls and image_ids and current_user_id:
                        from fim_one.web.api.files import _load_index as _dag_dv_load

                        _dag_dv_idx = _dag_dv_load(current_user_id)
                        _DAG_DOC_EXTS = {".pdf", ".docx", ".doc", ".pptx", ".ppt"}
                        for _dag_fid in image_ids.split(","):
                            _dag_fid = _dag_fid.strip()
                            _dag_meta = _dag_dv_idx.get(_dag_fid)
                            if _dag_meta:
                                _dag_name = str(_dag_meta.get("filename", ""))
                                if Path(_dag_name).suffix.lower() in _DAG_DOC_EXTS:
                                    dag_all_images.append(
                                        {
                                            "file_id": _dag_fid,
                                            "filename": _dag_name,
                                            "mime_type": str(_dag_meta.get("mime_type", "")),
                                            "source": "document",
                                        }
                                    )
                    if dag_all_images:
                        dag_final_metadata["images"] = dag_all_images
                    if dag_extra_meta:
                        dag_final_metadata.update(dag_extra_meta)
                    user_msg_id = str(uuid.uuid4())
                    user_msg = MessageModel(
                        id=user_msg_id,
                        conversation_id=conversation_id,
                        role="user",
                        content=q,
                        message_type="text",
                        metadata_=dag_final_metadata if dag_final_metadata else None,
                    )
                    db_session.add(user_msg)
                    await db_session.commit()
                    _recorder = _turn_recorder(sse_events)
                    if _recorder is not None:
                        _recorder.message(
                            "user",
                            message_id=user_msg_id,
                            content=q,
                            message_type="text",
                            metadata=dag_final_metadata or None,
                        )
                    # Release connection back to pool immediately — the session
                    # is not needed during the long-running LLM/DAG execution.
                    await db_session.close()
                    db_session = None
                except Exception:
                    logger.warning(
                        "Failed to persist user message for conversation %s",
                        conversation_id,
                        exc_info=True,
                    )
                    if db_session:
                        await db_session.close()
                    db_session = None
                except BaseException:
                    # Cancelled on the way (its client went away before the
                    # first frame): the session is closed, not left holding
                    # the database's write lock with its transaction open.
                    if db_session:
                        await asyncio.shield(db_session.close())
                    db_session = None
                    raise

        # Shielded: a cancel that lands on the write (the client went away
        # before the first frame) does not interrupt it. An interrupted
        # commit can leave the connection checked out with its transaction
        # open, holding SQLite's write lock. The write goes on; the turn's
        # close waits for it (``chat_turns.close_turn``), so that the message
        # is in the turn's log before the turn's end.
        _persist = asyncio.ensure_future(_persist_user_message())
        if client.handle is not None:
            client.handle.message_pending = False
        if isinstance(sse_events, _TurnEvents):
            sse_events.pending_write = _persist
        await asyncio.shield(_persist)
        if client.record_only:
            if db_session:
                await db_session.close()
            raise asyncio.CancelledError

        # -- MCP connection (must happen inside generator for anyio cancel scope) --
        dag_user_mcp_client = await agent_runtime.connect_mcp(tools, agent_cfg)

        # Register interrupt queue for mid-stream injection.
        dag_interrupt_queue: InterruptQueue | None = None
        if conversation_id:
            dag_interrupt_queue = await get_broker().register(conversation_id)

        fast_usage_tracker = UsageTracker()

        # -- Load conversation context for multi-turn DAG planning ----------
        # When images are attached, annotate the query so the text-only
        # planner is aware of them.
        enriched_query = q
        if dag_image_data or dag_doc_vision_urls:
            annotations: list[str] = []
            if dag_image_data:
                img_refs = ", ".join(
                    f"{fname} (file_id: {fid})" for fid, fname, _ in dag_image_data
                )
                annotations.append(f"Attached images: {img_refs}")
            if dag_doc_vision_urls:
                annotations.append(
                    f"Document vision: {len(dag_doc_vision_urls)} PDF page(s) rendered for visual analysis"
                )
            enriched_query = f"{q}\n\n[{'; '.join(annotations)}]"
        dag_memory = None
        if conversation_id:
            try:
                from fim_one.core.memory import DbMemory

                dag_memory = DbMemory(
                    conversation_id=conversation_id,
                    max_tokens=_context_budget,
                    compact_llm=fast_llm,
                    user_id=current_user_id,
                    usage_tracker=fast_usage_tracker,
                    compact_input_budget=_fast_context_budget,
                )
                history = await dag_memory.get_messages()
                if history:
                    from fim_one.core.memory.compact import CompactUtils as _CU

                    context_lines = []
                    for msg in history:
                        prefix = "User" if msg.role == "user" else "Assistant"
                        context_lines.append(f"{prefix}: {_CU.content_as_text(msg.content)}")
                    context_str = "\n".join(context_lines)
                    enriched_query = (
                        f"Previous conversation:\n{context_str}\n\nCurrent request: {q}"
                    )

                    # Truncate enriched_query if too large for planner.
                    from fim_one.core.memory.compact import CompactUtils
                    from fim_one.core.memory.context_guard import _COMPACT_PROMPTS

                    enriched_tokens = CompactUtils.estimate_tokens(enriched_query)
                    if enriched_tokens > 16_000:
                        # Summarised in parts when the history does not fit
                        # the fast model's window; None means it could not
                        # be summarised at all.
                        summary = (
                            await CompactUtils.summarize_history(
                                history,
                                fast_llm,
                                _COMPACT_PROMPTS["planner_input"],
                                input_budget=_fast_context_budget,
                                usage_tracker=fast_usage_tracker,
                            )
                            if fast_llm
                            else None
                        )
                        if summary:
                            enriched_query = (
                                f"Previous conversation (summary):\n{summary}\n\n"
                                f"Current request: {q}"
                            )
                        else:
                            enriched_query = (
                                f"Previous conversation:\n"
                                f"{context_str[-20000:]}\n\n"
                                f"Current request: {q}"
                            )
            except Exception:
                logger.warning(
                    "Failed to load conversation history for DAG planning (conversation %s)",
                    conversation_id,
                    exc_info=True,
                )

        progress_queue: asyncio.Queue[str] = asyncio.Queue(maxsize=1000)
        done_event = asyncio.Event()

        # Inline confirmation pump: the same entry as the ReAct handler,
        # so a chat with no agent is served under its conversation here too.
        exec_task: asyncio.Task[Any] | None = None
        _dag_confirmation_pump_task = _start_confirmation_pump(
            (agent_cfg or {}).get("agent_id"),
            conversation_id,
            current_user_id,
            progress_queue,
            sse_events,
        )

        # Step-level checkpoint: keyed by conversation + raw query hash so a
        # retry of the same request after a mid-execution crash resumes the
        # completed steps instead of redoing them (dev/incremental-dag.md).
        _dag_checkpoint = DAGCheckpoint()

        def on_step_progress(step_id: str, event: str, data: dict[str, Any]) -> None:
            # Persist step state on every completion so a crash loses at
            # most the in-flight steps.
            if event == "completed" and conversation_id and plan is not None:
                _dag_checkpoint.save(conversation_id, q, plan, round_num)
            # Convert raw artifact dicts (path-based) to download URLs.
            if conversation_id and "artifacts" in data and data["artifacts"]:
                data["artifacts"] = [
                    {
                        "name": a["name"],
                        "url": f"/api/conversations/{conversation_id}/artifacts/{a['path'].split('/')[-1].split('_', 1)[0]}",
                        "mime_type": a["mime_type"],
                        "size": a["size"],
                        "sha256": a.get("sha256", ""),
                    }
                    for a in data["artifacts"]
                ]
            step_payload = {"step_id": step_id, "event": event, **data}
            if event == "iteration" and data.get("status") == "progress":
                # Logged (``tool.progress``) and streamed, not kept with the
                # message: a replay shows the finished call.
                progress_recorder = _turn_recorder(sse_events)
                if progress_recorder is not None:
                    progress_recorder.observe_sse("step_progress", step_payload)
                if _progress_has_room(progress_queue):
                    progress_queue.put_nowait(_progress_frame("step_progress", step_payload))
                return
            _append_event(sse_events, "step_progress", step_payload)
            try:
                progress_queue.put_nowait(_sse("step_progress", step_payload))
            except asyncio.QueueFull:
                logger.warning("SSE progress queue full, dropping event")

        def on_dag_thinking_delta(token: str, step_id: str) -> None:
            """Push thinking delta tokens as step_progress events."""
            payload = {
                "step_id": step_id,
                "event": "thinking_delta",
                "content": token,
            }
            # Don't persist deltas — they are transient streaming tokens.
            try:
                progress_queue.put_nowait(_sse("step_progress", payload))
            except asyncio.QueueFull:
                pass

        try:
            plan: ExecutionPlan | None = None
            analysis: AnalysisResult | None = None
            cumulative_usage: UsageSummary | None = None

            max_replan_rounds = get_dag_max_replan_rounds()
            replan_stop_confidence = get_dag_replan_stop_confidence()
            dag_step_max_iters = get_dag_step_max_iterations()

            round_num = 0
            autonomous_replans = 0
            inject_in_round = False
            # Accumulate (plan, analysis) from every completed round so
            # the re-planner can see the full execution history.
            round_history: list[tuple[ExecutionPlan, AnalysisResult]] = []
            # Set once the user's cap is reached: the part of the turn that
            # would call a model next is not started, and the turn ends
            # with this payload (see ``_quota_stop``).
            dag_quota_stop: dict[str, Any] | None = None

            # -- Incremental replan carryover ---------------------------
            # Completed steps survive replan rounds (and crashes, via the
            # checkpoint) instead of being re-planned and re-executed.
            carryover_steps: list[PlanStep] = []
            if conversation_id:
                carryover_steps = _dag_checkpoint.load_completed_steps(
                    conversation_id, q,
                )
                if carryover_steps:
                    logger.info(
                        "Resuming DAG from checkpoint: %d completed step(s) carried",
                        len(carryover_steps),
                    )
                    yield _emit(
                        sse_events,
                        "phase",
                        {
                            "name": "checkpoint_resume",
                            "status": "done",
                            "carried_steps": [
                                {"id": s.id, "task": s.task} for s in carryover_steps
                            ],
                        },
                    )

            # -- Domain detection middleware — classify query domain for
            # planner guidance.  Called once before the planning loop.
            from fim_one.core.planner.domain import classify_domain

            _domain_hint = await classify_domain(q, fast_llm)

            dag_quota_stop = await _quota_stop(quota_at_start, turn_meter, current_user_id)
            if dag_quota_stop is not None:
                # Nothing left to plan with: the turn ends with no plan.
                plan = ExecutionPlan(goal=enriched_query)
                analysis = _quota_stopped_analysis()

            while dag_quota_stop is None:
                round_num += 1
                inject_in_round = False
                # -- Build replan context from ALL previous rounds ---------
                replan_context = ""
                if round_history:
                    replan_context = _format_replan_context(round_history)

                # Drain any injected messages at phase transition.
                if dag_interrupt_queue is not None:
                    for injected in await dag_interrupt_queue.drain():
                        current_phase = "planning" if plan is None else "replanning"
                        inject_payload = {
                            "type": "inject",
                            "content": injected.content,
                            "phase": current_phase,
                        }
                        _append_event(sse_events, "inject", inject_payload)
                        yield _sse("inject", inject_payload)
                        enriched_query += f"\n\n[User follow-up]: {injected.content}"
                        inject_in_round = True

                # Phase 1: Plan (smart LLM)
                yield _emit(
                    sse_events,
                    "phase",
                    {"name": "planning", "status": "start", "round": round_num},
                )
                if await client.is_disconnected():
                    logger.info("Client disconnected before planning round %d", round_num)
                    return

                tool_descriptors = [
                    {"name": t.name, "description": t.description} for t in tools.list_tools()
                ]
                _domain_context = replan_context
                if _domain_hint:
                    _domain_guidance = (
                        f"[Domain: {_domain_hint}] This is a {_domain_hint}-domain task. "
                        f"For steps that involve analysis, synthesis, or report writing, "
                        f'set model_hint="reasoning" to ensure accuracy and reduce '
                        f"citation hallucination.  Avoid splitting tightly coupled "
                        f"analysis dimensions into separate steps — keep cross-"
                        f"referencing analysis together in fewer, deeper steps."
                    )
                    _domain_context = (
                        _domain_guidance + "\n\n" + replan_context
                        if replan_context
                        else _domain_guidance
                    )

                planner = DAGPlanner(llm=llm, language_directive=lang_directive)
                plan = await planner.plan(
                    enriched_query,
                    context=_domain_context,
                    tools=tool_descriptors,
                    skill_descriptions=_dag_skill_descs or None,
                    completed_steps=carryover_steps or None,
                )
                plan.current_round = round_num
                if conversation_id:
                    _dag_checkpoint.save(conversation_id, q, plan, round_num)
                yield _emit(
                    sse_events,
                    "phase",
                    {
                        "name": "planning",
                        "status": "done",
                        "round": round_num,
                        "steps": [
                            {
                                "id": s.id,
                                "task": s.task,
                                "deps": s.dependencies,
                                "tool_hint": s.tool_hint,
                                # "completed" marks carried-over steps the
                                # frontend should render as already done.
                                "status": s.status,
                            }
                            for s in plan.steps
                        ],
                    },
                )

                dag_quota_stop = await _quota_stop(quota_at_start, turn_meter, current_user_id)
                if dag_quota_stop is not None:
                    # Planning used up the quota: nothing is executed.
                    analysis = _quota_stopped_analysis()
                    break

                # Phase 2: Execute — fast LLM (with real-time step progress)
                done_event.clear()
                yield _emit(
                    sse_events,
                    "phase",
                    {"name": "executing", "status": "start", "round": round_num},
                )
                dag_context_guard = ContextGuard(
                    compact_llm=fast_llm,
                    default_budget=_fast_context_budget,
                    usage_tracker=fast_usage_tracker,
                    custom_compact_prompt=agent_cfg.get("compact_instructions")
                    if agent_cfg
                    else None,
                    compact_input_budget=_fast_context_budget,
                )

                # Inject fast usage tracker into grounded retrieve tool
                from fim_one.core.tool.builtin.grounded_retrieve import GroundedRetrieveTool

                for tool in tools._tools.values():
                    if isinstance(tool, GroundedRetrieveTool):
                        tool.set_usage_tracker(fast_usage_tracker)

                # --- Hook System bootstrap for DAG ---
                _hook_registry_dag = await agent_runtime.build_hooks(
                    agent_cfg, conversation_id=conversation_id
                )

                agent = ReActAgent(
                    llm=fast_llm,
                    tools=tools,
                    extra_instructions=extra_instructions,
                    max_iterations=dag_step_max_iters,
                    context_guard=dag_context_guard,
                    user_timezone=user_timezone,
                    agent_directive=agent_instructions,
                    hook_registry=_hook_registry_dag,
                    agent_id=(agent_cfg or {}).get("agent_id"),
                    org_id=(agent_cfg or {}).get("org_id"),
                    user_id=current_user_id,
                    # DAG steps are single focused sub-tasks — a plan board
                    # is noise there; planning lives at the DAG level.
                    enable_plan_tool=False,
                    # Same per-conversation workspace as the ReAct path so
                    # step tool outputs get offload/rescue instead of loss.
                    workspace=_conversation_workspace(conversation_id),
                )
                from fim_one.db import create_session as _create_registry_session

                async with _create_registry_session() as _registry_db:
                    registry = await get_model_registry_with_group(_registry_db)
                registry = _step_models(registry, agent_cfg, llm, fast_llm)
                exec_stop_event = asyncio.Event()
                executor = DAGExecutor(
                    agent=agent,
                    max_concurrency=get_max_concurrency(),
                    model_registry=registry,
                    context_guard=dag_context_guard,
                    original_goal=enriched_query,
                    stop_event=exec_stop_event,
                    enable_tool_cache=get_dag_tool_cache_enabled(),
                    verify_llm=fast_llm if get_dag_step_verification() else None,
                    domain_hint=_domain_hint,
                    on_thinking_delta=on_dag_thinking_delta,
                )

                # Capture plan in closure to avoid late-binding issues
                _current_plan = plan

                async def _exec(_p: ExecutionPlan = _current_plan) -> Any:
                    try:
                        return await executor.execute(_p, on_progress=on_step_progress)
                    finally:
                        done_event.set()

                exec_task = asyncio.create_task(_exec())

                last_keepalive = time.time()
                while not done_event.is_set():
                    try:
                        item = await asyncio.wait_for(progress_queue.get(), timeout=0.5)
                    except TimeoutError:
                        if await client.is_disconnected():
                            logger.info("Client disconnected")
                            # The exec task is cancelled in the outer ``finally``.
                            return
                        # Drain inject queue during execution for real-time feedback.
                        if dag_interrupt_queue is not None:
                            for injected in await dag_interrupt_queue.drain():
                                inject_payload = {
                                    "type": "inject",
                                    "content": injected.content,
                                    "phase": "executing",
                                }
                                _append_event(sse_events, "inject", inject_payload)
                                yield _sse("inject", inject_payload)
                                enriched_query += f"\n\n[User follow-up]: {injected.content}"
                                inject_in_round = True
                                exec_stop_event.set()
                        now = time.time()
                        if now - last_keepalive >= 15.0:
                            yield ": keepalive\n\n"
                            last_keepalive = now
                        continue
                    last_keepalive = time.time()
                    yield item

                while not progress_queue.empty():
                    yield progress_queue.get_nowait()

                if exec_task.cancelled():
                    return

                plan = exec_task.result()

                yield _emit(
                    sse_events,
                    "phase",
                    {
                        "name": "executing",
                        "status": "done",
                        "round": round_num,
                        "results": [
                            {
                                "id": s.id,
                                "task": s.task,
                                "status": s.status,
                                "result": s.result.summary if s.result else None,
                                "started_at": s.started_at,
                                "completed_at": s.completed_at,
                                "duration": s.duration,
                            }
                            for s in plan.steps
                        ],
                    },
                )

                if await client.is_disconnected():
                    logger.info("Client disconnected — skipping DAG analysis phase")
                    return

                dag_quota_stop = await _quota_stop(quota_at_start, turn_meter, current_user_id)
                if dag_quota_stop is not None:
                    # The steps used up the quota: the plan is not analysed.
                    analysis = _quota_stopped_analysis()
                    if plan.total_usage is not None:
                        cumulative_usage = (
                            cumulative_usage + plan.total_usage
                            if cumulative_usage is not None
                            else plan.total_usage
                        )
                    break

                # Drain any injected messages before analysis.
                if dag_interrupt_queue is not None:
                    for injected in await dag_interrupt_queue.drain():
                        inject_payload = {
                            "type": "inject",
                            "content": injected.content,
                            "phase": "analyzing",
                        }
                        _append_event(sse_events, "inject", inject_payload)
                        yield _sse("inject", inject_payload)
                        enriched_query += f"\n\n[User follow-up]: {injected.content}"
                        inject_in_round = True

                # Phase 3: Analyze (smart LLM)
                yield _emit(
                    sse_events,
                    "phase",
                    {"name": "analyzing", "status": "start", "round": round_num},
                )
                if await client.is_disconnected():
                    logger.info("Client disconnected before analysis round %d", round_num)
                    return

                analyzer = PlanAnalyzer(llm=llm, language_directive=lang_directive)
                analysis = await analyzer.analyze(enriched_query, plan)
                yield _emit(
                    sse_events,
                    "phase",
                    {
                        "name": "analyzing",
                        "status": "done",
                        "round": round_num,
                        "achieved": analysis.achieved,
                        "confidence": analysis.confidence,
                        "reasoning": analysis.reasoning,
                    },
                )

                # -- Accumulate usage from this round ----------------------
                round_usage = plan.total_usage
                if analysis.usage is not None:
                    if round_usage is not None:
                        round_usage = round_usage + analysis.usage
                    else:
                        round_usage = analysis.usage
                if round_usage is not None:
                    if cumulative_usage is not None:
                        cumulative_usage = cumulative_usage + round_usage
                    else:
                        cumulative_usage = round_usage

                # -- Record this round for future re-planning context ------
                round_history.append((plan, analysis))

                # -- Update carryover for the next round -------------------
                # Everything that completed (including previously carried
                # steps) survives the next replan instead of being redone.
                carryover_steps = [
                    s
                    for s in plan.steps
                    if s.status == "completed" and s.result is not None
                ]

                # -- Check if goal achieved or confident enough ------------
                if analysis.achieved:
                    break

                dag_quota_stop = await _quota_stop(quota_at_start, turn_meter, current_user_id)
                if dag_quota_stop is not None:
                    # No quota left to plan another round with.
                    break

                if inject_in_round:
                    # User-initiated replan — always allowed, does not
                    # consume autonomous replan budget.
                    logger.info(
                        "DAG round %d: user inject triggered replan",
                        round_num,
                    )
                else:
                    # Autonomous replan — subject to budget and confidence gate.
                    # DAG_MAX_REPLAN_ROUNDS counts rounds in total: the first
                    # plan plus N-1 autonomous replans. Compare the replans
                    # already spent before counting the one about to start.
                    if autonomous_replans >= max_replan_rounds - 1:
                        logger.info(
                            "DAG round %d: autonomous replan budget exhausted (%d/%d)",
                            round_num,
                            autonomous_replans,
                            max_replan_rounds - 1,
                        )
                        break
                    if _should_stop_replanning(analysis, replan_stop_confidence):
                        logger.info(
                            "DAG round %d: goal judged unreachable with high "
                            "confidence (%.1f), stopping re-planning",
                            round_num,
                            analysis.confidence,
                        )
                        break
                    autonomous_replans += 1

                yield _emit(
                    sse_events,
                    "phase",
                    {
                        "name": "replanning",
                        "status": "start",
                        "round": round_num,
                        "reason": analysis.reasoning,
                    },
                )
                # Loop continues to next round

            # -- After loop: build answer and persist ----------------------
            # plan and analysis are guaranteed set (at least 1 iteration ran)
            if plan is None or analysis is None:
                raise RuntimeError("DAG loop completed without producing a plan and analysis")

            elapsed = round(time.time() - t0, 2)

            # Notify frontend if context was compacted
            if dag_memory and dag_memory.was_compacted:
                compact_payload = {
                    "original_messages": dag_memory._original_count,
                    "kept_messages": dag_memory._compacted_count,
                }
                yield _emit(sse_events, "compact", compact_payload)

            # -- Stream answer to client immediately --------------------
            yield _emit(sse_events, "answer", {"status": "start"})

            if dag_quota_stop is None:
                # The analysis may have used up the quota: the answer is
                # then its own draft, not a further model call.
                dag_quota_stop = await _quota_stop(quota_at_start, turn_meter, current_user_id)
            dag_quota_terminator_payload: dict[str, Any] | None = dag_quota_stop
            dag_quota_exceeded_mid_stream = dag_quota_stop is not None
            _dag_streamed_chars_since_check = 0
            answer = ""

            if analysis.achieved and not dag_quota_exceeded_mid_stream:
                # Real streaming synthesis from LLM
                answer_chunks = []
                try:
                    async for _token in analyzer.stream_synthesize(
                        enriched_query,
                        plan,
                        analysis,
                    ):
                        answer_chunks.append(_token)
                        yield _emit(
                            sse_events,
                            "answer",
                            {"status": "delta", "content": _token},
                        )
                        # Mid-stream quota guard — see ReAct handler for
                        # the rationale and the 200-char throttle.
                        if not quota_at_start.unlimited:
                            _dag_streamed_chars_since_check += len(_token)
                            if _dag_streamed_chars_since_check >= 200:
                                _dag_streamed_chars_since_check = 0
                                _dag_used = _used_by_now(quota_at_start, turn_meter)
                                if _dag_used >= quota_at_start.cap:
                                    dag_quota_exceeded_mid_stream = True
                                    dag_quota_terminator_payload = (
                                        _build_quota_terminator_payload(
                                            monthly_tokens=_dag_used,
                                            user_quota=quota_at_start.cap,
                                            reset_at=(
                                                await quota_reset_at(current_user_id)
                                            ).isoformat(),
                                        )
                                    )
                                    logger.info(
                                        "Token quota exhausted mid-stream (DAG) for "
                                        "user=%s (used=%s, quota=%s) — emitting "
                                        "structured terminator",
                                        current_user_id,
                                        _dag_used,
                                        quota_at_start.cap,
                                    )
                                    break
                    answer = "".join(answer_chunks)
                except Exception:
                    logger.warning(
                        "stream_synthesize failed, falling back to analysis.final_answer",
                        exc_info=True,
                    )
                    answer = strip_tool_protocol(analysis.final_answer or "")
                    for _ans_chunk in _chunk_answer(answer):
                        yield _emit(
                            sse_events,
                            "answer",
                            {"status": "delta", "content": _ans_chunk},
                        )
            else:
                if analysis.achieved:
                    answer = strip_tool_protocol(analysis.final_answer or "")
                # Goal not achieved — use fallback answer
                completed = [s for s in plan.steps if s.status == "completed" and s.result]
                if answer:
                    pass
                elif completed:
                    answer = "\n\n---\n\n".join(f"**{s.id}**: {s.result}" for s in completed)
                else:
                    answer = "The task could not be completed — none of the planned steps produced a result. You can try rephrasing the goal or breaking it into simpler steps."
                for _ans_chunk in _chunk_answer(answer):
                    yield _emit(
                        sse_events,
                        "answer",
                        {"status": "delta", "content": _ans_chunk},
                    )

            yield _emit(sse_events, "answer", {"status": "done"})

            # Emit the structured ``error`` terminator BEFORE ``done`` when
            # the quota was exhausted mid-stream so the frontend dialog
            # picks up fresh counters.  See the ReAct handler for details.
            if (
                dag_quota_exceeded_mid_stream
                and dag_quota_terminator_payload is not None
            ):
                yield _emit(sse_events, "error", dag_quota_terminator_payload)

            # -- Classify deliverables from all artifacts --
            dag_all_artifacts: list[dict[str, Any]] = []
            for evt in sse_events:
                if evt["event"] == "step_progress":
                    sp_data = evt["data"]
                    if sp_data.get("artifacts"):
                        for a in sp_data["artifacts"]:
                            dag_all_artifacts.append(
                                {
                                    **a,
                                    "tool_name": sp_data.get("tool_name", ""),
                                    "step_id": sp_data.get("step_id", ""),
                                }
                            )

            dag_all_artifacts = _dedupe_artifacts(dag_all_artifacts)

            dag_deliverables: list[dict[str, Any]] = []
            if dag_all_artifacts:
                # Terminal steps = steps that no other step depends on (DAG sinks)
                all_dep_targets: set[str] = set()
                for s in plan.steps:
                    all_dep_targets.update(s.dependencies)
                terminal_step_ids = {s.id for s in plan.steps} - all_dep_targets

                # Artifacts from terminal steps are deliverables
                dag_deliverables = [
                    a for a in dag_all_artifacts if a.get("step_id") in terminal_step_ids
                ]
                # Fallback: if terminal steps produced no artifacts, use all
                if not dag_deliverables:
                    dag_deliverables = dag_all_artifacts
                # Let the fast LLM drop intermediates and near-duplicate
                # registrations of the same deliverable (e.g. a generic
                # 'rendered.html' next to the specifically named save) that
                # the exact-hash dedup above cannot catch.  Falls back to
                # the full list on any failure.
                if len(dag_deliverables) > 1 and fast_llm and not dag_quota_exceeded_mid_stream:
                    dag_deliverables = await _classify_deliverables(
                        fast_llm,
                        answer,
                        dag_deliverables,
                        usage_tracker=fast_usage_tracker,
                    )

            dag_done_payload: dict[str, Any] = {
                "answer": answer,
                "achieved": analysis.achieved,
                "confidence": analysis.confidence,
                "elapsed": elapsed,
                "rounds": plan.current_round,
            }
            if dag_deliverables:
                # Strip internal keys from deliverable dicts before sending to client
                dag_done_payload["deliverables"] = [
                    {k: v for k, v in d.items() if k not in ("tool_name", "step_id")}
                    for d in dag_deliverables
                ]
            if cumulative_usage is not None:
                dag_done_payload["usage"] = {
                    "prompt_tokens": cumulative_usage.prompt_tokens,
                    "completion_tokens": cumulative_usage.completion_tokens,
                    "total_tokens": cumulative_usage.total_tokens,
                }
                # Prompt-cache observability: surface Anthropic-style
                # cache counters to the client so it can eventually
                # render cost savings.  Always present (zeros when the
                # provider doesn't report caching) so the frontend can
                # treat the field as non-optional.
                dag_done_payload["cache"] = {
                    "read_tokens": cumulative_usage.cache_read_input_tokens,
                    "creation_tokens": (cumulative_usage.cache_creation_input_tokens),
                }
            # Final drain: emit inject events for any late messages, then record them.
            if dag_interrupt_queue is not None:
                remaining = await dag_interrupt_queue.drain()
                for injected in remaining:
                    inject_payload = {
                        "type": "inject",
                        "content": injected.content,
                        "phase": "done",
                    }
                    _append_event(sse_events, "inject", inject_payload)
                    yield _sse("inject", inject_payload)
                if remaining:
                    dag_done_payload["pending_injections"] = [m.content for m in remaining]

            _dag_done_entry = _append_event(sse_events, "done", dag_done_payload)

            # -- Re-open a fresh DB session for persistence ----------------
            # The original session was closed right after saving the user
            # message to avoid holding a connection during DAG execution.
            if conversation_id:
                from fim_one.db import create_session

                db_session = create_session()

            # -- Persist assistant message BEFORE yielding done -----------
            if db_session and conversation_id:
                try:
                    from fim_one.db.models import (
                        Conversation as ConvModel,
                    )
                    from fim_one.db.models import (
                        Message as MessageModel,
                    )

                    # DAG plans don't hold ChatMessages directly, but when
                    # a future change surfaces the analyzer / last-step
                    # ChatMessage list here we will automatically pick up
                    # the thinking block via the same helper.
                    dag_thinking = _extract_final_thinking(
                        getattr(plan, "messages", None),
                    )
                    dag_metadata: dict[str, Any] = {
                        **dag_done_payload,
                        "sse_events": sse_events,
                        "mode": "dag",
                    }
                    if dag_thinking is not None:
                        dag_metadata["thinking"] = dag_thinking
                    assistant_msg_id = str(uuid.uuid4())
                    assistant_msg = MessageModel(
                        id=assistant_msg_id,
                        conversation_id=conversation_id,
                        role="assistant",
                        content=answer,
                        message_type="done",
                        metadata_=dag_metadata,
                    )
                    db_session.add(assistant_msg)
                    if "usage" in dag_done_payload:
                        stmt = sa_select(ConvModel).where(ConvModel.id == conversation_id)
                        conv = (await db_session.execute(stmt)).scalar_one_or_none()
                        if conv:
                            conv.total_tokens = (conv.total_tokens or 0) + dag_done_payload[
                                "usage"
                            ].get("total_tokens", 0)
                            if conv.model_name is None and llm.model_id:
                                conv.model_name = llm.model_id
                    await db_session.commit()
                    _recorder = _turn_recorder(sse_events)
                    if _recorder is not None:
                        _recorder.message(
                            "assistant",
                            message_id=assistant_msg_id,
                            content=answer,
                            message_type="done",
                            metadata=dag_metadata,
                        )
                except Exception:
                    logger.warning(
                        "Failed to persist assistant message for conversation %s",
                        conversation_id,
                        exc_info=True,
                    )

            # Turn finished and persisted — the checkpoint has served its
            # purpose; drop it so a later identical query starts fresh.
            if conversation_id:
                _dag_checkpoint.clear(conversation_id)

            # See the ReAct handler: the turn's usage goes to the ledger now.
            turn_meter.flush_soon()

            # -- Yield done IMMEDIATELY (no suggestions/title yet) ------
            yield _sse(
                "done",
                {"cursor": _dag_done_entry["cursor"], "data": dag_done_payload},
            )

            # -- Fire per-agent completion notification (if configured) ----
            # See the ReAct handler above for the full rationale.  For
            # DAG, ``tools_used`` comes from the tools each step actually
            # called, recorded by the executor in ``result.data``.
            try:
                from fim_one.db import create_session as _notify_create_session
                from fim_one.web.notifications import notify_agent_completion

                _dag_tools_used = _collect_dag_tools_used(plan.steps)

                _dag_agent_notify_shim = SimpleNamespace(
                    id=(agent_cfg or {}).get("agent_id"),
                    name=(agent_cfg or {}).get("name") or "Agent",
                    org_id=(agent_cfg or {}).get("org_id"),
                    user_id=(agent_cfg or {}).get("owner_user_id"),
                    model_config_json=(agent_cfg or {}).get("model_config_json"),
                )
                spawn_background(
                    notify_agent_completion(
                        agent=_dag_agent_notify_shim,
                        conversation_id=conversation_id,
                        user_message=q,
                        final_answer=answer,
                        tools_used=_dag_tools_used,
                        duration_seconds=float(elapsed),
                        session_factory=_notify_create_session,
                    )
                )
            except Exception:
                logger.debug(
                    "Failed to schedule DAG completion notification task",
                    exc_info=True,
                )

            # -- Unregister interrupt queue immediately after done ------
            # No agent loop is consuming injected messages anymore.
            # Unregistering causes inject API to return 404, signaling
            # the frontend to queue messages for the next turn instead.
            if dag_interrupt_queue is not None and conversation_id:
                await get_broker().unregister(conversation_id)
                dag_interrupt_queue = None  # prevent double-unregister in finally

            # -- Inline suggestions (no-agent always on; agents opt in) -----
            _dag_suggest_usage_tracker = UsageTracker()
            _dag_suggest_followups_on = _suggest_followups_enabled(agent_cfg)
            _dag_suggestions: list[str] = []
            if (
                _dag_suggest_followups_on
                and (answer or "").strip()
                and not dag_quota_exceeded_mid_stream
            ):
                yield _emit(sse_events, "post_processing", {})
                try:
                    _dag_suggestions = await _generate_suggestions(
                        fast_llm,
                        q,
                        answer,
                        preferred_language=preferred_language,
                        usage_tracker=_dag_suggest_usage_tracker,
                    )
                except Exception:
                    logger.debug(
                        "Inline DAG suggestions generation failed", exc_info=True
                    )
                yield _emit(
                    sse_events, "suggestions", {"items": _dag_suggestions}
                )
                if conversation_id and _dag_suggestions:
                    try:
                        from fim_one.db import create_session as _persist_create_session
                        from fim_one.db.models import Message as _MsgModel

                        async with _persist_create_session() as _persist_db:
                            _last_msg = (
                                await _persist_db.execute(
                                    sa_select(_MsgModel)
                                    .where(
                                        _MsgModel.conversation_id == conversation_id,
                                        _MsgModel.role == "assistant",
                                    )
                                    .order_by(_MsgModel.created_at.desc())
                                    .limit(1)
                                )
                            ).scalar_one_or_none()
                            if _last_msg is not None:
                                _md = dict(_last_msg.metadata_ or {})
                                _md["suggestions"] = _dag_suggestions
                                _md["sse_events"] = sse_events
                                _last_msg.metadata_ = _md
                                await _persist_db.commit()
                    except Exception:
                        logger.debug(
                            "Failed to persist inline DAG suggestions",
                            exc_info=True,
                        )

            # -- Send end after optional suggestions ------------------------
            yield _sse("end", {})

            # -- Background: title generation + fast-LLM token accounting --
            _dag_bg_conversation_id = conversation_id
            _dag_bg_fast_llm = fast_llm
            _dag_bg_query = q
            _dag_bg_answer = answer
            _dag_bg_preferred_language = preferred_language
            _dag_bg_inline_summary = _dag_suggest_usage_tracker.get_summary()

            async def _dag_post_processing() -> None:
                """Background task for DAG title + fast-LLM token tracking."""
                from fim_one.db import create_session as _bg_create_session

                _bg_db: AsyncSession | None = None
                try:
                    _bg_usage_tracker = UsageTracker()

                    if not _dag_bg_conversation_id:
                        return

                    dag_gen_title: str | None = None
                    try:
                        from sqlalchemy import func as _sa_func

                        from fim_one.db.models import (
                            Message as _MsgModel,
                        )

                        async with _bg_create_session() as _cnt_db:
                            msg_count = (
                                await _cnt_db.execute(
                                    sa_select(_sa_func.count())
                                    .select_from(_MsgModel)
                                    .where(_MsgModel.conversation_id == _dag_bg_conversation_id)
                                )
                            ).scalar() or 0
                        if msg_count <= 2:
                            dag_gen_title = await _generate_title(
                                _dag_bg_fast_llm,
                                _dag_bg_query,
                                _dag_bg_answer,
                                preferred_language=_dag_bg_preferred_language,
                                usage_tracker=_bg_usage_tracker,
                            )
                    except Exception:
                        logger.debug("Auto-title generation failed", exc_info=True)

                    _bg_db = _bg_create_session()
                    if dag_gen_title:
                        try:
                            from sqlalchemy import update as _sa_update

                            from fim_one.db.models import Conversation as ConvModel

                            await _bg_db.execute(
                                _sa_update(ConvModel)
                                .where(ConvModel.id == _dag_bg_conversation_id)
                                .values(title=dag_gen_title)
                            )
                            await _bg_db.commit()
                        except Exception:
                            logger.debug("Failed to persist title", exc_info=True)

                    bg_fast_summary = _bg_usage_tracker.get_summary()
                    combined_tokens = (
                        bg_fast_summary.total_tokens
                        + _dag_bg_inline_summary.total_tokens
                    )
                    if combined_tokens > 0:
                        try:
                            from sqlalchemy import func as _sa_func
                            from sqlalchemy import update as _sa_update

                            from fim_one.db.models import Conversation as ConvModel

                            await _bg_db.execute(
                                _sa_update(ConvModel)
                                .where(ConvModel.id == _dag_bg_conversation_id)
                                .values(
                                    total_tokens=_sa_func.coalesce(ConvModel.total_tokens, 0)
                                    + combined_tokens,
                                    fast_llm_tokens=_sa_func.coalesce(ConvModel.fast_llm_tokens, 0)
                                    + combined_tokens,
                                )
                            )
                            await _bg_db.commit()
                        except Exception:
                            logger.warning("Failed to persist fast LLM tokens", exc_info=True)
                except Exception:
                    logger.warning("DAG post-processing background task failed", exc_info=True)
                finally:
                    if _bg_db:
                        await _bg_db.close()

            spawn_background(_in_background_scope(turn_meter, _dag_post_processing()))
        except (
            InputGuardrailTripwireTriggered,
            OutputGuardrailTripwireTriggered,
        ) as exc:
            # Same handling as the ReAct branch; kept here so future DAG
            # integrations that wire guardrails into planner steps
            # surface a uniform SSE event.
            logger.info(
                "Guardrail tripwired (%s) — aborting DAG turn",
                type(exc).__name__,
            )
            payload = _build_guardrail_tripwired_payload(exc)
            yield _emit(sse_events, "guardrail_tripwired", payload)
            elapsed = round(time.time() - t0, 2)
            yield _sse(
                "done",
                {
                    "answer": payload["reason"],
                    "achieved": False,
                    "confidence": 0.0,
                    "elapsed": elapsed,
                    "guardrail_tripwired": True,
                },
            )
            yield _sse("end", {})
        except StructuredOutputError as exc:
            logger.warning(
                "Structured output failed for model %s: %s", getattr(llm, "model_id", "?"), exc
            )
            _recorder = _turn_recorder(sse_events)
            if _recorder is not None:
                _recorder.error({"code": "structured_output_failed", "error": str(exc)})
            elapsed = round(time.time() - t0, 2)
            yield _sse(
                "done",
                {
                    "answer": (
                        "The current planning model failed to generate a valid task plan after multiple attempts. "
                        "This usually means the model's structured output capability is insufficient. "
                        "Please try switching to a more capable planning model (e.g. GPT-4o, Claude).\n\n"
                        "当前规划模型多次尝试后仍无法生成有效的任务计划。"
                        "这通常意味着该模型的结构化输出能力不足，建议更换为更强的规划模型（如 GPT-4o、Claude）。"
                    ),
                    "achieved": False,
                    "confidence": 0.0,
                    "elapsed": elapsed,
                },
            )
            yield _sse("end", {})
        except Exception as exc:
            logger.exception("DAG pipeline failed")
            elapsed = round(time.time() - t0, 2)
            yield _emit(sse_events, "error", _run_failed_payload(exc, elapsed))
            yield _sse("end", {})
        finally:
            await _stop_turn_task(exec_task, "DAG exec task")
            if _dag_confirmation_pump_task is not None:
                _dag_confirmation_pump_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await _dag_confirmation_pump_task
            _end_turn_events(sse_events)
            # Each step runs whatever the one before it raised: closing the
            # connections of a turn that is being cancelled raises.
            try:
                if dag_user_mcp_client:
                    await dag_user_mcp_client.disconnect_all()
            finally:
                try:
                    if conversation_id:
                        await get_broker().unregister(conversation_id)
                finally:
                    try:
                        if db_session:
                            await db_session.close()
                    finally:
                        await _flush_turn_events(sse_events)

    return await _turn_response(
        generate,
        client,
        conversation_id=conversation_id,
        user_id=current_user_id,
        mode="dag",
        agent_cfg=agent_cfg,
        turn_meter=turn_meter,
        keep_running=body.keep_running,
        stores_message=True,
    )


# ---------------------------------------------------------------------------
# Auto-routing endpoint
# ---------------------------------------------------------------------------


@router.post("/auto")
async def auto_endpoint(
    request: Request,
    body: ChatStreamRequest,
) -> StreamingResponse:
    """Auto-route a query to ReAct or DAG based on LLM classification.

    Emits a ``routing`` SSE event with ``{"mode": "react"|"dag", "reasoning": ...}``
    before delegating to the corresponding generation logic.

    Parameters
    ----------
    request : Request
        The incoming HTTP request; used to detect client disconnects.
    body : ChatStreamRequest
        JSON request body containing the query and optional parameters.
    """
    q = body.q
    token = body.token or _bearer_token(request)

    # -- Pre-stream: resolve auth to get fast_llm for classification --------
    principal, system_instructions, preferred_language, user_timezone = await _resolve_user(
        token, allow_ticket=True
    )
    if principal is None:
        raise AppError("authentication_required", status_code=401)
    if body.page_context is not None:
        # Auto mode never runs an embedded session, and page content comes
        # from the embedded chat only: refused before anything is spent.
        raise AppError("page_context_embed_only", status_code=422)

    # The admission of the endpoint this turn is routed to, before the
    # classification below spends a model call: the conversation is the
    # caller's, plan and quota allow the turn, the agent is usable. The
    # routed endpoint is handed the result and does not admit again.
    agent_cfg, quota_at_start = await _admit_turn(principal, body.conversation_id, body.agent_id)
    # The turn's usage meter, open before the routing model is asked: that
    # call is the turn's too. The endpoint it is routed to carries it on.
    turn_meter = open_meter(
        _turn_scope(
            agent_runtime.call_context(
                principal, agent_cfg, conversation_id=body.conversation_id
            ),
            body.conversation_id,
            "auto",
        )
    )
    try:
        return await _auto_turn(
            request,
            body,
            _AdmittedTurn(
                principal=principal,
                system_instructions=system_instructions,
                preferred_language=preferred_language,
                timezone=user_timezone,
                agent_cfg=agent_cfg,
                quota=quota_at_start,
                meter=turn_meter,
            ),
        )
    except BaseException:
        _give_up_place()
        _done_preparing()
        await turn_meter.close()
        raise


async def _auto_turn(
    request: Request, body: ChatStreamRequest, admitted: _AdmittedTurn
) -> StreamingResponse:
    """Ask the routing model, then hand the admitted turn to the endpoint it names."""
    q = body.q
    agent_cfg = admitted.agent_cfg

    # Before the routing model is asked: a blocked message spends nothing.
    await _refuse_sensitive_words(q)

    # Determine execution mode
    from fim_one.core.planner.router import classify_execution_mode
    from fim_one.db import create_session as _create_session

    async with _create_session() as _llm_db:
        await refuse_limited_models(_llm_db, agent_cfg, admitted.principal.user_id)
        fast_llm = await _resolve_fast_llm(agent_cfg, _llm_db)

    decision = await classify_execution_mode(q, fast_llm)
    mode = decision.mode
    reasoning = decision.reasoning

    # Update conversation mode to the resolved value so exports show
    # the correct label instead of "auto".
    if body.conversation_id and mode != "auto":
        from sqlalchemy import update as _sa_update_mode

        from fim_one.db.models import Conversation as _ConvModelAuto

        async with _create_session() as _mode_db:
            await _mode_db.execute(
                _sa_update_mode(_ConvModelAuto)
                .where(_ConvModelAuto.id == body.conversation_id)
                .values(mode=mode)
            )
            await _mode_db.commit()

    # Domain detection is handled independently inside each endpoint.

    # Wrap the inner endpoint's StreamingResponse to prepend the routing event
    if mode == "dag":
        inner_response = await _dag_turn(request, body, admitted)
    else:
        inner_response = await _react_turn(request, body, admitted)

    async def auto_generate() -> AsyncGenerator[str, None]:
        # Emit routing decision first
        yield _sse("routing", {"mode": mode, "reasoning": reasoning})
        # Then delegate to the inner endpoint's generator
        inner = inner_response.body_iterator
        try:
            async for chunk in inner:
                yield str(chunk) if not isinstance(chunk, str) else chunk
        finally:
            # A client that goes away closes this generator; the turn's own
            # is closed with it, here and now, so that it stops the agent
            # and records what the turn consumed.
            close_inner = getattr(inner, "aclose", None)
            if close_inner is not None:
                await close_inner()

    headers = dict(_STREAM_HEADERS)
    turn_id = inner_response.headers.get("x-turn-id")
    if turn_id:
        headers["X-Turn-Id"] = turn_id
    return StreamingResponse(auto_generate(), media_type="text/event-stream", headers=headers)
