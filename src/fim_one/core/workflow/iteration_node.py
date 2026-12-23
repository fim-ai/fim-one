"""Batch step: run one step for each item of a list.

The held step is an ordinary step (LLM, Agent, Knowledge Retrieval,
Connector, MCP, HTTP Request) and runs through its ordinary executor, so
access, credentials, call records and token accounting are the same as
for that step on the canvas: each item is one execution of it, counted and
recorded as one.

A held step cannot wait for a person. The run can only be suspended and
continued between steps of the canvas, and a list that is half done is not
a place it can be continued from: a connector action flagged "requires
confirmation" therefore fails its item, and the Human Review step cannot
be held at all (the blueprint schema refuses it).

The engine cuts a step off at its timeout and the step then has no output
at all. A Batch or Loop step therefore keeps a time limit of its own, a
little before that timeout (:func:`own_time_limit`): when it is reached no
further item starts and the ones in progress are cancelled, and the step
ends by its own rules, with the items it finished.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import re
import time
from typing import Any

from fim_one.core.assembly.errors import TOKEN_QUOTA_EXCEEDED

from .blueprint_v2 import NODE_TYPES_BY_NAME, SUB_STEP_TYPES
from .limits import (
    BATCH_MAX_CONCURRENCY,
    BATCH_MAX_ITEMS,
    BATCH_MAX_OUTPUT_BYTES,
    HELD_STEPS_TIMEOUT_MARGIN_FRACTION,
    HELD_STEPS_TIMEOUT_MARGIN_SECONDS,
    LOOP_DEFAULT_ITERATIONS,
    LOOP_MAX_ITERATIONS,
)
from .nodes import (
    NodeExecutor,
    _compare,
    _lookup_variable,
    _missing_identity,
    _ms_since,
    _store_output,
)
from .parser import parse_timeout_ms
from .types import ExecutionContext, NodeResult, NodeStatus, NodeType, WorkflowNodeDef
from .variable_store import VARIABLE_REFERENCE, VariableStore

logger = logging.getLogger(__name__)

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_NO_VALUE = object()


def get_executor(node_type: NodeType) -> NodeExecutor:
    """The executor of a held step (the registry is complete only once
    ``nodes`` has finished importing, which is after this module)."""
    from .nodes import get_executor as registered

    return registered(node_type)


# Why a held step cannot ask a person (see the module docstring).
HELD_STEP_CANNOT_WAIT = (
    "a step run for each item of a Batch or Loop step cannot wait for a person. "
    "Move the step out of the Batch or Loop step to have it confirmed"
)


class SubStepError(Exception):
    """The held step did not complete; ``detail`` says why."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def held_step(node: WorkflowNodeDef) -> tuple[str, dict[str, Any]] | None:
    """The v2 type name and data of the step *node* holds, if it holds one."""
    step = node.data.get("step")
    if not isinstance(step, dict) or step.get("type") not in SUB_STEP_TYPES:
        return None
    data = step.get("data")
    return str(step["type"]), dict(data) if isinstance(data, dict) else {}


async def run_held_step(
    node: WorkflowNodeDef,
    step_type: str,
    step_data: dict[str, Any],
    variables: dict[str, Any],
    context: ExecutionContext,
) -> Any:
    """Run the held step once over *variables*; return its output.

    The step sees the run's variables plus the ones of this execution
    (``item``, ``index`` ...), in a store of its own: what it writes stays
    there. It runs under the holding step's id, so its call records point
    at the step on the canvas. Raises :class:`SubStepError` when it fails.
    """
    node_type = NODE_TYPES_BY_NAME[step_type]
    sub_node = WorkflowNodeDef(
        id=node.id,
        type=node_type,
        data=step_data,
        timeout_ms=parse_timeout_ms(step_data.get("timeout_ms"), node_type),
    )
    store = VariableStore()
    await store.set_many(variables)
    # Nobody can be asked from inside the list (see the module docstring).
    sub_context = dataclasses.replace(
        context,
        can_suspend=False,
        suspensions={},
        cannot_suspend_reason=HELD_STEP_CANNOT_WAIT,
    )
    try:
        result = await asyncio.wait_for(
            get_executor(node_type).execute(sub_node, store, sub_context),
            timeout=sub_node.timeout_ms / 1000,
        )
    except TimeoutError:
        raise SubStepError(f"timed out after {sub_node.timeout_ms / 1000:.0f}s") from None
    if result.status == NodeStatus.WAITING:
        raise SubStepError("a step run for each item cannot wait for a person")
    if result.status != NodeStatus.COMPLETED:
        raise SubStepError(result.error or "the step failed")
    return await store.get(f"{node.id}.output")


