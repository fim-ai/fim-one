"""Variable Aggregator step: bring several variables together.

After a branch only one path has run, so only one of its variables has a
value; this step gives what follows one name to read whichever it was.
"""

from __future__ import annotations

import time
from typing import Any

from .nodes import _MISSING, _lookup_variable, _ms_since, _store_output
from .types import ExecutionContext, NodeResult, NodeStatus, WorkflowNodeDef
from .variable_store import VariableStore


def _has_value(value: Any) -> bool:
    return value is not _MISSING and value is not None and value != ""


class VariableAggregatorExecutor:
    """Take the first, all, or a named set of the listed variables.

    Node data: ``mode`` (``first``, ``list`` or ``object``) and ``sources``
    (``[{name, variable}]``). Environment variables are not readable here:
    the step only passes on what other steps produced.
    """

    @staticmethod
    def output_schema() -> list[dict[str, str]]:
        return [
            {"name": "output", "type": "object", "description": "The aggregated value"},
            {"name": "source", "type": "string", "description": "The variable the value came from"},
        ]

    async def execute(
        self,
        node: WorkflowNodeDef,
        store: VariableStore,
        context: ExecutionContext,
    ) -> NodeResult:
        t0 = time.time()
        mode = node.data.get("mode") or "first"
        sources = [
            source
            for source in node.data.get("sources") or []
            if isinstance(source, dict) and str(source.get("variable") or "").strip()
        ]
        if not sources:
            return NodeResult(
                node_id=node.id,
                status=NodeStatus.FAILED,
                error="Variable Aggregator step has no variables to read",
                duration_ms=_ms_since(t0),
            )
        snapshot = await store.snapshot_safe()
        values = [
            (str(source["variable"]).strip(), _lookup_variable(snapshot, str(source["variable"])))
            for source in sources
        ]

        output: Any
        taken_from = ""
        if mode == "list":
            output = [value for _, value in values if _has_value(value)]
        elif mode == "object":
            output = {
                str(source.get("name") or ""): (value if _has_value(value) else None)
                for source, (_, value) in zip(sources, values, strict=True)
            }
        else:
            output = None
            for variable, value in values:
                if _has_value(value):
                    output, taken_from = value, variable
                    break

        await _store_output(node, store, output)
        await store.set(f"{node.id}.source", taken_from)
        return NodeResult(
            node_id=node.id,
            status=NodeStatus.COMPLETED,
            output=output,
            duration_ms=_ms_since(t0),
        )
