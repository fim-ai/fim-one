"""Text workflow step: template, split, join, replace, truncate, JSON parse."""

from __future__ import annotations

from typing import Any

import pytest

from fim_one.core.workflow.blueprint_v2 import BlueprintSchemaError, normalize_for_save
from fim_one.core.workflow.limits import TEXT_MAX_CHARS, TEXT_MAX_PARTS
from fim_one.core.workflow.nodes import get_executor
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
            {"id": "text_1", "type": "textProcess", "position": {"x": 1, "y": 0}, "data": data},
            {"id": "end_1", "type": "end", "position": {"x": 2, "y": 0}, "data": {}},
        ],
        "edges": [
            {"id": "e1", "source": "start_1", "target": "text_1"},
            {"id": "e2", "source": "text_1", "target": "end_1"},
        ],
        "viewport": {"x": 0, "y": 0, "zoom": 1},
    }


async def _run(
    data: dict[str, Any],
    variables: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
) -> tuple[NodeResult, Any]:
    store = VariableStore(env_vars=env)
    await store.set_many(variables or {})
    node = WorkflowNodeDef(id="text_1", type=NodeType.TEXT_PROCESS, data=data)
    context = ExecutionContext(run_id="r", user_id="runner", workflow_id="wf")
    result = await get_executor(NodeType.TEXT_PROCESS).execute(node, store, context)
    return result, await store.get("text_1.output")


class TestSaving:
    def test_accepted(self) -> None:
        normalize_for_save(_blueprint({}))
        normalize_for_save(
            _blueprint({"operation": "truncate", "input": "{{a.output}}", "max_length": 100})
        )

    @pytest.mark.parametrize(
        ("data", "field"),
        [
            ({"operation": "regex"}, "operation"),
            ({"max_length": 0}, "max_length"),
            ({"max_length": TEXT_MAX_CHARS + 1}, "max_length"),
        ],
    )
    def test_refusal_names_the_step_and_the_field(self, data: dict[str, Any], field: str) -> None:
        with pytest.raises(BlueprintSchemaError) as refused:
            normalize_for_save(_blueprint(data))
        assert [(e["node_id"], e["loc"]) for e in refused.value.errors] == [
            ("text_1", f"nodes.1.data.{field}")
        ]


class TestOperations:
    async def test_template(self) -> None:
        result, output = await _run(
            {"input": "Dear {{input.name}}, order {{order.output.id}}", "output_variable": "mail"},
            {"input.name": "Ann", "order.output": {"id": 7}},
        )
        assert result.status == NodeStatus.COMPLETED
        # A nested field is not a stored variable: the reference stays as written.
        assert output == "Dear Ann, order {{order.output.id}}"

    async def test_split_on_a_line_break_by_default_and_on_a_written_one(self) -> None:
        _, output = await _run({"operation": "split", "input": "a\nb\nc"})
        assert output == ["a", "b", "c"]
        _, output = await _run({"operation": "split", "input": "a\nb", "separator": "\\n"})
        assert output == ["a", "b"]
        _, output = await _run({"operation": "split", "input": "a, b", "separator": ", "})
        assert output == ["a", "b"]

    async def test_join(self) -> None:
        _, output = await _run(
            {"operation": "join", "input": "{{batch_1.output}}", "separator": "; "},
            {"batch_1.output": ["a", 2, {"k": True}]},
        )
        assert output == 'a; 2; {"k": true}'
        _, output = await _run({"operation": "join", "input": '["x", "y"]'})
        assert output == "x\ny"

    @pytest.mark.parametrize(
        ("variables", "said"),
        [({}, "no value"), ({"a.output": "plain"}, "not JSON"), ({"a.output": {"k": 1}}, "dict")],
    )
    async def test_join_needs_a_list(self, variables: dict[str, Any], said: str) -> None:
        result, _ = await _run({"operation": "join", "input": "{{a.output}}"}, variables)
        assert result.status == NodeStatus.FAILED
        assert said in (result.error or "")

    async def test_replace_is_plain_text(self) -> None:
        _, output = await _run(
            {"operation": "replace", "input": "a.b.c (x)", "search": ".", "replacement": "{{input.sep}}"},
            {"input.sep": "/"},
        )
        assert output == "a/b/c (x)"
        result, _ = await _run({"operation": "replace", "input": "abc"})
        assert result.status == NodeStatus.FAILED

    async def test_truncate(self) -> None:
        _, output = await _run({"operation": "truncate", "input": "abcdef", "max_length": 3})
        assert output == "abc"
        result, _ = await _run({"operation": "truncate", "input": "abcdef"})
        assert result.status == NodeStatus.FAILED

    async def test_json_parse(self) -> None:
        _, output = await _run(
            {"operation": "json_parse", "input": "{{llm_1.output}}"},
            {"llm_1.output": '{"rows": [1, 2]}'},
        )
        assert output == {"rows": [1, 2]}

    @pytest.mark.parametrize("text", ['{"score": NaN}', "[Infinity]", '{"n": 1e999}'])
    async def test_json_parse_refuses_what_no_json_document_holds(self, text: str) -> None:
        result, _ = await _run({"operation": "json_parse", "input": text})
        assert result.status == NodeStatus.FAILED
        assert "not valid JSON" in (result.error or "")
        result, _ = await _run({"operation": "json_parse", "input": "not json"})
        assert result.status == NodeStatus.FAILED
        assert "not valid JSON" in (result.error or "")