def item_variables(node_id: str, item: Any, index: int) -> dict[str, Any]:
    """What the held step can refer to for one item."""
    variables: dict[str, Any] = {
        "item": item,
        "index": index,
        f"{node_id}.item": item,
        f"{node_id}.index": index,
    }
    if isinstance(item, dict):
        for key, value in item.items():
            if isinstance(key, str) and _IDENTIFIER.fullmatch(key):
                variables[f"item.{key}"] = value
    return variables


async def _items(store: VariableStore, written: str) -> list[Any]:
    """The list *written* refers to. Raises ``ValueError`` when it is none."""
    written = written.strip()
    if not written:
        raise ValueError("Batch step has no list to work through")
    reference = VARIABLE_REFERENCE.fullmatch(written)
    value: Any
    if reference:
        value = await store.resolve(reference.group(1), _NO_VALUE)
        if value is _NO_VALUE or value is None:
            raise ValueError(
                f"The list refers to {{{{{reference.group(1)}}}}}, which has no value in this run"
            )
    else:
        value = await store.interpolate(written)
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            raise ValueError("The list is not a list (it is text that is not JSON)") from None
    if isinstance(value, tuple):
        value = list(value)
    if not isinstance(value, list):
        raise ValueError(f"The list is not a list (it is {type(value).__name__})")
    return value


def _tokens_spent(context: ExecutionContext) -> int:
    """Tokens the run's steps have used so far, by the run's own count."""
    tracker = context.usage_tracker
    if tracker is None:
        return 0
    try:
        return int(tracker.get_summary().total_tokens or 0)
    except Exception:
        return 0


class TokenBudget:
    """The quota of whoever the run executes as, watched from inside a step.

    The run was admitted once, before its first step. A Batch or Loop step
    can spend many times what one step does, so it reads the user's usage
    and cap when it starts and then, before each item, adds what the run
    has used since by its own count: no further query. An item in progress
    when the cap is reached finishes; no further one starts.
    """

    def __init__(self, quota: Any, context: ExecutionContext) -> None:
        self._quota = quota
        self._context = context
        self._spent_at_start = _tokens_spent(context)

    @classmethod
    async def at_start(cls, context: ExecutionContext) -> TokenBudget:
        from fim_one.core.assembly.quota import quota_status

        principal = context.call_context.principal if context.call_context else None
        user_id = (principal.user_id if principal is not None else None) or context.user_id
        try:
            quota: Any = await quota_status(user_id)
        except Exception as unreadable:
            # The run was admitted; without the numbers it goes on unchecked
            # (as a batch of runs does). A context built by hand has no
            # quota backend at all.
            logger.info(
                "Quota of user %s not read (%s); run %s is not checked between items",
                user_id,
                type(unreadable).__name__,
                context.run_id,
            )
            quota = None
        return cls(quota, context)

    def used_up(self) -> bool:
        if self._quota is None:
            return False
        spent = _tokens_spent(self._context) - self._spent_at_start
        return bool(self._quota.exhausted_after(max(spent, 0)))


def quota_used_up(done: int, total: int, what: str) -> str:
    """The failure of a step that stopped because the quota was used up."""
    return (
        f"The token quota was used up ({TOKEN_QUOTA_EXCEEDED}) after {done} of {total} "
        f"{what} completed; the rest were not run."
    )


