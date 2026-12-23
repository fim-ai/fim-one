"""Batch workflow step: one held step run for each item of a list.

- What may be saved: the held step is validated by its own type's model;
  steps that wait for a person, branch or hold a step cannot be held.
- What runs: outputs in the list's order, the concurrency and item limits,
  the two ways a failed item is handled, cancellation, and the output size
  limit.
- Accounting: usage is what the executed items consumed, no more.
- Waiting: a held step cannot wait for a person; it fails its item.
- Who runs it: someone other than the author has none of the author's
  environment variables inside the held step either.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from fim_one.core.workflow import http_node, iteration_node
from fim_one.core.workflow.blueprint_v2 import BlueprintSchemaError, normalize_for_save
from fim_one.core.workflow.engine import WorkflowEngine
from fim_one.core.workflow.import_resolver import _extract_references
from fim_one.core.workflow.iteration_node import IterationExecutor
from fim_one.core.workflow.limits import BATCH_MAX_CONCURRENCY, BATCH_MAX_ITEMS
from fim_one.core.workflow.parser import parse_blueprint
from fim_one.core.workflow.types import (
    ExecutionContext,
    NodeResult,
    NodeStatus,
    NodeType,
    WorkflowNodeDef,
)
from fim_one.core.workflow.variable_store import VariableStore


class _Usage:
    def __init__(self) -> None:
        self.tokens = 0


class FakeStep:
    """Stands in for the held step's executor.

    Echoes ``{{item}}`` through the step's ``prompt_template``; an item
    equal to ``"bad"`` fails, ``"wait"`` asks for a person, ``"slow"``
    never finishes, ``"big"`` returns a megabyte.
    """

    def __init__(self) -> None:
        self.seen: list[Any] = []
        self.contexts: list[ExecutionContext] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self.delay = 0.0
        self.started = asyncio.Event()

    async def execute(
        self, node: WorkflowNodeDef, store: VariableStore, context: ExecutionContext
    ) -> NodeResult:
        item = await store.get("item")
        self.seen.append(item)
        self.contexts.append(context)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        self.started.set()
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            if item == "slow":
                await asyncio.sleep(3600)
            if isinstance(context.usage_tracker, _Usage):
                context.usage_tracker.tokens += 10
            if item == "bad":
                return NodeResult(node_id=node.id, status=NodeStatus.FAILED, error="no good")
            if item == "wait":
                return NodeResult(node_id=node.id, status=NodeStatus.WAITING, suspension={})
            text = "x" * 1_100_000 if item == "big" else await store.interpolate(
                node.data.get("prompt_template", "")
            )
            await store.set(f"{node.id}.output", text)
            await store.set("leak", "written by the held step")
            return NodeResult(node_id=node.id, status=NodeStatus.COMPLETED, output=text[:50])
        finally:
            self.in_flight -= 1


@pytest.fixture
def step(monkeypatch: pytest.MonkeyPatch) -> FakeStep:
    fake = FakeStep()
    monkeypatch.setattr(iteration_node, "get_executor", lambda node_type: fake)
    return fake


def _node(**data: Any) -> WorkflowNodeDef:
    data.setdefault("items", "{{input.rows}}")
    data.setdefault("step", {"type": "llm", "data": {"prompt_template": "{{index}}:{{item}}"}})
    return WorkflowNodeDef(id="batch_1", type=NodeType.ITERATION, data=data)


def _context(**kwargs: Any) -> ExecutionContext:
    kwargs.setdefault("usage_tracker", _Usage())
    return ExecutionContext(run_id="run-1", user_id="runner", workflow_id="wf-1", **kwargs)


async def _run(
    node: WorkflowNodeDef, rows: Any, context: ExecutionContext | None = None
) -> tuple[NodeResult, VariableStore, ExecutionContext]:
    store = VariableStore()
    await store.set("input.rows", rows)
    await store.set("input.greeting", "hello")
    context = context or _context()
    result = await IterationExecutor().execute(node, store, context)
    return result, store, context


# ---------------------------------------------------------------------------
# Saving
# ---------------------------------------------------------------------------


def _blueprint(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": 2,
        "nodes": [
            {"id": "start_1", "type": "start", "position": {"x": 0, "y": 0}, "data": {}},
            {"id": "batch_1", "type": "iteration", "position": {"x": 1, "y": 0}, "data": data},
            {"id": "end_1", "type": "end", "position": {"x": 2, "y": 0}, "data": {}},
        ],
        "edges": [
            {"id": "e1", "source": "start_1", "target": "batch_1"},
            {"id": "e2", "source": "batch_1", "target": "end_1"},
        ],
        "viewport": {"x": 0, "y": 0, "zoom": 1},
    }


class TestSaving:
    def test_a_new_step_and_a_filled_in_one_are_accepted(self) -> None:
        normalize_for_save(_blueprint({}))
        normalize_for_save(
            _blueprint(
                {
                    "items": "{{start_1.rows}}",
                    "concurrency": BATCH_MAX_CONCURRENCY,
                    "on_item_error": "skip",
                    "step": {
                        "type": "httpRequest",
                        "data": {"url": "https://api.example.com/{{item.id}}"},
                    },
                }
            )
        )

    @pytest.mark.parametrize(
        ("data", "field"),
        [
            ({"concurrency": BATCH_MAX_CONCURRENCY + 1}, "concurrency"),
            ({"concurrency": 0}, "concurrency"),
            ({"on_item_error": "retry"}, "on_item_error"),
            ({"step": {"type": "llm", "data": {"max_tokens": -1}}}, "step.data.max_tokens"),
            (
                {
                    "step": {
                        "type": "httpRequest",
                        "data": {"headers": [{"name": "Authorization", "value": "Bearer abc"}]},
                    }
                },
                "step.data.headers.0.value",
            ),
            ({"step": {"type": "humanIntervention", "data": {}}}, "step"),
            ({"step": {"type": "iteration", "data": {}}}, "step"),
            ({"step": {"type": "conditionBranch", "data": {}}}, "step"),
            ({"step": {"type": "end", "data": {}}}, "step"),
        ],
    )
    def test_refusal_names_the_step_and_the_field(self, data: dict[str, Any], field: str) -> None:
        with pytest.raises(BlueprintSchemaError) as refused:
            normalize_for_save(_blueprint(data))
        assert [(e["node_id"], e["loc"]) for e in refused.value.errors] == [
            ("batch_1", f"nodes.1.data.{field}")
        ]

    def test_what_the_held_step_refers_to_is_found_on_import(self) -> None:
        parsed = parse_blueprint(
            _blueprint(
                {
                    "items": "{{start_1.rows}}",
                    "step": {"type": "connector", "data": {"connector_id": "c-1", "action_id": "a"}},
                }
            )
        )
        (reference,) = _extract_references(parsed)
        assert (reference.node_id, reference.referenced_id, reference.resource_type) == (
            "batch_1",
            "c-1",
            "connector",
        )


# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------


class TestItems:
    async def test_outputs_in_the_lists_order(self, step: FakeStep) -> None:
        result, store, _ = await _run(_node(concurrency=3), ["a", "b", "c", "d"])
        assert result.status == NodeStatus.COMPLETED, result.error
        assert await store.get("batch_1.output") == ["0:a", "1:b", "2:c", "3:d"]
        assert await store.get("batch_1.count") == 4
        assert await store.get("batch_1.failed_count") == 0
        assert await store.get("batch_1.errors") == []

    async def test_fields_of_an_item_and_the_runs_variables(self, step: FakeStep) -> None:
        node = _node(
            step={
                "type": "llm",
                "data": {"prompt_template": "{{input.greeting}} {{item.name}} ({{batch_1.index}})"},
            }
        )
        result, store, _ = await _run(node, [{"name": "Ann"}, {"name": "Bo"}])
        assert result.status == NodeStatus.COMPLETED, result.error
        assert await store.get("batch_1.output") == ["hello Ann (0)", "hello Bo (1)"]

    async def test_what_the_held_step_writes_stays_with_its_item(self, step: FakeStep) -> None:
        _, store, _ = await _run(_node(), ["a"])
        assert not await store.has("leak")
        assert not await store.has("item")

    async def test_output_variable(self, step: FakeStep) -> None:
        _, store, _ = await _run(_node(output_variable="answers"), ["a"])
        assert await store.get("batch_1.answers") == ["0:a"]

    async def test_a_list_given_as_json_text(self, step: FakeStep) -> None:
        result, store, _ = await _run(_node(), '["a", "b"]')
        assert result.status == NodeStatus.COMPLETED
        assert await store.get("batch_1.output") == ["0:a", "1:b"]

    async def test_an_empty_list(self, step: FakeStep) -> None:
        result, store, _ = await _run(_node(), [])
        assert result.status == NodeStatus.COMPLETED
        assert await store.get("batch_1.output") == []
        assert step.seen == []

    @pytest.mark.parametrize("rows", ["not json", {"a": 1}, 7])
    async def test_not_a_list(self, step: FakeStep, rows: Any) -> None:
        result, _, _ = await _run(_node(), rows)
        assert result.status == NodeStatus.FAILED
        assert "not a list" in (result.error or "")
        assert step.seen == []

    async def test_no_list_and_no_step(self, step: FakeStep) -> None:
        result, _, _ = await _run(_node(items="{{input.missing}}"), ["a"])
        assert result.status == NodeStatus.FAILED
        assert "{{input.missing}}" in (result.error or "")
        result, _, _ = await _run(_node(step=None), ["a"])
        assert result.status == NodeStatus.FAILED
        assert "no step" in (result.error or "")


class TestLimits:
    async def test_a_list_over_the_limit_runs_nothing(self, step: FakeStep) -> None:
        result, store, context = await _run(_node(), ["a"] * (BATCH_MAX_ITEMS + 1))
        assert result.status == NodeStatus.FAILED
        assert f"at most {BATCH_MAX_ITEMS}" in (result.error or "")
        assert step.seen == []
        assert context.usage_tracker.tokens == 0
        assert not await store.has("batch_1.output")

    async def test_a_list_at_the_limit_runs(self, step: FakeStep) -> None:
        result, _, _ = await _run(_node(concurrency=5), ["a"] * BATCH_MAX_ITEMS)
        assert result.status == NodeStatus.COMPLETED
        assert len(step.seen) == BATCH_MAX_ITEMS

    @pytest.mark.parametrize(("asked", "allowed"), [(1, 1), (3, 3), (50, BATCH_MAX_CONCURRENCY)])
    async def test_concurrency(self, step: FakeStep, asked: int, allowed: int) -> None:
        step.delay = 0.01
        result, _, _ = await _run(_node(concurrency=asked), list(range(12)))
        assert result.status == NodeStatus.COMPLETED
        assert step.max_in_flight == allowed

    async def test_outputs_over_the_size_limit(self, step: FakeStep) -> None:
        result, store, _ = await _run(_node(), ["big", "big", "a"])
        assert result.status == NodeStatus.FAILED
        assert "larger than" in (result.error or "")
        assert step.seen == ["big", "big"]
        assert not await store.has("batch_1.output")

    async def test_an_item_that_takes_too_long(self, step: FakeStep) -> None:
        node = _node(
            on_item_error="skip",
            step={"type": "llm", "data": {"prompt_template": "{{item}}", "timeout_ms": 50}},
        )
        result, store, _ = await _run(node, ["a", "slow"])
        assert result.status == NodeStatus.COMPLETED
        assert await store.get("batch_1.errors") == [{"index": 1, "error": "timed out after 0s"}]


class TestFailedItems:
    async def test_stop_fails_the_step_at_the_first_failure(self, step: FakeStep) -> None:
        result, store, context = await _run(_node(), ["a", "bad", "c", "d"])
        assert result.status == NodeStatus.FAILED
        assert result.error == "Item 1 failed: no good"
        assert step.seen == ["a", "bad"]
        # Usage is what ran: two items, not four.
        assert context.usage_tracker.tokens == 20
        assert not await store.has("batch_1.output")

    async def test_skip_records_the_failure_and_goes_on(self, step: FakeStep) -> None:
        result, store, context = await _run(_node(on_item_error="skip"), ["a", "bad", "c"])
        assert result.status == NodeStatus.COMPLETED
        assert await store.get("batch_1.output") == ["0:a", None, "2:c"]
        assert await store.get("batch_1.errors") == [{"index": 1, "error": "no good"}]
        assert await store.get("batch_1.failed_count") == 1
        assert context.usage_tracker.tokens == 30

    async def test_skip_with_every_item_failing_fails_the_step(self, step: FakeStep) -> None:
        result, _, _ = await _run(_node(on_item_error="skip"), ["bad", "bad"])
        assert result.status == NodeStatus.FAILED
        assert result.error == "All 2 items failed. First error (item 0): no good"


class TestCancellation:
    async def test_cancel_signal_stops_before_the_next_item(self, step: FakeStep) -> None:
        cancel = asyncio.Event()
        context = _context(cancel_event=cancel)
        step.delay = 0.01

        async def cancel_soon() -> None:
            await step.started.wait()
            cancel.set()

        asyncio.get_running_loop().create_task(cancel_soon())
        result, store, _ = await _run(_node(), ["a", "b", "c"], context)
        assert result.status == NodeStatus.FAILED
        assert result.error == "The run was cancelled"
        assert step.seen == ["a"]
        assert context.usage_tracker.tokens == 10
        assert not await store.has("batch_1.output")

    async def test_cancelling_the_step_cancels_items_in_progress(self, step: FakeStep) -> None:
        task = asyncio.get_running_loop().create_task(_run(_node(concurrency=2), ["slow", "slow"]))
        while step.in_flight < 2:
            await asyncio.sleep(0.005)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert step.in_flight == 0

    async def test_a_run_closed_elsewhere_stops(self, step: FakeStep) -> None:
        answers = iter([True, False])

        async def still_owned() -> bool:
            return next(answers)

        result, _, _ = await _run(_node(), ["a", "b", "c"], _context(still_owned=still_owned))
        assert result.status == NodeStatus.FAILED
        assert "closed" in (result.error or "")
        assert step.seen == ["a"]


class TestTheStepsOwnTimeLimit:
    """The engine cuts a step off at its timeout, and the step then has no
    output: every item that ran was paid for and none is kept. The step
    ends itself a little earlier, by its own rules."""

    @staticmethod
    def _timed(timeout_ms: int, **data: Any) -> WorkflowNodeDef:
        node = _node(**data)
        node.timeout_ms = timeout_ms
        return node

    def test_the_limit_is_a_little_before_the_timeout(self) -> None:
        assert iteration_node.own_time_limit(self._timed(600_000)) == 595.0
        assert iteration_node.own_time_limit(self._timed(1000)) == 0.9

    async def test_skip_completes_with_the_unfinished_items_as_timed_out(
        self, step: FakeStep
    ) -> None:
        step.delay = 0.1
        rows = list("abcdefghij")
        result, store, context = await _run(self._timed(600, on_item_error="skip"), rows)
        assert result.status == NodeStatus.COMPLETED, result.error
        outputs = await store.get("batch_1.output")
        errors = await store.get("batch_1.errors")
        done = [index for index, output in enumerate(outputs) if output is not None]
        # About five of the ten fit (fewer on a busy machine), in order.
        assert done == list(range(len(done))) and 1 <= len(done) <= 6
        # The item in progress was cancelled, the ones after it never started.
        assert errors[0] == {
            "index": len(done),
            "error": "Timed out: cancelled when the step's timeout of 0.6s was reached",
        }
        assert [e["index"] for e in errors] == list(range(len(done), 10))
        assert {e["error"] for e in errors[1:]} == {
            "Timed out: not started before the step's timeout of 0.6s was reached"
        }
        assert await store.get("batch_1.count") == 10
        assert await store.get("batch_1.failed_count") == len(errors)
        assert f"Ran {len(done)} of 10 items" in str(result.output)
        assert step.in_flight == 0
        # Usage is what ran.
        assert context.usage_tracker.tokens == 10 * len(done)

    async def test_an_item_that_failed_before_the_limit_keeps_its_own_error(
        self, step: FakeStep
    ) -> None:
        step.delay = 0.1
        result, store, _ = await _run(
            self._timed(600, on_item_error="skip"), ["a", "bad", *"cdefghij"]
        )
        assert result.status == NodeStatus.COMPLETED, result.error
        errors = {e["index"]: e["error"] for e in await store.get("batch_1.errors")}
        assert errors[1] == "no good"
        assert errors[9].startswith("Timed out: not started")
        assert "1 failed and were skipped" in str(result.output)

    async def test_stop_fails_and_says_how_many_items_completed(self, step: FakeStep) -> None:
        step.delay = 0.1
        result, store, _ = await _run(self._timed(600), list("abcdefghij"))
        assert result.status == NodeStatus.FAILED
        assert result.error is not None
        assert result.error.startswith("The step's timeout of 0.6s was reached after ")
        assert " of 10 items completed" in result.error
        assert len(step.seen) < 10
        assert not await store.has("batch_1.output")
        assert step.in_flight == 0

    async def test_skip_with_nothing_finished_fails(self, step: FakeStep) -> None:
        result, _, _ = await _run(self._timed(100, on_item_error="skip"), ["slow", "slow"])
        assert result.status == NodeStatus.FAILED
        assert result.error is not None
        assert result.error.startswith("All 2 items failed. First error (item 0): Timed out: cancelled")

    async def test_the_engine_keeps_the_finished_items(self, step: FakeStep) -> None:
        """Through the engine, whose own timeout would have left nothing."""
        step.delay = 0.1
        blueprint = _blueprint(
            {
                "items": "{{input.rows}}",
                "on_item_error": "skip",
                "timeout_ms": 600,
                "step": {"type": "llm", "data": {"prompt_template": "{{item}}"}},
            }
        )
        blueprint["nodes"][2]["data"] = {"output_mapping": {"answers": "batch_1.output"}}
        engine = WorkflowEngine(run_id="r", user_id="runner", workflow_id="wf")
        events = [
            event
            async for event in engine.execute_streaming(
                parse_blueprint(blueprint), inputs={"rows": list("abcdefghij")}
            )
        ]
        name, data = events[-1]
        assert name == "run_completed", data
        assert data["outputs"]["answers"][0] == "a"
        assert data["outputs"]["answers"][-1] is None

    async def test_a_loop_fails_and_says_how_many_rounds_completed(self, step: FakeStep) -> None:
        from fim_one.core.workflow.iteration_node import LoopExecutor

        step.delay = 0.1
        node = WorkflowNodeDef(
            id="loop_1",
            type=NodeType.LOOP,
            data={"max_iterations": 10, "step": {"type": "llm", "data": {}}},
            timeout_ms=600,
        )
        result = await LoopExecutor().execute(node, VariableStore(), _context())
        assert result.status == NodeStatus.FAILED
        import re

        told = re.fullmatch(
            r"The step's timeout of 0\.6s was reached after (\d) of 10 rounds completed; "
            r"round (\d) was cancelled\.",
            result.error or "",
        )
        assert told is not None, result.error
        assert told.group(1) == told.group(2) and 1 <= int(told.group(1)) <= 6
        assert step.in_flight == 0


class TestAnExecutorThatRaises:
    """An item that fails returns a failure. An executor that raises has
    broken: the step fails, and the items beside it are cancelled, not
    left running behind a step that is over."""

    class _Raising:
        def __init__(self) -> None:
            self.started = 0
            self.finished = 0
            self.cancelled = 0

        async def execute(
            self, node: WorkflowNodeDef, store: VariableStore, context: ExecutionContext
        ) -> NodeResult:
            self.started += 1
            if await store.get("item") == "boom":
                await asyncio.sleep(0.01)
                raise RuntimeError("boom")
            try:
                await asyncio.sleep(0.3)
            except asyncio.CancelledError:
                self.cancelled += 1
                raise
            self.finished += 1
            await store.set(f"{node.id}.output", "x")
            return NodeResult(node_id=node.id, status=NodeStatus.COMPLETED)

    @pytest.mark.parametrize("mode", ["stop", "skip"])
    async def test_the_other_items_in_progress_are_cancelled(
        self, monkeypatch: pytest.MonkeyPatch, mode: str
    ) -> None:
        held = self._Raising()
        monkeypatch.setattr(iteration_node, "get_executor", lambda node_type: held)
        with pytest.raises(RuntimeError, match="boom"):
            await _run(_node(concurrency=5, on_item_error=mode), ["boom", *range(39)])
        at_the_end = (held.started, held.finished, held.cancelled)
        await asyncio.sleep(0.5)
        # Five started; the four beside the one that raised were cancelled,
        # and nothing started or finished after the step was over.
        assert at_the_end == (5, 0, 4)
        assert (held.started, held.finished, held.cancelled) == at_the_end

    async def test_the_engine_fails_the_step_with_the_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        held = self._Raising()
        monkeypatch.setattr(iteration_node, "get_executor", lambda node_type: held)
        blueprint = _blueprint(
            {"items": "{{input.rows}}", "concurrency": 3, "step": {"type": "llm", "data": {}}}
        )
        engine = WorkflowEngine(run_id="r", user_id="runner", workflow_id="wf")
        events = [
            event
            async for event in engine.execute_streaming(
                parse_blueprint(blueprint), inputs={"rows": ["boom", 1, 2, 3]}
            )
        ]
        assert events[-1][0] == "run_failed"
        (failed,) = [data for name, data in events if name == "node_failed"]
        assert failed["error"] == "boom"
        assert (held.finished, held.cancelled) == (0, 2)

    async def test_an_item_that_fails_in_skip_mode_cancels_nothing(self, step: FakeStep) -> None:
        step.delay = 0.02
        result, store, _ = await _run(
            _node(concurrency=3, on_item_error="skip"), ["a", "bad", "c", "d", "e"]
        )
        assert result.status == NodeStatus.COMPLETED
        assert await store.get("batch_1.output") == ["0:a", None, "2:c", "3:d", "4:e"]


class TestWaiting:
    async def test_a_held_step_cannot_wait_for_a_person(self, step: FakeStep) -> None:
        context = _context(can_suspend=True, suspensions={"batch_1": {"confirmation_id": "old"}})
        result, _, _ = await _run(_node(), ["a", "wait", "c"], context)
        assert result.status == NodeStatus.FAILED
        assert result.error == (
            "Item 1 failed: a step run for each item cannot wait for a person"
        )
        # The held step is told so, and is not handed an earlier request.
        assert all(c.can_suspend is False and c.suspensions == {} for c in step.contexts)
        # The run's own context is untouched.
        assert context.can_suspend is True
        assert context.suspensions == {"batch_1": {"confirmation_id": "old"}}

    async def test_a_confirmed_connector_action_is_refused_not_asked(self) -> None:
        """The real connector path: with nobody to ask, the action is not run."""
        from types import SimpleNamespace

        from fim_one.core.assembly.principal import CallContext, provisional_principal
        from fim_one.core.workflow.nodes import _confirmed

        context = _context(can_suspend=False, db_session_factory=lambda: None)
        outcome = await _confirmed(
            WorkflowNodeDef(id="batch_1", type=NodeType.CONNECTOR),
            context,
            CallContext(principal=provisional_principal("runner"), binding=None, entry="x"),
            SimpleNamespace(id="c", name="CRM"),
            SimpleNamespace(id="a", name="delete", requires_confirmation=True),
            {},
            0.0,
        )
        assert isinstance(outcome, NodeResult)
        assert outcome.status == NodeStatus.FAILED
        assert "requires confirmation" in (outcome.error or "")


class TestSecretsOfTheAuthor:
    async def _run_as(
        self, user: str, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[NodeResult, list[httpx.Request]]:
        from fim_one.core.assembly.principal import CallContext, provisional_principal
        from fim_one.core.security.encryption import encrypt_credential
        from fim_one.core.workflow.run_service import author_env_vars, workflow_binding
        from fim_one.db.models.workflow import Workflow

        sent: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return httpx.Response(200, text="ok")

        monkeypatch.setattr(http_node, "resolve_and_check", lambda hostname: None)
        monkeypatch.setattr(
            http_node,
            "_client",
            lambda timeout: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        workflow = Workflow(id="wf", user_id="author", name="x", blueprint={})
        workflow.env_vars_blob = encrypt_credential({"API_TOKEN": "s3cret"})
        call_context = CallContext(
            principal=provisional_principal(user),
            binding=workflow_binding(workflow),
            entry="workflow_node",
        )
        env_vars = author_env_vars(workflow, call_context)
        context = ExecutionContext(
            run_id="run-1", user_id=user, workflow_id="wf", env_vars=env_vars,
            call_context=call_context,
        )
        store = VariableStore(env_vars=env_vars)
        await store.set("input.rows", [1, 2])
        node = _node(
            step={
                "type": "httpRequest",
                "data": {
                    "url": "https://api.example.com/items/{{item}}",
                    "headers": [{"name": "Authorization", "value": "Bearer {{env.API_TOKEN}}"}],
                },
            }
        )
        return await IterationExecutor().execute(node, store, context), sent

    async def test_the_author_sends_the_secret_with_each_item(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        result, sent = await self._run_as("author", monkeypatch)
        assert result.status == NodeStatus.COMPLETED, result.error
        assert [str(r.url) for r in sent] == [
            "https://api.example.com/items/1",
            "https://api.example.com/items/2",
        ]
        assert all(r.headers["authorization"] == "Bearer s3cret" for r in sent)

    async def test_another_user_sends_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        result, sent = await self._run_as("subscriber", monkeypatch)
        assert result.status == NodeStatus.FAILED
        assert "{{env.API_TOKEN}}" in (result.error or "")
        assert "s3cret" not in (result.error or "")
        assert sent == []


class TestRetries:
    async def test_the_steps_retry_count_does_not_run_the_list_again(self, step: FakeStep) -> None:
        """A retry would run again the items that already went through."""
        blueprint = _blueprint(
            {
                "items": "{{input.rows}}",
                "retry_count": 3,
                "retry_delay_ms": 0,
                "step": {"type": "llm", "data": {"prompt_template": "{{item}}"}},
            }
        )
        engine = WorkflowEngine(run_id="r", user_id="runner", workflow_id="wf")
        events = [
            event
            async for event in engine.execute_streaming(
                parse_blueprint(blueprint), inputs={"rows": ["a", "bad", "c"]}
            )
        ]
        assert events[-1][0] == "run_failed"
        assert not [name for name, _ in events if name == "node_retrying"]
        assert step.seen == ["a", "bad"]

    def test_a_step_field_on_another_step_type_is_not_a_held_step(self) -> None:
        from fim_one.core.workflow.blueprint_v2 import sub_step_of

        node = {"type": "connector", "data": {"connector_id": "c-1", "step": {"type": "llm"}}}
        assert sub_step_of(node) is None
        assert sub_step_of({"type": "loop", "data": {"step": {"type": "llm", "data": {}}}})


class TestInARun:
    async def test_the_engine_runs_it_between_start_and_end(self, step: FakeStep) -> None:
        blueprint = _blueprint(
            {
                "items": "{{input.rows}}",
                "step": {"type": "llm", "data": {"prompt_template": "{{item}}!"}},
            }
        )
        blueprint["nodes"][2]["data"] = {"output_mapping": {"answers": "batch_1.output"}}
        engine = WorkflowEngine(run_id="r", user_id="runner", workflow_id="wf")
        events = [
            event
            async for event in engine.execute_streaming(
                parse_blueprint(blueprint), inputs={"rows": ["a", "b"]}
            )
        ]
        failures = [d for n, d in events if n == "node_failed"]
        assert failures == []
        name, data = events[-1]
        assert name == "run_completed", data
        assert data["outputs"] == {"answers": ["a!", "b!"]}


class _Spending:
    """A held step that uses 50 tokens per item, on the run's own tracker."""

    def __init__(self) -> None:
        self.seen: list[Any] = []
        # Holds each item until this many have started.
        self.together: asyncio.Barrier | None = None

    async def execute(
        self, node: WorkflowNodeDef, store: VariableStore, context: ExecutionContext
    ) -> NodeResult:
        self.seen.append(await store.get("index"))
        if self.together is not None:
            await self.together.wait()
        await asyncio.sleep(0.01)
        await context.usage_tracker.record(
            {"prompt_tokens": 50, "completion_tokens": 0, "total_tokens": 50}
        )
        await store.set(f"{node.id}.output", "ok")
        return NodeResult(node_id=node.id, status=NodeStatus.COMPLETED)


