"""``ConnectorToolAdapter.call`` says whether a call failed; ``run`` text is unchanged.

``run`` is what the model reads in chat, so its text is pinned here for
every kind of outcome. ``call`` returns the same text with the failure
kind and the HTTP status, which a workflow step decides on instead of
reading the text.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from fim_one.core.tool.connector import adapter as adapter_mod
from fim_one.core.tool.connector.adapter import ConnectorToolAdapter
from fim_one.core.tool.connector.circuit_breaker import CircuitOpenError

_ANSWER: dict[str, Any] = {}


@pytest.fixture(autouse=True)
def _http(monkeypatch: pytest.MonkeyPatch) -> None:
    _ANSWER.clear()

    def _handler(_request: httpx.Request) -> httpx.Response:
        if "raise" in _ANSWER:
            raise _ANSWER["raise"]
        return httpx.Response(_ANSWER.get("status", 200), text=_ANSWER.get("body", "ok"))

    def _client(**_kwargs: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(_handler))

    monkeypatch.setattr(adapter_mod, "validate_url", lambda *a, **k: None)
    monkeypatch.setattr(adapter_mod, "get_safe_async_client", _client)


def _adapter(name: str) -> ConnectorToolAdapter:
    # A connector of its own per test: the circuit breaker is per connector.
    return ConnectorToolAdapter(
        connector_name=name,
        connector_base_url="https://api.example.com",
        connector_auth_type="none",
        connector_auth_config=None,
        action_name="get_order",
        action_description="get",
        action_method="GET",
        action_path="/orders",
        action_parameters_schema=None,
        action_request_body_template=None,
        action_response_extract=None,
        action_requires_confirmation=False,
        connector_id=f"conn-{name}",
        on_call_complete=None,
    )


@pytest.mark.parametrize(
    ("answer", "text", "failure", "status"),
    [
        ({"status": 200, "body": "[Error] a body"}, "[Error] a body", None, 200),
        ({"status": 404, "body": "missing"}, "[HTTP 404] missing", "http_status", 404),
        ({"status": 503, "body": "down"}, "[HTTP 503] down", "http_status", 503),
        (
            {"raise": httpx.ReadTimeout("slow")},
            "[Timeout] Request exceeded 30 seconds.",
            "timeout",
            None,
        ),
        (
            {"raise": httpx.ConnectError("Connection refused")},
            "[Error] ConnectError: Connection refused",
            "network",
            None,
        ),
    ],
    ids=["200", "404", "503", "timeout", "refused"],
)
async def test_call_and_run(
    request: pytest.FixtureRequest,
    answer: dict[str, Any],
    text: str,
    failure: str | None,
    status: int | None,
) -> None:
    _ANSWER.update(answer)
    name = request.node.callspec.id

    outcome = await _adapter(f"call-{name}").call()
    assert (outcome.text, outcome.failure, outcome.status) == (text, failure, status)
    assert outcome.failed is (failure is not None)
    assert await _adapter(f"run-{name}").run() == text


async def test_another_host_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = _adapter("host")
    tool._path = "/{p}"
    outcome = await tool.call(p="x")
    assert outcome.failure is None

    monkeypatch.setattr(tool, "_base_url", "https://api.example.com")
    tool._path = "@evil.test/{p}"
    outcome = await tool.call(p="x")
    assert outcome.failure == "refused"
    assert outcome.text == "[Error] Path parameters may not change the request host."


async def test_an_open_circuit(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Open:
        async def check_and_acquire(self, _key: str) -> None:
            raise CircuitOpenError("conn-open", 0.0)

    async def _registry() -> Any:
        return _Open()

    monkeypatch.setattr(adapter_mod, "get_circuit_breaker_registry", _registry)
    outcome = await _adapter("open").call()
    assert outcome.failure == "circuit_open"
    assert outcome.text.startswith("[CircuitBreaker] The connector 'open' is temporarily")