def own_time_limit(node: WorkflowNodeDef) -> float:
    """Seconds a Batch or Loop step gives its items: the step's timeout
    less a margin, so that the step ends itself before the engine does."""
    timeout = node.timeout_ms / 1000
    margin = min(HELD_STEPS_TIMEOUT_MARGIN_SECONDS, timeout * HELD_STEPS_TIMEOUT_MARGIN_FRACTION)
    return timeout - margin


def _timeout_text(node: WorkflowNodeDef) -> str:
    return f"the step's timeout of {node.timeout_ms / 1000:g}s"


async def run_is_over(context: ExecutionContext) -> str | None:
    """Why no further item should start, or ``None`` to go on."""
    if context.cancel_event is not None and context.cancel_event.is_set():
        return "The run was cancelled"
    if context.still_owned is not None:
        try:
            owned = bool(await context.still_owned())
        except Exception:
            logger.warning("Could not check whether run %s is still ours", context.run_id)
            return "The server could not confirm that this run is still its own"
        if not owned:
            return "The run was closed while it was in progress"
    return None


class IterationExecutor:
    """Run the held step for each item of a list.

    Node data: ``items`` (a reference to the list), ``step`` (``{type,
    data}``), ``concurrency`` and ``on_item_error`` (``stop`` or ``skip``).
    Output: the items' outputs in the list's order (``None`` for an item
    that was skipped). ``errors`` lists ``{index, error}`` for the items
    that failed, ``count`` the items and ``failed_count`` the failures.

    When the step's time limit is reached: with ``skip`` the step completes
    and the items not finished are in ``errors`` as timed out; with
    ``stop`` it fails, and the error says how many items completed.
    """

    @staticmethod
    def output_schema() -> list[dict[str, str]]:
        return [
            {"name": "output", "type": "array", "description": "Each item's output, in order"},
            {"name": "errors", "type": "array", "description": "Index and error of failed items"},
            {"name": "count", "type": "number", "description": "Number of items"},
            {"name": "failed_count", "type": "number", "description": "Number of failed items"},
        ]

    async def execute(
        self,
        node: WorkflowNodeDef,
        store: VariableStore,
        context: ExecutionContext,
    ) -> NodeResult:
        t0 = time.time()
        deadline = asyncio.get_running_loop().time() + own_time_limit(node)
        if (failed := _missing_identity(node, context, t0)) is not None:
            return failed

        def failure(error: str) -> NodeResult:
            return NodeResult(
                node_id=node.id, status=NodeStatus.FAILED, error=error, duration_ms=_ms_since(t0)
            )

        held = held_step(node)
        if held is None:
            return failure("Batch step has no step to run for each item")
        step_type, step_data = held
        try:
            items = await _items(store, str(node.data.get("items") or ""))
        except ValueError as problem:
            return failure(str(problem))
        if len(items) > BATCH_MAX_ITEMS:
            return failure(
                f"The list has {len(items)} items; a Batch step works through at most "
                f"{BATCH_MAX_ITEMS}. Nothing was run."
            )

        try:
            concurrency = int(node.data.get("concurrency") or 1)
        except (TypeError, ValueError):
            concurrency = 1
        concurrency = max(1, min(concurrency, BATCH_MAX_CONCURRENCY))
        skip_failures = node.data.get("on_item_error") == "skip"

        shared = await store.snapshot()
        outputs: list[Any] = [None] * len(items)
        errors: dict[int, str] = {}
        # Set once no further item should start: a failure in "stop" mode,
        # a cancelled or closed run, a used-up quota, or outputs over the
        # size limit.
        stopped: dict[str, str] = {}
        output_bytes = 0
        completed = 0
        # Items whose held step was started (it may still be running).
        started: set[int] = set()
        # Items whose output was taken.
        finished: set[int] = set()
        next_index = iter(range(len(items)))
        budget = await TokenBudget.at_start(context)

        async def worker() -> None:
            nonlocal output_bytes, completed
            for index in next_index:
                if stopped:
                    return
                if (over := await run_is_over(context)) is not None:
                    stopped.setdefault("reason", over)
                    return
                if budget.used_up():
                    stopped.setdefault("reason", quota_used_up(completed, len(items), "items"))
                    return
                variables = {**shared, **item_variables(node.id, items[index], index)}
                started.add(index)
                try:
                    output = await run_held_step(node, step_type, step_data, variables, context)
                except SubStepError as item_failed:
                    errors[index] = item_failed.detail
                    if not skip_failures:
                        stopped.setdefault("reason", f"Item {index} failed: {item_failed.detail}")
                        return
                    continue
                output_bytes += len(json.dumps(output, ensure_ascii=False, default=str))
                if output_bytes > BATCH_MAX_OUTPUT_BYTES:
                    stopped.setdefault(
                        "reason",
                        f"The items' outputs together are larger than {BATCH_MAX_OUTPUT_BYTES} "
                        "bytes. Have the step return less, or split the list.",
                    )
                    return
                outputs[index] = output
                finished.add(index)
                completed += 1

        # Cancelling this step cancels the items in progress with it, and so
        # does a held step's executor that raises (an item that fails
        # returns a failure; raising is the executor breaking): the items
        # running beside it are not left to go on behind a failed step.
        # When the step's own time limit is reached they are cancelled too,
        # and the step ends below with what it has.
        timed_out = False
        try:
            async with asyncio.timeout_at(deadline):
                async with asyncio.TaskGroup() as group:
                    for _ in range(min(concurrency, len(items))):
                        group.create_task(worker())
        except TimeoutError:
            timed_out = True
        except BaseExceptionGroup as broke:
            raise broke.exceptions[0] from None

        if stopped:
            return failure(stopped["reason"])
        unfinished = 0
        if timed_out:
            if not skip_failures:
                return failure(
                    f"{_timeout_text(node).capitalize()} was reached after {completed} of "
                    f"{len(items)} items completed; the rest were cancelled or not started. "
                    "Raise the timeout, split the list, or skip failed items to keep "
                    "the outputs of the items that finish."
                )
            for index in range(len(items)):
                if index not in finished and index not in errors:
                    unfinished += 1
                    errors[index] = (
                        f"Timed out: cancelled when {_timeout_text(node)} was reached"
                        if index in started
                        else f"Timed out: not started before {_timeout_text(node)} was reached"
                    )
        if items and len(errors) == len(items):
            return failure(f"All {len(items)} items failed. First error (item 0): {errors[0]}")

        error_list = [{"index": index, "error": errors[index]} for index in sorted(errors)]
        await _store_output(node, store, outputs)
        await store.set(f"{node.id}.errors", error_list)
        await store.set(f"{node.id}.count", len(items))
        await store.set(f"{node.id}.failed_count", len(errors))
        summary = f"Ran {len(items)} items"
        if unfinished:
            summary = (
                f"Ran {len(items) - unfinished} of {len(items)} items; {unfinished} were not "
                f"finished when {_timeout_text(node)} was reached"
            )
        if len(errors) > unfinished:
            summary += f", {len(errors) - unfinished} failed and were skipped"
        return NodeResult(
            node_id=node.id,
            status=NodeStatus.COMPLETED,
            output=summary,
            duration_ms=_ms_since(t0),
        )


