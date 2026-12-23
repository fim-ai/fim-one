"""Text step: template, split, join, replace, truncate and JSON parsing.

No model and no pattern matching: every operation takes time in proportion
to the text, which is held to :data:`TEXT_MAX_CHARS`. The length of a
result is worked out before the result is built: a short template can
refer to a long value many times over.
"""

from __future__ import annotations

import json
import time
from typing import Any

from .limits import TEXT_MAX_CHARS, TEXT_MAX_PARTS
from .nodes import _as_text, _ms_since, _StepFailed, _store_output, strict_json
from .types import ExecutionContext, NodeResult, NodeStatus, WorkflowNodeDef
from .variable_store import VARIABLE_REFERENCE, VariableStore, _lookup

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


def _filled_length(value: Any, placeholder: int) -> int:
    """Characters a reference takes once filled in, as ``interpolate`` fills it."""
    if value is None:
        return placeholder  # left as written
    if isinstance(value, str):
        return len(value)
    try:
        return len(json.dumps(value, ensure_ascii=False))
    except (TypeError, ValueError):
        return len(str(value))


async def _filled(store: VariableStore, written: str) -> str:
    """*written* with its references filled in, at most :data:`TEXT_MAX_CHARS` long.

    Refused before it is built when it would be longer.
    """
    variables = await store.snapshot()
    length = len(written)
    lengths: dict[str, int] = {}
    for reference in VARIABLE_REFERENCE.finditer(written):
        name = reference.group(1)
        placeholder = reference.end() - reference.start()
        if name not in lengths:
            lengths[name] = _filled_length(_lookup(variables, name, None), placeholder)
        length += lengths[name] - placeholder
        if length > TEXT_MAX_CHARS:
            raise _StepFailed(
                f"The text would be more than {TEXT_MAX_CHARS} characters long with its "
                f"variables filled in; a Text step handles at most {TEXT_MAX_CHARS}"
            )
    return _within_limit(await store.interpolate(written))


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
            separator = _separator(str(data.get("separator") or ""), "\n")
            joined_length = sum(map(len, parts)) + len(separator) * max(len(parts) - 1, 0)
            if joined_length > TEXT_MAX_CHARS:
                raise _StepFailed(
                    f"The text would be {joined_length} characters long after joining; a "
                    f"Text step handles at most {TEXT_MAX_CHARS}"
                )
            return separator.join(parts)

        text = await _filled(store, written)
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
            replacement = await _filled(store, str(data.get("replacement") or ""))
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
                return strict_json(text)
            except ValueError as invalid:
                raise _StepFailed(f"The input is not valid JSON: {invalid}") from None
            except RecursionError:
                raise _StepFailed(
                    "The input is not valid JSON: it is nested too deeply to read"
                ) from None
        raise _StepFailed(f"Unknown text operation: {operation}")


def _within_limit(text: str) -> str:
    if len(text) > TEXT_MAX_CHARS:
        raise _StepFailed(
            f"The text is {len(text)} characters long; a Text step handles at most {TEXT_MAX_CHARS}"
        )
    return text
