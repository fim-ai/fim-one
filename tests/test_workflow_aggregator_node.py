"""Variable Aggregator workflow step."""

from __future__ import annotations

from typing import Any

import pytest

from fim_one.core.workflow.blueprint_v2 import BlueprintSchemaError, normalize_for_save
from fim_one.core.workflow.engine import WorkflowEngine
from fim_one.core.workflow.limits import AGGREGATOR_MAX_SOURCES
from fim_one.core.workflow.nodes import get_executor
from fim_one.core.workflow.parser import parse_blueprint
from fim_one.core.workflow.types import (
    ExecutionContext,
    NodeResult,
    NodeStatus,
    NodeType,
    WorkflowNodeDef,
)
from fim_one.core.workflow.variable_store import VariableStore


def _blueprint(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": 2,
        "nodes": [
            {"id": "start_1", "type": "start", "position": {"x": 0, "y": 0}, "data": {}},
            {"id": "agg_1", "type": "variableAggregator", "position": {"x": 1, "y": 0},
             "data": data},
            {"id": "end_1", "type": "end", "position": {"x": 2, "y": 0}, "data": {}},
        ],
        "edges": [
            {"id": "e1", "source": "start_1", "target": "agg_1"},
            {"id": "e2", "source": "agg_1", "target": "end_1"},
        ],
        "viewport": {"x": 0, "y": 0, "zoom": 1},
    }


async def _run(
    data: dict[str, Any], variables: dict[str, Any], env: dict[str, str] | None = None
) -> tuple[NodeResult, VariableStore]:
    store = VariableStore(env_vars=env)
    await store.set_many(variables)
    node = WorkflowNodeDef(id="agg_1", type=NodeType.VARIABLE_AGGREGATOR, data=data)
    context = ExecutionContext(run_id="r", user_id="runner", workflow_id="wf")
    return await get_executor(NodeType.VARIABLE_AGGREGATOR).execute(node, store, context), store


class TestSaving:
    def test_accepted(self) -> None:
        normalize_for_save(_blueprint({}))
        normalize_for_save(
            _blueprint({"mode": "first", "sources": [{"variable": "{{a.output}}"}, {"variable": ""}]})
        )
        normalize_for_save(
            _blueprint({"mode": "object", "sources": [{"name": "a", "variable": "{{a.output}}"}]})
        )

    @pytest.mark.parametrize(
        ("data", "field"),
        [
            ({"mode": "merge"}, "mode"),
            ({"mode": "object", "sources": [{"name": "", "variable": "{{a.output}}"}]}, "sources"),
            ({"mode": "object", "sources": [{"name": "1a", "variable": "x"}]}, "sources"),
            (
                {"mode": "object", "sources": [{"name": "a", "variable": "x"},
                                               {"name": "a", "variable": "y"}]},
                "sources",
            ),
            (
                {"sources": [{"variable": "x"}] * (AGGREGATOR_MAX_SOURCES + 1)},
                "sources",
            ),
            ({"sources": [{"variable": "x", "extra": 1}]}, "sources.0.extra"),
        ],
    )
    def test_refusal_names_the_step_and_the_field(self, data: dict[str, Any], field: str) -> None:
        with pytest.raises(BlueprintSchemaError) as refused:
            normalize_for_save(_blueprint(data))
        assert [(e["node_id"], e["loc"]) for e in refused.value.errors] == [
            ("agg_1", f"nodes.1.data.{field}")
        ]


