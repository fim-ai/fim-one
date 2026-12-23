"""A step whose callee answers with an error fails, with the error on the step.

The MCP, connector and knowledge-base steps used to turn some failures of
what they called into a completed step: an MCP tool's error result
(``isError``), a connector's 4xx / 5xx answer, a connection refused or a
timeout, and a knowledge base whose search raised. The step's output was
the error text (or nothing), the run completed, and the step's retries and
error strategy never applied. Now each fails the step with the error text,
so the engine's failure policy decides what happens next, as it does for
the HTTP Request step (whose "a 4xx / 5xx answer is the output" is an
explicit option, ``fail_on_error_status``).

Run against a seeded database; only the outside world (HTTP, the MCP
server, the knowledge-base search) is faked.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import fim_one.db.models  # noqa: F401
from fim_one.core.mcp.adapter import MCPToolAdapter
from fim_one.core.workflow.nodes import (
    ConnectorExecutor,
    KnowledgeRetrievalExecutor,
    MCPExecutor,
)
from fim_one.core.workflow.types import (
    ExecutionContext,
    NodeResult,
    NodeStatus,
    NodeType,
    WorkflowNodeDef,
)
from fim_one.core.workflow.variable_store import VariableStore
from fim_one.db.base import Base
from fim_one.rag.base import Document
from tests.assembly import matrix as m

pytestmark = pytest.mark.timeout(60)

OWNER_SCENE = m.SceneKey("owner", True, True, False)


@pytest.fixture()
async def factory(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'node.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def _context(scene: m.Scene) -> ExecutionContext:
    return ExecutionContext(run_id="run-1", user_id=scene.actor, workflow_id="wf-1")


# ---------------------------------------------------------------------------
# Connector step
# ---------------------------------------------------------------------------


def _answering(handler: Any) -> Any:
    def _client(**kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("transport", None)
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)

    return _client


async def _run_connector(scene: m.Scene, handler: Any) -> tuple[NodeResult, VariableStore]:
    node = WorkflowNodeDef(
        id="conn_1",
        type=NodeType.CONNECTOR,
        data={
            "connector_id": scene.ids["api_bearer"],
            "action_id": scene.actions["api_bearer"]["ping"],
            "parameters": {},
        },
    )
    store = VariableStore()
    with patch(
        "fim_one.core.tool.connector.adapter.get_safe_async_client", _answering(handler)
    ):
        result = await ConnectorExecutor().execute(node, store, _context(scene))
    return result, store


def _status(code: int, body: str) -> Any:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(code, text=body)

    return handler


def _raising(exc: Exception) -> Any:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise exc

    return handler


class TestAConnectorStepFailsWhenItsCallFails:
    @pytest.mark.parametrize(
        ("handler", "expected"),
        [
            (_status(500, "database is down"), "HTTP 500"),
            (_status(503, "maintenance"), "HTTP 503"),
            (_status(404, "no such order"), "HTTP 404"),
            (_status(401, "bad token"), "HTTP 401"),
            (_raising(httpx.ConnectError("Connection refused")), "ConnectError"),
            (_raising(httpx.ReadTimeout("slow")), "Timeout"),
        ],
        ids=["500", "503", "404", "401", "refused", "timeout"],
    )
    async def test_the_step_fails_with_the_error(
        self, factory: async_sessionmaker[AsyncSession], handler: Any, expected: str
    ) -> None:
        scene = await m.seed_scene(factory, OWNER_SCENE)
        with m.outside_world(factory):
            result, store = await _run_connector(scene, handler)

        assert result.status == NodeStatus.FAILED
        assert expected in (result.error or "")
        # Bounded: the step record does not carry a whole error page.
        assert len(result.error or "") <= 600
        # Nothing downstream reads the error as if it were the answer.
        assert await store.get("conn_1.output") is None

    @pytest.mark.parametrize(
        "body",
        [
            '["Error", "ok"]',
            "[Error] is how this service starts every log line",
            "[HTTP 500] was the status yesterday",
            "[Timeout] and [CircuitBreaker] are words in this answer",
        ],
    )
    async def test_an_answer_that_worked_still_completes(
        self, factory: async_sessionmaker[AsyncSession], body: str
    ) -> None:
        """Whatever its text: success is the adapter's flag, not a prefix."""
        scene = await m.seed_scene(factory, OWNER_SCENE)
        with m.outside_world(factory):
            result, store = await _run_connector(scene, _status(200, body))

        assert result.status == NodeStatus.COMPLETED
        assert await store.get("conn_1.output") == body

    async def test_a_long_error_page_is_cut_on_the_step(
        self, factory: async_sessionmaker[AsyncSession]
    ) -> None:
        scene = await m.seed_scene(factory, OWNER_SCENE)
        with m.outside_world(factory):
            result, _ = await _run_connector(scene, _status(502, "x" * 5000))

        assert result.status == NodeStatus.FAILED
        assert (result.error or "").startswith("[HTTP 502] xxx")
        assert len(result.error or "") == 500

    async def test_an_answer_too_large_to_read_fails_the_step(
        self, factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fim_one.core.tool.connector import adapter as adapter_module

        monkeypatch.setattr(adapter_module, "CONNECTOR_RESPONSE_MAX_BYTES", 100)
        scene = await m.seed_scene(factory, OWNER_SCENE)
        with m.outside_world(factory):
            result, _ = await _run_connector(scene, _status(200, "y" * 1000))

        assert result.status == NodeStatus.FAILED
        assert (result.error or "").startswith("[Error]")

    async def test_an_address_the_policy_refuses_fails_the_step(
        self, factory: async_sessionmaker[AsyncSession]
    ) -> None:
        checked: list[str] = []

        def _refuse(url: str) -> None:
            # The tool is built (the base address is checked) and then the
            # request's address is refused, as when DNS changed in between.
            checked.append(url)
            if len(checked) > 1:
                raise ValueError("The address is not allowed")

        scene = await m.seed_scene(factory, OWNER_SCENE)
        with m.outside_world(factory):
            with patch("fim_one.core.tool.connector.adapter.validate_url", _refuse):
                result, _ = await _run_connector(scene, _status(200, "ok"))

        assert result.status == NodeStatus.FAILED
        assert result.error == "[Error] The address is not allowed"

    async def test_the_circuit_breaker_refusal_fails_the_step(
        self, factory: async_sessionmaker[AsyncSession]
    ) -> None:
        from fim_one.core.tool.connector.circuit_breaker import CircuitOpenError

        scene = await m.seed_scene(factory, OWNER_SCENE)

        class _Open:
            async def check_and_acquire(self, _key: str) -> None:
                raise CircuitOpenError("open", 0.0)

        async def _registry() -> Any:
            return _Open()

        with (
            m.outside_world(factory),
            patch("fim_one.core.tool.connector.adapter.get_circuit_breaker_registry", _registry),
        ):
            result, _ = await _run_connector(scene, _status(200, "ok"))

        assert result.status == NodeStatus.FAILED
        assert "temporarily unavailable" in (result.error or "")


# ---------------------------------------------------------------------------
# MCP step
# ---------------------------------------------------------------------------


def _mcp_client(call: Any) -> type:
    class _Client:
        async def connect_streamable_http(self, *, name: str, **_: Any) -> list[Any]:
            return [
                MCPToolAdapter(
                    server_name=name,
                    tool_def={"name": "echo", "inputSchema": {"type": "object", "properties": {}}},
                    call_fn=call,
                )
            ]

        async def disconnect_all(self) -> None:
            return None

    return _Client


def _tool_result(text: str, *, is_error: bool) -> Any:
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], isError=is_error)


