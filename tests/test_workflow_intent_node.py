"""Intent workflow step: the model picks one of the listed intents."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from fim_one.core.workflow.blueprint_v2 import BlueprintSchemaError, normalize_for_save
from fim_one.core.workflow.engine import WorkflowEngine
from fim_one.core.workflow.limits import (
    INTENT_MAX_DESCRIPTION_CHARS,
    INTENT_MAX_INTENTS,
    INTENT_MAX_QUERY_CHARS,
)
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

INTENTS = [
    {"id": "refund", "name": "Refund", "description": "Wants money back"},
    {"id": "ship", "name": "Shipping", "description": "Asks where the parcel is"},
]


@asynccontextmanager
async def _fake_session() -> AsyncIterator[MagicMock]:
    yield MagicMock()


def _llm(answer: str | Exception) -> MagicMock:
    llm = MagicMock()
    llm.model_id = "fast"
    if isinstance(answer, Exception):
        llm.chat = AsyncMock(side_effect=answer)
    else:
        llm.chat = AsyncMock(
            return_value=SimpleNamespace(
                message=SimpleNamespace(content=answer),
                usage={"prompt_tokens": 7, "completion_tokens": 1, "total_tokens": 8},
            )
        )
    return llm


async def _run(
    data: dict[str, Any],
    answer: str | Exception = "1",
    variables: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
) -> tuple[NodeResult, VariableStore, MagicMock, MagicMock]:
    store = VariableStore(env_vars=env)
    await store.set_many({"input.q": "Where is my parcel?", **(variables or {})})
    node = WorkflowNodeDef(id="intent_1", type=NodeType.INTENT_CLASSIFIER, data=data)
    context = ExecutionContext(run_id="r", user_id="runner", workflow_id="wf")
    context.usage_tracker = MagicMock()
    context.usage_tracker.record = AsyncMock()
    llm = _llm(answer)
    with (
        patch("fim_one.db.create_session", _fake_session),
        patch("fim_one.web.deps.get_effective_fast_llm", AsyncMock(return_value=llm)),
    ):
        result = await get_executor(NodeType.INTENT_CLASSIFIER).execute(node, store, context)
    return result, store, llm, context.usage_tracker


def _data(**overrides: Any) -> dict[str, Any]:
    return {"query_template": "{{input.q}}", "intents": INTENTS, **overrides}


def _blueprint(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": 2,
        "nodes": [
            {"id": "start_1", "type": "start", "position": {"x": 0, "y": 0}, "data": {}},
            {"id": "intent_1", "type": "intentClassifier", "position": {"x": 1, "y": 0},
             "data": data},
            {"id": "end_1", "type": "end", "position": {"x": 2, "y": 0}, "data": {}},
        ],
        "edges": [
            {"id": "e1", "source": "start_1", "target": "intent_1"},
            {"id": "e2", "source": "intent_1", "target": "end_1", "sourceHandle": "source-default"},
        ],
        "viewport": {"x": 0, "y": 0, "zoom": 1},
    }


class TestSaving:
    def test_accepted(self) -> None:
        normalize_for_save(_blueprint({}))
        normalize_for_save(_blueprint(_data(instructions="Prefer Refund when in doubt.")))

    @pytest.mark.parametrize(
        ("data", "field"),
        [
            ({"intents": [{"id": "a", "name": "A"}, {"id": "a", "name": "B"}]}, "intents"),
            ({"intents": [{"id": "", "name": "A"}]}, "intents.0.id"),
            ({"intents": [{"id": "a b", "name": "A"}]}, "intents.0.id"),
            (
                {"intents": [{"id": "a", "name": "A",
                              "description": "x" * (INTENT_MAX_DESCRIPTION_CHARS + 1)}]},
                "intents.0.description",
            ),
            (
                {"intents": [{"id": f"i{n}", "name": "A"} for n in range(INTENT_MAX_INTENTS + 1)]},
                "intents",
            ),
        ],
    )
    def test_refusal_names_the_step_and_the_field(self, data: dict[str, Any], field: str) -> None:
        with pytest.raises(BlueprintSchemaError) as refused:
            normalize_for_save(_blueprint(data))
        assert [(e["node_id"], e["loc"]) for e in refused.value.errors] == [
            ("intent_1", f"nodes.1.data.{field}")
        ]


class TestChoosing:
    @pytest.mark.parametrize(
        ("answer", "handle", "name", "intent_id"),
        [
            ("2", "intent-ship", "Shipping", "ship"),
            (" 1 \n", "intent-refund", "Refund", "refund"),
            ("shipping", "intent-ship", "Shipping", "ship"),
            ("0", "source-default", "", ""),
            ("7", "source-default", "", ""),
            ("I am not sure", "source-default", "", ""),
            # Only an answer that is a whole positive number is read as one.
            ("-1", "source-default", "", ""),
            ("+1", "source-default", "", ""),
            ("1.5", "source-default", "", ""),
            ("1, 2", "source-default", "", ""),
            ("1 or 2?", "source-default", "", ""),
            # A number followed by that intent's own name, as the list shows it.
            (" 1. Refund", "intent-refund", "Refund", "refund"),
            ("#2 Shipping", "intent-ship", "Shipping", "ship"),
            ("2) shipping ", "intent-ship", "Shipping", "ship"),
            ("1: REFUND", "intent-refund", "Refund", "refund"),
            ("2 - Shipping", "source-default", "", ""),
            ("2-Shipping", "intent-ship", "Shipping", "ship"),
            # The name has to be the one of that number.
            ("1. Shipping", "source-default", "", ""),
            ("1. Refund and shipping", "source-default", "", ""),
            ("7. Refund", "source-default", "", ""),
            ("#2", "source-default", "", ""),
            ("2.", "source-default", "", ""),
            ("\uff11. Refund", "source-default", "", ""),
            ("\uff12", "source-default", "", ""),
            # Leading zeros are read through; a number of any length is
            # read without an error.
            ("002", "intent-ship", "Shipping", "ship"),
            ("0" * 5000 + "1", "intent-refund", "Refund", "refund"),
            ("9" * 5000, "source-default", "", ""),
            ("9" * 5000 + " Refund", "source-default", "", ""),
            # Digits further in are not an answer (a model repeating the text).
            ("The customer ordered 2 items", "source-default", "", ""),
            ("", "source-default", "", ""),
        ],
    )
    async def test_answer(self, answer: str, handle: str, name: str, intent_id: str) -> None:
        result, store, _, _ = await _run(_data(output_variable="topic"), answer)
        assert result.status == NodeStatus.COMPLETED, result.error
        assert result.active_handles == [handle]
        assert await store.get("intent_1.output") == name
        assert await store.get("intent_1.topic") == name
        assert await store.get("intent_1.intent_id") == intent_id
        assert await store.get("intent_1.active_handle") == handle

    async def test_an_intent_named_with_a_number_is_matched_by_name(self) -> None:
        intents = [{"id": "nf", "name": "404 error"}, {"id": "ok", "name": "Other question"}]
        result, _, _, _ = await _run(_data(intents=intents), "404 error")
        assert result.active_handles == ["intent-nf"]

    async def test_what_the_model_is_sent(self) -> None:
        _, _, llm, usage = await _run(_data(instructions="Prefer Refund when in doubt."), "2")
        system, user = (message.content for message in llm.chat.await_args.args[0])
        assert "1. Refund: Wants money back" in system
        assert "2. Shipping: Asks where the parcel is" in system
        assert "Prefer Refund when in doubt." in system
        assert user == "Text to classify:\nWhere is my parcel?"
        usage.record.assert_awaited_once()

    async def test_a_long_text_is_cut_before_it_is_sent(self) -> None:
        _, _, llm, _ = await _run(_data(), "1", {"input.q": "x" * (INTENT_MAX_QUERY_CHARS * 2)})
        user = llm.chat.await_args.args[0][1].content
        assert len(user) == len("Text to classify:\n") + INTENT_MAX_QUERY_CHARS

    async def test_nothing_to_classify_or_to_choose_from(self) -> None:
        result, _, llm, usage = await _run(_data(query_template="  "))
        assert result.status == NodeStatus.FAILED
        assert "no text" in (result.error or "")
        result, _, llm, usage = await _run(_data(intents=[{"id": "a", "name": " "}]))
        assert result.status == NodeStatus.FAILED
        assert "no intents" in (result.error or "")
        llm.chat.assert_not_awaited()
        usage.record.assert_not_awaited()

    async def test_the_model_failing_fails_the_step(self) -> None:
        result, store, _, _ = await _run(_data(), RuntimeError("model unavailable"))
        assert result.status == NodeStatus.FAILED
        assert "model unavailable" in (result.error or "")
        assert not await store.has("intent_1.output")

    async def test_only_a_run_as_the_author_has_the_authors_variables(self) -> None:
        """A text that refers to the author's environment variable is sent to the
        model filled in for the author, and as written for anyone else."""
        from fim_one.core.assembly.principal import CallContext, provisional_principal
        from fim_one.core.security.encryption import encrypt_credential
        from fim_one.core.workflow.run_service import author_env_vars, workflow_binding
        from fim_one.db.models.workflow import Workflow

        workflow = Workflow(id="wf", user_id="author", name="x", blueprint={})
        workflow.env_vars_blob = encrypt_credential({"TENANT": "acme"})
        sent = {}
        for user in ("author", "subscriber"):
            env = author_env_vars(
                workflow,
                CallContext(
                    principal=provisional_principal(user),
                    binding=workflow_binding(workflow),
                    entry="workflow_node",
                ),
            )
            _, _, llm, _ = await _run(_data(query_template="{{env.TENANT}}: {{input.q}}"), env=env)
            sent[user] = llm.chat.await_args.args[0][1].content
        assert "acme" in sent["author"]
        assert "acme" not in sent["subscriber"]


class TestInARun:
    async def test_the_run_follows_the_chosen_intent(self) -> None:
        blueprint = {
            "schema_version": 2,
            "nodes": [
                {"id": "start_1", "type": "start", "position": {"x": 0, "y": 0}, "data": {}},
                {"id": "intent_1", "type": "intentClassifier", "position": {"x": 1, "y": 0},
                 "data": _data()},
                {"id": "refund_1", "type": "textProcess", "position": {"x": 2, "y": 0},
                 "data": {"input": "refund path"}},
                {"id": "ship_1", "type": "textProcess", "position": {"x": 2, "y": 1},
                 "data": {"input": "shipping path"}},
                {"id": "other_1", "type": "textProcess", "position": {"x": 2, "y": 2},
                 "data": {"input": "other path"}},
                {"id": "agg_1", "type": "variableAggregator", "position": {"x": 3, "y": 0},
                 "data": {"sources": [{"variable": "{{refund_1.output}}"},
                                      {"variable": "{{ship_1.output}}"},
                                      {"variable": "{{other_1.output}}"}]}},
                {"id": "end_1", "type": "end", "position": {"x": 4, "y": 0},
                 "data": {"output_mapping": {"path": "agg_1.output"}}},
            ],
            "edges": [
                {"id": "e1", "source": "start_1", "target": "intent_1"},
                {"id": "e2", "source": "intent_1", "target": "refund_1",
                 "sourceHandle": "intent-refund"},
                {"id": "e3", "source": "intent_1", "target": "ship_1", "sourceHandle": "intent-ship"},
                {"id": "e4", "source": "intent_1", "target": "other_1",
                 "sourceHandle": "source-default"},
                {"id": "e5", "source": "refund_1", "target": "agg_1"},
                {"id": "e6", "source": "ship_1", "target": "agg_1"},
                {"id": "e7", "source": "other_1", "target": "agg_1"},
                {"id": "e8", "source": "agg_1", "target": "end_1"},
            ],
            "viewport": {"x": 0, "y": 0, "zoom": 1},
        }
        parsed = parse_blueprint(normalize_for_save(blueprint))
        for answer, expected in (("1", "refund path"), ("2", "shipping path"), ("0", "other path")):
            engine = WorkflowEngine(run_id="r", user_id="runner", workflow_id="wf")
            with (
                patch("fim_one.db.create_session", _fake_session),
                patch(
                    "fim_one.web.deps.get_effective_fast_llm",
                    AsyncMock(return_value=_llm(answer)),
                ),
            ):
                events = [
                    event
                    async for event in engine.execute_streaming(parsed, inputs={"q": "hello"})
                ]
            name, data = events[-1]
            assert name == "run_completed", events
            assert data["outputs"] == {"path": expected}
