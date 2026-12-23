"""ReAct (Reasoning + Acting) agent implementation.

This module provides a ``ReActAgent`` that uses structured JSON output from an
LLM to drive an iterative tool-use loop.  It also supports an optional *native*
function-calling mode where the LLM produces ``tool_calls`` directly (OpenAI
style) instead of emitting JSON action objects.
"""

from __future__ import annotations

__fim_license__ = "FIM-SAL-1.1"
__fim_origin__ = "https://github.com/fim-ai/fim-one"

import asyncio
import hashlib
import json
import logging
import os
import re
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

from fim_one.core.memory.base import BaseMemory
from fim_one.core.memory.compact import CompactUtils, is_summary_message
from fim_one.core.memory.context_guard import ContextGuard
from fim_one.core.memory.microcompact import micro_compact
from fim_one.core.model import BaseLLM, ChatMessage, LLMResult
from fim_one.core.model.retry import is_context_overflow
from fim_one.core.model.structured import StructuredCallResult, structured_llm_call
from fim_one.core.model.types import ToolCallRequest
from fim_one.core.model.usage import UsageTracker, scope_budget_spent
from fim_one.core.prompt import is_cache_capable
from fim_one.core.tool import ToolRegistry
from fim_one.core.tool.base import reset_progress_reporter, set_progress_reporter
from fim_one.core.tool.time_limit import time_limited
from fim_one.core.utils import extract_json, strip_tool_protocol

from .builtin_guardrails import (
    get_default_input_guardrails,
    get_default_output_guardrails,
)
from .context.tool_notices import ToolCallStoppedNotice
from .guardrail import (
    InputGuardrail,
    InputGuardrailResult,
    InputGuardrailTripwireTriggered,
    OutputGuardrail,
    OutputGuardrailResult,
    OutputGuardrailTripwireTriggered,
)
from .hooks import HookContext, HookPoint, HookRegistry
from .plan_tool import (
    PlanReminderTracker,
    PlanState,
    UpdatePlanTool,
    make_open_plan_note,
)
from .system_prompt import (
    JSON_MODE_SYSTEM_PROMPT,
    NATIVE_MODE_SYSTEM_PROMPT,
    NATIVE_MODE_SYSTEM_PROMPT_FINISH,
)
from .tool_pipeline import (
    ERROR_POLICY_CANCEL,
    CallStats,
    ProgressThrottle,
    is_read_only,
    plan_batches,
    read_only_concurrency,
    resolve_error_policy,
    retries_for,
    run_with_retries,
)
from .turn_profiler import TurnProfiler, make_profiler
from .types import Action, AgentResult, StepResult
from .workspace import NO_OFFLOAD_TOOLS, AgentWorkspace

# Callback invoked after each ReAct iteration.
# Signature: (iteration, action, observation, error, step_result)
IterationCallback = Callable[[int, Action, str | None, str | None, "StepResult | None"], Any]

logger = logging.getLogger(__name__)

# When the total number of available tools exceeds this threshold, the agent
# runs a lightweight "selection" LLM call first to pick the most relevant
# tools for the current query.  This avoids injecting dozens of full schemas
# into the main conversation context.
TOOL_SELECTION_THRESHOLD = int(os.getenv("REACT_TOOL_SELECTION_THRESHOLD", "12"))

# Maximum number of tools the selection phase may pick.
_TOOL_SELECTION_MAX = int(os.getenv("REACT_TOOL_SELECTION_MAX", "6"))

# Every N tool-call iterations, inject a lightweight self-reflection prompt
# to prevent goal drift in long reasoning chains.
_SELF_REFLECTION_INTERVAL = int(os.getenv("REACT_SELF_REFLECTION_INTERVAL", "6"))

# Max chars per tool observation in synthesis prompt to prevent context overflow.
_TOOL_OBS_TRUNCATION = int(os.getenv("REACT_TOOL_OBS_TRUNCATION", "8000"))

# Approximate token budget for all tool results combined across a single run.
# Tool results exceeding this cumulative budget are truncated.
_TOOL_RESULT_BUDGET = int(os.getenv("REACT_TOOL_RESULT_BUDGET", "40000"))

# Floor on what a single tool result keeps once the aggregate budget is
# spent.  Without it the remaining allowance clamps to zero and every later
# result collapses to a bare truncation note, so the model keeps calling
# tools and sees nothing come back — blind for the rest of the run.  The
# full text still goes to the workspace, so this only sizes the inline
# window, not what is recoverable.
_TOOL_RESULT_MIN_TOKENS = int(os.getenv("REACT_TOOL_RESULT_MIN_TOKENS", "400"))

# Cap on a single mid-run user interrupt as the model sees it.  The SSE
# event still carries the full text for the UI; this only stops a very
# long paste from displacing the in-flight work in the context window.
_MAX_INJECT_CHARS = int(os.getenv("REACT_MAX_INJECT_CHARS", "25000"))

# Wall-clock backstop around a single tool call.  Deliberately above every
# builtin's own internal limit (the longest is 120s) so it never preempts a
# tool's finer-grained timeout — it exists to stop a tool with NO timeout of
# its own (a hung MCP server, a stalled connector) from wedging the turn
# forever.  A server-side loop has no human to abort it, and a stuck call
# holds a worker and keeps billing, so the bound matters more here than in
# an interactive CLI.  Set to 0 to disable.
_TOOL_TIMEOUT_SECONDS = float(os.getenv("REACT_TOOL_TIMEOUT", "180"))

_TOOL_TIMEOUT_TEMPLATE = (
    "Tool '{tool_name}' exceeded its {timeout:.0f}s time limit and was "
    "cancelled, so it returned nothing. Do not retry it unchanged — narrow "
    "the work (a smaller range, a more specific query, fewer items) or use "
    "a different tool."
)

# Cycle detection: when the same (tool_name, args_hash) pair appears this many
# times, inject a deterministic warning message.
_CYCLE_DETECTION_THRESHOLD = int(os.getenv("REACT_CYCLE_DETECTION_THRESHOLD", "2"))

_CYCLE_WARNING_TEMPLATE = (
    "\u26a0 You have called `{tool_name}` with identical arguments "
    "{count} times and received the same result. "
    "Please try a different approach or tool."
)

# Repeats at which the loop stops advising and starts refusing.  Warning
# alone never broke a loop: the call still ran, burning an iteration and a
# tool invocation each time, and the only real bound was max_iterations.
# Refusing also caps how many warnings can pile up per (tool, args) pair.
_CYCLE_BLOCK_THRESHOLD = int(os.getenv("REACT_CYCLE_BLOCK_THRESHOLD", "3"))

_CYCLE_BLOCKED_TEMPLATE = (
    "\u26a0 Refused: `{tool_name}` has already been called {count} times "
    "with these exact arguments and returned the same result each time, so "
    "it was not run again. Repeating it cannot produce new information. "
    "Change the arguments, use a different tool, or proceed with what you "
    "already have."
)

# Stall breaker: once the cycle guard has refused every call the model made
# for this many consecutive rounds, the run stops and hands back what it has.
# The refusal tells the model to change course; a model that keeps issuing
# refused calls is not going to, and without this the only bound left is
# max_iterations.  Set to 0 to disable.
_STALL_ROUNDS = int(os.getenv("REACT_STALL_ROUNDS", "3"))

# Wall-clock limit for a single run() comes from REACT_MAX_TURN_SECONDS
# (read per agent, like REACT_MAX_TURN_TOKENS) and is checked between
# iterations; a tool call in flight is bounded by REACT_TOOL_TIMEOUT.


# Why a run stopped when its scope's token budget ran out.
_QUOTA_STOP_REASON = "The token quota for this account is used up."


def _now() -> float:
    """Monotonic clock for the run limit (a seam so tests can drive it)."""
    return time.monotonic()

# Endpoint-level near-duplicate guard: the exact-args guard above is blind
# to a model that tweaks a query parameter each round (pagination thrash:
# one observed run re-fetched the same 100-item endpoint ~50 times with
# varying _start/_limit while the full result already sat in a workspace
# file).  For tools whose args carry a ``url``, also count calls per
# (tool, host+path) \u2014 ignoring the query string \u2014 and escalate on the same
# warn-then-refuse ladder.  Thresholds are deliberately loose so legitimate
# pagination (a 10-page sweep) never trips them.
_ENDPOINT_WARN_THRESHOLD = int(os.getenv("REACT_ENDPOINT_WARN_THRESHOLD", "8"))
_ENDPOINT_BLOCK_THRESHOLD = int(os.getenv("REACT_ENDPOINT_BLOCK_THRESHOLD", "15"))

_ENDPOINT_WARNING_TEMPLATE = (
    "\u26a0 You have called `{tool_name}` against `{endpoint}` {count} times "
    "with varying parameters. If you are re-fetching because earlier "
    "results were truncated: STOP \u2014 every truncated result was saved in "
    "full to a workspace file (tool_result_*.txt); call "
    "read_workspace_file to read it instead of fetching again."
)

_ENDPOINT_BLOCKED_TEMPLATE = (
    "\u26a0 Refused: `{tool_name}` has hit `{endpoint}` {count} times this "
    "run, so this call was not executed. The data is already in your "
    "earlier results or their workspace files (tool_result_*.txt \u2014 read "
    "them with read_workspace_file). Proceed with what you have."
)

# Background tool execution: whitelisted slow tools (supports_background)
# get an extra ``run_in_background`` boolean in their advertised schema.
# When set, the tool runs as an asyncio task, the model immediately gets a
# placeholder with a task id, and the result is injected later as a
# <task_notification> user message (native mode only).
_BACKGROUND_TOOLS_ENABLED = os.getenv(
    "REACT_BACKGROUND_TOOLS_ENABLED", "true"
).strip().lower() in ("1", "true", "yes")

# Max seconds to wait for pending background tasks when the model wants to
# finalize while tasks are still running.
_BG_WAIT_TIMEOUT = float(os.getenv("REACT_BG_WAIT_TIMEOUT", "300"))

_BG_PARAM = "run_in_background"

_BG_PARAM_SCHEMA = {
    "type": "boolean",
    "description": (
        "Set true to run this call in the background: you immediately get "
        "a task id and can continue with other work; the result arrives "
        "later as a <task_notification> message. Use for slow operations "
        "(long computations, builds, batch jobs). Do not re-issue the same "
        "call while its background task is pending."
    ),
}

# Output-truncation continuation: when the assistant's final answer is cut
# off by the provider's output token limit (finish_reason == "length"), a
# continuation prompt is injected and the loop resumes, stitching segments
# together.  Bounded to avoid infinite continuation on degenerate outputs.
_MAX_CONTINUATIONS = int(os.getenv("REACT_MAX_CONTINUATIONS", "3"))

_CONTINUATION_PROMPT = (
    "[Output truncated] Your previous message hit the output token limit. "
    "Resume EXACTLY where you stopped — no apology, no recap, no repetition. "
    "Pick up mid-sentence if necessary."
)

# --- Finish signal (FINAL-first answering) ---
# When enabled, a synthetic ``finish`` tool is advertised alongside the real
# tools.  The model calls it to *announce* completion instead of writing the
# answer inline; the loop hands off to ``stream_answer()``, which continues
# the same native message history as a token-streamed turn.  This gives the
# answer channel true streaming (the buffered-replay path only pseudo-streams
# the loop's own final text) without the detail loss of the text-projection
# synthesis fallback.
FINISH_SIGNAL_ENABLED = os.getenv("REACT_FINISH_SIGNAL", "true").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)

_FINISH_TOOL_NAME = "finish"

_FINISH_TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": _FINISH_TOOL_NAME,
        "description": (
            "Signal that you have everything needed to answer the user. "
            "Call this INSTEAD of writing the final answer: once the signal "
            "is acknowledged you will be asked to write the full answer in "
            "your next turn. Do not write the answer in the same turn as "
            "this call, and do not combine it with other tool calls."
        ),
        "parameters": {"type": "object", "properties": {}},
    },
}

_FINISH_ACK_PROMPT = (
    "Signal received. Write your complete final answer to the user now, in "
    "natural language. Do not call any more tools and do not mention this "
    "signal."
)

_FINISH_DEFER_PROMPT = (
    "Finish signal noted, but other tool calls ran in this turn. Review "
    "their results first, then call finish again on its own once you are "
    "ready to answer."
)

_FINISH_BG_PROMPT = (
    "Finish signal noted, but background tasks are still running. Their "
    "results follow as task notifications — incorporate them, then call "
    "finish again."
)

# A tool call cut off mid-arguments cannot be resumed token-by-token the way
# prose can — the call never reached the tool at all.  Tell the model what
# happened so it retries with a payload that fits the budget.
_TOOL_CALL_TRUNCATED_PROMPT = (
    "[Tool call truncated] Your last tool call hit the output token limit "
    "while its arguments were still being written, so it never ran and "
    "nothing was saved. Do not repeat it unchanged. Split the work to fit: "
    "write long content in several smaller calls (create the file with the "
    "first part, then append the rest), or shorten the payload."
)

# Plan tool: when enabled, the agent gets an ``update_plan`` todo tool and
# the loop injects a stale-plan reminder after this many consecutive
# tool-call rounds without a plan update (Claude Code TodoWrite pattern).
_PLAN_TOOL_ENABLED = os.getenv("REACT_PLAN_TOOL_ENABLED", "true").strip().lower() in (
    "1",
    "true",
    "yes",
)
_PLAN_REMINDER_INTERVAL = int(os.getenv("REACT_PLAN_REMINDER_INTERVAL", "3"))

# Repetition escalation: same tool called this many consecutive rounds
# (different args — exact duplicates are cycle detection's job) → the
# reminder tells the model to change approach instead of grinding.
_PLAN_REPEAT_THRESHOLD = int(os.getenv("REACT_PLAN_REPEAT_THRESHOLD", "4"))

# No-plan nudge: this many tool rounds with an empty plan board → a
# one-shot suggestion to write the plan down.
_PLAN_NUDGE_AFTER = int(os.getenv("REACT_PLAN_NUDGE_AFTER", "5"))

_PLAN_GUIDANCE = (
    "Planning:\n"
    "- For multi-step tasks (3+ distinct steps), FIRST call update_plan to "
    "write down your plan as a todo list, then update statuses as you "
    "complete each step (exactly one item in_progress at a time).\n"
    "- Do not finish while plan items are still pending or in_progress — "
    "either complete them or update the plan to reflect why they are no "
    "longer needed."
)

# Completion checklist: one-time verification prompt injected before accepting
# a final answer when the agent has used enough tools to warrant verification.
_COMPLETION_CHECK_MIN_TOOLS = int(
    os.getenv("REACT_COMPLETION_CHECK_MIN_TOOLS", "3"),
)

# Character threshold for skipping the completion check.  Answers longer
# than this (~200 tokens) are almost always substantive enough that the
# extra verification round-trip adds latency without value.
_COMPLETION_CHECK_SKIP_CHARS = int(
    os.getenv("REACT_COMPLETION_CHECK_SKIP_CHARS", "800"),
)

_COMPLETION_CHECK_PROMPT = (
    "[Internal check — this exchange is never shown to the user.]\n"
    "Before your answer is delivered, verify:\n"
    "1. Does your answer fully address the original question?\n"
    "2. Did you verify key facts from tool results?\n"
    "3. Are there any contradictions in the information gathered?\n"
    "If something is missing or wrong, keep investigating (call tools). "
    "Otherwise reply with a short confirmation only — do NOT write the "
    "answer itself here; you will be asked for it in the next message."
)

# Follow-up to the checklist: the verification turn is internal, so the
# user-facing answer is always produced by its own dedicated turn.
_POST_CHECK_ANSWER_PROMPT = (
    "[Internal] Verification is done. Now write the final answer for the "
    "user.\n"
    "- Answer the original question directly and completely.\n"
    "- Do not mention this check, the verification steps, or your own "
    "process — no 'let me verify', no checklist, no '✓ verified'.\n"
    "- The user has seen none of the messages above, so the answer must "
    "stand on its own."
)

# Finish-signal variant: after verification the model must hand off via the
# finish tool, not write the answer inline — otherwise every checklist run
# would funnel a compliant model back onto the buffered-answer path.
_POST_CHECK_FINISH_PROMPT = (
    "[Internal] Verification is done. If everything checks out, call the "
    "`finish` tool now — by itself, with no answer text. If something is "
    "missing, keep investigating with tools first."
)

# Checklist delivered as the finish call's tool_result.  Unlike
# _COMPLETION_CHECK_PROMPT (which requests a text confirmation turn and
# therefore a follow-up prompt), this one asks the model to re-call finish
# directly — collapsing the finish → check → confirm → prompt → finish
# dance into finish → check → finish.  A text reply still lands safely in
# the verification_pending consume path.
_FINISH_CHECK_PROMPT = (
    "[Internal check — this exchange is never shown to the user.]\n"
    "Before your answer is delivered, verify:\n"
    "1. Does the information you gathered fully address the original "
    "question?\n"
    "2. Did you verify key facts from tool results?\n"
    "3. Are there any contradictions in the information gathered?\n"
    "If something is missing or wrong, keep investigating with tools. "
    "Otherwise call the `finish` tool again immediately — no text reply "
    "needed."
)

_SELF_REFLECTION_PROMPT = (
    "[Self-check] You have completed {iteration} tool-call iterations. "
    "Pause and reflect:\n"
    "- Original goal: {goal}\n"
    "- Are you still on track toward this goal?\n"
    "- Have you been repeating similar actions or going in circles?\n"
    "- What is the most direct next step to finish?\n"
    "If you have enough information, produce your final answer now."
)

# Finish-signal variant — keep in sync with _SELF_REFLECTION_PROMPT; only
# the closing instruction differs.
_SELF_REFLECTION_PROMPT_FINISH = _SELF_REFLECTION_PROMPT.replace(
    "produce your final answer now.",
    "call the `finish` tool now (by itself) to hand off to the final answer.",
)

_TOOL_SELECTION_PROMPT = """\
You are a tool selection assistant.  Given a user query and a catalog of \
available tools, select the tools most likely to be needed.

User query: {query}

Available tools:
{catalog}

Return a JSON object with a single key "tools" whose value is a list of \
tool names (strings) you would use to answer this query.  Select at most \
{max_tools} tools.  Only include tools that are clearly relevant.

Example response:
{{"tools": ["web_search", "python_exec"]}}
"""

_TOOL_SELECTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "tools": {
            "type": "array",
            "items": {"type": "string"},
        },
    },
    "required": ["tools"],
}

# The two default system-prompt templates are composed from shared
# ``PromptSection`` building blocks in :mod:`.system_prompt` so the common
# spine (identity, FILE INTEGRITY, language, error-handling bullets) has a
# single source of truth.  ``_SYSTEM_PROMPT_TEMPLATE`` still carries the
# ``{tool_descriptions}`` ``str.format`` placeholder used below.
_SYSTEM_PROMPT_TEMPLATE = JSON_MODE_SYSTEM_PROMPT

_VISION_CONTEXT_HINT = """\
- VISION CONTEXT: Images from uploaded documents have been included in this \
conversation. You can see them directly in the message. When a file's text \
content cannot be extracted (e.g., scanned PDFs, image-based documents), \
look at the attached images to describe and answer questions about the file's \
content. Do NOT report that you cannot read the file if its visual content \
is visible to you in the conversation."""

