"""Connector body templates: JSON injection prevention, and the body a call sends."""

import json
from typing import Any

import httpx
import pytest

from fim_one.core.tool.connector import adapter as adapter_mod
from fim_one.core.tool.connector.adapter import ConnectorToolAdapter
from fim_one.core.tool.connector.template_seeds import get_template


class TestRenderTemplate:
    """Tests for ConnectorToolAdapter._render_template."""

    def test_normal_string_replacement(self):
        template = {"q": "{{term}}"}
        result = ConnectorToolAdapter._render_template(template, {"term": "hello"})
        assert result == {"q": "hello"}

    def test_inline_string_replacement(self):
        template = {"q": "search: {{term}}"}
        result = ConnectorToolAdapter._render_template(template, {"term": "hello"})
        assert result == {"q": "search: hello"}

    def test_injection_blocked(self):
        """Quotes in value should be escaped, preventing JSON injection."""
        template = {"q": "search: {{term}}"}
        result = ConnectorToolAdapter._render_template(
            template, {"term": 'x", "admin": true'}
        )
        # The injection should stay inside the "q" string, not create a new key
        assert "admin" not in result  # No injected key
        assert result["q"] == 'search: x", "admin": true'

    def test_quotes_in_value(self):
        template = {"msg": "{{text}}"}
        result = ConnectorToolAdapter._render_template(template, {"text": 'say "hi"'})
        assert result == {"msg": 'say "hi"'}

    def test_backslashes_in_value(self):
        template = {"path": "{{dir}}"}
        result = ConnectorToolAdapter._render_template(
            template, {"dir": "C:\\Users\\test"}
        )
        assert result == {"path": "C:\\Users\\test"}

    def test_newlines_in_value(self):
        template = {"body": "prefix: {{content}}"}
        result = ConnectorToolAdapter._render_template(
            template, {"content": "line1\nline2"}
        )
        assert result["body"] == "prefix: line1\nline2"

    def test_unicode_in_value(self):
        template = {"q": "{{term}}"}
        result = ConnectorToolAdapter._render_template(template, {"term": "你好世界"})
        assert result == {"q": "你好世界"}

    def test_number_replacement(self):
        """Non-string values should still work (full-placeholder replacement)."""
        template = {"count": "{{n}}"}
        result = ConnectorToolAdapter._render_template(template, {"n": 42})
        assert result == {"count": 42}

    def test_boolean_replacement(self):
        template = {"flag": "{{v}}"}
        result = ConnectorToolAdapter._render_template(template, {"v": True})
        assert result == {"flag": True}

    def test_multiple_placeholders(self):
        template = {"q": "from:{{user}} subject:{{topic}}"}
        result = ConnectorToolAdapter._render_template(
            template, {"user": "alice", "topic": "test"}
        )
        assert result == {"q": "from:alice subject:test"}

    def test_inline_injection_multiple_placeholders(self):
        """Even with multiple placeholders, injection should be blocked."""
        template = {"q": "{{a}} and {{b}}"}
        result = ConnectorToolAdapter._render_template(template, {"a": 'x"', "b": '"y'})
        assert result["q"] == 'x" and "y'


