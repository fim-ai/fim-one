"""Loop workflow step: one held step run round after round."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from fim_one.core.workflow import iteration_node
from fim_one.core.workflow.blueprint_v2 import BlueprintSchemaError, normalize_for_save
from fim_one.core.workflow.import_resolver import _extract_references
from fim_one.core.workflow.iteration_node import LoopExecutor
from fim_one.core.workflow.limits import LOOP_DEFAULT_ITERATIONS, LOOP_MAX_ITERATIONS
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
    """Each round returns the next of ``answers`` (the last one from then on)."""

    def __init__(self) -> None:
        self.answers: list[Any] = ["draft"]
        self.prompts: list[str] = []
        self.contexts: list[ExecutionContext] = []

    async def execute(
        self, node: WorkflowNodeDef, store: VariableStore, context: ExecutionContext
    ) -> NodeResult:
        self.contexts.append(context)
        self.prompts.append(await store.interpolate(node.data.get("prompt_template", "")))
        if isinstance(context.usage_tracker, _Usage):
            context.usage_tracker.tokens += 10
        answer = self.answers[min(len(self.prompts), len(self.answers)) - 1]
        if answer == "FAIL":
            return NodeResult(node_id=node.id, status=NodeStatus.FAILED, error="no good")
        if answer == "WAIT":
            return NodeResult(node_id=node.id, status=NodeStatus.WAITING, suspension={})
        if answer == "BIG":
            answer = "x" * 1_100_000
        await store.set(f"{node.id}.output", answer)
        return NodeResult(node_id=node.id, status=NodeStatus.COMPLETED, output="ok")


@pytest.fixture
def step(monkeypatch: pytest.MonkeyPatch) -> FakeStep:
    fake = FakeStep()
    monkeypatch.setattr(iteration_node, "get_executor", lambda node_type: fake)
    return fake


def _node(**data: Any) -> WorkflowNodeDef:
    data.setdefault(
        "step", {"type": "llm", "data": {"prompt_template": "{{index}}|{{previous}}|{{input.topic}}"}}
    )
    return WorkflowNodeDef(id="loop_1", type=NodeType.LOOP, data=data)


def _context(**kwargs: Any) -> ExecutionContext:
    kwargs.setdefault("usage_tracker", _Usage())
    return ExecutionContext(run_id="run-1", user_id="runner", workflow_id="wf-1", **kwargs)


async def _run(
    node: WorkflowNodeDef, context: ExecutionContext | None = None
) -> tuple[NodeResult, VariableStore, ExecutionContext]:
    store = VariableStore(env_vars={"SECRET": "s3cret"})
    await store.set("input.topic", "tea")
    await store.set("input.limit", 2)
    context = context or _context()
    return await LoopExecutor().execute(node, store, context), store, context


def _blueprint(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": 2,
        "nodes": [
            {"id": "start_1", "type": "start", "position": {"x": 0, "y": 0}, "data": {}},
            {"id": "loop_1", "type": "loop", "position": {"x": 1, "y": 0}, "data": data},
            {"id": "end_1", "type": "end", "position": {"x": 2, "y": 0}, "data": {}},
        ],
        "edges": [
            {"id": "e1", "source": "start_1", "target": "loop_1"},
            {"id": "e2", "source": "loop_1", "target": "end_1"},
        ],
        "viewport": {"x": 0, "y": 0, "zoom": 1},
    }


class TestSaving:
    def test_accepted(self) -> None:
        normalize_for_save(_blueprint({}))
        normalize_for_save(
            _blueprint(
                {
                    "max_iterations": LOOP_MAX_ITERATIONS,
                    "until": {"variable": "output.done", "operator": "==", "value": True},
                    "step": {"type": "agent", "data": {"agent_id": "a-1"}},
                }
            )
        )

    @pytest.mark.parametrize(
        ("data", "field"),
        [
            ({"max_iterations": LOOP_MAX_ITERATIONS + 1}, "max_iterations"),
            ({"max_iterations": 0}, "max_iterations"),
            ({"until": {"operator": "matches"}}, "until.operator"),
            ({"until": {"variable": "output", "unknown": 1}}, "until.unknown"),
            ({"step": {"type": "loop", "data": {}}}, "step"),
            ({"step": {"type": "humanIntervention", "data": {}}}, "step"),
            ({"step": {"type": "llm", "data": {"max_tokens": 0}}}, "step.data.max_tokens"),
        ],
    )
    def test_refusal_names_the_step_and_the_field(self, data: dict[str, Any], field: str) -> None:
        with pytest.raises(BlueprintSchemaError) as refused:
            normalize_for_save(_blueprint(data))
        assert [(e["node_id"], e["loc"]) for e in refused.value.errors] == [
            ("loop_1", f"nodes.1.data.{field}")
        ]

    def test_what_the_held_step_refers_to_is_found_on_import(self) -> None:
        parsed = parse_blueprint(
            _blueprint({"step": {"type": "mcp", "data": {"server_id": "s-1", "tool_name": "t"}}})
        )
        (reference,) = _extract_references(parsed)
        assert (reference.node_id, reference.referenced_id, reference.resource_type) == (
            "loop_1",
            "s-1",
            "mcp_server",
        )


class TestRounds:
    async def test_runs_the_given_number_of_rounds_without_a_condition(self, step: FakeStep) -> None:
        step.answers = ["a", "b", "c"]
        result, store, context = await _run(_node(max_iterations=3, output_variable="final"))
        assert result.status == NodeStatus.COMPLETED, result.error
        assert step.prompts == ["0||tea", "1|a|tea", "2|b|tea"]
        assert await store.get("loop_1.output") == "c"
        assert await store.get("loop_1.final") == "c"
        assert await store.get("loop_1.outputs") == ["a", "b", "c"]
        assert await store.get("loop_1.iterations") == 3
        assert await store.get("loop_1.condition_met") is False
        assert context.usage_tracker.tokens == 30

    async def test_default_and_capped_rounds(self, step: FakeStep) -> None:
        await _run(_node())
        assert len(step.prompts) == LOOP_DEFAULT_ITERATIONS
        step.prompts.clear()
        await _run(_node(max_iterations=10_000))
        assert len(step.prompts) == LOOP_MAX_ITERATIONS

    async def test_stops_once_the_condition_is_met(self, step: FakeStep) -> None:
        step.answers = ["draft", "better", "DONE: final", "never"]
        result, store, context = await _run(
            _node(
                max_iterations=10,
                until={"variable": "output", "operator": "contains", "value": "DONE"},
            )
        )
        assert result.status == NodeStatus.COMPLETED
        assert await store.get("loop_1.iterations") == 3
        assert await store.get("loop_1.output") == "DONE: final"
        assert await store.get("loop_1.condition_met") is True
        # Usage is the three rounds that ran.
        assert context.usage_tracker.tokens == 30

    async def test_condition_on_a_field_of_the_output_and_on_the_round(self, step: FakeStep) -> None:
        step.answers = [{"done": False}, {"done": True}, {"done": True}]
        _, store, _ = await _run(
            _node(max_iterations=5, until={"variable": "output.done", "operator": "==", "value": "true"})
        )
        assert await store.get("loop_1.iterations") == 2
        step.prompts.clear()
        _, store, _ = await _run(
            _node(max_iterations=5, until={"variable": "index", "operator": ">=", "value": "{{x}}"})
        )
        # A value that is not a number never compares: the loop uses up its rounds.
        assert await store.get("loop_1.iterations") == 5
        assert await store.get("loop_1.condition_met") is False

    async def test_using_up_the_rounds_completes_with_the_condition_unmet(
        self, step: FakeStep
    ) -> None:
        result, store, _ = await _run(
            _node(max_iterations=2, until={"variable": "output", "operator": "==", "value": "x"})
        )
        assert result.status == NodeStatus.COMPLETED
        assert await store.get("loop_1.condition_met") is False
        assert "not met" in str(result.output)

    async def test_the_condition_cannot_read_environment_variables(self, step: FakeStep) -> None:
        _, store, _ = await _run(
            _node(
                max_iterations=2,
                until={"variable": "env.SECRET", "operator": "==", "value": "s3cret"},
            )
        )
        assert await store.get("loop_1.condition_met") is False

    async def test_previous_fields(self, step: FakeStep) -> None:
        step.answers = [{"score": 4}, {"score": 9}]
        node = _node(
            max_iterations=2,
            step={"type": "llm", "data": {"prompt_template": "last score {{previous.score}}"}},
        )
        await _run(node)
        assert step.prompts == ["last score {{previous.score}}", "last score 4"]


class TestFailures:
    async def test_a_failed_round_fails_the_step(self, step: FakeStep) -> None:
        step.answers = ["a", "FAIL", "c"]
        result, store, context = await _run(_node(max_iterations=3))
        assert result.status == NodeStatus.FAILED
        assert result.error == "Round 1 failed: no good"
        assert context.usage_tracker.tokens == 20
        assert not await store.has("loop_1.output")

    async def test_no_step(self, step: FakeStep) -> None:
        result, _, _ = await _run(_node(step=None))
        assert result.status == NodeStatus.FAILED
        assert "no step" in (result.error or "")

    async def test_a_held_step_cannot_wait_for_a_person(self, step: FakeStep) -> None:
        step.answers = ["WAIT"]
        context = _context(can_suspend=True)
        result, _, _ = await _run(_node(), context)
        assert result.status == NodeStatus.FAILED
        assert "cannot wait for a person" in (result.error or "")
        assert all(c.can_suspend is False for c in step.contexts)

    async def test_outputs_over_the_size_limit(self, step: FakeStep) -> None:
        step.answers = ["BIG"]
        result, _, _ = await _run(_node(max_iterations=5))
        assert result.status == NodeStatus.FAILED
        assert "larger than" in (result.error or "")
        assert len(step.prompts) == 2

    async def test_cancelling_the_run_stops_before_the_next_round(
        self, step: FakeStep, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cancel = asyncio.Event()
        original = step.execute

        async def cancel_after_first(
            node: WorkflowNodeDef, store: VariableStore, context: ExecutionContext
        ) -> NodeResult:
            result = await original(node, store, context)
            cancel.set()
            return result

        monkeypatch.setattr(step, "execute", cancel_after_first)
        result, _, context = await _run(_node(max_iterations=5), _context(cancel_event=cancel))
        assert result.status == NodeStatus.FAILED
        assert result.error == "The run was cancelled"
        assert len(step.prompts) == 1
        assert context.usage_tracker.tokens == 10