class TestLimits:
    async def test_text_over_the_limit(self) -> None:
        result, output = await _run(
            {"input": "{{a.output}}"}, {"a.output": "x" * (TEXT_MAX_CHARS + 1)}
        )
        assert result.status == NodeStatus.FAILED
        assert f"at most {TEXT_MAX_CHARS}" in (result.error or "")
        assert output is None

    async def test_text_at_the_limit(self) -> None:
        result, _ = await _run({"input": "{{a.output}}"}, {"a.output": "x" * TEXT_MAX_CHARS})
        assert result.status == NodeStatus.COMPLETED

    async def test_replace_that_grows_past_the_limit(self) -> None:
        result, _ = await _run(
            {"operation": "replace", "input": "{{a.output}}", "search": "x", "replacement": "xxx"},
            {"a.output": "x" * (TEXT_MAX_CHARS // 2)},
        )
        assert result.status == NodeStatus.FAILED
        assert "after replacing" in (result.error or "")

    async def test_replace_is_refused_before_a_huge_text_is_built(self) -> None:
        result, _ = await _run(
            {"operation": "replace", "input": "{{a.output}}", "search": "a",
             "replacement": "{{b.output}}"},
            {"a.output": "a" * TEXT_MAX_CHARS, "b.output": "b" * 20_000},
        )
        assert result.status == NodeStatus.FAILED

    async def test_json_nested_too_deeply_is_a_parse_failure(self) -> None:
        """The parser gives up with a RecursionError, not a ValueError."""
        result, output = await _run(
            {"operation": "json_parse", "input": "{{a.output}}"},
            {"a.output": "[" * 200_000 + "]" * 200_000},
        )
        assert result.status == NodeStatus.FAILED
        assert result.error == "The input is not valid JSON: it is nested too deeply to read"
        assert output is None

    @pytest.mark.parametrize("operation", ["template", "split", "truncate", "json_parse"])
    async def test_a_template_is_refused_before_a_huge_text_is_built(
        self, operation: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A 1.2 MB template of references to a 1 MB value would fill in to
        100 GB. It is refused from the lengths alone."""
        store_interpolate = VariableStore.interpolate
        built: list[int] = []

        async def interpolate(self: VariableStore, template: str) -> str:
            built.append(len(template))
            return await store_interpolate(self, template)

        monkeypatch.setattr(VariableStore, "interpolate", interpolate)
        result, output = await _run(
            {"operation": operation, "input": "{{a.output}}" * 100_000, "max_length": 5},
            {"a.output": "x" * TEXT_MAX_CHARS},
        )
        assert result.status == NodeStatus.FAILED
        assert f"more than {TEXT_MAX_CHARS} characters long" in (result.error or "")
        assert built == []
        assert output is None

    async def test_the_length_is_worked_out_as_the_text_is_filled_in(self) -> None:
        """Exactly: a value at the limit fits, lists and numbers count as
        the JSON they are written as, an unknown reference stays as written."""
        at_limit = "x" * (TEXT_MAX_CHARS - len('[1, "two"]7{{nobody.set}}'))
        result, output = await _run(
            {"input": "{{a.rows}}{{a.count}}{{nobody.set}}{{a.text}}"},
            {"a.rows": [1, "two"], "a.count": 7, "a.text": at_limit},
        )
        assert result.status == NodeStatus.COMPLETED, result.error
        assert len(output) == TEXT_MAX_CHARS
        assert output.startswith('[1, "two"]7{{nobody.set}}x')
        result, _ = await _run(
            {"input": "{{a.rows}}{{a.count}}{{nobody.set}}{{a.text}}!"},
            {"a.rows": [1, "two"], "a.count": 7, "a.text": at_limit},
        )
        assert result.status == NodeStatus.FAILED

    async def test_a_replacement_is_refused_before_it_is_built(self) -> None:
        result, _ = await _run(
            {
                "operation": "replace",
                "input": "ab",
                "search": "a",
                "replacement": "{{b.output}}" * 1000,
            },
            {"b.output": "b" * 2000},
        )
        assert result.status == NodeStatus.FAILED
        assert f"more than {TEXT_MAX_CHARS} characters long" in (result.error or "")

    async def test_a_join_is_refused_before_it_is_built(self) -> None:
        result, output = await _run(
            {"operation": "join", "input": "{{a.rows}}", "separator": "-" * 1000},
            {"a.rows": ["x"] * 2000},
        )
        assert result.status == NodeStatus.FAILED
        assert "after joining" in (result.error or "")
        assert output is None

    async def test_too_many_parts(self) -> None:
        result, _ = await _run(
            {"operation": "split", "input": "{{a.output}}", "separator": ","},
            {"a.output": "," * TEXT_MAX_PARTS},
        )
        assert result.status == NodeStatus.FAILED
        assert f"at most {TEXT_MAX_PARTS}" in (result.error or "")


class TestSecretsOfTheAuthor:
    async def test_only_a_run_as_the_author_has_the_authors_variables(self) -> None:
        from fim_one.core.assembly.principal import CallContext, provisional_principal
        from fim_one.core.security.encryption import encrypt_credential
        from fim_one.core.workflow.run_service import author_env_vars, workflow_binding
        from fim_one.db.models.workflow import Workflow

        workflow = Workflow(id="wf", user_id="author", name="x", blueprint={})
        workflow.env_vars_blob = encrypt_credential({"SIGNATURE": "s3cret"})
        outputs = {}
        for user in ("author", "subscriber"):
            env = author_env_vars(
                workflow,
                CallContext(
                    principal=provisional_principal(user),
                    binding=workflow_binding(workflow),
                    entry="workflow_node",
                ),
            )
            _, outputs[user] = await _run({"input": "signed: {{env.SIGNATURE}}"}, env=env)
        assert outputs == {
            "author": "signed: s3cret",
            "subscriber": "signed: {{env.SIGNATURE}}",
        }