_NATIVE_TOOLS_SYSTEM_PROMPT_TEMPLATE = NATIVE_MODE_SYSTEM_PROMPT

# Dynamic suffix appended **after** the cacheable prefix.  Kept small so
# only the per-call wall-clock-sensitive bits land in the non-cached
# portion of the system prompt.
_DATETIME_CONTEXT_TEMPLATE = (
    "Current date and time: {current_datetime} "
    "(the current year is {current_year}). "
    "When searching for up-to-date information, always use the current year "
    "({current_year}) in your queries, NOT a previous year."
)


def _iter_answer_chunks(text: str, size: int = 240) -> Iterator[str]:
    """Yield *text* in fixed-size slices for progressive SSE streaming.

    Used when the ReAct loop already produced its final answer and we stream
    that text verbatim instead of re-deriving it via a second LLM call.
    Slicing is by Unicode code point, so multi-byte characters are never
    split mid-token.
    """
    for start in range(0, len(text), size):
        yield text[start : start + size]


class ReActAgent:
    """A ReAct agent that reasons and acts through structured JSON output.

    The agent maintains a growing conversation history.  At each iteration it
    asks the LLM for a JSON action, executes any requested tool call, appends
    the observation, and continues until a ``final_answer`` is produced or the
    maximum iteration count is reached.

    When ``use_native_tools=True`` and the LLM advertises ``tool_call``
    capability, the agent delegates tool invocation to the LLM's native
    function-calling interface instead of parsing JSON actions.

    Args:
        llm: The language model backend to use for reasoning.
        tools: A registry of tools the agent may invoke.
        system_prompt: An optional override for the default system prompt.
            When provided the default ReAct instructions are *replaced*
            entirely -- make sure to include tool descriptions yourself.
        extra_instructions: Optional additional instructions appended to the
            default system prompt.  Unlike ``system_prompt``, these are
            *merged* with the default template rather than replacing it.
            Ideal for per-agent customisation (e.g. "You are a financial
            analyst...").
        max_iterations: Safety limit on reasoning iterations.
        use_native_tools: Whether to prefer the LLM's native function-calling
            interface.  The feature is only activated when the LLM also
            advertises ``tool_call`` capability.
        memory: Optional conversation memory for multi-turn sessions.
        context_guard: Optional context-window budget manager.  When
            provided, messages are checked against a token budget before
            each LLM call and compacted if necessary.
        hook_registry: Optional hook registry for deterministic enforcement
            hooks that run outside the LLM loop.  When provided, hooks
            are executed at PRE_TOOL_USE, POST_TOOL_USE, and SESSION_START
            points automatically.
        workspace: Optional per-conversation workspace for offloading large
            tool outputs.  When provided, workspace tools are auto-registered
            and tool outputs exceeding the offload threshold are saved to
            files with a preview injected into the conversation.
        agent_directive: Optional agent-level instructions that define the
            agent's core purpose (e.g. "translate Chinese to English").
            Unlike ``extra_instructions`` (which bundles Skills, KB hints,
            and preferences), this is injected into the **synthesis** step
            so the final answer honours the agent's identity.
        enable_plan_tool: Whether to register the ``update_plan`` todo
            tool and inject stale-plan reminders during the loop.  ``None``
            (default) falls back to the ``REACT_PLAN_TOOL_ENABLED`` env
            setting (default on).  DAG step agents pass ``False``.
    """

    def __init__(
        self,
        llm: BaseLLM,
        tools: ToolRegistry,
        system_prompt: str | None = None,
        extra_instructions: str | None = None,
        max_iterations: int = int(os.getenv("REACT_MAX_ITERATIONS", "50")),
        use_native_tools: bool = True,
        memory: BaseMemory | None = None,
        context_guard: ContextGuard | None = None,
        hook_registry: HookRegistry | None = None,
        workspace: AgentWorkspace | None = None,
        fast_llm: BaseLLM | None = None,
        user_timezone: str | None = None,
        agent_directive: str | None = None,
        pinned_tools: list[str] | None = None,
        max_turn_tokens: int = int(os.getenv("REACT_MAX_TURN_TOKENS", "0")),
        max_turn_seconds: float | None = None,
        completion_check: bool = True,
        agent_id: str | None = None,
        org_id: str | None = None,
        user_id: str | None = None,
        enable_plan_tool: bool | None = None,
        finish_signal: bool = False,
        tool_error_policy: str | None = None,
    ) -> None:
        self._llm = llm
        # What a failed call does to the other calls of its step
        # (``tool_pipeline``): unset or unknown takes the deployment's.
        self._tool_error_policy = resolve_error_policy(tool_error_policy)
        self._fast_llm = fast_llm
        # Tool-decision iterations use the fast model when available;
        # final synthesis (stream_answer) keeps the primary model.
        self._tool_llm = fast_llm or llm
        self._tools = tools
        self._system_prompt_override = system_prompt
        self._user_timezone = user_timezone
        self._extra_instructions = extra_instructions
        self._agent_directive = agent_directive
        self._pinned_tools = pinned_tools or []
        self._max_iterations = max_iterations
        self._use_native_tools = use_native_tools
        self._memory = memory
        self._context_guard = context_guard
        self._hook_registry = hook_registry
        # SESSION_START dispatch guard — the registry's run_session_start
        # had no production caller before this flag existed, so configured
        # session hooks were silently skipped.  Fires once per instance,
        # on the first run() (a reused instance is one session).
        self._session_started = False
        self._workspace = workspace
        self._max_turn_tokens = max_turn_tokens
        self._max_turn_seconds = (
            float(os.getenv("REACT_MAX_TURN_SECONDS", "0"))
            if max_turn_seconds is None
            else max_turn_seconds
        )
        self._completion_check = completion_check
        # Finish-signal handoff (see the constants block).  Default off:
        # callers that consume ``run()`` directly (DAG steps, call_agent,
        # eval runs) rely on ``result.answer`` being the answer; only
        # callers that always follow up with ``stream_answer()`` (the chat
        # SSE path) should opt in.
        self._finish_signal = finish_signal
        # Set by _build_tools_payload: True only when the finish schema was
        # actually advertised (feature on, tools present, no name clash).
        self._finish_tool_active = False
        # Stashed at finish handoff so stream_answer can replay the same
        # tools payload with tool_choice="none" — some providers reject a
        # history containing tool_use blocks when no tools are defined.
        self._finish_stream_tools: list[dict[str, Any]] | None = None
        # Identity — forwarded into HookContext so hooks (e.g. ApprovalGateHook)
        # can look up org-scoped resources and persist audit rows.
        self._agent_id = agent_id
        self._org_id = org_id
        self._user_id = user_id

        # Auto-register workspace tools when a workspace is provided.
        if workspace is not None:
            self._register_workspace_tools(workspace)
            # Snapshot full history to the workspace before any lossy
            # compaction so the original conversation stays recoverable.
            if context_guard is not None:
                context_guard.set_transcript_sink(workspace.save_transcript)

        # Plan tool — per-agent todo board the model maintains itself.
        # ``enable_plan_tool=None`` falls back to the env default; DAG step
        # agents pass ``False`` (single focused sub-task, a plan board is
        # noise there).  Chat-only agents (empty registry) skip it too:
        # with no tools there is no multi-step tool work to track, and
        # registering it would turn every "tools=None" call into a
        # tool-carrying call.
        plan_enabled = _PLAN_TOOL_ENABLED if enable_plan_tool is None else enable_plan_tool
        if plan_enabled and len(self._tools) == 0:
            plan_enabled = False
        self._plan_state: PlanState | None = PlanState() if plan_enabled else None
        if self._plan_state is not None and "update_plan" not in self._tools:
            self._tools.register(UpdatePlanTool(self._plan_state))

    # ------------------------------------------------------------------
    # Public read-only properties
    # ------------------------------------------------------------------

    @property
    def tools(self) -> ToolRegistry:
        """The tool registry available to this agent."""
        return self._tools

    @property
    def system_prompt_override(self) -> str | None:
        """The custom system prompt, if one was provided."""
        return self._system_prompt_override

    @property
    def extra_instructions(self) -> str | None:
        """Additional instructions appended to the default system prompt."""
        return self._extra_instructions

    @property
    def max_iterations(self) -> int:
        """Maximum number of reasoning iterations."""
        return self._max_iterations

    @property
    def context_guard(self) -> ContextGuard | None:
        """The context-window budget manager, if configured."""
        return self._context_guard

    @property
    def hook_registry(self) -> HookRegistry | None:
        """The hook registry for deterministic enforcement hooks."""
        return self._hook_registry

    @property
    def workspace(self) -> AgentWorkspace | None:
        """The per-conversation workspace, if configured."""
        return self._workspace

    @property
    def _native_mode_active(self) -> bool:
        """Whether native function-calling mode is currently active."""
        return self._use_native_tools and self._tool_llm.abilities.get("tool_call", False)

    def _register_workspace_tools(self, workspace: AgentWorkspace) -> None:
        """Register the three workspace builtin tools into the tool registry.

        This is called automatically during ``__init__`` when a workspace
        is provided.  Tools that are already registered (e.g. from a
        previous call) are silently skipped.
        """
        from .workspace_tools import (
            ListWorkspaceFilesTool,
            ReadWorkspaceFileTool,
            WriteHandoffTool,
        )

        workspace_tools = [
            ReadWorkspaceFileTool(workspace),
            ListWorkspaceFilesTool(workspace),
            WriteHandoffTool(workspace),
        ]
        for tool in workspace_tools:
            if tool.name not in self._tools:
                self._tools.register(tool)

    def _build_hook_metadata(
        self,
        tool_name: str,
        tool_call_id: str | None = None,
        tool_args: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Assemble the ``HookContext.metadata`` dict for a tool call.

        The metadata carries cross-cutting info that hooks need but the
        raw ``HookContext`` fields don't cover:

        - ``requires_confirmation`` — derived from the connector action
          row.  Read by :class:`ApprovalGateHook` to decide whether to
          prompt for human approval.  Always ``False`` for built-in
          tools (workspace, web_search, etc.).
        - ``org_id`` — needed by :class:`ApprovalGateHook` to locate the
          active Feishu channel for the owning organization.
        - ``tool_call_id`` — surfaced for audit / traceability when the
          underlying LLM assigned one (native function-calling mode).
        """
        meta: dict[str, Any] = {}
        if self._org_id is not None:
            meta["org_id"] = self._org_id
        if tool_call_id is not None:
            meta["tool_call_id"] = tool_call_id

        # ``requires_confirmation`` resolution — three paths in order:
        #   1. ``tool.requires_confirmation_for(args)`` — used by
        #      :class:`ConnectorMetaTool`, which proxies many connector
        #      actions through a single tool.  The flag lives per-action,
        #      so the meta tool needs the args to look up the right one.
        #   2. ``tool.requires_confirmation`` attribute — used by
        #      per-action :class:`ConnectorToolAdapter` instances.
        #   3. Default ``False`` for every built-in tool.
        tool = self._tools.get(tool_name)
        requires: bool = False
        per_args_fn = getattr(tool, "requires_confirmation_for", None)
        if callable(per_args_fn):
            try:
                requires = bool(per_args_fn(tool_args or {}))
            except Exception:  # pragma: no cover - defensive
                logger.exception(
                    "requires_confirmation_for raised on %s — falling back",
                    tool_name,
                )
                requires = False
        else:
            requires = bool(getattr(tool, "requires_confirmation", False))
        meta["requires_confirmation"] = requires
        return meta

    @staticmethod
    def _compute_args_hash(args: dict[str, Any] | None) -> str:
        """Compute a stable hash of tool arguments for cycle detection.

        Args:
            args: The tool arguments dict.

        Returns:
            An MD5 hex digest of the JSON-serialised arguments.
        """
        serialised = json.dumps(args or {}, sort_keys=True, ensure_ascii=False)
        return hashlib.md5(serialised.encode()).hexdigest()

    @staticmethod
    def _endpoint_signature(args: dict[str, Any] | None) -> str | None:
        """Extract a query-string-blind endpoint key from URL-bearing args.

        Returns ``host/path`` for args carrying a parseable http(s) ``url``,
        else ``None`` (non-URL tools get no endpoint tracking — repeating
        e.g. ``read_file`` with different offsets is normal work, and the
        exact-args guard already covers true repeats).
        """
        url = (args or {}).get("url")
        if not isinstance(url, str) or not url.strip():
            return None
        parsed = urlparse(url.strip())
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return None
        return f"{parsed.hostname}{parsed.path or '/'}"

    def _check_cycle(
        self,
        tool_name: str,
        tool_args: dict[str, Any] | None,
        cycle_tracker: dict[tuple[str, str], int],
    ) -> tuple[str | None, bool]:
        """Record a tool call and decide whether to warn about or refuse it.

        Must be called **before** the tool runs.  Checking afterwards let
        the duplicate execute first, so the guard only ever commented on
        work it had already paid for.

        The response is graduated: the first repeat still runs (a retry is
        sometimes legitimate — a flaky endpoint, a file that changed) but
        earns a warning; past ``_CYCLE_BLOCK_THRESHOLD`` the call is
        refused outright.

        URL-bearing calls climb a second, looser ladder keyed on the
        query-string-blind endpoint (``host/path``), catching pagination
        thrash the exact-args guard cannot see.  The exact-args ladder
        wins when both fire on the same call.

        Args:
            tool_name: The name of the tool being called.
            tool_args: The arguments passed to the tool.
            cycle_tracker: Mutable dict tracking call counts per
                ``(tool_name, args_hash)`` pair.

        Returns:
            ``(message, blocked)``.  *message* is the text to surface, or
            ``None`` when the call is unremarkable.  *blocked* is ``True``
            when the caller must skip execution and report *message* as
            the tool's result.
        """
        args_hash = self._compute_args_hash(tool_args)
        key = (tool_name, args_hash)
        count = cycle_tracker.get(key, 0) + 1
        cycle_tracker[key] = count

        # Endpoint counting happens unconditionally (even for calls the
        # exact-args guard goes on to refuse): a blocked repeat is still
        # pressure on the same endpoint and must advance the ladder.
        endpoint = self._endpoint_signature(tool_args)
        endpoint_count = 0
        if endpoint is not None:
            # Keyed disjointly from args hashes via the "endpoint:" prefix
            # so both ladders share one tracker dict.
            endpoint_key = (tool_name, f"endpoint:{endpoint}")
            endpoint_count = cycle_tracker.get(endpoint_key, 0) + 1
            cycle_tracker[endpoint_key] = endpoint_count

        if count >= _CYCLE_BLOCK_THRESHOLD:
            logger.warning(
                "Cycle blocked: %s called %d times with identical args — refusing",
                tool_name,
                count,
            )
            return (
                _CYCLE_BLOCKED_TEMPLATE.format(tool_name=tool_name, count=count),
                True,
            )

        if endpoint is not None and endpoint_count >= _ENDPOINT_BLOCK_THRESHOLD:
            logger.warning(
                "Endpoint cycle blocked: %s hit %s %d times — refusing",
                tool_name,
                endpoint,
                endpoint_count,
            )
            return (
                _ENDPOINT_BLOCKED_TEMPLATE.format(
                    tool_name=tool_name, endpoint=endpoint, count=endpoint_count
                ),
                True,
            )

        if count >= _CYCLE_DETECTION_THRESHOLD:
            logger.warning(
                "Cycle detected: %s called %d times with identical args",
                tool_name,
                count,
            )
            return (
                _CYCLE_WARNING_TEMPLATE.format(tool_name=tool_name, count=count),
                False,
            )

        if endpoint is not None and endpoint_count >= _ENDPOINT_WARN_THRESHOLD:
            logger.warning(
                "Endpoint cycle detected: %s hit %s %d times",
                tool_name,
                endpoint,
                endpoint_count,
            )
            return (
                _ENDPOINT_WARNING_TEMPLATE.format(
                    tool_name=tool_name, endpoint=endpoint, count=endpoint_count
                ),
                False,
            )

        return None, False

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def run(
        self,
        query: str,
        on_iteration: IterationCallback | None = None,
        image_urls: list[str] | None = None,
        interrupt_queue: Any | None = None,
        on_thinking_delta: Callable[[str], None] | None = None,
    ) -> AgentResult:
        """Execute the ReAct loop for a given user query.

        When the number of registered tools exceeds
        ``TOOL_SELECTION_THRESHOLD``, a lightweight selection phase runs
        first to pick only the most relevant tools for *query*.  The
        selected subset is then used for the main reasoning loop,
        reducing context consumption significantly.

        Args:
            query: The user question or task description.
            on_iteration: Optional callback invoked after each iteration with
                ``(iteration, action, observation, error)``.
            image_urls: Optional list of base64 data-URLs for images to
                include in the first user message (vision model support).
            interrupt_queue: Optional queue for mid-stream user message
                injection.  Messages are drained between iterations.

        Returns:
            An ``AgentResult`` containing the final answer and full step trace.
        """
        # --- Input content guardrails -------------------------------------
        # Run BEFORE any LLM call so a tripwire aborts the turn without
        # spending tokens.  Guardrails run in parallel; if any one trips
        # we raise ``InputGuardrailTripwireTriggered`` and the SSE layer
        # surfaces a structured ``guardrail_tripwired`` event.
        await self._run_input_guardrails(query)

        # --- SESSION_START hooks ---
        # After the input guardrails so a tripwired turn stays free of
        # hook side effects; before any LLM call.  Cannot block the run.
        if self._hook_registry is not None and not self._session_started:
            self._session_started = True
            session_ctx = HookContext(
                hook_point=HookPoint.SESSION_START,
                agent_id=self._agent_id,
                user_id=self._user_id,
                metadata={"org_id": self._org_id} if self._org_id else None,
            )
            await self._hook_registry.run_session_start(session_ctx)

        # Fresh plan board per run — plans must not leak across runs of a
        # reused agent instance.
        if self._plan_state is not None:
            self._plan_state.reset()

        # --- Two-phase tool selection ---
        effective_tools = self._tools
        if len(self._tools) > TOOL_SELECTION_THRESHOLD:
            effective_tools = await self._select_relevant_tools(
                query,
                on_iteration,
            )

            # Register the request_tools meta-tool when tool selection
            # actually filtered the set (effective_tools is a strict subset
            # of self._tools).  This lets the LLM dynamically load tools
            # that weren't included in the initial selection.
            if effective_tools is not self._tools:
                from fim_one.core.tool.builtin.request_tools import (
                    RequestToolsTool,
                )

                request_tools_tool = RequestToolsTool(
                    all_tools=self._tools,
                    active_tools=effective_tools,
                )
                if "request_tools" not in effective_tools:
                    effective_tools.register(request_tools_tool)
                # Also register in self._tools so _execute_tool_call /
                # _execute_native_tool_calls can find it during lookup.
                if "request_tools" not in self._tools:
                    self._tools.register(request_tools_tool)

        if self._native_mode_active:
            # Background tool tasks live here so they are always cancelled
            # when the run ends — normally, early, or via exception.
            background: dict[str, dict[str, Any]] = {}
            try:
                result = await self._run_native(
                    query,
                    on_iteration,
                    image_urls=image_urls,
                    interrupt_queue=interrupt_queue,
                    effective_tools=effective_tools,
                    on_thinking_delta=on_thinking_delta,
                    background=background,
                )
            finally:
                await self._cancel_background(background)
        else:
            result = await self._run_json(
                query,
                on_iteration,
                image_urls=image_urls,
                interrupt_queue=interrupt_queue,
                effective_tools=effective_tools,
            )

        # --- Output content guardrails ------------------------------------
        # Serial, post-hoc check on the final answer.  When a tripwire
        # fires the AgentResult is discarded — the SSE layer translates
        # the exception into a ``guardrail_tripwired`` event.
        await self._run_output_guardrails(result.answer)
        return result

    def _guardrail_context(self) -> dict[str, Any]:
        """Build the context dict passed to guardrail ``run()`` calls."""
        return {
            "agent_id": self._agent_id,
            "user_id": self._user_id,
            "org_id": self._org_id,
        }

    async def _run_input_guardrails(self, query: str) -> None:
        """Execute all configured input guardrails in parallel.

        Raises :class:`InputGuardrailTripwireTriggered` on the first guardrail
        that flags the input.  Errors raised by individual guardrails are
        logged and treated as a non-trip — guardrail bugs must never break
        the chat surface.
        """
        guardrails: list[InputGuardrail] = get_default_input_guardrails()
        if not guardrails:
            return
        context = self._guardrail_context()
        results = await asyncio.gather(
            *(g.run(query, context=context) for g in guardrails),
            return_exceptions=True,
        )
        for guardrail, result in zip(guardrails, results, strict=False):
            if isinstance(result, BaseException):
                logger.warning(
                    "Input guardrail %s errored: %s",
                    guardrail.name,
                    result,
                )
                continue
            if result.tripwire_triggered:
                logger.info(
                    "Input guardrail '%s' tripwired (info=%s)",
                    guardrail.name,
                    result.output_info,
                )
                raise InputGuardrailTripwireTriggered(
                    InputGuardrailResult(guardrail=guardrail, output=result),
                )

    async def _run_output_guardrails(self, agent_output: str) -> None:
        """Execute all configured output guardrails serially.

        Output guardrails run after the final answer is available so they
        do not race with the streaming path.  Raises
        :class:`OutputGuardrailTripwireTriggered` on first trip; per-guardrail
        errors are logged and treated as non-trips.
        """
        guardrails: list[OutputGuardrail] = get_default_output_guardrails()
        if not guardrails or not agent_output:
            return
        context = self._guardrail_context()
        for guardrail in guardrails:
            try:
                result = await guardrail.run(agent_output, context=context)
            except Exception as exc:  # noqa: BLE001 — we never want a buggy guardrail to break chat
                logger.warning(
                    "Output guardrail %s errored: %s",
                    guardrail.name,
                    exc,
                )
                continue
            if result.tripwire_triggered:
                logger.info(
                    "Output guardrail '%s' tripwired (info=%s)",
                    guardrail.name,
                    result.output_info,
                )
                raise OutputGuardrailTripwireTriggered(
                    OutputGuardrailResult(
                        guardrail=guardrail,
                        agent_output=agent_output,
                        output=result,
                    ),
                )

    async def stream_answer(
        self,
        query: str,
        result: AgentResult,
        *,
        language_directive: str | None = None,
    ) -> AsyncIterator[str]:
        """Stream the final answer via a dedicated LLM call.

        Mirrors ``PlanAnalyzer.stream_synthesize()`` -- tool iterations use
        fast non-streaming ``chat()``, then this method generates the real
        streamed answer from the full conversation context.

        Args:
            query: The original user query.
            result: The ``AgentResult`` from :meth:`run`, containing
                ``messages`` (full conversation history) used as context.
            language_directive: Optional language override directive.

        Yields:
            Incremental text chunks (tokens) of the synthesised answer.
        """
        # --- Approach A0: finish-signal handoff — native streamed turn ----
        # The loop ended on a ``finish`` tool call: the answer has NOT been
        # generated yet.  Continue the same native message history (thinking
        # blocks, tool results and all) as one more turn — every delta below
        # is a genuinely streamed answer token, with none of the detail loss
        # of the text-projection synthesis (the model still sees its full
        # trajectory).  On any failure before the first token, fall through
        # to the synthesis fallback.
        if result.finish_signaled:
            native_messages: list[ChatMessage] = list(result.messages)
            if language_directive:
                # Fold the directive into an explicit write-the-answer
                # instruction.  A bare "(Language note: ...)" user message
                # here reads as the latest user request, and the model
                # answers IT instead of the original question ("好的，后续
                # 我会默认使用中文回复。" — prod bug 2026-08-10).
                native_messages.append(
                    ChatMessage(
                        role="user",
                        content=(
                            "[Internal] Now write your complete final answer "
                            "to the user's original question. Do not reply "
                            f"to this instruction itself. {language_directive}"
                        ),
                    ),
                )
            streamed: list[str] = []
            try:
                for _continuation in range(_MAX_CONTINUATIONS + 1):
                    native_finish_reason: str | None = None
                    segment: list[str] = []
                    # Primary model on purpose (synthesis parity).  The
                    # tools payload is replayed with tool_choice="none" so
                    # providers that validate tool_use history accept the
                    # request without letting the model call anything.
                    async for chunk in self._llm.stream_chat(
                        native_messages,
                        tools=self._finish_stream_tools,
                        tool_choice="none" if self._finish_stream_tools else None,
                    ):
                        if chunk.delta_content:
                            segment.append(chunk.delta_content)
                            streamed.append(chunk.delta_content)
                            yield chunk.delta_content
                        if chunk.finish_reason:
                            native_finish_reason = chunk.finish_reason
                    if native_finish_reason != "length" or not segment:
                        break
                    native_messages.append(
                        ChatMessage(role="assistant", content="".join(segment)),
                    )
                    native_messages.append(
                        ChatMessage(role="user", content=_CONTINUATION_PROMPT),
                    )
                    logger.warning(
                        "Finish-signal answer truncated (finish_reason="
                        "length), requesting continuation",
                    )
            except Exception:
                if streamed:
                    # Tokens already reached the client — a synthesis rerun
                    # would duplicate the answer.  Propagate instead.
                    raise
                logger.warning(
                    "Finish-signal answer stream failed before the first "
                    "token — falling back to synthesis",
                    exc_info=True,
                )
            else:
                answer_text = strip_tool_protocol("".join(streamed)).strip()
                if answer_text:
                    # Guardrails BEFORE result.answer is set: a tripwire
                    # must not leave the vetoed text as the fallback the
                    # caller re-emits.
                    await self._run_output_guardrails(answer_text)
                    result.answer = answer_text
                    await self._save_to_memory(query, answer_text)
                    return
                logger.warning(
                    "Finish-signal answer stream produced no text — "
                    "falling back to synthesis",
                )

        # --- Approach A: stream the loop's own final answer verbatim ------
        # When the ReAct loop ended with a genuine final-answer turn (no tool
        # call on the last iteration), that text was produced by the model
        # with the ENTIRE trajectory in its context window — every prior
        # thinking block and tool result it was given.  Re-deriving the answer
        # here, via a second LLM call over a *truncated text projection* of
        # the trace, silently drops the model's own conclusions (the root
        # cause of "thinking found it, the final answer lost it").  Stream the
        # model's answer directly instead.  Only fall through to synthesis
        # when the loop produced NO usable textual answer (ended on tool
        # results, hit max iterations, or dumped everything into a thinking
        # block — handled below by replaying reasoning_content).
        final_answer = (result.answer or "").strip()
        ended_with_answer = bool(result.steps) and (
            result.steps[-1].action.type == "final_answer"
        )
        if ended_with_answer and final_answer:
            for piece in _iter_answer_chunks(final_answer):
                yield piece
            return

        # Build a synthesis context from the conversation messages.
        # Filter to tool calls and their results for a concise summary.
        context_parts: list[str] = []
        for msg in result.messages:
            if msg.role == "assistant":
                # Replay the model's extended-thinking into the synthesis
                # context too.  A clue the model discovered in an earlier
                # turn's thinking block must not be dropped here — otherwise
                # the fallback re-derives a poorer answer than the model
                # already reasoned out (the detail-loss root cause, applied
                # to the tool-only / max-iteration finish).
                if msg.reasoning_content:
                    thinking = strip_tool_protocol(msg.reasoning_content)
                    if thinking:
                        context_parts.append(f"Assistant thinking: {thinking}")
                if msg.tool_calls:
                    for tc in msg.tool_calls:
                        context_parts.append(
                            f"Tool call: {tc.name}({json.dumps(tc.arguments, ensure_ascii=False)})"
                        )
                # Final/intermediate iteration content (the brief/fallback
                # answer).  Strip any tool-call pseudo-protocol the model
                # emitted as plain text — otherwise a fabricated
                # <tool_call>/<tool_response> blob would be fed to the
                # synthesis LLM as "reasoning" and echoed verbatim into the
                # user-facing answer.
                if isinstance(msg.content, str) and msg.content:
                    reasoning = strip_tool_protocol(msg.content)
                    if reasoning:
                        context_parts.append(f"Assistant reasoning: {reasoning}")
            elif msg.role == "tool":
                obs = msg.content if isinstance(msg.content, str) else ""
                # Truncate very long tool results to keep the synthesis
                # prompt within reasonable token limits while preserving
                # enough content for structured data (JSON, tables, code).
                if len(obs) > _TOOL_OBS_TRUNCATION:
                    obs = obs[:_TOOL_OBS_TRUNCATION] + "... (truncated)"
                context_parts.append(f"Tool result: {obs}")
            elif msg.role == "user" and isinstance(msg.content, str) and (
                msg.content.startswith("Observation: ")
            ):
                # JSON-mode ReAct feeds tool results back as user-role
                # "Observation: ..." messages — without this branch the
                # synthesis fallback would see the tool calls but none of
                # their results for non-native-tool models.
                obs = msg.content[len("Observation: "):]
                if len(obs) > _TOOL_OBS_TRUNCATION:
                    obs = obs[:_TOOL_OBS_TRUNCATION] + "... (truncated)"
                context_parts.append(f"Tool result: {obs}")

        system_parts = [
            "You are FIM One, an AI-powered assistant. Never claim to be any "
            "other AI — you are FIM One. "
            "You synthesize a final answer from ReAct agent execution results. "
            "Provide a concise, coherent response that addresses the original "
            "question. Do NOT include meta-commentary like 'based on the results' "
            "or 'according to the tool output' -- just answer directly.",
        ]

        # Carry agent directive into synthesis so the agent's purpose is
        # honoured in the final answer (e.g. a translation agent should
        # output a translation, not a conversational reply).
        # Only the directive is injected — Skills/KB hints are irrelevant
        # for synthesis (tool execution is already complete).
        if self._agent_directive:
            system_parts.append("")
            system_parts.append(f"## Agent Directive\n{self._agent_directive}")

        system_parts.extend(
            [
                "",
                "Guidelines:",
                "- Present key results clearly; use markdown formatting when helpful.",
                "- NEVER reproduce raw tool-call protocol in your answer. Do not "
                "output <tool_call>, <tool_response>, <function_call> tags, their "
                "JSON payloads, or base64 blobs. The trace is for your reference "
                "only — answer in natural language.",
                "- LANGUAGE: By default answer in the same language as the original "
                "question. If the Agent Directive specifies different language "
                "behaviour (e.g. translation), follow the Agent Directive.",
                "- FILE DELIVERY: If the agent wrote results to a file (e.g. via file_operations "
                "or python_exec writing to disk), do NOT repeat the full file content in your "
                "response. Instead, briefly summarize the key findings/conclusions (2-4 sentences) "
                "and mention the file name so the user knows where to find the details.",
                "- MARKDOWN SOURCE: When a tool returns converted or extracted markdown content "
                "(e.g. from convert_to_markdown), you MUST present the markdown inside a PLAIN "
                "code fence with NO language tag (use four backticks: ```` followed by a newline, "
                "then the content, then ```` on its own line). Do NOT add a language identifier "
                "like 'markdown' after the backticks. NEVER paste raw markdown outside a code "
                "fence — it will be rendered by the UI and the user cannot copy the source.",
            ]
        )
        # Static prefix = identity + agent directive + generic guidelines.
        # These are stable for the lifetime of the agent, so cache-capable
        # providers can cache them across synthesis calls.  Dynamic
        # suffix = per-call language directive (when set).
        static_prefix = "\n".join(system_parts)
        dynamic_suffix = f"- {language_directive}" if language_directive else ""

        tool_context = "\n".join(context_parts) if context_parts else "(no tool calls)"
        user_content = f"Question: {query}\n\nAgent execution trace:\n{tool_context}"

        synthesis_model_id = getattr(self._llm, "model_id", None)
        messages: list[ChatMessage]
        if is_cache_capable(synthesis_model_id) and dynamic_suffix:
            # Two-message form with a cache breakpoint on the static
            # prefix.  Synthesis is a single-shot call, so the cache hit
            # only pays off when the same agent is invoked repeatedly —
            # which is exactly the common case.
            messages = [
                ChatMessage(
                    role="system",
                    content=static_prefix,
                    cache_control={"type": "ephemeral"},
                ),
                ChatMessage(role="system", content=dynamic_suffix),
                ChatMessage(role="user", content=user_content),
            ]
        else:
            combined = static_prefix
            if dynamic_suffix:
                combined = combined + "\n" + dynamic_suffix
            messages = [
                ChatMessage(role="system", content=combined),
                ChatMessage(role="user", content=user_content),
            ]

        # Stream the synthesis, continuing past output-token truncation:
        # when the stream ends with finish_reason == "length", replay the
        # partial output as an assistant turn, inject the continuation
        # prompt, and keep streaming — the frontend sees one seamless answer.
        synthesis_total: list[str] = []
        for continuation in range(_MAX_CONTINUATIONS + 1):
            finish_reason: str | None = None
            parts: list[str] = []
            async for chunk in self._llm.stream_chat(messages):
                if chunk.delta_content:
                    parts.append(chunk.delta_content)
                    synthesis_total.append(chunk.delta_content)
                    yield chunk.delta_content
                if chunk.finish_reason:
                    finish_reason = chunk.finish_reason
            if finish_reason != "length" or not parts:
                break
            messages.append(
                ChatMessage(role="assistant", content="".join(parts)),
            )
            messages.append(
                ChatMessage(role="user", content=_CONTINUATION_PROMPT),
            )
            logger.warning(
                "Synthesis output truncated (finish_reason=length), "
                "requesting continuation %d/%d",
                continuation + 1,
                _MAX_CONTINUATIONS,
            )
        # Finish-signal runs skip the loop's memory save (the answer did not
        # exist yet) — persist the synthesized fallback answer here so the
        # turn is not lost from conversation memory.
        if result.finish_signaled:
            fallback_text = "".join(synthesis_total).strip()
            if fallback_text:
                result.answer = fallback_text
                await self._save_to_memory(query, fallback_text)

    # ------------------------------------------------------------------
    # Tool selection phase
    # ------------------------------------------------------------------

    # Common English stop-words excluded from keyword matching to reduce
    # false positives.  Keep this set small and focused on function words
    # that carry no domain meaning.
    _KEYWORD_STOP_WORDS: set[str] = frozenset(
        {  # type: ignore[assignment]
            "a",
            "an",
            "the",
            "is",
            "are",
            "was",
            "were",
            "be",
            "been",
            "being",
            "have",
            "has",
            "had",
            "do",
            "does",
            "did",
            "will",
            "would",
            "could",
            "should",
            "may",
            "might",
            "shall",
            "can",
            "to",
            "of",
            "in",
            "for",
            "on",
            "with",
            "at",
            "by",
            "from",
            "as",
            "into",
            "about",
            "between",
            "through",
            "during",
            "before",
            "after",
            "above",
            "below",
            "up",
            "down",
            "out",
            "off",
            "over",
            "under",
            "and",
            "but",
            "or",
            "nor",
            "not",
            "so",
            "yet",
            "both",
            "either",
            "neither",
            "each",
            "every",
            "all",
            "any",
            "few",
            "more",
            "most",
            "other",
            "some",
            "such",
            "no",
            "only",
            "own",
            "same",
            "than",
            "too",
            "very",
            "just",
            "because",
            "if",
            "when",
            "while",
            "how",
            "what",
            "which",
            "who",
            "whom",
            "this",
            "that",
            "these",
            "those",
            "i",
            "me",
            "my",
            "we",
            "our",
            "you",
            "your",
            "he",
            "him",
            "his",
            "she",
            "her",
            "it",
            "its",
            "they",
            "them",
            "their",
            "use",
            "using",
            "used",
            "get",
            "set",
            "make",
        }
    )

    @staticmethod
    def _tokenize_for_keywords(text: str) -> set[str]:
        """Split *text* into a set of lowercase alphanumeric tokens.

        Underscores and hyphens are treated as word boundaries so that
        tool names like ``web_search`` yield ``{"web", "search"}``.
        Single-character tokens are discarded.
        """
        return {tok for tok in re.split(r"[^a-z0-9]+", text.lower()) if len(tok) > 1}

    def _select_by_keywords(
        self,
        query: str,
        max_tools: int = _TOOL_SELECTION_MAX,
    ) -> list[str] | None:
        """Attempt to select tools via keyword overlap with the query.

        Tokenises the *query* and each tool's ``name`` + ``description``,
        then scores tools by the number of overlapping content words
        (stop-words excluded).

        Returns a list of tool names when the match is **unambiguous**:
        - The top-scoring tool has score >= 2, **and**
        - The top score is more than twice the second-highest score.

        When these conditions are not met, returns ``None`` to signal
        that the caller should fall back to LLM-based selection.

        Args:
            query: The user's current query.
            max_tools: Maximum number of tools to return.

        Returns:
            A list of tool names, or ``None`` if matching is ambiguous.
        """
        query_tokens = self._tokenize_for_keywords(query) - self._KEYWORD_STOP_WORDS
        if not query_tokens:
            return None

        scores: list[tuple[str, int]] = []
        for tool in self._tools.list_tools():
            tool_tokens = (
                self._tokenize_for_keywords(tool.name)
                | self._tokenize_for_keywords(tool.description)
            ) - self._KEYWORD_STOP_WORDS
            overlap = len(query_tokens & tool_tokens)
            if overlap > 0:
                scores.append((tool.name, overlap))

        if not scores:
            return None

        # Sort descending by score.
        scores.sort(key=lambda x: x[1], reverse=True)

        top_score = scores[0][1]
        second_score = scores[1][1] if len(scores) > 1 else 0

        # Confidence gate: need a meaningful match that clearly
        # dominates alternatives.
        if top_score < 2:
            logger.debug(
                "Keyword tool selection: top score %d < 2; skipping",
                top_score,
            )
            return None

        if second_score > 0 and top_score <= 2 * second_score:
            logger.debug(
                "Keyword tool selection: top=%d, second=%d — ambiguous; falling back to LLM",
                top_score,
                second_score,
            )
            return None

        # Collect all tools sharing the top score (there may be ties).
        selected = [name for name, sc in scores if sc == top_score]
        selected = selected[:max_tools]

        logger.debug(
            "Keyword tool selection: confident match — %s (score=%d, runner-up=%d)",
            selected,
            top_score,
            second_score,
        )
        return selected

    async def _select_relevant_tools(
        self,
        query: str,
        on_iteration: IterationCallback | None = None,
    ) -> ToolRegistry:
        """Run a lightweight LLM call to select the most relevant tools.

        Builds a compact catalog (name + one-line description, no parameter
        schemas) and asks the LLM to choose up to ``_TOOL_SELECTION_MAX``
        tools.  This keeps the main conversation context lean when many
        tools are available.

        If the selection call fails or returns unparseable output, the full
        tool set is returned as a safe fallback.

        Args:
            query: The user's current query.
            on_iteration: Optional callback to emit a ``selecting_tools``
                phase event to the SSE stream.

        Returns:
            A filtered ``ToolRegistry`` with only the selected tools.
        """
        # --- Fast path: keyword-based selection (no LLM call) ---
        keyword_result = self._select_by_keywords(query)
        if keyword_result is not None:
            filtered = self._tools.filter_by_names(keyword_result)
            if len(filtered) > 0:
                # Apply the same pinning logic as the LLM path.
                pin_names = {"read_skill", "update_plan", *self._pinned_tools}
                for pin_name in pin_names:
                    if pin_name not in [t.name for t in filtered.list_tools()]:
                        pin_tool = self._tools.get(pin_name)
                        if pin_tool is not None:
                            filtered.register(pin_tool)
                            logger.debug(
                                "Keyword tool selection: pinned '%s'",
                                pin_name,
                            )
                logger.info(
                    "Tool selection (keyword shortcut): %d/%d tools "
                    "selected: %s — LLM call skipped",
                    len(filtered),
                    len(self._tools),
                    [t.name for t in filtered.list_tools()],
                )
                return filtered

        # --- Slow path: LLM-based selection ---
        # Not when the scope's token budget is already used up: the loop
        # is about to stop on it, and choosing tools would be a model call.
        if scope_budget_spent():
            return self._tools
        catalog = self._tools.to_compact_catalog()
        prompt = _TOOL_SELECTION_PROMPT.format(
            query=query,
            catalog=catalog,
            max_tools=_TOOL_SELECTION_MAX,
        )

        # Emit phase event so the frontend can show a brief indicator.
        if on_iteration is not None:
            on_iteration(
                0,
                Action(
                    type="tool_call",
                    reasoning="Selecting relevant tools from catalog",
                    tool_name="__selecting_tools__",
                    tool_args={"total": len(self._tools)},
                ),
                None,
                None,
                None,
            )

        try:
            selection_llm = self._fast_llm or self._llm
            call_result: StructuredCallResult[Any] = await structured_llm_call(
                selection_llm,
                [
                    ChatMessage(
                        role="system",
                        content="You are a tool selection assistant. Respond only with JSON.",
                    ),
                    ChatMessage(role="user", content=prompt),
                ],
                schema=_TOOL_SELECTION_SCHEMA,
                function_name="select_tools",
                default_value=None,
            )

            if call_result.value is None:
                logger.warning(
                    "Tool selection: all extraction levels failed; falling back to all tools"
                )
                return self._tools

            selected_names: list[str] = call_result.value.get("tools", [])
            if not isinstance(selected_names, list) or not selected_names:
                logger.warning(
                    "Tool selection returned empty or invalid list; falling back to all tools"
                )
                return self._tools

            # Ensure names are strings and cap at max.
            selected_names = [str(n) for n in selected_names[:_TOOL_SELECTION_MAX]]

            filtered = self._tools.filter_by_names(selected_names)

            # If filtering resulted in zero tools (all names were bogus),
            # fall back to the full set.
            if len(filtered) == 0:
                logger.warning("Tool selection produced 0 valid tools; falling back to all tools")
                return self._tools

            # Pin essential tools that must always be available when their
            # capabilities are needed.  read_skill is pinned when the agent
            # has skills configured (indicated by the tool being registered).
            # Caller-specified pinned_tools (e.g. web_search for domain
            # tasks) are also added here.
            pin_names = {"read_skill", "update_plan", *self._pinned_tools}
            for pin_name in pin_names:
                if pin_name not in [t.name for t in filtered.list_tools()]:
                    pin_tool = self._tools.get(pin_name)
                    if pin_tool is not None:
                        filtered.register(pin_tool)
                        logger.debug(
                            "Tool selection: pinned '%s' (always required)",
                            pin_name,
                        )

            logger.info(
                "Tool selection: %d/%d tools selected: %s",
                len(filtered),
                len(self._tools),
                [t.name for t in filtered.list_tools()],
            )
            return filtered

        except Exception:
            logger.warning(
                "Tool selection failed; falling back to all tools",
                exc_info=True,
            )
            return self._tools

    # ------------------------------------------------------------------
    # JSON mode (original ReAct loop)
    # ------------------------------------------------------------------

    async def _run_json(
        self,
        query: str,
        on_iteration: IterationCallback | None = None,
        image_urls: list[str] | None = None,
        interrupt_queue: Any | None = None,
        effective_tools: ToolRegistry | None = None,
    ) -> AgentResult:
        """Execute the JSON-based ReAct loop.

        Args:
            effective_tools: When provided, overrides ``self._tools`` for
                this run (used by the two-phase tool selection mechanism).
        """
        tools = effective_tools if effective_tools is not None else self._tools
        usage_tracker = UsageTracker()

        # Measure the one-time pre-loop setup costs so they can be
        # attributed to the first turn's profiler (I.16).
        _schema_start = time.perf_counter()
        static_prefix, dynamic_suffix = self._build_system_prompt_split(tools=tools)
        messages: list[ChatMessage] = self._emit_system_messages(
            static_prefix,
            dynamic_suffix,
            vision_hint=bool(image_urls),
        )
        _initial_schema_build = time.perf_counter() - _schema_start

        # Load history from memory.
        _initial_memory_load = 0.0
        if self._memory is not None:
            _mem_start = time.perf_counter()
            history = await self._memory.get_messages()
            _initial_memory_load = time.perf_counter() - _mem_start
            messages.extend(self._history_to_replay(history))

        # Build user message -- use vision content array when images are attached.
        user_content: str | list[dict[str, Any]] = query
        if image_urls:
            user_content = ChatMessage.build_vision_content(query, image_urls)
        messages.append(ChatMessage(role="user", content=user_content, pinned=True))

        steps: list[StepResult] = []
        response_format = self._json_response_format()
        tool_call_count = 0  # Track actual tool-call iterations for self-reflection
        cycle_tracker: dict[tuple[str, str], int] = {}  # (tool_name, args_hash) -> count
        completion_check_done = False  # One-shot flag for completion checklist
        verification_pending = False  # Next final answer is the internal check
        tool_result_tokens = 0  # Cumulative token estimate for tool results (I.8)
        context_overflow_recovered = False  # One-shot flag for I.9 reactive compact
        plan_tracker = (
            PlanReminderTracker(
                self._plan_state,
                stale_interval=_PLAN_REMINDER_INTERVAL,
                repeat_threshold=_PLAN_REPEAT_THRESHOLD,
                no_plan_after=_PLAN_NUDGE_AFTER,
            )
            if self._plan_state is not None
            else None
        )

        run_started = _now()
        stalled_rounds = 0  # Consecutive rounds where every call was refused
        for iteration in range(1, self._max_iterations + 1):
            logger.debug("ReAct iteration %d", iteration)

            # Per-turn phase profiler (I.16).  On turn 1, absorb the
            # one-time pre-loop setup costs (memory load + tool schema
            # build) so all wall time is attributed to *some* turn.
            profiler: TurnProfiler = make_profiler(turn_id=iteration)
            if iteration == 1:
                profiler.add("memory_load", _initial_memory_load)
                profiler.add("tool_schema_build", _initial_schema_build)

            # --- Run limits: token budget, wall clock, stall ---
            stop_reason = self._run_limit_reason(
                usage_tracker, run_started, stalled_rounds,
            )
            if stop_reason is not None:
                return await self._stop_for_limit(
                    stop_reason, query, steps, iteration - 1,
                    usage_tracker, messages,
                )
            # Any round that is not entirely refused calls ends the streak;
            # the tool-call path below re-raises it from prior_stalled.
            prior_stalled, stalled_rounds = stalled_rounds, 0

            # Signal thinking start before LLM call.
            if on_iteration is not None:
                on_iteration(
                    iteration,
                    Action(type="thinking", reasoning=""),
                    None,
                    None,
                    None,
                )

            with profiler.phase("compact"):
                messages = micro_compact(messages)
                if self._context_guard is not None:
                    messages = await self._context_guard.check_and_compact(
                        messages,
                        hint="react_iteration",
                    )

            # Tool-decision iterations use the fast model (when available)
            # since choosing a tool + params doesn't need primary-tier reasoning.
            with profiler.phase("llm_total"):
                try:
                    result: LLMResult = await self._tool_llm.chat(
                        messages,
                        response_format=response_format,
                        reasoning_effort=None,
                    )
                except Exception as exc:
                    if is_context_overflow(exc) and not context_overflow_recovered:
                        context_overflow_recovered = True
                        logger.warning(
                            "Context overflow detected in JSON mode "
                            "(iteration %d), forcing compact to 50%%",
                            iteration,
                        )
                        messages = await self._force_compact(
                            messages,
                            target_ratio=0.5,
                            hint="react_iteration",
                        )
                        result = await self._tool_llm.chat(
                            messages,
                            response_format=response_format,
                            reasoning_effort=None,
                        )
                    else:
                        raise
            # Non-streaming chat: first-token latency equals full call time.
            profiler.add("llm_first_token", profiler.phases.get("llm_total", 0.0))
            await usage_tracker.record(result.usage)
            # Feed any Anthropic-style cache counters into the turn
            # profiler.  Returns zeros for non-caching providers so the
            # call is a no-op in that case (model-agnostic).
            profiler.add_cache_hit(
                cache_read=result.usage.get("cache_read_input_tokens", 0),
                cache_creation=result.usage.get("cache_creation_input_tokens", 0),
                model_id=self._llm.model_id,
            )

            raw_content = result.message.content
            assistant_content = raw_content if isinstance(raw_content, str) else ""
            action = self._parse_action(assistant_content)

            # Use API-level reasoning_content as fallback when the JSON
            # reasoning field is empty (extended thinking models like
            # DeepSeek R1 return reasoning outside the content body).
            if not action.reasoning and result.message.reasoning_content:
                action.reasoning = result.message.reasoning_content

            # If JSON parsing failed, ask the LLM to re-format as JSON
            # (one retry).  The ``continue`` naturally advances ``iteration``
            # so this counts against ``max_iterations``.
            if (
                action.type == "final_answer"
                and action.reasoning == "(could not parse LLM output as JSON)"
                and iteration < self._max_iterations
            ):
                logger.info(
                    "JSON parse failed, requesting LLM to re-format (iteration %d)",
                    iteration,
                )
                # Append the raw reply so the LLM sees what it said.
                messages.append(
                    ChatMessage(role="assistant", content=assistant_content),
                )
                # Ask it to wrap the content in JSON.
                messages.append(
                    ChatMessage(
                        role="user",
                        content=(
                            "Your previous response was not valid JSON. "
                            "Please re-format your answer as a JSON object "
                            "with the structure: "
                            '{"type": "final_answer", "reasoning": "...", '
                            '"answer": "..."}. '
                            'Put your full answer inside the "answer" field '
                            "as a string."
                        ),
                    ),
                )
                profiler.emit(self._profiler_conversation_id())
                continue  # Skip to next iteration, which will call LLM again

            # Append the raw assistant reply to the conversation.
            messages.append(
                ChatMessage(role="assistant", content=assistant_content),
            )

            # --- Interrupt check: drain queued user messages ---
            # Drain BEFORE checking final_answer so injections are never lost.
            # (In JSON mode there is no tool_use/tool_result pairing constraint,
            # so it is safe to insert a user message here.)
            injected_msgs = (await interrupt_queue.drain()) if interrupt_queue is not None else []
            self._emit_and_append_injections(
                injected_msgs,
                messages,
                iteration,
                on_iteration,
            )

            # -- Final answer path --
            if action.type == "final_answer":
                # If user injected messages, force another iteration so the
                # agent sees them instead of ending.
                if injected_msgs and iteration < self._max_iterations:
                    logger.info(
                        "Deferring final answer -- %d injected message(s) pending (iteration %d)",
                        len(injected_msgs),
                        iteration,
                    )
                    profiler.emit(self._profiler_conversation_id())
                    continue

                # --- Completion checklist (I.12 lightweighted) ---
                # When the agent used tools and hasn't been verified yet,
                # inject a one-time verification prompt and let the LLM
                # re-evaluate before accepting the final answer.
                # Long answers (> ~200 tokens) are almost always substantive
                # enough to skip this extra round-trip.
                final_answer_text = action.answer or ""
                # An open plan is a strong "not actually done" signal: it
                # forces the check regardless of the answer-length skip
                # (and of the min-tools floor — a plan implies tool use).
                open_plan = (
                    self._plan_state
                    if self._plan_state is not None
                    and self._plan_state.has_open_items
                    else None
                )
                if (
                    self._completion_check
                    and not completion_check_done
                    and iteration < self._max_iterations - 1
                    and (
                        open_plan is not None
                        or (
                            tool_call_count >= _COMPLETION_CHECK_MIN_TOOLS
                            and len(final_answer_text) <= _COMPLETION_CHECK_SKIP_CHARS
                        )
                    )
                ):
                    completion_check_done = True
                    verification_pending = True
                    check_prompt = _COMPLETION_CHECK_PROMPT
                    if open_plan is not None:
                        check_prompt += "\n" + make_open_plan_note(open_plan)
                    messages.append(
                        ChatMessage(role="user", content=check_prompt),
                    )
                    logger.info(
                        "Injected completion checklist at iteration %d "
                        "(tool_call_count=%d, answer_len=%d, open_plan=%s)",
                        iteration,
                        tool_call_count,
                        len(final_answer_text),
                        open_plan is not None,
                    )
                    profiler.emit(self._profiler_conversation_id())
                    continue

                # The turn right after the checklist is the verification
                # itself — meta-commentary about the answer, not the answer.
                # Consume it internally and spend one more turn on the real
                # user-facing answer.
                if verification_pending:
                    verification_pending = False
                    if iteration < self._max_iterations:
                        messages.append(
                            ChatMessage(
                                role="user",
                                content=_POST_CHECK_ANSWER_PROMPT,
                            ),
                        )
                        logger.info(
                            "Consumed verification turn at iteration %d, "
                            "requesting the user-facing answer",
                            iteration,
                        )
                        profiler.emit(self._profiler_conversation_id())
                        continue
                    logger.warning(
                        "No iteration left for the post-check answer — "
                        "falling back to the verification turn's text",
                    )

                if (
                    self._completion_check
                    and not completion_check_done
                    and len(final_answer_text) > _COMPLETION_CHECK_SKIP_CHARS
                ):
                    completion_check_done = True
                    logger.info(
                        "Skipped completion check — answer length %d exceeds threshold %d",
                        len(final_answer_text),
                        _COMPLETION_CHECK_SKIP_CHARS,
                    )

                steps.append(StepResult(action=action))
                if on_iteration is not None:
                    on_iteration(iteration, action, None, None, None)
                answer = final_answer_text
                await self._save_to_memory(query, answer)
                profiler.emit(self._profiler_conversation_id())
                return AgentResult(
                    answer=answer,
                    steps=steps,
                    iterations=iteration,
                    usage=usage_tracker.get_summary(),
                    messages=messages,
                )

            # -- Tool call path --
            if on_iteration is not None:
                on_iteration(iteration, action, None, None, None)

            # --- Cycle detection (before execution) ---
            # Counting here rather than after the call is what lets a
            # refusal actually prevent the work.
            cycle_message, cycle_blocked = self._check_cycle(
                action.tool_name or "",
                action.tool_args,
                cycle_tracker,
            )

            if cycle_blocked:
                stalled_rounds = prior_stalled + 1
            if cycle_blocked:
                step = StepResult(action=action, error=cycle_message)
            else:
                _tool_start = time.perf_counter()
                step = await self._execute_tool_call(action)
                profiler.add("tool_exec", time.perf_counter() - _tool_start)
            steps.append(step)
            tool_call_count += 1
            # NOTE: verification_pending deliberately survives tool calls.
            # The verification turn often re-runs tools to double-check
            # facts; the next text-only turn is still the verification
            # summary, not the user-facing answer (prod bug 2026-08-04).

            # Feed the tool result/error back into the conversation so the LLM
            # can observe and adapt on the next iteration (Observe step of ReAct).
            observation = step.observation or (
                f"Tool '{action.tool_name or 'unknown'}' completed successfully "
                f"with no output. Do not retry with same arguments."
            )
            # Offload large outputs to workspace when available.
            if self._workspace is not None and step.observation and not step.error:
                observation = self._workspace.maybe_offload(
                    action.tool_name or "unknown",
                    observation,
                )
            obs_content = (
                f"Observation: Error: {step.error}" if step.error else f"Observation: {observation}"
            )

            # --- Tool result aggregate budget (I.8) ---
            estimated_tokens = CompactUtils.estimate_tokens(obs_content)
            if tool_result_tokens + estimated_tokens > _TOOL_RESULT_BUDGET:
                remaining_tokens = max(
                    _TOOL_RESULT_MIN_TOKENS,
                    _TOOL_RESULT_BUDGET - tool_result_tokens,
                )
                # Persist the full observation before cutting it (skip when
                # it already carries a workspace pointer from maybe_offload,
                # and for workspace reads — re-saving content that already
                # lives in a workspace file would send the model chasing an
                # endless chain of pointer files).
                saved_note = ""
                if (
                    self._workspace is not None
                    and "workspace://" not in obs_content
                    and (action.tool_name or "") not in NO_OFFLOAD_TOOLS
                ):
                    uri = self._workspace.save_tool_output(
                        action.tool_name or "tool",
                        obs_content,
                    )
                    saved_note = (
                        f" The COMPLETE output is already saved to {uri} — "
                        "do NOT re-run the call or re-fetch the data; "
                        f"call read_workspace_file on {uri} instead."
                    )
                # Banner leads: a trailing note gets skimmed past; weaker
                # models re-fetched for a dozen iterations before reading it.
                obs_content = (
                    f"[Truncated: tool result exceeded aggregate budget "
                    f"({tool_result_tokens}/{_TOOL_RESULT_BUDGET} tokens used).{saved_note}]"
                    + "\n\n"
                    + CompactUtils.truncate_head_tail(obs_content, remaining_tokens)
                )
                estimated_tokens = CompactUtils.estimate_tokens(obs_content)
                logger.warning(
                    "Tool result budget exceeded: %d/%d tokens after truncation",
                    tool_result_tokens + estimated_tokens,
                    _TOOL_RESULT_BUDGET,
                )
            tool_result_tokens += estimated_tokens

            messages.append(ChatMessage(role="user", content=obs_content))

            # A refusal is already carried by the observation above; only a
            # warning (the call still ran) needs its own message.
            if cycle_message is not None and not cycle_blocked:
                messages.append(ChatMessage(role="user", content=cycle_message))

            # --- Plan reminders (stale / repetition / no-plan) ---
            # The tracker owns the counters; see PlanReminderTracker for
            # when each reminder fires.
            if plan_tracker is not None:
                plan_reminder = plan_tracker.observe_round(
                    [action.tool_name or ""],
                )
                if plan_reminder is not None:
                    messages.append(
                        ChatMessage(role="user", content=plan_reminder.message),
                    )
                    logger.info(
                        "Injected %s plan reminder at iteration %d",
                        plan_reminder.kind,
                        iteration,
                    )

            # --- Dynamic tool reload (request_tools) ---
            # When request_tools successfully loads new tools into the
            # effective registry, rebuild the system prompt so the LLM
            # sees updated tool descriptions on the next iteration.
            if action.tool_name == "request_tools" and not step.error:
                with profiler.phase("tool_schema_build"):
                    new_prefix, new_suffix = self._build_system_prompt_split(
                        tools=tools,
                    )
                    new_system_messages = self._emit_system_messages(
                        new_prefix,
                        new_suffix,
                        vision_hint=bool(image_urls),
                    )
                    # Replace the leading system message(s).  The
                    # original ``_emit_system_messages`` call may have
                    # produced 1 or 2 entries; count how many leading
                    # ``role="system"`` messages we currently have and
                    # swap them in-place.
                    old_count = 0
                    for m in messages:
                        if m.role == "system":
                            old_count += 1
                        else:
                            break
                    messages[:old_count] = new_system_messages
                logger.info(
                    "Rebuilt system prompt after request_tools (now %d tools)",
                    len(tools),
                )

            # --- Mid-loop self-reflection ---
            # Every N tool calls, inject a lightweight goal-check prompt to
            # prevent drift in long reasoning chains.
            if (
                tool_call_count % _SELF_REFLECTION_INTERVAL == 0
                and iteration < self._max_iterations
            ):
                reflection = _SELF_REFLECTION_PROMPT.format(
                    iteration=tool_call_count,
                    goal=query if isinstance(query, str) else "(see original query)",
                )
                messages.append(ChatMessage(role="user", content=reflection))
                logger.info(
                    "Injected self-reflection at tool-call #%d (iteration %d)",
                    tool_call_count,
                    iteration,
                )

            if on_iteration is not None:
                on_iteration(iteration, action, step.observation, step.error, step)

            profiler.emit(self._profiler_conversation_id())

        # Max iterations exceeded -- synthesise a timeout answer.
        logger.warning(
            "ReAct loop exhausted after %d iterations",
            self._max_iterations,
        )
        answer = (
            f"I was unable to complete the task within {self._max_iterations} "
            "iterations.  Here is what I gathered so far:\n" + self._summarise_steps(steps)
        )
        await self._save_to_memory(query, answer)
        return AgentResult(
            answer=answer,
            steps=steps,
            iterations=self._max_iterations,
            usage=usage_tracker.get_summary(),
            messages=messages,
        )

    # ------------------------------------------------------------------
    # Native function-calling mode
    # ------------------------------------------------------------------

    async def _run_native(
        self,
        query: str,
        on_iteration: IterationCallback | None = None,
        image_urls: list[str] | None = None,
        interrupt_queue: Any | None = None,
        effective_tools: ToolRegistry | None = None,
        on_thinking_delta: Callable[[str], None] | None = None,
        background: dict[str, dict[str, Any]] | None = None,
    ) -> AgentResult:
        """Execute the native function-calling loop.

        Tool-decision iterations use streaming ``stream_chat()`` so that
        reasoning/thinking tokens can be pushed to the frontend in real-time
        via the ``on_thinking_delta`` callback.  The final answer is still
        generated by a separate ``stream_answer()`` call (like DAG).

        Args:
            effective_tools: When provided, overrides ``self._tools`` for
                building the tools payload (used by two-phase selection).
        """
        usage_tracker = UsageTracker()

        # NOTE: the thinking-delta subscription is deliberately unconditional.
        # It used to be gated on ``abilities["thinking"]``, which resolves from
        # a hard-coded model-name allowlist — every model released after that
        # list was written (deepseek-v4, glm-5, kimi-k2-thinking, …) silently
        # lost live reasoning and dumped the whole block at the end of the
        # iteration instead.  The callback only fires on a non-empty delta
        # (see ``_stream_tool_decision``), so a model that emits no reasoning
        # simply never triggers it; there are no empty events to guard against.

        # Measure the one-time pre-loop setup costs (I.16).
        _schema_start = time.perf_counter()
        static_prefix, dynamic_suffix = self._build_system_prompt_split_native()
        messages: list[ChatMessage] = self._emit_system_messages(
            static_prefix,
            dynamic_suffix,
            vision_hint=bool(image_urls),
        )

        # Load history from memory.
        _initial_memory_load = 0.0
        if self._memory is not None:
            _mem_start = time.perf_counter()
            history = await self._memory.get_messages()
            _initial_memory_load = time.perf_counter() - _mem_start
            messages.extend(self._history_to_replay(history))

        # Build user message -- use vision content array when images are attached.
        user_content: str | list[dict[str, Any]] = query
        if image_urls:
            user_content = ChatMessage.build_vision_content(query, image_urls)
        messages.append(ChatMessage(role="user", content=user_content, pinned=True))

        steps: list[StepResult] = []
        tool_call_count = 0  # Track actual tool-call iterations for self-reflection
        cycle_tracker: dict[tuple[str, str], int] = {}  # (tool_name, args_hash) -> count
        completion_check_done = False  # One-shot flag for completion checklist
        verification_pending = False  # Next final answer is the internal check
        tool_result_tokens = 0  # Cumulative token estimate for tool results (I.8)
        context_overflow_recovered = False  # One-shot flag for I.9 reactive compact
        plan_tracker = (
            PlanReminderTracker(
                self._plan_state,
                stale_interval=_PLAN_REMINDER_INTERVAL,
                repeat_threshold=_PLAN_REPEAT_THRESHOLD,
                no_plan_after=_PLAN_NUDGE_AFTER,
            )
            if self._plan_state is not None
            else None
        )
        continuation_count = 0  # Output-truncation continuations issued
        answer_parts: list[str] = []  # Truncated answer segments to stitch

        # Build OpenAI-format tool definitions using the effective (possibly
        # filtered) tool set for context efficiency.
        tools_payload = self._build_tools_payload(tools=effective_tools)
        tool_choice: str | None = "auto" if tools_payload else None
        _initial_schema_build = time.perf_counter() - _schema_start

        run_started = _now()
        stalled_rounds = 0  # Consecutive rounds where every call was refused
        for iteration in range(1, self._max_iterations + 1):
            logger.debug("Native ReAct iteration %d", iteration)

            # Per-turn phase profiler (I.16).  Attribute the one-time
            # pre-loop setup costs to turn 1.
            profiler: TurnProfiler = make_profiler(turn_id=iteration)
            if iteration == 1:
                profiler.add("memory_load", _initial_memory_load)
                profiler.add("tool_schema_build", _initial_schema_build)

            # --- Run limits: token budget, wall clock, stall ---
            stop_reason = self._run_limit_reason(
                usage_tracker, run_started, stalled_rounds,
            )
            if stop_reason is not None:
                return await self._stop_for_limit(
                    stop_reason, query, steps, iteration - 1,
                    usage_tracker, messages,
                )
            # Any round that is not entirely refused calls ends the streak;
            # the tool-call path below re-raises it from prior_stalled.
            prior_stalled, stalled_rounds = stalled_rounds, 0

            # Signal thinking start before LLM call.
            if on_iteration is not None:
                on_iteration(
                    iteration,
                    Action(type="thinking", reasoning=""),
                    None,
                    None,
                    None,
                )

            # --- Background task notifications (non-blocking drain) ---
            # Completed background tools surface as <task_notification>
            # user messages so the model consumes them naturally.
            if background:
                messages.extend(
                    self._drain_background_notifications(
                        background,
                        on_iteration=on_iteration,
                        iteration=iteration,
                    ),
                )

            with profiler.phase("compact"):
                messages = micro_compact(messages)
                if self._context_guard is not None:
                    messages = await self._context_guard.check_and_compact(
                        messages,
                        hint="react_iteration",
                    )

            # Tool-decision iterations use streaming so that reasoning /
            # thinking tokens can be pushed to the frontend in real-time.
            # The final answer is still streamed separately via
            # stream_answer() using the primary model.
            with profiler.phase("llm_total"):
                try:
                    result = await self._stream_tool_decision(
                        messages,
                        tools_payload=tools_payload,
                        tool_choice=tool_choice,
                        on_thinking_delta=on_thinking_delta,
                        profiler=profiler,
                    )
                except Exception as exc:
                    if is_context_overflow(exc) and not context_overflow_recovered:
                        context_overflow_recovered = True
                        logger.warning(
                            "Context overflow detected in native mode "
                            "(iteration %d), forcing compact to 50%%",
                            iteration,
                        )
                        messages = await self._force_compact(
                            messages,
                            target_ratio=0.5,
                            hint="react_iteration",
                        )
                        result = await self._stream_tool_decision(
                            messages,
                            tools_payload=tools_payload,
                            tool_choice=tool_choice,
                            on_thinking_delta=on_thinking_delta,
                            profiler=profiler,
                        )
                    else:
                        raise
            await usage_tracker.record(result.usage)
            # Feed any Anthropic-style cache counters into the turn
            # profiler.  Returns zeros for non-caching providers so the
            # call is a no-op in that case (model-agnostic).
            profiler.add_cache_hit(
                cache_read=result.usage.get("cache_read_input_tokens", 0),
                cache_creation=result.usage.get("cache_creation_input_tokens", 0),
                model_id=self._llm.model_id,
            )

            assistant_msg = result.message

            # Append the full assistant message (may contain tool_calls).
            messages.append(assistant_msg)

            # -- Tool call path --
            # In native mode, tool_result blocks MUST immediately follow the
            # assistant's tool_use blocks.  Drain the interrupt queue only
            # AFTER tool results are appended to preserve this ordering.
            if assistant_msg.tool_calls:
                # --- Finish signal (FINAL-first) ---
                # The model announces completion via the ``finish`` tool
                # instead of writing the answer inline.  A pure finish turn
                # routes the pre-answer gates (background wait, completion
                # checklist) through the finish tool_result, then hands off
                # to stream_answer(), which continues this native history as
                # a genuinely token-streamed answer turn.
                finish_calls: list[ToolCallRequest] = (
                    [
                        tc
                        for tc in assistant_msg.tool_calls
                        if tc.name == _FINISH_TOOL_NAME
                    ]
                    if self._finish_tool_active
                    else []
                )
                exec_calls = [
                    tc
                    for tc in assistant_msg.tool_calls
                    if tc.name != _FINISH_TOOL_NAME or not self._finish_tool_active
                ]
                if finish_calls and not exec_calls:
                    # Pending background tasks: wait (bounded), inject their
                    # results, and let the model reconsider before finishing.
                    if background and iteration < self._max_iterations:
                        messages.extend(
                            self._finish_tool_results(
                                finish_calls, _FINISH_BG_PROMPT,
                            ),
                        )
                        logger.info(
                            "Finish signal deferred — %d background task(s) "
                            "pending",
                            len(background),
                        )
                        await asyncio.wait(
                            {info["task"] for info in background.values()},
                            timeout=_BG_WAIT_TIMEOUT,
                            return_when=asyncio.ALL_COMPLETED,
                        )
                        notes = self._drain_background_notifications(
                            background,
                            on_iteration=on_iteration,
                            iteration=iteration,
                        )
                        if background:
                            notes.extend(
                                await self._cancel_background(
                                    background, notify=True,
                                ),
                            )
                        messages.extend(notes)
                        profiler.emit(self._profiler_conversation_id())
                        continue

                    # Completion checklist: same trigger conditions as the
                    # inline-answer path, delivered as the finish result.
                    open_plan = (
                        self._plan_state
                        if self._plan_state is not None
                        and self._plan_state.has_open_items
                        else None
                    )
                    if (
                        self._completion_check
                        and not completion_check_done
                        and iteration < self._max_iterations - 1
                        and (
                            open_plan is not None
                            or tool_call_count >= _COMPLETION_CHECK_MIN_TOOLS
                        )
                    ):
                        completion_check_done = True
                        verification_pending = True
                        check_prompt = _FINISH_CHECK_PROMPT
                        if open_plan is not None:
                            check_prompt += "\n" + make_open_plan_note(open_plan)
                        messages.extend(
                            self._finish_tool_results(finish_calls, check_prompt),
                        )
                        logger.info(
                            "Injected completion checklist via finish signal "
                            "at iteration %d (tool_call_count=%d)",
                            iteration,
                            tool_call_count,
                        )
                        profiler.emit(self._profiler_conversation_id())
                        continue

                    # Hand off.  Pair the tool_use blocks FIRST (native
                    # ordering), then drain injections — a mid-run user
                    # message must be addressed before finishing.
                    messages.extend(
                        self._finish_tool_results(finish_calls, _FINISH_ACK_PROMPT),
                    )
                    injected_msgs = (
                        (await interrupt_queue.drain())
                        if interrupt_queue is not None
                        else []
                    )
                    self._emit_and_append_injections(
                        injected_msgs,
                        messages,
                        iteration,
                        on_iteration,
                    )
                    if injected_msgs and iteration < self._max_iterations:
                        profiler.emit(self._profiler_conversation_id())
                        continue
                    # Close this iteration's thinking card and open the
                    # answer block — without this the finish turn's card
                    # spins as "processing" while the answer streams.
                    if on_iteration is not None:
                        on_iteration(
                            iteration,
                            Action(
                                type="final_answer",
                                reasoning=assistant_msg.reasoning_content or "",
                                answer="",
                            ),
                            None,
                            None,
                            None,
                        )
                    self._finish_stream_tools = tools_payload
                    logger.info(
                        "Finish signal accepted at iteration %d — handing "
                        "off to stream_answer",
                        iteration,
                    )
                    profiler.emit(self._profiler_conversation_id())
                    return AgentResult(
                        answer="",
                        steps=steps,
                        iterations=iteration,
                        usage=usage_tracker.get_summary(),
                        messages=messages,
                        reasoning_content=assistant_msg.reasoning_content,
                        finish_signaled=True,
                    )

                # NOTE: verification_pending deliberately survives tool calls.
                # The verification turn often re-runs tools to double-check
                # facts; the next text-only turn is still the verification
                # summary, not the user-facing answer (prod bug 2026-08-04).
                # --- Cycle detection (before execution) ---
                # Count the whole batch up front so a refusal can stop the
                # call from running, rather than commenting on work already
                # done.  Warnings are collected and appended after the
                # tool_use/tool_result pairing is complete.
                cycle_warnings: list[str] = []
                blocked_call_ids: set[str] = set()
                for tc in exec_calls:
                    cycle_message, cycle_blocked = self._check_cycle(
                        tc.name,
                        dict(tc.arguments),
                        cycle_tracker,
                    )
                    if cycle_blocked:
                        blocked_call_ids.add(tc.id)
                    elif cycle_message is not None:
                        cycle_warnings.append(cycle_message)
                if exec_calls and len(blocked_call_ids) == len(exec_calls):
                    stalled_rounds = prior_stalled + 1

                _tool_start = time.perf_counter()
                tool_results = await self._execute_native_tool_calls(
                    exec_calls,
                    iteration,
                    steps,
                    on_iteration,
                    reasoning=assistant_msg.reasoning_content or "",
                    background=background,
                    blocked_call_ids=blocked_call_ids,
                )
                profiler.add("tool_exec", time.perf_counter() - _tool_start)
                # Mixed batch: the finish signal rode along with real tool
                # calls.  Every tool_use still needs a result — defer the
                # signal instead of honouring it.
                if finish_calls:
                    tool_results.extend(
                        self._finish_tool_results(finish_calls, _FINISH_DEFER_PROMPT),
                    )

                # Tool result messages carry only tool_call_id — recover the
                # tool name for the budget-rescue exemption below.
                tool_name_by_call_id = {
                    tc.id: tc.name for tc in exec_calls
                }

                # --- Tool result aggregate budget (I.8) ---
                for tr_msg in tool_results:
                    raw_content = tr_msg.content
                    # Tool results are always strings; skip vision arrays.
                    if not isinstance(raw_content, str):
                        continue
                    content_str: str = raw_content or ""
                    estimated_tokens = CompactUtils.estimate_tokens(content_str)
                    if tool_result_tokens + estimated_tokens > _TOOL_RESULT_BUDGET:
                        remaining_tokens = max(
                            _TOOL_RESULT_MIN_TOKENS,
                            _TOOL_RESULT_BUDGET - tool_result_tokens,
                        )
                        # Persist the full result before cutting it so the
                        # data stays recoverable (skip when it already
                        # carries a workspace pointer from maybe_offload,
                        # and for workspace reads — re-saving those spawns
                        # an endless chain of pointer files).
                        saved_note = ""
                        tr_tool_name = tool_name_by_call_id.get(
                            tr_msg.tool_call_id or "", "tool",
                        )
                        if (
                            self._workspace is not None
                            and "workspace://" not in content_str
                            and tr_tool_name not in NO_OFFLOAD_TOOLS
                        ):
                            uri = self._workspace.save_tool_output(
                                tr_tool_name,
                                content_str,
                            )
                            saved_note = (
                                f" The COMPLETE output is already saved to "
                                f"{uri} — do NOT re-run the call or re-fetch "
                                "the data; call read_workspace_file on "
                                f"{uri} instead."
                            )
                        # Banner leads: a trailing note gets skimmed past
                        # (see text-mode loop for the failure this fixes).
                        truncated = (
                            f"[Truncated: tool result exceeded aggregate "
                            f"budget ({tool_result_tokens}/"
                            f"{_TOOL_RESULT_BUDGET} tokens used).{saved_note}]"
                            + "\n\n"
                            + CompactUtils.truncate_head_tail(
                                content_str, remaining_tokens,
                            )
                        )
                        tr_msg.content = truncated
                        estimated_tokens = CompactUtils.estimate_tokens(truncated)
                        logger.warning(
                            "Tool result budget exceeded: %d/%d tokens after truncation",
                            tool_result_tokens + estimated_tokens,
                            _TOOL_RESULT_BUDGET,
                        )
                    tool_result_tokens += estimated_tokens

                messages.extend(tool_results)
                tool_call_count += 1

                # Refusals already reached the model as tool results; only
                # warnings (whose calls did run) need their own message.
                for warning in cycle_warnings:
                    messages.append(ChatMessage(role="user", content=warning))

                # --- Plan reminders (stale / repetition / no-plan) ---
                # The tracker owns the counters; see PlanReminderTracker
                # for when each reminder fires.
                if plan_tracker is not None:
                    plan_reminder = plan_tracker.observe_round(
                        [tc.name for tc in exec_calls],
                    )
                    if plan_reminder is not None:
                        messages.append(
                            ChatMessage(
                                role="user",
                                content=plan_reminder.message,
                            ),
                        )
                        logger.info(
                            "Injected %s plan reminder at iteration %d",
                            plan_reminder.kind,
                            iteration,
                        )

                # --- Dynamic tool reload (request_tools) ---
                # If request_tools was among the tool calls and succeeded,
                # rebuild the tools payload so the LLM can see the newly
                # loaded tools on the next iteration.
                if any(tc.name == "request_tools" for tc in assistant_msg.tool_calls):
                    with profiler.phase("tool_schema_build"):
                        tools_payload = self._build_tools_payload(tools=effective_tools)
                        tool_choice = "auto" if tools_payload else None
                    logger.info(
                        "Rebuilt tools payload after request_tools (now %d tools)",
                        len(effective_tools) if effective_tools else 0,
                    )

                # Now safe to drain -- tool_use/tool_result pairing is intact.
                injected_msgs = (
                    (await interrupt_queue.drain()) if interrupt_queue is not None else []
                )
                self._emit_and_append_injections(
                    injected_msgs,
                    messages,
                    iteration,
                    on_iteration,
                )

                # --- Mid-loop self-reflection ---
                if (
                    tool_call_count % _SELF_REFLECTION_INTERVAL == 0
                    and iteration < self._max_iterations
                ):
                    reflection_template = (
                        _SELF_REFLECTION_PROMPT_FINISH
                        if self._finish_tool_active
                        else _SELF_REFLECTION_PROMPT
                    )
                    reflection = reflection_template.format(
                        iteration=tool_call_count,
                        goal=query if isinstance(query, str) else "(see original query)",
                    )
                    messages.append(ChatMessage(role="user", content=reflection))
                    logger.info(
                        "Injected self-reflection at tool-call #%d (iteration %d)",
                        tool_call_count,
                        iteration,
                    )
                profiler.emit(self._profiler_conversation_id())
                continue

            # -- Final answer path (no tool calls) --
            # Drain before returning so injections are never lost.
            injected_msgs = (await interrupt_queue.drain()) if interrupt_queue is not None else []
            self._emit_and_append_injections(
                injected_msgs,
                messages,
                iteration,
                on_iteration,
            )
            if injected_msgs and iteration < self._max_iterations:
                profiler.emit(self._profiler_conversation_id())
                continue

            # --- Completion checklist (I.12 lightweighted) ---
            # When the agent used tools and hasn't been verified yet,
            # inject a one-time verification prompt and let the LLM
            # re-evaluate before accepting the final answer.
            # Long answers (> ~200 tokens) are almost always substantive
            # enough to skip this extra round-trip.
            raw_answer = assistant_msg.content
            native_answer_text = raw_answer if isinstance(raw_answer, str) else ""
            # Strip any tool-call pseudo-protocol the model emitted as plain
            # text (e.g. <tool_call>/<tool_response> for an unregistered tool).
            # This is the result.answer fallback used when stream_answer fails
            # and what gets persisted to memory — it must never carry raw
            # protocol noise.
            native_answer_text = strip_tool_protocol(native_answer_text)

            # --- Truncated tool call ---
            # The output limit landed inside a tool call's arguments, so the
            # call was dropped before it could run.  Whatever text arrived is
            # only the preamble the model wrote before it started the call —
            # accepting it as the answer would report work that never
            # happened.  Tell the model and let it retry with a smaller call.
            if (
                result.truncated_tool_call
                and continuation_count < _MAX_CONTINUATIONS
                and iteration < self._max_iterations
            ):
                continuation_count += 1
                messages.append(
                    ChatMessage(role="user", content=_TOOL_CALL_TRUNCATED_PROMPT),
                )
                logger.warning(
                    "Tool call truncated by the output limit, "
                    "requesting a smaller retry %d/%d (iteration %d)",
                    continuation_count,
                    _MAX_CONTINUATIONS,
                    iteration,
                )
                profiler.emit(self._profiler_conversation_id())
                continue

            # --- Output-truncation continuation ---
            # The answer was cut off by the provider's output token limit.
            # Keep the truncated segment, ask the model to resume mid-thought,
            # and stitch the segments when the answer finally completes.
            if (
                result.finish_reason == "length"
                and native_answer_text
                and continuation_count < _MAX_CONTINUATIONS
                and iteration < self._max_iterations
            ):
                continuation_count += 1
                answer_parts.append(native_answer_text)
                messages.append(
                    ChatMessage(role="user", content=_CONTINUATION_PROMPT),
                )
                logger.warning(
                    "Assistant output truncated (finish_reason=length), "
                    "requesting continuation %d/%d",
                    continuation_count,
                    _MAX_CONTINUATIONS,
                )
                profiler.emit(self._profiler_conversation_id())
                continue
            if answer_parts:
                native_answer_text = "".join(answer_parts) + native_answer_text
                # Segments are consumed — a later final answer (e.g. after
                # the completion checklist) must not get them re-prepended.
                answer_parts = []

            # --- Pending background tasks gate ---
            # The model wants to finalize while background tools are still
            # running.  Wait for them (bounded), inject their results, and
            # loop once more so the answer can incorporate them.
            if background and iteration < self._max_iterations:
                logger.info(
                    "Final answer deferred — %d background task(s) pending",
                    len(background),
                )
                await asyncio.wait(
                    {info["task"] for info in background.values()},
                    timeout=_BG_WAIT_TIMEOUT,
                    return_when=asyncio.ALL_COMPLETED,
                )
                notes = self._drain_background_notifications(
                    background,
                    on_iteration=on_iteration,
                    iteration=iteration,
                )
                if background:
                    # Still pending after the wait window — cancel with an
                    # explicit timeout notification.
                    notes.extend(
                        await self._cancel_background(background, notify=True),
                    )
                messages.extend(notes)
                profiler.emit(self._profiler_conversation_id())
                continue

            # An open plan is a strong "not actually done" signal: it
            # forces the check regardless of the answer-length skip (and
            # of the min-tools floor — a plan implies tool use).
            open_plan = (
                self._plan_state
                if self._plan_state is not None and self._plan_state.has_open_items
                else None
            )
            if (
                self._completion_check
                and not completion_check_done
                and iteration < self._max_iterations - 1
                and (
                    open_plan is not None
                    or (
                        tool_call_count >= _COMPLETION_CHECK_MIN_TOOLS
                        and len(native_answer_text) <= _COMPLETION_CHECK_SKIP_CHARS
                    )
                )
            ):
                completion_check_done = True
                verification_pending = True
                check_prompt = _COMPLETION_CHECK_PROMPT
                if open_plan is not None:
                    check_prompt += "\n" + make_open_plan_note(open_plan)
                messages.append(
                    ChatMessage(role="user", content=check_prompt),
                )
                logger.info(
                    "Injected completion checklist at iteration %d "
                    "(tool_call_count=%d, answer_len=%d, open_plan=%s)",
                    iteration,
                    tool_call_count,
                    len(native_answer_text),
                    open_plan is not None,
                )
                profiler.emit(self._profiler_conversation_id())
                continue

            # The turn right after the checklist is the verification itself —
            # meta-commentary about the answer, not the answer.  Consume it
            # internally and spend one more turn on the real user-facing
            # answer (stream_answer streams result.answer verbatim).
            if verification_pending:
                verification_pending = False
                if iteration < self._max_iterations:
                    messages.append(
                        ChatMessage(
                            role="user",
                            content=(
                                _POST_CHECK_FINISH_PROMPT
                                if self._finish_tool_active
                                else _POST_CHECK_ANSWER_PROMPT
                            ),
                        ),
                    )
                    logger.info(
                        "Consumed verification turn at iteration %d, "
                        "requesting the user-facing answer",
                        iteration,
                    )
                    profiler.emit(self._profiler_conversation_id())
                    continue
                logger.warning(
                    "No iteration left for the post-check answer — "
                    "falling back to the verification turn's text",
                )

            if (
                self._completion_check
                and not completion_check_done
                and len(native_answer_text) > _COMPLETION_CHECK_SKIP_CHARS
            ):
                completion_check_done = True
                logger.info(
                    "Skipped completion check — answer length %d exceeds threshold %d",
                    len(native_answer_text),
                    _COMPLETION_CHECK_SKIP_CHARS,
                )

            answer = native_answer_text
            action = Action(
                type="final_answer",
                reasoning=assistant_msg.reasoning_content or "",
                answer=answer,
            )
            steps.append(StepResult(action=action))
            if on_iteration is not None:
                on_iteration(iteration, action, None, None, None)
            await self._save_to_memory(query, answer)
            profiler.emit(self._profiler_conversation_id())
            return AgentResult(
                answer=answer,
                steps=steps,
                iterations=iteration,
                usage=usage_tracker.get_summary(),
                messages=messages,
                reasoning_content=assistant_msg.reasoning_content,
            )

        # Max iterations exceeded.
        logger.warning(
            "Native ReAct loop exhausted after %d iterations",
            self._max_iterations,
        )
        answer = (
            f"I was unable to complete the task within {self._max_iterations} "
            "iterations.  Here is what I gathered so far:\n" + self._summarise_steps(steps)
        )
        await self._save_to_memory(query, answer)
        return AgentResult(
            answer=answer,
            steps=steps,
            iterations=self._max_iterations,
            usage=usage_tracker.get_summary(),
            messages=messages,
        )

    @staticmethod
    def _finish_tool_results(
        finish_calls: list[ToolCallRequest],
        text: str,
    ) -> list[ChatMessage]:
        """Build ``role="tool"`` replies pairing each finish tool_use block.

        The API requires one tool_result per tool_use; the reply text
        doubles as the loop's instruction back to the model (acknowledge,
        defer, or run the completion checklist).
        """
        return [
            ChatMessage(role="tool", content=text, tool_call_id=tc.id)
            for tc in finish_calls
        ]

    async def _stream_tool_decision(
        self,
        messages: list[ChatMessage],
        *,
        tools_payload: list[dict[str, Any]] | None,
        tool_choice: str | None,
        on_thinking_delta: Callable[[str], None] | None,
        profiler: TurnProfiler,
    ) -> LLMResult:
        """Stream a tool-decision LLM call, accumulating into ``LLMResult``.

        Reasoning and content tokens are pushed to the frontend in real-time
        via ``on_thinking_delta``.  The accumulated result has the same shape
        as a non-streaming ``chat()`` response so downstream code is unaffected.
        """
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        final_tool_calls: list[ToolCallRequest] | None = None
        final_usage: dict[str, int] = {}
        first_token_recorded = False
        thinking_signature: str | None = None
        final_finish_reason: str | None = None
        truncated_tool_call = False
        # Opaque GPT-5.x reasoning items, kept in arrival order.  Replaying
        # them on the next tool round is what stops the model re-deriving
        # its chain of thought from scratch each time.
        reasoning_items: list[dict[str, Any]] = []

        stream = self._tool_llm.stream_chat(
            messages,
            tools=tools_payload,
            tool_choice=tool_choice,
        )
        async for chunk in stream:
            # Record first-token latency on the first meaningful delta.
            if not first_token_recorded and (chunk.delta_content or chunk.delta_reasoning):
                first_token_recorded = True
                profiler.add(
                    "llm_first_token",
                    profiler.phases.get("llm_total", 0.0),
                )

            if chunk.delta_reasoning:
                reasoning_parts.append(chunk.delta_reasoning)
                if on_thinking_delta:
                    on_thinking_delta(chunk.delta_reasoning)
            if chunk.delta_content:
                content_parts.append(chunk.delta_content)
                if on_thinking_delta:
                    on_thinking_delta(chunk.delta_content)
            if chunk.signature:
                thinking_signature = chunk.signature
            if chunk.reasoning_item:
                reasoning_items.append(chunk.reasoning_item)
            if chunk.tool_calls:
                final_tool_calls = chunk.tool_calls
            if chunk.usage:
                final_usage = chunk.usage
            if chunk.finish_reason:
                final_finish_reason = chunk.finish_reason
            if chunk.truncated_tool_call:
                truncated_tool_call = True

        return LLMResult(
            message=ChatMessage(
                role="assistant",
                content="".join(content_parts) if content_parts else None,
                tool_calls=final_tool_calls,
                reasoning_content=("".join(reasoning_parts) if reasoning_parts else None),
                signature=thinking_signature,
                reasoning_items=reasoning_items or None,
            ),
            usage=final_usage,
            finish_reason=final_finish_reason,
            truncated_tool_call=truncated_tool_call,
        )

    async def _execute_native_tool_calls(
        self,
        tool_calls: list[ToolCallRequest],
        iteration: int,
        steps: list[StepResult],
        on_iteration: IterationCallback | None,
        reasoning: str = "",
        background: dict[str, dict[str, Any]] | None = None,
        blocked_call_ids: set[str] | None = None,
    ) -> list[ChatMessage]:
        """Execute the native tool calls of one step.

        Read-only calls run side by side, every other call on its own, in
        the model's order; a read-only call that raised is retried; with
        the ``cancel`` failure policy the first failed call stops the step
        (see :mod:`fim_one.core.agent.tool_pipeline`). Each call reports
        its start and its end through *on_iteration* when it happens, so
        calls running side by side finish independently.

        Args:
            tool_calls: The tool call requests from the assistant message.
            iteration: The current iteration number.
            steps: The running list of step results (mutated in-place).
            on_iteration: Optional callback.
            reasoning: LLM reasoning/thinking content for this turn.
            background: Registry of running background tool tasks.  When
                provided and the model set ``run_in_background`` on a
                whitelisted tool, the call is dispatched as an asyncio task
                and a placeholder result is returned immediately.
            blocked_call_ids: Ids the cycle guard refused.  Each still gets
                a ``role="tool"`` reply — the API requires one per
                ``tool_use`` block — carrying the refusal instead of a
                result, and its tool is never invoked.

        Returns:
            A list of ``ChatMessage`` objects with role ``"tool"`` to append
            to the conversation.
        """
        blocked = blocked_call_ids or set()
        policy = self._tool_error_policy

        # The id each call's events carry: the model's, made unique when the
        # model gave two calls of the step the same one (the second gets
        # ``<id>#2``). The tool message still answers the model's id.
        event_ids: list[str] = []
        seen_ids: dict[str, int] = {}
        for tc in tool_calls:
            count = seen_ids.get(tc.id, 0) + 1
            seen_ids[tc.id] = count
            event_ids.append(tc.id if count == 1 else f"{tc.id}#{count}")

        async def _run_single(
            tc: ToolCallRequest, stats: CallStats, call_id: str
        ) -> tuple[StepResult, ChatMessage]:
            from fim_one.core.tool.base import ToolResult

            tool_args = dict(tc.arguments)
            # The background flag is loop infrastructure, not a tool arg —
            # strip it before hooks and execution see the arguments.
            run_bg = bool(tool_args.pop(_BG_PARAM, False))
            action = Action(
                type="tool_call",
                reasoning="",
                tool_name=tc.name,
                tool_args=tool_args,
                tool_call_id=call_id,
            )

            # --- Cycle guard refusal ---
            # Short-circuit ahead of the hooks: the point of refusing is
            # that nothing runs, and a PRE hook could have side effects
            # (an approval prompt, an audit row) for a call that will not
            # happen.
            if tc.id in blocked:
                refusal = _CYCLE_BLOCKED_TEMPLATE.format(
                    tool_name=tc.name,
                    count=_CYCLE_BLOCK_THRESHOLD,
                )
                step = StepResult(action=action, error=refusal)
                msg = ChatMessage(
                    role="tool",
                    content=f"Error: {refusal}",
                    tool_call_id=tc.id,
                )
                return step, msg

            # --- PRE_TOOL_USE hooks ---
            if self._hook_registry is not None:
                pre_ctx = HookContext(
                    hook_point=HookPoint.PRE_TOOL_USE,
                    tool_name=tc.name,
                    tool_args=tool_args,
                    agent_id=self._agent_id,
                    user_id=self._user_id,
                    metadata=self._build_hook_metadata(
                        tc.name, tool_call_id=tc.id, tool_args=tool_args
                    ),
                )
                pre_result = await self._hook_registry.run_pre_tool(pre_ctx)
                if not pre_result.allow:
                    error_msg = pre_result.error or "Tool call blocked by hook"
                    logger.info("Hook blocked tool '%s': %s", tc.name, error_msg)
                    # A refused approval stops the step under ``cancel``.
                    step = StepResult(action=action, error=error_msg, stops_step=True)
                    msg = ChatMessage(
                        role="tool",
                        content=f"Error: {error_msg}",
                        tool_call_id=tc.id,
                    )
                    return step, msg
                if pre_result.modified_args is not None:
                    tool_args = pre_result.modified_args

            tool = self._tools.get(tc.name)
            if tool is None:
                error_msg = (
                    f"Unknown tool '{tc.name}'. "
                    f"Available tools: {[t.name for t in self._tools.list_tools()]}"
                )
                step = StepResult(action=action, error=error_msg)
                msg = ChatMessage(
                    role="tool",
                    content=f"Error: {error_msg}",
                    tool_call_id=tc.id,
                )
                return step, msg

            # --- Background dispatch ---
            if (
                run_bg
                and _BACKGROUND_TOOLS_ENABLED
                and background is not None
                and getattr(tool, "supports_background", False)
            ):
                bg_id = f"bg_{uuid.uuid4().hex[:8]}"
                bg_task = asyncio.create_task(
                    self._run_tool_in_background(tool, tc.name, dict(tool_args), tc.id),
                )
                background[bg_id] = {"task": bg_task, "tool": tc.name}
                placeholder = (
                    f"[Background task {bg_id} started for tool '{tc.name}'.] "
                    "The result will arrive as a <task_notification> message "
                    "when it completes. Continue with other work; do not "
                    "re-issue this call while the task is pending."
                )
                logger.info(
                    "Dispatched tool '%s' to background as %s", tc.name, bg_id,
                )
                step = StepResult(action=action, observation=placeholder)
                msg = ChatMessage(
                    role="tool",
                    content=placeholder,
                    tool_call_id=tc.id,
                )
                return step, msg

            reporter: ProgressThrottle | None = None
            if on_iteration is not None:
                _cb = on_iteration

                def _progress(message: str | None, fraction: float | None) -> None:
                    _cb(
                        iteration,
                        Action(
                            type="tool_progress",
                            reasoning="",
                            tool_name=tc.name,
                            tool_call_id=call_id,
                            progress={"message": message, "fraction": fraction},
                        ),
                        None,
                        None,
                        None,
                    )

                reporter = ProgressThrottle(_progress)
            progress_token = set_progress_reporter(reporter)
            call_args = tool_args
            try:
                raw_result: str | ToolResult = await run_with_retries(
                    lambda: self._run_tool_guarded(tool, tc.name, call_args),
                    retries=retries_for(tool),
                    stats=stats,
                    tool_name=tc.name,
                    time_limit=self._tool_time_limit(tool),
                )
                if reporter is not None:
                    reporter.close()

                # Determine observation for POST hooks.
                if isinstance(raw_result, ToolResult):
                    observation = raw_result.content
                else:
                    observation = raw_result
                result_chars = len(observation) if isinstance(observation, str) else None

                # --- POST_TOOL_USE hooks ---
                if self._hook_registry is not None:
                    post_ctx = HookContext(
                        hook_point=HookPoint.POST_TOOL_USE,
                        tool_name=tc.name,
                        tool_args=tool_args,
                        tool_result=observation,
                        agent_id=self._agent_id,
                        user_id=self._user_id,
                        metadata=self._build_hook_metadata(
                            tc.name, tool_call_id=tc.id, tool_args=tool_args
                        ),
                    )
                    post_result = await self._hook_registry.run_post_tool(post_ctx)
                    if post_result.modified_result is not None:
                        observation = post_result.modified_result
                        if isinstance(raw_result, ToolResult):
                            raw_result = ToolResult(
                                content=observation,
                                content_type=raw_result.content_type,
                                artifacts=raw_result.artifacts,
                            )
                        else:
                            raw_result = observation

                if isinstance(raw_result, ToolResult):
                    step = StepResult(
                        action=action,
                        observation=raw_result.content,
                        content_type=raw_result.content_type,
                        artifacts=[
                            {
                                "name": a.name,
                                "path": a.path,
                                "mime_type": a.mime_type,
                                "size": a.size,
                                "sha256": a.sha256,
                            }
                            for a in raw_result.artifacts
                        ]
                        if raw_result.artifacts
                        else None,
                        result_chars=result_chars,
                    )
                    # For rich content types, give the LLM a short summary
                    # instead of the full content (which the frontend renders
                    # via iframe / markdown).  This prevents the LLM from
                    # echoing large HTML blobs in its final answer.
                    llm_content = raw_result.content or (
                        f"Tool '{tc.name}' completed successfully "
                        f"with no output. Do not retry with same arguments."
                    )
                    if raw_result.content_type in ("html", "markdown") and raw_result.artifacts:
                        names = ", ".join(a.name for a in raw_result.artifacts)
                        llm_content = (
                            f"[Artifact generated: {names}] "
                            "The content is rendered as a preview in the UI, "
                            "available for download, and saved to the workspace "
                            "under the same filename. "
                            "Do NOT paste the raw source in your answer, and do "
                            "NOT re-save or rewrite this content with other tools "
                            "— that would produce a duplicate deliverable."
                        )
                    # Offload large ToolResult content to workspace.
                    if self._workspace is not None:
                        llm_content = self._workspace.maybe_offload(
                            tc.name,
                            llm_content,
                        )
                    msg = ChatMessage(
                        role="tool",
                        content=llm_content,
                        tool_call_id=tc.id,
                    )
                    return step, msg
                # Offload large plain-string results to workspace.
                llm_result = raw_result or (
                    f"Tool '{tc.name}' completed successfully "
                    f"with no output. Do not retry with same arguments."
                )
                if self._workspace is not None:
                    llm_result = self._workspace.maybe_offload(
                        tc.name,
                        llm_result,
                    )
                step = StepResult(
                    action=action, observation=raw_result, result_chars=result_chars
                )
                msg = ChatMessage(
                    role="tool",
                    content=llm_result,
                    tool_call_id=tc.id,
                )
                return step, msg
            except TimeoutError:
                error_msg = self._timeout_message(tool, tc.name)
                step = StepResult(action=action, error=error_msg, stops_step=True)
                msg = ChatMessage(
                    role="tool",
                    content=f"Error: {error_msg}",
                    tool_call_id=tc.id,
                )
                return step, msg
            except Exception as exc:
                error_msg = f"{type(exc).__name__}: {exc}"
                logger.exception("Tool '%s' raised an exception", tc.name)
                step = StepResult(action=action, error=error_msg, stops_step=True)
                msg = ChatMessage(
                    role="tool",
                    content=f"Error: {error_msg}",
                    tool_call_id=tc.id,
                )
                return step, msg
            finally:
                if reporter is not None:
                    reporter.close()
                reset_progress_reporter(progress_token)

        def _emit_start(index: int) -> None:
            if on_iteration is None:
                return
            tc = tool_calls[index]
            on_iteration(
                iteration,
                Action(
                    type="tool_call",
                    reasoning=reasoning if index == 0 else "",
                    tool_name=tc.name,
                    tool_args=tc.arguments,
                    tool_call_id=event_ids[index],
                ),
                None,
                None,
                None,
            )

        results: list[tuple[StepResult, ChatMessage] | None] = [None] * len(tool_calls)
        failed_tool: str | None = None

        async def _tracked(index: int) -> tuple[StepResult, ChatMessage]:
            nonlocal failed_tool
            stats = CallStats()
            stats.start()
            step, msg = await _run_single(tool_calls[index], stats, event_ids[index])
            stats.finish()
            step.elapsed = stats.elapsed
            step.retries = stats.retries
            step.timed_out = step.timed_out or stats.timed_out
            # Said here, before this call gives up its slot, so a call
            # waiting for the slot does not start after the step stopped.
            if policy == ERROR_POLICY_CANCEL and failed_tool is None and step.stops_step:
                failed_tool = tool_calls[index].name
            return step, msg


        def _stopped(index: int, started: bool) -> tuple[StepResult, ChatMessage]:
            tc = tool_calls[index]
            args = dict(tc.arguments)
            args.pop(_BG_PARAM, None)
            notice = ToolCallStoppedNotice(
                tool_name=tc.name, failed_tool=failed_tool or "", started=started
            ).render()
            step = StepResult(
                action=Action(
                    type="tool_call",
                    reasoning="",
                    tool_name=tc.name,
                    tool_args=args,
                    tool_call_id=event_ids[index],
                ),
                error=notice,
                cancelled=True,
            )
            msg = ChatMessage(role="tool", content=f"Error: {notice}", tool_call_id=tc.id)
            return step, msg

        def _settle(index: int, outcome: tuple[StepResult, ChatMessage]) -> None:
            results[index] = outcome
            step = outcome[0]
            if on_iteration is not None:
                on_iteration(iteration, step.action, step.observation, step.error, step)

        parallel = [
            tc.id in blocked or is_read_only(self._tools.get(tc.name)) for tc in tool_calls
        ]
        started: set[int] = set()
        gate = asyncio.Semaphore(read_only_concurrency())

        async def _gated(index: int) -> tuple[StepResult, ChatMessage]:
            # A call waiting for a slot has not started: its start event
            # goes out when it gets one.
            async with gate:
                _emit_start(index)
                if failed_tool is not None:
                    return _stopped(index, started=False)
                started.add(index)
                return await _tracked(index)

        for batch in plan_batches(parallel):
            if failed_tool is not None:
                for index in batch:
                    _emit_start(index)
                    _settle(index, _stopped(index, started=False))
                continue
            if len(batch) == 1:
                started.add(batch[0])
                _emit_start(batch[0])
                _settle(batch[0], await _tracked(batch[0]))
                continue
            tasks = {asyncio.create_task(_gated(index)): index for index in batch}
            pending: set[asyncio.Task[tuple[StepResult, ChatMessage]]] = set(tasks)
            try:
                while pending:
                    done, pending = await asyncio.wait(
                        pending, return_when=asyncio.FIRST_COMPLETED
                    )
                    for task in sorted(done, key=lambda t: tasks[t]):
                        _settle(tasks[task], task.result())
                    if failed_tool is not None and pending:
                        for task in pending:
                            task.cancel()
                        await asyncio.gather(*pending, return_exceptions=True)
                        for task in sorted(pending, key=lambda t: tasks[t]):
                            index = tasks[task]
                            if task.cancelled() or task.exception() is not None:
                                ran = index in started
                                if not ran:
                                    _emit_start(index)
                                _settle(index, _stopped(index, started=ran))
                            else:
                                _settle(index, task.result())
                        pending = set()
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()

        if background:
            # One pass of the event loop: a background task that finishes
            # at once (a call that failed on entry) is then done, and its
            # notification is drained before the next model call.
            await asyncio.sleep(0)

        tool_messages: list[ChatMessage] = []
        for outcome in results:
            assert outcome is not None
            step_result, tool_msg = outcome
            steps.append(step_result)
            tool_messages.append(tool_msg)

        return tool_messages

    # ------------------------------------------------------------------
    # Background tool execution
    # ------------------------------------------------------------------

    async def _run_tool_in_background(
        self,
        tool: Any,
        tool_name: str,
        tool_args: dict[str, Any],
        tool_call_id: str | None,
    ) -> str:
        """Run a tool as a background task, returning its text result.

        Mirrors the foreground path's POST-hook and workspace-offload
        handling; errors become an ``Error: ...`` string (data, not an
        exception) so the notification is always deliverable.  PRE hooks
        already ran before dispatch.
        """
        from fim_one.core.tool.base import ToolResult

        try:
            raw: str | ToolResult = await self._run_tool_guarded(
                tool, tool_name, tool_args,
            )
            observation = raw.content if isinstance(raw, ToolResult) else raw

            if self._hook_registry is not None:
                post_ctx = HookContext(
                    hook_point=HookPoint.POST_TOOL_USE,
                    tool_name=tool_name,
                    tool_args=tool_args,
                    tool_result=observation,
                    agent_id=self._agent_id,
                    user_id=self._user_id,
                    metadata=self._build_hook_metadata(
                        tool_name, tool_call_id=tool_call_id, tool_args=tool_args,
                    ),
                )
                post_result = await self._hook_registry.run_post_tool(post_ctx)
                if post_result.modified_result is not None:
                    observation = post_result.modified_result

            observation = observation or (
                f"Tool '{tool_name}' completed successfully with no output."
            )
            if self._workspace is not None:
                observation = self._workspace.maybe_offload(tool_name, observation)
            return observation
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            return f"Error: {self._timeout_message(tool, tool_name)}"
        except Exception as exc:
            logger.exception("Background tool '%s' raised an exception", tool_name)
            return f"Error: {type(exc).__name__}: {exc}"

    @staticmethod
    def _drain_background_notifications(
        background: dict[str, dict[str, Any]],
        on_iteration: IterationCallback | None = None,
        iteration: int = 0,
    ) -> list[ChatMessage]:
        """Collect finished background tasks as notification messages.

        Non-blocking: pending tasks stay in *background*.  Notifications
        are user-role messages (a fresh turn), never reusing the original
        tool_call_id — that id was already answered by the placeholder.

        When *on_iteration* is given, each drained result is also emitted
        as a standard tool start/done event pair under the real tool name
        (``tool_args`` carries ``background: True`` and the task id).
        Without this, the real output would only exist inside the
        ``<task_notification>`` user message — invisible to the SSE stream
        and to the DAG executor's evidence collection, which would then
        hold nothing but the dispatch placeholder.
        """
        notifications: list[ChatMessage] = []
        for bg_id, info in list(background.items()):
            task: asyncio.Task[str] = info["task"]
            if not task.done():
                continue
            try:
                output = task.result()
            except asyncio.CancelledError:
                output = "Error: task was cancelled."
            except Exception as exc:  # pragma: no cover - defensive
                output = f"Error: {type(exc).__name__}: {exc}"
            notifications.append(
                ChatMessage(
                    role="user",
                    content=(
                        "<task_notification>\n"
                        f"<task_id>{bg_id}</task_id>\n"
                        f"<tool>{info['tool']}</tool>\n"
                        "<status>completed</status>\n"
                        f"<result>\n{output}\n</result>\n"
                        "</task_notification>"
                    ),
                ),
            )
            del background[bg_id]
            if on_iteration is not None:
                bg_action = Action(
                    type="tool_call",
                    reasoning="",
                    tool_name=info["tool"],
                    tool_args={"background": True, "task_id": bg_id},
                )
                on_iteration(iteration, bg_action, None, None, None)
                error = output if output.startswith("Error: ") else None
                observation = None if error else output
                on_iteration(iteration, bg_action, observation, error, None)
        return notifications

    @staticmethod
    async def _cancel_background(
        background: dict[str, dict[str, Any]],
        notify: bool = False,
    ) -> list[ChatMessage]:
        """Cancel all remaining background tasks and await their exit.

        Awaiting the cancelled tasks (with exceptions swallowed) ensures
        cancellation has actually taken effect before the caller moves on,
        and retrieves any stored exception so asyncio never logs
        "Task exception was never retrieved" for an undrained failure.

        Args:
            background: The background task registry (cleared in place).
            notify: When ``True``, return timeout notifications for the
                cancelled tasks so the model learns they did not finish.

        Returns:
            Notification messages (empty unless *notify* is set).
        """
        notifications: list[ChatMessage] = []
        for bg_id, info in background.items():
            task: asyncio.Task[str] = info["task"]
            if not task.done():
                task.cancel()
            if notify:
                notifications.append(
                    ChatMessage(
                        role="user",
                        content=(
                            "<task_notification>\n"
                            f"<task_id>{bg_id}</task_id>\n"
                            f"<tool>{info['tool']}</tool>\n"
                            "<status>timeout</status>\n"
                            "<result>\nError: the background task did not "
                            "finish within the wait window and was "
                            "cancelled.\n</result>\n"
                            "</task_notification>"
                        ),
                    ),
                )
        tasks = [info["task"] for info in background.values()]
        background.clear()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        return notifications

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    async def _run_tool_guarded(tool: Any, tool_name: str, tool_args: dict[str, Any]) -> Any:
        """Execute *tool* under a wall-clock backstop.

        Raises :class:`TimeoutError` when the tool overruns its budget, so
        callers can report the overrun distinctly from a tool that raised.

        Args:
            tool: The resolved tool instance.
            tool_name: Name used for logging.
            tool_args: Keyword arguments forwarded to ``tool.run``.

        Returns:
            Whatever ``tool.run`` returned (``str`` or ``ToolResult``).
        """
        timeout = getattr(tool, "timeout_seconds", None)
        if timeout is None:
            timeout = _TOOL_TIMEOUT_SECONDS
        if not timeout or timeout <= 0:
            return await tool.run(**tool_args)
        try:
            # ``asyncio.timeout`` bounds the *current* task rather than
            # wrapping the call in a new one, the way ``wait_for`` does.
            # That extra task costs a scheduling hop, which is enough to
            # push an instantly-finishing background tool past the point
            # where the loop drains its notifications.
            async with asyncio.timeout(timeout):
                with time_limited(timeout):
                    return await tool.run(**tool_args)
        except TimeoutError:
            logger.warning(
                "Tool '%s' timed out after %.0fs", tool_name, timeout,
            )
            raise

    @staticmethod
    def _tool_time_limit(tool: Any) -> float:
        """Seconds the loop gives one call of *tool* (0: no limit)."""
        timeout = getattr(tool, "timeout_seconds", None)
        if timeout is None:
            timeout = _TOOL_TIMEOUT_SECONDS
        return float(timeout or 0)

    @staticmethod
    def _timeout_message(tool: Any, tool_name: str) -> str:
        """Render the observation shown to the model after a tool timeout."""
        timeout = getattr(tool, "timeout_seconds", None)
        if timeout is None:
            timeout = _TOOL_TIMEOUT_SECONDS
        return _TOOL_TIMEOUT_TEMPLATE.format(tool_name=tool_name, timeout=timeout)

    @staticmethod
    def _history_to_replay(history: list[ChatMessage]) -> list[ChatMessage]:
        """Select the history messages worth replaying into a fresh run.

        System messages are dropped because the agent builds its own system
        prompt on every run and a stale one from history would fight it.
        A compaction summary is the exception: it is carried *context*, not
        instructions, so dropping it throws away both the earlier
        conversation and the fast-LLM call that condensed it.
        """
        return [msg for msg in history if msg.role != "system" or is_summary_message(msg)]

    @staticmethod
    def _emit_and_append_injections(
        injected_msgs: list[Any],
        messages: list[ChatMessage],
        iteration: int,
        on_iteration: IterationCallback | None,
    ) -> None:
        """Emit SSE inject events and append one user message per inject.

        Each drained inject becomes its own ``[USER INTERRUPT]`` user message
        (a distinct block) rather than being concatenated into a single blob,
        matching how the UI and DB already treat each inject separately.

        This is shared by both ``_run_json`` and ``_run_native`` to avoid
        duplicating the drain -> emit -> append logic.
        """
        if not injected_msgs:
            return

        # Emit individual SSE inject events for frontend rendering.
        for injected in injected_msgs:
            if on_iteration:
                on_iteration(
                    iteration,
                    Action(
                        type="tool_call",
                        reasoning="",
                        tool_name="__inject__",
                        tool_args={"content": injected.content, "id": injected.id},
                    ),
                    injected.content,
                    None,
                    None,
                )

        # Append each injected message as its OWN user block so the LLM sees
        # them as distinct messages (mirroring how the UI renders and the DB
        # persists each inject separately) rather than one concatenated blob.
        # Each carries a lightweight ``[USER INTERRUPT]`` prefix so the model
        # knows it arrived mid-work; only the final block states the
        # acknowledge-and-adjust instruction, so it is said once rather than
        # repeated N times.
        last_idx = len(injected_msgs) - 1
        for idx, injected in enumerate(injected_msgs):
            # Bound what reaches the context.  The SSE event above still
            # carries the full text, so the UI shows exactly what was
            # typed; only the model's copy is capped, so a long paste
            # cannot crowd out the work already in flight.
            injected_text = str(injected.content or "")
            if len(injected_text) > _MAX_INJECT_CHARS:
                injected_text = (
                    injected_text[:_MAX_INJECT_CHARS] + "... [truncated]"
                )
            content = f"[USER INTERRUPT]: {injected_text}"
            if idx == last_idx:
                if last_idx == 0:
                    content += "\n\nAcknowledge and adjust if needed."
                else:
                    content += (
                        "\n\n(These interrupts arrived while you were working — "
                        "acknowledge ALL of them and adjust your response if needed.)"
                    )
            messages.append(
                ChatMessage(
                    role="user",
                    content=content,
                    pinned=True,
                )
            )

    def _get_localized_time(self) -> tuple[datetime, str, int]:
        """Return ``(datetime_obj, formatted_str, year)`` in the user's tz."""
        import zoneinfo

        utc_now = datetime.now(UTC)
        tz_name = self._user_timezone
        if tz_name:
            try:
                tz = zoneinfo.ZoneInfo(tz_name)
                local_now = utc_now.astimezone(tz)
                formatted = local_now.strftime(f"%Y-%m-%d %H:%M ({tz_name})")
                return local_now, formatted, local_now.year
            except (KeyError, zoneinfo.ZoneInfoNotFoundError):
                pass  # invalid tz name, fall through to UTC
        formatted = utc_now.strftime("%Y-%m-%d %H:%M UTC")
        return utc_now, formatted, utc_now.year

    def _build_system_prompt(
        self,
        tools: ToolRegistry | None = None,
    ) -> str:
        """Build the system prompt, including descriptions of available tools.

        The returned string is the **joined** form of static prefix +
        dynamic suffix — useful for non-cache-capable providers and for
        the ``messages[0]`` replacement path after ``request_tools``
        refreshes the tool registry.  Cache-capable call sites should
        prefer :meth:`_build_system_messages` to emit two separate
        :class:`ChatMessage` objects with a cache-control breakpoint on
        the prefix.

        Args:
            tools: Optional tool registry override.  When ``None``,
                ``self._tools`` is used.

        Returns:
            The full system prompt string.
        """
        prefix, suffix = self._build_system_prompt_split(tools=tools)
        if not suffix:
            return prefix
        if not prefix:
            return suffix
        return prefix + "\n\n" + suffix

    def _build_system_prompt_native(self) -> str:
        """Build the system prompt for native function-calling mode.

        See :meth:`_build_system_prompt` for the split variant used by
        cache-capable call sites.

        Returns:
            The system prompt string (tool descriptions are passed via the
            ``tools`` parameter instead of being embedded in the prompt).
        """
        prefix, suffix = self._build_system_prompt_split_native()
        if not suffix:
            return prefix
        if not prefix:
            return suffix
        return prefix + "\n\n" + suffix

    def _build_system_prompt_split(
        self,
        tools: ToolRegistry | None = None,
    ) -> tuple[str, str]:
        """Return ``(static_prefix, dynamic_suffix)`` for JSON-mode prompt.

        The prefix contains identity, response format, tool descriptions,
        extra instructions, and handoff — everything that is stable for
        the lifetime of a ReAct run.  The suffix contains only the
        wall-clock-sensitive datetime context, so cache-capable providers
        can cache the prefix and re-send only the suffix on every turn.

        A user-supplied ``system_prompt`` override disables the split
        entirely (the whole string goes into the prefix).

        Args:
            tools: Optional tool registry override.

        Returns:
            ``(static_prefix, dynamic_suffix)``.
        """
        if self._system_prompt_override is not None:
            return self._system_prompt_override, ""

        tool_descriptions = self._format_tool_descriptions(tools=tools)
        prefix = _SYSTEM_PROMPT_TEMPLATE.format(
            tool_descriptions=tool_descriptions,
        )
        if self._plan_state is not None:
            prefix += "\n\n" + _PLAN_GUIDANCE
        if self._extra_instructions:
            prefix += f"\n\nAdditional instructions:\n{self._extra_instructions}"
        prefix = self._inject_handoff_context(prefix)

        suffix = self._build_datetime_suffix()
        return prefix, suffix

    def _build_system_prompt_split_native(self) -> tuple[str, str]:
        """Return ``(static_prefix, dynamic_suffix)`` for native-tool mode."""
        if self._system_prompt_override is not None:
            return self._system_prompt_override, ""

        # FINAL-first flow swaps the synthesis bullet for the finish
        # protocol — without this the two instructions contradict and the
        # model keeps writing the answer inline, never calling finish.
        use_finish_prompt = (
            self._finish_signal
            and bool(self._tools.list_tools())
            and self._tools.get(_FINISH_TOOL_NAME) is None
        )
        prefix = (
            NATIVE_MODE_SYSTEM_PROMPT_FINISH
            if use_finish_prompt
            else _NATIVE_TOOLS_SYSTEM_PROMPT_TEMPLATE
        )
        if self._plan_state is not None:
            prefix += "\n\n" + _PLAN_GUIDANCE
        if self._extra_instructions:
            prefix += f"\n\nAdditional instructions:\n{self._extra_instructions}"
        prefix = self._inject_handoff_context(prefix)

        suffix = self._build_datetime_suffix()
        return prefix, suffix

    def _build_datetime_suffix(self) -> str:
        """Format the localized datetime context for the dynamic suffix."""
        _now_dt, now, year = self._get_localized_time()
        return _DATETIME_CONTEXT_TEMPLATE.format(
            current_datetime=now,
            current_year=year,
        )

    def _emit_system_messages(
        self,
        static_prefix: str,
        dynamic_suffix: str,
        *,
        vision_hint: bool = False,
    ) -> list[ChatMessage]:
        """Build the initial system-message list for a ReAct run.

        Cache-capable models (Claude, Bedrock/Anthropic, Vertex Claude)
        get **two** system messages: a cacheable static prefix with
        ``cache_control={"type": "ephemeral"}``, then the per-call
        dynamic suffix.  Every other provider gets a single concatenated
        system message — ``cache_control`` would either be silently
        dropped or rejected by strict vendor proxies.

        Args:
            static_prefix: The cacheable portion of the system prompt.
            dynamic_suffix: The per-call portion (datetime, etc.).
            vision_hint: When ``True``, append :data:`_VISION_CONTEXT_HINT`
                to whichever message carries the dynamic suffix (or the
                prefix when there is no suffix).  The vision hint is
                per-conversation content and therefore goes after the
                cache breakpoint.

        Returns:
            A list of one or two :class:`ChatMessage` objects ready to
            prepend to the conversation.
        """
        suffix = dynamic_suffix
        if vision_hint:
            # Vision hint piggy-backs on the dynamic side so the static
            # prefix stays byte-identical across conversations with and
            # without attachments.
            suffix = (suffix + "\n" + _VISION_CONTEXT_HINT) if suffix else _VISION_CONTEXT_HINT

        model_id = getattr(self._tool_llm, "model_id", None)
        if not is_cache_capable(model_id) or not suffix or not static_prefix:
            # Single-message fallback: concatenate everything.  Non-
            # cache-capable providers see exactly the same prompt text
            # they saw before this refactor.
            combined = static_prefix
            if suffix:
                if combined:
                    combined = combined + "\n\n" + suffix
                else:
                    combined = suffix
            return [ChatMessage(role="system", content=combined)]

        # Two-message form with an Anthropic cache breakpoint on the
        # static prefix.  Every token up to and including this message
        # becomes part of the cached prefix; the suffix re-processes
        # every turn (cheap since it's just the datetime line).
        return [
            ChatMessage(
                role="system",
                content=static_prefix,
                cache_control={"type": "ephemeral"},
            ),
            ChatMessage(role="system", content=suffix),
        ]

    def _inject_handoff_context(self, prompt: str) -> str:
        """Append the latest handoff note to a system prompt, if available.

        This allows the agent to pick up context from a previous session
        or from a context-compression event.

        Args:
            prompt: The system prompt to augment.

        Returns:
            The prompt with handoff context appended, or unchanged if no
            handoff is available.
        """
        if self._workspace is None:
            return prompt
        handoff = self._workspace.read_latest_handoff()
        if not handoff:
            return prompt
        return prompt + "\n\n## Previous Session Context (Handoff Note)\n" + handoff

    def _format_tool_descriptions(
        self,
        tools: ToolRegistry | None = None,
    ) -> str:
        """Format tool descriptions for inclusion in the system prompt.

        Args:
            tools: Optional tool registry override.  When ``None``,
                ``self._tools`` is used.

        Returns:
            A human-readable listing of every registered tool with its
            name, description, and parameter schema.
        """
        registry = tools if tools is not None else self._tools
        tool_list = registry.list_tools()
        if not tool_list:
            return "(no tools available)"

        lines: list[str] = []
        for tool in tool_list:
            schema_str = json.dumps(tool.parameters_schema, indent=2)
            lines.append(f"- **{tool.name}**: {tool.description}\n  Parameters: {schema_str}")
        return "\n".join(lines)

    def _build_tools_payload(
        self,
        tools: ToolRegistry | None = None,
    ) -> list[dict[str, Any]] | None:
        """Build OpenAI-format tool definitions for native mode.

        Args:
            tools: Optional tool registry override.  When ``None``,
                ``self._tools`` is used.

        Returns:
            A list of tool definition dicts, or ``None`` if no tools are
            registered.
        """
        registry = tools if tools is not None else self._tools
        tool_list = registry.list_tools()
        if not tool_list:
            self._finish_tool_active = False
            return None

        payload: list[dict[str, Any]] = []
        for tool in tool_list:
            parameters = tool.parameters_schema
            # Advertise the background option on whitelisted slow tools.
            if _BACKGROUND_TOOLS_ENABLED and getattr(tool, "supports_background", False):
                parameters = json.loads(json.dumps(parameters))  # deep copy
                parameters.setdefault("properties", {})[_BG_PARAM] = dict(
                    _BG_PARAM_SCHEMA,
                )
            payload.append(
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": parameters,
                    },
                }
            )
        # Advertise the finish signal tool.  Skipped on a name clash with a
        # real registry tool — in that case the loop must not intercept
        # calls to that name either (_finish_tool_active gates both).
        self._finish_tool_active = self._finish_signal and all(
            entry["function"]["name"] != _FINISH_TOOL_NAME for entry in payload
        )
        if self._finish_tool_active:
            payload.append(_FINISH_TOOL_SCHEMA)
        return payload

    def _json_response_format(self) -> dict[str, Any] | None:
        """Return a JSON-mode response format dict if the LLM supports it.

        Returns:
            ``{"type": "json_object"}`` when the model advertises
            ``json_mode`` support, otherwise ``None``.
        """
        if self._tool_llm.abilities.get("json_mode", False):
            return {"type": "json_object"}
        return None

    def _parse_action(self, content: str) -> Action:
        """Parse an LLM response into an ``Action``.

        Handles malformed JSON gracefully by wrapping the raw content in a
        ``final_answer`` action so the agent never crashes on unexpected
        output.

        Args:
            content: The raw string content from the assistant message.

        Returns:
            A parsed ``Action`` instance.
        """
        data = extract_json(content)
        if data is None:
            logger.warning("LLM returned non-JSON content, treating as final answer")
            return Action(
                type="final_answer",
                reasoning="(could not parse LLM output as JSON)",
                answer=strip_tool_protocol(content),
            )

        action_type = data.get("type", "final_answer")
        reasoning = data.get("reasoning", "")

        if action_type == "tool_call":
            return Action(
                type="tool_call",
                reasoning=reasoning,
                tool_name=data.get("tool_name"),
                tool_args=data.get("tool_args") or {},
            )

        # Hermes / Qwen-style dialect: the model emitted a tool call as
        # ``{"name": ..., "arguments": {...}}`` (often wrapped in <tool_call>
        # tags) instead of the expected ``{"type": "tool_call", ...}`` schema.
        # Treat it as a real tool call so it is dispatched (and a missing tool
        # surfaces as an error observation) rather than leaked as text.
        if "type" not in data and isinstance(data.get("name"), str) and "arguments" in data:
            return Action(
                type="tool_call",
                reasoning=reasoning,
                tool_name=data["name"],
                tool_args=data.get("arguments") or {},
            )

        # Default to final_answer for any unrecognised type.
        return Action(
            type="final_answer",
            reasoning=reasoning,
            answer=strip_tool_protocol(data.get("answer", content)),
        )

    async def _execute_tool_call(self, action: Action) -> StepResult:
        """Look up and execute a tool, returning a ``StepResult``.

        When a ``HookRegistry`` is configured, PRE_TOOL_USE hooks run
        before the tool and POST_TOOL_USE hooks run after.  PRE hooks
        can block the call or modify args; POST hooks can modify the result.

        Args:
            action: A ``tool_call`` action specifying the tool name and args.

        Returns:
            A ``StepResult`` with either an observation or an error.
        """
        from fim_one.core.tool.base import ToolResult

        tool_name = action.tool_name or ""
        tool_args = dict(action.tool_args or {})
        # JSON mode never advertises the background option, but a model may
        # still hallucinate the flag — strip it so ``tool.run(**args)``
        # doesn't blow up on an unexpected keyword argument.
        tool_args.pop(_BG_PARAM, None)

        # --- PRE_TOOL_USE hooks ---
        if self._hook_registry is not None:
            pre_ctx = HookContext(
                hook_point=HookPoint.PRE_TOOL_USE,
                tool_name=tool_name,
                tool_args=tool_args,
                agent_id=self._agent_id,
                user_id=self._user_id,
                metadata=self._build_hook_metadata(tool_name, tool_args=tool_args),
            )
            pre_result = await self._hook_registry.run_pre_tool(pre_ctx)
            if not pre_result.allow:
                error_msg = pre_result.error or "Tool call blocked by hook"
                logger.info("Hook blocked tool '%s': %s", tool_name, error_msg)
                return StepResult(action=action, error=error_msg)
            if pre_result.modified_args is not None:
                tool_args = pre_result.modified_args

        tool = self._tools.get(tool_name)

        if tool is None:
            error_msg = (
                f"Unknown tool '{tool_name}'. "
                f"Available tools: {[t.name for t in self._tools.list_tools()]}"
            )
            logger.warning(error_msg)
            return StepResult(action=action, error=error_msg)

        try:
            raw_result: str | ToolResult = await self._run_tool_guarded(
                tool, tool_name, tool_args,
            )

            # Determine the observation string for POST hooks.
            if isinstance(raw_result, ToolResult):
                observation = raw_result.content
            else:
                observation = raw_result

            # --- POST_TOOL_USE hooks ---
            if self._hook_registry is not None:
                post_ctx = HookContext(
                    hook_point=HookPoint.POST_TOOL_USE,
                    tool_name=tool_name,
                    tool_args=tool_args,
                    tool_result=observation,
                    agent_id=self._agent_id,
                    user_id=self._user_id,
                    metadata=self._build_hook_metadata(tool_name, tool_args=tool_args),
                )
                post_result = await self._hook_registry.run_post_tool(post_ctx)
                if post_result.modified_result is not None:
                    observation = post_result.modified_result
                    if isinstance(raw_result, ToolResult):
                        raw_result = ToolResult(
                            content=observation,
                            content_type=raw_result.content_type,
                            artifacts=raw_result.artifacts,
                        )
                    else:
                        raw_result = observation

            if isinstance(raw_result, ToolResult):
                return StepResult(
                    action=action,
                    observation=raw_result.content,
                    content_type=raw_result.content_type,
                    artifacts=[
                        {
                            "name": a.name,
                            "path": a.path,
                            "mime_type": a.mime_type,
                            "size": a.size,
                            "sha256": a.sha256,
                        }
                        for a in raw_result.artifacts
                    ]
                    if raw_result.artifacts
                    else None,
                )
            return StepResult(action=action, observation=raw_result)
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            return StepResult(action=action, error=self._timeout_message(tool, tool_name))
        except Exception as exc:
            error_msg = f"{type(exc).__name__}: {exc}"
            logger.exception("Tool '%s' raised an exception", tool_name)
            return StepResult(action=action, error=error_msg)

    async def _save_to_memory(self, query: str, answer: str) -> None:
        """Save the user query and final answer to memory, if configured.

        Args:
            query: The original user query.
            answer: The agent's final answer.
        """
        if self._memory is None:
            return
        await self._memory.add_message(ChatMessage(role="user", content=query))
        await self._memory.add_message(
            ChatMessage(role="assistant", content=answer),
        )

    def _profiler_conversation_id(self) -> str | None:
        """Best-effort extraction of a conversation id for turn-profile logs.

        Falls back to ``None`` when the configured memory backend does
        not carry a conversation identifier.  Used only for diagnostic
        logging — never affects agent behaviour.
        """
        if self._memory is None:
            return None
        conv_id = getattr(self._memory, "_conversation_id", None)
        if isinstance(conv_id, str) and conv_id:
            return conv_id
        return None

    async def _force_compact(
        self,
        messages: list[ChatMessage],
        target_ratio: float = 0.5,
        hint: str = "react_iteration",
    ) -> list[ChatMessage]:
        """Force-compact messages to a fraction of the context budget.

        Used by reactive compact (I.9) when a context overflow exception is
        caught.  If no ``ContextGuard`` is configured, falls back to
        heuristic truncation via ``CompactUtils.smart_truncate``.

        Args:
            messages: The current message list.
            target_ratio: Target budget as a fraction of the default budget
                (e.g. 0.5 means 50%).
            hint: Compact prompt variant.

        Returns:
            A compacted message list.
        """
        if self._context_guard is not None:
            target_budget = int(self._context_guard._default_budget * target_ratio)
            return await self._context_guard.check_and_compact(
                messages,
                budget=target_budget,
                hint=hint,
            )

        # No context guard — use heuristic truncation with a conservative
        # estimate (assume 32k default budget).
        target_budget = int(32000 * target_ratio)
        return CompactUtils.smart_truncate(messages, target_budget)

    def _run_limit_reason(
        self,
        usage_tracker: UsageTracker,
        run_started: float,
        stalled_rounds: int,
    ) -> str | None:
        """Return why the run must stop now, or ``None`` to keep going.

        Checked at the top of each iteration, where the message list is
        consistent (every tool_use already has its result).

        Args:
            usage_tracker: Token usage accumulated by this run.
            run_started: ``_now()`` when the loop began.
            stalled_rounds: Consecutive rounds in which the cycle guard
                refused every call the model made.

        Returns:
            A sentence fragment naming the limit, or ``None``.
        """
        # The budget of the turn or run this agent works in (what was left
        # of the payer's quota when it was admitted), shared with every
        # other agent of that turn.
        if scope_budget_spent():
            return _QUOTA_STOP_REASON
        if self._max_turn_tokens > 0:
            used = usage_tracker.get_summary().total_tokens
            if used >= self._max_turn_tokens:
                return (
                    f"I've reached the token budget "
                    f"({used:,} of {self._max_turn_tokens:,} tokens used)."
                )
        if self._max_turn_seconds > 0:
            elapsed = _now() - run_started
            if elapsed >= self._max_turn_seconds:
                return (
                    f"I've reached the time limit "
                    f"({elapsed:.0f}s of {self._max_turn_seconds:.0f}s)."
                )
        if _STALL_ROUNDS > 0 and stalled_rounds >= _STALL_ROUNDS:
            return (
                f"Every call I made in my last {stalled_rounds} rounds was "
                "refused as a repeat, so I was making no progress. "
                "Please tell me how to proceed."
            )
        return None

    async def _stop_for_limit(
        self,
        reason: str,
        query: str,
        steps: list[StepResult],
        iterations: int,
        usage_tracker: UsageTracker,
        messages: list[ChatMessage],
    ) -> AgentResult:
        """End the run on a limit with what has been gathered so far.

        Args:
            reason: Sentence naming the limit, from ``_run_limit_reason``.
            query: The user query, saved to memory with the answer.
            steps: Steps completed before the stop.
            iterations: Iterations completed before the stop.
            usage_tracker: Token usage accumulated by this run.
            messages: The run's message list, returned for synthesis.

        Returns:
            An ``AgentResult`` whose answer states the reason and lists
            the steps taken.
        """
        logger.warning(
            "ReAct run stopped after %d iterations: %s", iterations, reason,
        )
        answer = (
            f"{reason} Stopped after {iterations} iterations. "
            "Here is what I have so far:\n" + self._summarise_steps(steps)
        )
        await self._save_to_memory(query, answer)
        return AgentResult(
            answer=answer,
            steps=steps,
            iterations=iterations,
            usage=usage_tracker.get_summary(),
            messages=messages,
        )

    @staticmethod
    def _summarise_steps(steps: list[StepResult]) -> str:
        """Produce a short textual summary of the steps taken so far.

        Args:
            steps: The list of completed steps.

        Returns:
            A newline-separated summary string.
        """
        lines: list[str] = []
        for i, step in enumerate(steps, 1):
            if step.action.type == "tool_call":
                status = "OK" if step.error is None else f"ERROR: {step.error}"
                lines.append(f"  Step {i}: called {step.action.tool_name} -> {status}")
            else:
                lines.append(f"  Step {i}: final answer")
        return "\n".join(lines) if lines else "(no steps taken)"