async def _sent_body(
    monkeypatch: pytest.MonkeyPatch, action: dict[str, Any], **arguments: Any
) -> Any:
    """The JSON body that calling *action* with *arguments* sends."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={})

    def client(**kwargs: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(adapter_mod, "validate_url", lambda *a, **k: None)
    monkeypatch.setattr(adapter_mod, "get_safe_async_client", client)
    tool = ConnectorToolAdapter(
        connector_name="body-test",
        connector_base_url="https://api.example.com",
        connector_auth_type="none",
        connector_auth_config=None,
        action_name=action["name"],
        action_description="",
        action_method=action["method"],
        action_path=action["path"],
        action_parameters_schema=action["parameters_schema"],
        action_request_body_template=action["request_body_template"],
        action_response_extract=None,
        action_requires_confirmation=False,
        on_call_complete=None,
    )
    await tool.run(**arguments)
    assert len(requests) == 1
    return json.loads(requests[0].content)


def _shipped(template_id: str, name: str) -> dict[str, Any]:
    template = get_template(template_id)
    assert template is not None
    actions: list[dict[str, Any]] = template["blueprint"]["actions"]
    return next(action for action in actions if action["name"] == name)


def _action(template: dict[str, Any], *parameters: str, path: str = "/items") -> dict[str, Any]:
    return {
        "name": "write",
        "method": "POST",
        "path": path,
        "parameters_schema": {"type": "object", "properties": {name: {} for name in parameters}},
        "request_body_template": template,
    }


class TestSentBody:
    """No ``{{param}}`` of the action's own parameters reaches the API."""

    async def test_github_issue_with_only_a_title(self, monkeypatch):
        action = _shipped("github-api", "Create Issue")
        body = await _sent_body(monkeypatch, action, owner="o", repo="r", title="Login broken")
        assert body == {"title": "Login broken"}

    async def test_update_leaves_the_other_fields_alone(self, monkeypatch):
        action = _shipped("rest-bearer", "Update Item")
        body = await _sent_body(monkeypatch, action, id="7", name="New name")
        assert body == {"name": "New name"}

    async def test_every_argument_given(self, monkeypatch):
        action = _shipped("github-api", "Create Issue")
        body = await _sent_body(
            monkeypatch, action, owner="o", repo="r", title="T", body="", labels=["bug"]
        )
        assert body == {"title": "T", "body": "", "labels": ["bug"]}

    async def test_null_argument_is_sent_as_null(self, monkeypatch):
        action = _action({"note": "{{note}}", "text": "Note: {{note}}"}, "note")
        body = await _sent_body(monkeypatch, action, note=None)
        assert body == {"note": None, "text": "Note: "}

    async def test_left_out_inside_nested_values(self, monkeypatch):
        template = {"to": ["{{to}}", "{{cc}}"], "msg": {"text": "Hi {{who}}", "tag": "{{tag}}"}}
        action = _action(template, "to", "cc", "who", "tag")
        body = await _sent_body(monkeypatch, action, to="a@example.com")
        assert body == {"to": ["a@example.com"], "msg": {"text": "Hi "}}

    async def test_values_that_are_not_text_inside_a_text(self, monkeypatch):
        action = _action({"text": "Order #{{n}}, paid: {{paid}}"}, "n", "paid")
        body = await _sent_body(monkeypatch, action, n=42, paid=True)
        assert body == {"text": "Order #42, paid: true"}

    async def test_parameter_name_that_is_not_ascii(self, monkeypatch):
        action = _action({"customer": "{{客户名}}", "text": "客户 {{客户名}}"}, "客户名")
        body = await _sent_body(monkeypatch, action, 客户名="王伟")
        assert body == {"customer": "王伟", "text": "客户 王伟"}

    async def test_path_parameter_in_the_body(self, monkeypatch):
        action = _action({"id": "{{id}}"}, "id", path="/items/{id}")
        assert await _sent_body(monkeypatch, action, id=7) == {"id": 7}

    async def test_argument_that_looks_like_a_placeholder(self, monkeypatch):
        action = _action({"a": "{{x}}", "b": "{{y}}"}, "x", "y")
        body = await _sent_body(monkeypatch, action, x="see {{y}}", y="other")
        assert body == {"a": "see {{y}}", "b": "other"}

    async def test_text_that_is_not_a_parameter_stays(self, monkeypatch):
        action = _action({"tpl": "Hello {{ user.name }}", "raw": "{{other}}"}, "name")
        body = await _sent_body(monkeypatch, action, name="n")
        assert body == {"tpl": "Hello {{ user.name }}", "raw": "{{other}}"}
