"""Text step: template, split, join, replace, truncate and JSON parsing.

No model and no pattern matching: every operation takes time in proportion
to the text, which is held to :data:`TEXT_MAX_CHARS`.
"""

from __future__ import annotations

import json
import time
from typing import Any

from .limits import TEXT_MAX_CHARS, TEXT_MAX_PARTS
from .nodes import _as_text, _ms_since, _StepFailed, _store_output
from .types import ExecutionContext, NodeResult, NodeStatus, WorkflowNodeDef
from .variable_store import VARIABLE_REFERENCE, VariableStore

_NO_VALUE = object()


def _separator(written: str, default: str) -> str:
    """The separator as meant: ``\\n`` and ``\\t`` typed into the field."""
    if not written:
        return default
    return written.replace("\\n", "\n").replace("\\t", "\t")


async def _list(store: VariableStore, written: str) -> list[Any]:
    reference = VARIABLE_REFERENCE.fullmatch(written.strip())
    value: Any
    if reference:
        value = await store.resolve(reference.group(1), _NO_VALUE)
        if value is _NO_VALUE or value is None:
            raise _StepFailed(
                f"The input refers to {{{{{reference.group(1)}}}}}, which has no value in this run"
            )
    else:
        value = await store.interpolate(written)
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            raise _StepFailed("Join needs a list; the input is text that is not JSON") from None
    if not isinstance(value, (list, tuple)):
        raise _StepFailed(f"Join needs a list; the input is {type(value).__name__}")
    return list(value)


class TextProcessExecutor:
    """Run one text operation on the step's ``input``.

    Node data: ``operation``, ``input`` and the operation's own fields
    (``separator``, ``search`` and ``replacement``, ``max_length``).
    """

    @staticmethod
    def output_schema() -> list[dict[str, str]]:
        return [
            {"name": "output", "type": "object", "description": "Text, a list of parts, or parsed JSON"},
        ]

    async def execute(
        self,
        node: WorkflowNodeDef,
        store: VariableStore,
        context: ExecutionContext,
    ) -> NodeResult:
        t0 = time.time()
        try:
            output = await self._run(node.data, store)
        except _StepFailed as failed:
            return NodeResult(
                node_id=node.id,
                status=NodeStatus.FAILED,
                error=failed.detail,
                duration_ms=_ms_since(t0),
            )
        await _store_output(node, store, output)
        preview = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False, default=str)
        return NodeResult(
            node_id=node.id,
            status=NodeStatus.COMPLETED,
            output=preview[:500],
            duration_ms=_ms_since(t0),
        )

    async def _run(self, data: dict[str, Any], store: VariableStore) -> Any:
        operation = data.get("operation") or "template"
        written = str(data.get("input") or "")

        if operation == "join":
            if not written.strip():
                raise _StepFailed("Text step has no input")
            parts = [_as_text(part) for part in await _list(store, written)]
            joined = _separator(str(data.get("separator") or ""), "\n").join(parts)
            return _within_limit(joined)

        text = _within_limit(await store.interpolate(written))
        if operation == "template":
            return text
        if operation == "split":
            parts = text.split(_separator(str(data.get("separator") or ""), "\n"))
            if len(parts) > TEXT_MAX_PARTS:
                raise _StepFailed(
                    f"The text splits into {len(parts)} parts; a Text step returns at most "
                    f"{TEXT_MAX_PARTS}"
                )
            return parts
        if operation == "replace":
            search = str(data.get("search") or "")
            if not search:
                raise _StepFailed("Replace has no text to search for")
            replacement = await store.interpolate(str(data.get("replacement") or ""))
            # Judged before the text is built: it can be far longer than both.
            grown = len(text) + text.count(search) * (len(replacement) - len(search))
            if grown > TEXT_MAX_CHARS:
                raise _StepFailed(
                    f"The text would be {grown} characters long after replacing; a Text "
                    f"step handles at most {TEXT_MAX_CHARS}"
                )
            return text.replace(search, replacement)
        if operation == "truncate":
            try:
                max_length = int(data.get("max_length") or 0)
            except (TypeError, ValueError):
                max_length = 0
            if max_length <= 0:
                raise _StepFailed("Truncate has no maximum length")
            return text[:max_length]
        if operation == "json_parse":
            try:
                return json.loads(text)
            except ValueError as invalid:
                raise _StepFailed(f"The input is not valid JSON: {invalid}") from None
        raise _StepFailed(f"Unknown text operation: {operation}")


def _within_limit(text: str) -> str:
    if len(text) > TEXT_MAX_CHARS:
        raise _StepFailed(
            f"The text is {len(text)} characters long; a Text step handles at most {TEXT_MAX_CHARS}"
        )
    return text