async def _run_mcp(scene: m.Scene, call: Any) -> tuple[NodeResult, VariableStore]:
    node = WorkflowNodeDef(
        id="mcp_1",
        type=NodeType.MCP,
        data={"server_id": scene.ids["mcp_http"], "tool_name": "echo", "parameters": {}},
    )
    store = VariableStore()
    with patch("fim_one.core.mcp.MCPClient", _mcp_client(call)):
        result = await MCPExecutor().execute(node, store, _context(scene))
    return result, store


class TestAnMcpStepFailsWhenTheToolReportsAnError:
    async def test_an_error_result_fails_the_step(
        self, factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async def call(_name: str, _args: dict[str, Any], **_: Any) -> Any:
            return _tool_result("file not found: /tmp/x", is_error=True)

        scene = await m.seed_scene(factory, OWNER_SCENE)
        with m.outside_world(factory):
            result, store = await _run_mcp(scene, call)

        assert result.status == NodeStatus.FAILED
        assert "file not found: /tmp/x" in (result.error or "")
        assert await store.get("mcp_1.output") is None

    async def test_a_result_that_worked_completes(
        self, factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async def call(_name: str, _args: dict[str, Any], **_: Any) -> Any:
            # Text that merely looks like an error is still the tool's answer.
            return _tool_result("[MCP Error] is a string this tool returns", is_error=False)

        scene = await m.seed_scene(factory, OWNER_SCENE)
        with m.outside_world(factory):
            result, store = await _run_mcp(scene, call)

        assert result.status == NodeStatus.COMPLETED
        assert await store.get("mcp_1.output") == "[MCP Error] is a string this tool returns"

    async def test_a_call_that_raises_fails_the_step(
        self, factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async def call(_name: str, _args: dict[str, Any], **_: Any) -> Any:
            raise ConnectionError("server went away")

        scene = await m.seed_scene(factory, OWNER_SCENE)
        with m.outside_world(factory):
            result, _ = await _run_mcp(scene, call)

        assert result.status == NodeStatus.FAILED
        assert "server went away" in (result.error or "")


# ---------------------------------------------------------------------------
# Knowledge-base step
# ---------------------------------------------------------------------------


class _Manager:
    def __init__(self, exc: Exception | None) -> None:
        self.exc = exc

    async def retrieve(self, _query: str, **_: Any) -> list[Any]:
        if self.exc is not None:
            raise self.exc
        return [Document(content="a chunk", score=0.9)]


async def _run_kb(scene: m.Scene, manager: _Manager) -> tuple[NodeResult, VariableStore]:
    node = WorkflowNodeDef(
        id="kb_1",
        type=NodeType.KNOWLEDGE_RETRIEVAL,
        data={"kb_ids": [scene.ids["kb"]], "query_template": "refund policy", "top_k": 3},
    )
    store = VariableStore()
    with patch("fim_one.web.deps.get_kb_manager", lambda: manager):
        result = await KnowledgeRetrievalExecutor().execute(node, store, _context(scene))
    return result, store


class TestAKnowledgeStepFailsWhenTheSearchFails:
    async def test_a_search_that_raises_fails_the_step(
        self, factory: async_sessionmaker[AsyncSession]
    ) -> None:
        scene = await m.seed_scene(factory, OWNER_SCENE)
        with m.outside_world(factory):
            result, store = await _run_kb(
                scene, _Manager(ConnectionError("embedding service unreachable"))
            )

        assert result.status == NodeStatus.FAILED
        assert "embedding service unreachable" in (result.error or "")
        assert await store.get("kb_1.output") is None

    async def test_a_search_that_works_completes(
        self, factory: async_sessionmaker[AsyncSession]
    ) -> None:
        scene = await m.seed_scene(factory, OWNER_SCENE)
        with m.outside_world(factory):
            result, store = await _run_kb(scene, _Manager(None))

        assert result.status == NodeStatus.COMPLETED
        assert await store.get("kb_1.output") == "a chunk"


# ---------------------------------------------------------------------------
# Batch step whose every item fails
# ---------------------------------------------------------------------------


class TestABatchWhoseEveryItemFails:
    async def test_the_error_says_all_items_failed_and_why(
        self, factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Each item runs an action that needs a confirmation nobody can give there."""
        from fim_one.core.workflow.iteration_node import IterationExecutor

        scene = await m.seed_scene(factory, OWNER_SCENE)
        node = WorkflowNodeDef(
            id="batch_1",
            type=NodeType.ITERATION,
            data={
                "items": "{{input.rows}}",
                "on_item_error": "skip",
                "step": {
                    "type": "connector",
                    "data": {
                        "connector_id": scene.ids["api_bearer"],
                        "action_id": scene.actions["api_bearer"]["wipe"],
                        "parameters": {},
                    },
                },
            },
        )
        store = VariableStore()
        await store.set("input.rows", ["a", "b", "c"])
        context = _context(scene)
        context.can_suspend = True
        with m.outside_world(factory) as out:
            result = await IterationExecutor().execute(node, store, context)

        assert result.status == NodeStatus.FAILED
        error = result.error or ""
        assert error.startswith("All 3 items failed.")
        assert "requires confirmation" in error
        assert "for each item" in error
        assert "Run the workflow itself" not in error
        assert out.http == []


# ---------------------------------------------------------------------------
# Retries: only what running the call again can fix
# ---------------------------------------------------------------------------


def _retried_blueprint(step: dict[str, Any]) -> Any:
    from fim_one.core.workflow.parser import parse_blueprint

    return parse_blueprint(
        {
            "nodes": [
                {"id": "start_1", "type": "start", "position": {"x": 0, "y": 0},
                 "data": {"type": "START"}},
                {"id": "step_1", "type": step["type"].lower(), "position": {"x": 1, "y": 0},
                 "data": {**step, "retry_count": 2, "retry_delay_ms": 0}},
                {"id": "end_1", "type": "end", "position": {"x": 2, "y": 0},
                 "data": {"type": "END"}},
            ],
            "edges": [
                {"id": "e1", "source": "start_1", "target": "step_1"},
                {"id": "e2", "source": "step_1", "target": "end_1"},
            ],
        }
    )


async def _run_with_retries(scene: m.Scene, step: dict[str, Any]) -> list[str]:
    """Run start -> *step* (2 retries) -> end; the step's final status events."""
    from fim_one.core.workflow.engine import WorkflowEngine

    events = []
    async for name, data in WorkflowEngine(max_concurrency=1).execute_streaming(
        _retried_blueprint(step), {}, _context(scene)
    ):
        if data.get("node_id") == "step_1":
            events.append(name)
    return events


def _counting(handler: Any, calls: list[int]) -> Any:
    def counted(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return handler(request)

    return counted


class TestAConnectorStepIsRetriedOnlyWhenThatCanHelp:
    @pytest.mark.parametrize(
        ("handler", "sent"),
        [
            (_status(404, "no such order"), 1),
            (_status(409, "conflict"), 1),
            (_status(500, "database is down"), 3),
            (_status(503, "maintenance"), 3),
            (_raising(httpx.ConnectError("Connection refused")), 3),
            (_raising(httpx.ReadTimeout("slow")), 3),
        ],
        ids=["404", "409", "500", "503", "network", "timeout"],
    )
    async def test_requests_sent_with_two_retries(
        self, factory: async_sessionmaker[AsyncSession], handler: Any, sent: int
    ) -> None:
        scene = await m.seed_scene(factory, OWNER_SCENE)
        calls: list[int] = []
        step = {
            "type": "CONNECTOR",
            "connector_id": scene.ids["api_bearer"],
            "action_id": scene.actions["api_bearer"]["ping"],
            "parameters": {},
        }
        with (
            m.outside_world(factory),
            patch(
                "fim_one.core.tool.connector.adapter.get_safe_async_client",
                _answering(_counting(handler, calls)),
            ),
        ):
            events = await _run_with_retries(scene, step)

        assert len(calls) == sent
        assert events.count("node_retrying") == sent - 1
        assert events[-1] == "node_failed"

    @pytest.mark.parametrize(
        ("kind", "attempts"),
        [("refused", 1), ("too_large", 1), ("circuit_open", 3)],
    )
    async def test_failures_before_or_after_the_exchange(
        self,
        factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
        kind: str,
        attempts: int,
    ) -> None:
        from fim_one.core.tool.connector import adapter as adapter_module
        from fim_one.core.tool.connector.adapter import ConnectorToolAdapter

        scene = await m.seed_scene(factory, OWNER_SCENE)
        tried: list[int] = []
        original = ConnectorToolAdapter.call

        async def counted(self: Any, **kwargs: Any) -> Any:
            tried.append(1)
            return await original(self, **kwargs)

        monkeypatch.setattr(ConnectorToolAdapter, "call", counted)
        handler = _status(200, "ok")
        if kind == "too_large":
            monkeypatch.setattr(adapter_module, "CONNECTOR_RESPONSE_MAX_BYTES", 10)
            handler = _status(200, "y" * 1000)
        step = {
            "type": "CONNECTOR",
            "connector_id": scene.ids["api_bearer"],
            "action_id": scene.actions["api_bearer"]["ping"],
            "parameters": {},
        }
        # Patched inside, undone inside: undone later, it would put back the
        # address check that lets everything through, for every later test.
        with m.outside_world(factory), pytest.MonkeyPatch.context() as inside:
            checked: list[str] = []

            def _refuse_requests(url: str) -> None:
                checked.append(url)
                if len(checked) % 2 == 0:
                    raise ValueError("The address is not allowed")

            class _Open:
                async def check_and_acquire(self, _key: str) -> None:
                    from fim_one.core.tool.connector.circuit_breaker import CircuitOpenError

                    raise CircuitOpenError("open", 0.0)

            async def _registry() -> Any:
                return _Open()

            if kind == "refused":
                inside.setattr(adapter_module, "validate_url", _refuse_requests)
            if kind == "circuit_open":
                inside.setattr(adapter_module, "get_circuit_breaker_registry", _registry)
            with patch(
                "fim_one.core.tool.connector.adapter.get_safe_async_client", _answering(handler)
            ):
                events = await _run_with_retries(scene, step)

        assert len(tried) == attempts
        assert events[-1] == "node_failed"


class TestAnMcpStepIsRetriedOnlyWhenThatCanHelp:
    @pytest.mark.parametrize(
        ("outcome", "attempts"),
        [("is_error", 1), ("transport", 3)],
    )
    async def test_calls_made_with_two_retries(
        self, factory: async_sessionmaker[AsyncSession], outcome: str, attempts: int
    ) -> None:
        tried: list[int] = []

        async def call(_name: str, _args: dict[str, Any], **_: Any) -> Any:
            tried.append(1)
            if outcome == "transport":
                raise ConnectionError("server went away")
            return _tool_result("quota exceeded", is_error=True)

        scene = await m.seed_scene(factory, OWNER_SCENE)
        step = {
            "type": "MCP",
            "server_id": scene.ids["mcp_http"],
            "tool_name": "echo",
            "parameters": {},
        }
        with m.outside_world(factory), patch("fim_one.core.mcp.MCPClient", _mcp_client(call)):
            events = await _run_with_retries(scene, step)

        assert len(tried) == attempts
        assert events[-1] == "node_failed"


class TestAnApprovedActionRunsOnce:
    async def test_a_failure_after_approval_is_not_retried(
        self, factory: async_sessionmaker[AsyncSession]
    ) -> None:
        scene = await m.seed_scene(factory, OWNER_SCENE)
        node = WorkflowNodeDef(
            id="conn_1",
            type=NodeType.CONNECTOR,
            data={
                "connector_id": scene.ids["api_bearer"],
                "action_id": scene.actions["api_bearer"]["wipe"],
                "parameters": {},
            },
        )
        context = _context(scene)
        context.can_suspend = True
        context.db_session_factory = factory
        calls: list[int] = []
        with (
            m.outside_world(factory),
            patch(
                "fim_one.core.tool.connector.adapter.get_safe_async_client",
                _answering(_counting(_status(503, "busy"), calls)),
            ),
        ):
            asked = await ConnectorExecutor().execute(node, VariableStore(), context)
            assert asked.status == NodeStatus.WAITING
            context.suspensions[node.id] = dict(asked.suspension or {})
            result = await ConnectorExecutor().execute(node, VariableStore(), context)

        assert len(calls) == 1
        assert result.status == NodeStatus.FAILED
        # A 503 is retried, except after an approval: one approval, one call.
        assert result.no_retry is True