class TestQuotaBetweenItems:
    """The run was admitted once. A list of 100 items can spend many times
    what was left of the quota then, so it is looked at before each item."""

    @pytest.fixture
    def spending(self, monkeypatch: pytest.MonkeyPatch) -> _Spending:
        held = _Spending()
        monkeypatch.setattr(iteration_node, "get_executor", lambda node_type: held)
        return held

    @staticmethod
    def _quota(monkeypatch: pytest.MonkeyPatch, used: int, cap: int) -> list[str]:
        from fim_one.core.assembly import quota
        from fim_one.core.assembly.quota import QuotaStatus

        readings: list[str] = []

        async def status(user_id: str, **_: Any) -> QuotaStatus:
            readings.append(user_id)
            return QuotaStatus(used=used, cap=cap)

        monkeypatch.setattr(quota, "quota_status", status)
        return readings

    @staticmethod
    def _tracked() -> ExecutionContext:
        from fim_one.core.model.usage import UsageTracker

        return _context(usage_tracker=UsageTracker())

    @pytest.mark.parametrize("mode", ["stop", "skip"])
    async def test_no_item_starts_once_the_quota_is_used_up(
        self, spending: _Spending, monkeypatch: pytest.MonkeyPatch, mode: str
    ) -> None:
        readings = self._quota(monkeypatch, used=900, cap=1000)
        context = self._tracked()
        result, store, _ = await _run(_node(on_item_error=mode), list(range(100)), context)
        assert result.status == NodeStatus.FAILED
        assert result.error == (
            "The token quota was used up (token_quota_exceeded) after 2 of 100 items "
            "completed; the rest were not run."
        )
        # 100 tokens were left: two items of 50, not a hundred.
        assert spending.seen == [0, 1]
        assert context.usage_tracker.get_summary().total_tokens == 100
        # Read once, when the step started.
        assert readings == ["runner"]
        assert not await store.has("batch_1.output")

    async def test_items_in_progress_finish(
        self, spending: _Spending, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The first item to finish uses up what is left.
        self._quota(monkeypatch, used=960, cap=1000)
        spending.together = asyncio.Barrier(5)
        context = self._tracked()
        result, _, _ = await _run(_node(concurrency=5), list(range(100)), context)
        assert result.status == NodeStatus.FAILED
        assert "token_quota_exceeded" in (result.error or "")
        # The first five started together; none after them.
        assert sorted(spending.seen) == [0, 1, 2, 3, 4]

    async def test_a_quota_already_used_up_runs_nothing(
        self, spending: _Spending, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._quota(monkeypatch, used=1000, cap=1000)
        result, _, _ = await _run(_node(), [1, 2, 3], self._tracked())
        assert result.status == NodeStatus.FAILED
        assert "after 0 of 3 items" in (result.error or "")
        assert spending.seen == []

    async def test_no_cap_and_an_unreadable_quota_do_not_stop_the_list(
        self, spending: _Spending, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fim_one.core.assembly import quota

        self._quota(monkeypatch, used=10**9, cap=0)
        result, _, _ = await _run(_node(), [1, 2, 3], self._tracked())
        assert result.status == NodeStatus.COMPLETED

        async def unreadable(user_id: str, **_: Any) -> Any:
            raise RuntimeError("no backend")

        monkeypatch.setattr(quota, "quota_status", unreadable)
        result, _, _ = await _run(_node(), [1, 2, 3], self._tracked())
        assert result.status == NodeStatus.COMPLETED

    async def test_a_loop_stops_between_rounds(
        self, spending: _Spending, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fim_one.core.workflow.iteration_node import LoopExecutor

        self._quota(monkeypatch, used=900, cap=1000)
        context = self._tracked()
        node = WorkflowNodeDef(
            id="loop_1",
            type=NodeType.LOOP,
            data={"max_iterations": 10, "step": {"type": "llm", "data": {}}},
        )
        result = await LoopExecutor().execute(node, VariableStore(), context)
        assert result.status == NodeStatus.FAILED
        assert result.error == (
            "The token quota was used up (token_quota_exceeded) after 2 of 10 rounds "
            "completed; the rest were not run."
        )
        assert spending.seen == [0, 1]