class TestRunning:
    async def test_first_takes_the_branch_that_ran(self) -> None:
        result, store = await _run(
            {"sources": [{"variable": "{{llm_a.output}}"}, {"variable": "{{llm_b.output}}"}],
             "output_variable": "answer"},
            {"llm_b.output": "from b"},
        )
        assert result.status == NodeStatus.COMPLETED
        assert await store.get("agg_1.output") == "from b"
        assert await store.get("agg_1.answer") == "from b"
        assert await store.get("agg_1.source") == "{{llm_b.output}}"

    async def test_first_skips_empty_text_and_keeps_zero_and_false(self) -> None:
        result, store = await _run(
            {"sources": [{"variable": "a.output"}, {"variable": "b.output"}, {"variable": "c.output"}]},
            {"a.output": "", "b.output": 0, "c.output": "later"},
        )
        assert result.status == NodeStatus.COMPLETED
        assert await store.get("agg_1.output") == 0

    async def test_first_with_no_value_anywhere(self) -> None:
        result, store = await _run({"sources": [{"variable": "{{a.output}}"}]}, {})
        assert result.status == NodeStatus.COMPLETED
        assert await store.get("agg_1.output") is None
        assert await store.get("agg_1.source") == ""

    async def test_list(self) -> None:
        _, store = await _run(
            {"mode": "list",
             "sources": [{"variable": "{{a.output}}"}, {"variable": "{{b.output}}"},
                         {"variable": "{{c.output.items.0}}"}]},
            {"a.output": "x", "c.output": {"items": [7]}},
        )
        assert await store.get("agg_1.output") == ["x", 7]

    async def test_object(self) -> None:
        _, store = await _run(
            {"mode": "object",
             "sources": [{"name": "summary", "variable": "{{a.output}}"},
                         {"name": "score", "variable": "{{b.output}}"}]},
            {"a.output": "short"},
        )
        assert await store.get("agg_1.output") == {"summary": "short", "score": None}

    async def test_no_sources(self) -> None:
        result, _ = await _run({"sources": [{"variable": "  "}]}, {})
        assert result.status == NodeStatus.FAILED
        assert "no variables" in (result.error or "")

    async def test_environment_variables_are_not_readable(self) -> None:
        """Whoever runs it: the step passes on step outputs, never the author's secrets."""
        result, store = await _run(
            {"mode": "list", "sources": [{"variable": "{{env.API_TOKEN}}"}, {"variable": "env.API_TOKEN"}]},
            {},
            env={"API_TOKEN": "s3cret"},
        )
        assert result.status == NodeStatus.COMPLETED
        assert await store.get("agg_1.output") == []

    async def test_after_a_branch_in_a_run(self) -> None:
        blueprint = {
            "schema_version": 2,
            "nodes": [
                {"id": "start_1", "type": "start", "position": {"x": 0, "y": 0}, "data": {}},
                {"id": "branch_1", "type": "conditionBranch", "position": {"x": 1, "y": 0},
                 "data": {"conditions": [{"id": "big", "variable": "input.n", "operator": ">",
                                          "value": 10}]}},
                {"id": "big_1", "type": "variableAggregator", "position": {"x": 2, "y": 0},
                 "data": {"sources": [{"variable": "input.big_text"}]}},
                {"id": "small_1", "type": "variableAggregator", "position": {"x": 2, "y": 1},
                 "data": {"sources": [{"variable": "input.small_text"}]}},
                {"id": "agg_1", "type": "variableAggregator", "position": {"x": 3, "y": 0},
                 "data": {"sources": [{"variable": "{{big_1.output}}"},
                                      {"variable": "{{small_1.output}}"}]}},
                {"id": "end_1", "type": "end", "position": {"x": 4, "y": 0},
                 "data": {"output_mapping": {"answer": "agg_1.output"}}},
            ],
            "edges": [
                {"id": "e1", "source": "start_1", "target": "branch_1"},
                {"id": "e2", "source": "branch_1", "target": "big_1", "sourceHandle": "condition-big"},
                {"id": "e3", "source": "branch_1", "target": "small_1",
                 "sourceHandle": "source-default"},
                {"id": "e4", "source": "big_1", "target": "agg_1"},
                {"id": "e5", "source": "small_1", "target": "agg_1"},
                {"id": "e6", "source": "agg_1", "target": "end_1"},
            ],
            "viewport": {"x": 0, "y": 0, "zoom": 1},
        }
        for n, expected in ((50, "BIG"), (1, "small")):
            engine = WorkflowEngine(run_id="r", user_id="runner", workflow_id="wf")
            events = [
                event
                async for event in engine.execute_streaming(
                    parse_blueprint(normalize_for_save(blueprint)),
                    inputs={"n": n, "big_text": "BIG", "small_text": "small"},
                )
            ]
            name, data = events[-1]
            assert name == "run_completed", events
            assert data["outputs"] == {"answer": expected}