def round_variables(node_id: str, index: int, previous: Any) -> dict[str, Any]:
    """What the held step can refer to in one round of a loop."""
    variables: dict[str, Any] = {
        "index": index,
        "previous": previous,
        f"{node_id}.index": index,
        f"{node_id}.previous": previous,
    }
    if isinstance(previous, dict):
        for key, value in previous.items():
            if isinstance(key, str) and _IDENTIFIER.fullmatch(key):
                variables[f"previous.{key}"] = value
    return variables


class LoopExecutor:
    """Run the held step round after round.

    Node data: ``step`` (``{type, data}``), ``max_iterations`` and
    ``until`` (``{variable, operator, value}`` or nothing). Output: what
    the last round returned. ``outputs`` lists every round's output,
    ``iterations`` counts the rounds, and ``condition_met`` says whether
    ``until`` was met (always false without one): a loop that used up its
    rounds without meeting it completes, and what follows can branch on
    that.

    A round that fails fails the step, and so does reaching the step's
    time limit; the error says how many rounds completed. Like in a Batch
    step, the held step cannot wait for a person.
    """

    @staticmethod
    def output_schema() -> list[dict[str, str]]:
        return [
            {"name": "output", "type": "object", "description": "The last round's output"},
            {"name": "outputs", "type": "array", "description": "Every round's output"},
            {"name": "iterations", "type": "number", "description": "Rounds run"},
            {"name": "condition_met", "type": "boolean", "description": "Whether the stop condition was met"},
        ]

    async def execute(
        self,
        node: WorkflowNodeDef,
        store: VariableStore,
        context: ExecutionContext,
    ) -> NodeResult:
        t0 = time.time()
        deadline = asyncio.get_running_loop().time() + own_time_limit(node)
        if (failed := _missing_identity(node, context, t0)) is not None:
            return failed

        def failure(error: str) -> NodeResult:
            return NodeResult(
                node_id=node.id, status=NodeStatus.FAILED, error=error, duration_ms=_ms_since(t0)
            )

        held = held_step(node)
        if held is None:
            return failure("Loop step has no step to run")
        step_type, step_data = held
        try:
            rounds = int(node.data.get("max_iterations") or LOOP_DEFAULT_ITERATIONS)
        except (TypeError, ValueError):
            rounds = LOOP_DEFAULT_ITERATIONS
        rounds = max(1, min(rounds, LOOP_MAX_ITERATIONS))
        until = node.data.get("until")
        until = until if isinstance(until, dict) else None

        shared = await store.snapshot()
        # What the condition may read: the run's variables, without the
        # author's environment variables.
        readable = {key: value for key, value in shared.items() if not key.startswith("env.")}
        outputs: list[Any] = []
        output_bytes = 0
        previous: Any = ""
        met = False
        budget = await TokenBudget.at_start(context)
        for index in range(rounds):
            if (over := await run_is_over(context)) is not None:
                return failure(over)
            if budget.used_up():
                return failure(quota_used_up(index, rounds, "rounds"))
            variables = {**shared, **round_variables(node.id, index, previous)}
            try:
                # The held step's own timeout is a failed round (below);
                # this one is the Loop step's.
                async with asyncio.timeout_at(deadline):
                    output = await run_held_step(node, step_type, step_data, variables, context)
            except SubStepError as round_failed:
                return failure(f"Round {index} failed: {round_failed.detail}")
            except TimeoutError:
                return failure(
                    f"{_timeout_text(node).capitalize()} was reached after {len(outputs)} of "
                    f"{rounds} rounds completed; round {index} was cancelled."
                )
            output_bytes += len(json.dumps(output, ensure_ascii=False, default=str))
            if output_bytes > BATCH_MAX_OUTPUT_BYTES:
                return failure(
                    f"The rounds' outputs together are larger than {BATCH_MAX_OUTPUT_BYTES} bytes"
                )
            outputs.append(output)
            previous = output
            if until is not None:
                actual = _lookup_variable(
                    {**readable, "output": output, "index": index},
                    str(until.get("variable") or "output"),
                )
                try:
                    met = _compare(actual, str(until.get("operator") or "=="), until.get("value"))
                except ValueError as problem:
                    return failure(f"Loop condition error: {problem}")
                if met:
                    break

        await _store_output(node, store, previous)
        await store.set(f"{node.id}.outputs", outputs)
        await store.set(f"{node.id}.iterations", len(outputs))
        await store.set(f"{node.id}.condition_met", met)
        summary = f"Ran {len(outputs)} rounds"
        if until is not None:
            summary += "; the stop condition was met" if met else "; the stop condition was not met"
        return NodeResult(
            node_id=node.id,
            status=NodeStatus.COMPLETED,
            output=summary,
            duration_ms=_ms_since(t0),
        )
