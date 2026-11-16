# ruff: noqa: F811  (the harness fixtures are imported by name)
"""Call records of the HTTP Request workflow step.

Every request the step sends, each hop of a redirect included, leaves one
row in ``connector_call_logs`` (kind ``http``): the run, the step, the
method, where it went without query string or user-info (a path segment
a variable fills in is written ``***``), the status or
the kind of error, how long it took and who ran it. Administrators read
them in the call records list; the connector statistics leave them out.
A record that cannot be written does not fail the request.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from itertools import pairwise
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from fim_one.core.workflow import http_node
from fim_one.db.models import User
from fim_one.db.models.connector_call_log import ConnectorCallLog
from fim_one.db.models.workflow import Workflow
from tests.audit.harness import World, backends, world  # noqa: F401

Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture(params=backends())
def audit_backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture()
async def service(
    world: World, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Any]:
    from fim_one.core.workflow import run_service as rs
    from fim_one.core.workflow.rate_limiter import WorkflowRateLimiter

    runs = rs.WorkflowRunService(
        rate_limiter=WorkflowRateLimiter(max_runs_per_minute=100_000, max_concurrent_runs=1000)
    )
    monkeypatch.setattr(rs, "_default_service", runs)
    monkeypatch.setattr("fim_one.core.assembly.sandbox._BASE", tmp_path / "run-sandboxes")
    monkeypatch.setattr(http_node, "resolve_and_check", _public_names)
    await world.enable_module("workflows")
    yield runs
    for _ in range(200):
        if not runs.active_run_ids():
            break
        await asyncio.sleep(0.02)


def _public_names(hostname: str) -> None:
    if hostname.endswith(".internal"):
        raise ValueError(f"SSRF blocked: {hostname} is not a public address")


def _serve(monkeypatch: pytest.MonkeyPatch, handler: Handler) -> None:
    monkeypatch.setattr(
        http_node,
        "_client",
        lambda timeout: httpx.AsyncClient(
            transport=httpx.MockTransport(handler), timeout=timeout, follow_redirects=False
        ),
    )


def _blueprint(*steps: dict[str, Any]) -> dict[str, Any]:
    nodes = [
        {"id": "start_1", "type": "start", "position": {"x": 0, "y": 0}, "data": {}},
        *steps,
        {"id": "end_1", "type": "end", "position": {"x": 0, "y": 0}, "data": {}},
    ]
    ids = [node["id"] for node in nodes]
    return {
        "schema_version": 2,
        "nodes": nodes,
        "edges": [{"id": f"{a}->{b}", "source": a, "target": b} for a, b in pairwise(ids)],
        "viewport": {"x": 0, "y": 0, "zoom": 1},
    }


def _http(**data: Any) -> dict[str, Any]:
    return {"id": "http_1", "type": "httpRequest", "position": {"x": 0, "y": 0}, "data": data}


async def _run(
    world: World,
    service: Any,
    owner: User,
    blueprint: dict[str, Any],
    env: dict[str, str] | None = None,
) -> Any:
    from fim_one.core.security.encryption import encrypt_credential
    from fim_one.core.workflow.run_service import RunMode

    workflow = Workflow(
        id="wf-1",
        user_id=owner.id,
        name="calls out",
        blueprint=blueprint,
        status="active",
        is_active=True,
        env_vars_blob=encrypt_credential(env or {"T": "s3cret"}),
    )
    await world.add(workflow)
    return await service.run_to_completion(
        workflow, caller_id=owner.id, inputs={"rows": ["a", "b"]}, mode=RunMode.INTERACTIVE
    )


async def _records(world: World, expected: int) -> list[ConnectorCallLog]:
    """The call records, once *expected* of them are written (they are
    written after the step, in a task of their own)."""
    rows: list[ConnectorCallLog] = []
    for _ in range(200):
        async with world.factory() as db:
            rows = list(
                (await db.execute(select(ConnectorCallLog).order_by(ConnectorCallLog.created_at)))
                .scalars()
                .all()
            )
        if len(rows) >= expected:
            break
        await asyncio.sleep(0.02)
    assert len(rows) == expected, [(r.request_method, r.request_url) for r in rows]
    return rows


class TestWhatIsRecorded:
    async def test_one_record_per_hop_without_query_string_or_user_info(
        self, world: World, service: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/old":
                return httpx.Response(302, headers={"location": "/new?token=zz-tok-zz"})
            return httpx.Response(200, json={"ok": True})

        _serve(monkeypatch, handler)
        alice = await world.user("alice")
        outcome = await _run(
            world,
            service,
            alice,
            _blueprint(
                _http(
                    url="https://user:{{env.T}}@api.example.com:8443/old?api_key={{env.T}}#frag",
                    headers=[{"name": "Authorization", "value": "Bearer {{env.T}}"}],
                )
            ),
        )
        assert outcome.status == "completed", outcome.error

        first, second = sorted(await _records(world, 2), key=lambda r: r.request_url, reverse=True)
        assert (first.request_url, first.response_status, first.success) == (
            "https://api.example.com:8443/old",
            302,
            True,
        )
        assert (second.request_url, second.response_status, second.success) == (
            "https://api.example.com:8443/new",
            200,
            True,
        )
        for row in (first, second):
            assert row.resource_kind == "http"
            assert (row.connector_id, row.mcp_server_id) == (None, None)
            assert (row.connector_name, row.action_name) == ("HTTP Request", "http_1")
            assert row.request_method == "GET"
            assert (row.user_id, row.workflow_run_id) == (alice.id, outcome.run_id)
            assert row.entry == "workflow_node"
            assert row.response_time_ms is not None and row.response_time_ms >= 0
            assert row.error_message is None
            stored = " ".join(str(getattr(row, c.key)) for c in row.__mapper__.column_attrs)
            assert "s3cret" not in stored and "zz-tok-zz" not in stored

    async def test_an_error_status_is_a_failed_call(
        self, world: World, service: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _serve(monkeypatch, lambda r: httpx.Response(503, text="down"))
        outcome = await _run(
            world,
            service,
            await world.user("alice"),
            _blueprint(_http(method="POST", url="https://api.example.com/x", body="{}")),
        )
        assert outcome.status == "failed"
        (row,) = await _records(world, 1)
        assert (row.request_method, row.response_status, row.success) == ("POST", 503, False)

    @pytest.mark.parametrize(
        ("url", "recorded"),
        [
            # A value that does not look like a token is written *** all the
            # same: it is where a variable stands that counts.
            ("https://api.example.com/hooks/{{env.T}}/send", "https://api.example.com/hooks/***/send"),
            ("https://api.example.com/t/pre-{{env.T}}", "https://api.example.com/t/***"),
            # The host a variable fills in is kept; its path segments are not.
            ("{{env.HOST}}/hooks/{{env.T}}", "https://api.example.com/hooks/***"),
            ("{{env.BASE}}/send", "https://api.example.com/***/***/send"),
            ("https://{{env.LABEL}}.example.com/x", "https://eu.example.com/x"),
        ],
    )
    async def test_a_path_segment_a_variable_fills_in_is_recorded_masked(
        self,
        world: World,
        service: Any,
        monkeypatch: pytest.MonkeyPatch,
        url: str,
        recorded: str,
    ) -> None:
        sent: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(str(request.url))
            return httpx.Response(200, json={})

        _serve(monkeypatch, handler)
        env = {
            "T": "hunter2",
            "HOST": "https://api.example.com",
            "BASE": "https://api.example.com/v1/hunter2",
            "LABEL": "eu",
        }
        outcome = await _run(
            world, service, await world.user("alice"), _blueprint(_http(url=url)), env
        )
        assert outcome.status == "completed", outcome.error
        assert "hunter2" in sent[0] or "eu.example.com" in sent[0]
        (row,) = await _records(world, 1)
        assert row.request_url == recorded

    async def test_a_redirect_that_keeps_the_path_does_not_record_the_value(
        self, world: World, service: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A relative ``Location`` is joined to the path the variable is in."""

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/send"):
                return httpx.Response(302, headers={"location": "done"})
            return httpx.Response(200, json={})

        _serve(monkeypatch, handler)
        outcome = await _run(
            world,
            service,
            await world.user("alice"),
            _blueprint(_http(url="https://api.example.com/hooks/{{env.T}}/send")),
            {"T": "hunter2"},
        )
        assert outcome.status == "completed", outcome.error
        rows = await _records(world, 2)
        assert sorted(row.request_url for row in rows) == [
            "https://api.example.com/hooks/***/done",
            "https://api.example.com/hooks/***/send",
        ]

    @pytest.mark.parametrize(
        ("url", "handler", "kind"),
        [
            ("https://db.internal/x", lambda r: httpx.Response(200), "blocked_address"),
            (
                "https://api.example.com/x",
                lambda r: (_ for _ in ()).throw(httpx.ConnectError("no route", request=r)),
                "ConnectError",
            ),
            (
                "https://api.example.com/x",
                lambda r: (_ for _ in ()).throw(httpx.ReadTimeout("slow", request=r)),
                "timeout",
            ),
            (
                "https://api.example.com/x",
                lambda r: httpx.Response(200, content=b"x" * 5000),
                "response_too_large",
            ),
        ],
        ids=["blocked", "connect-error", "timeout", "too-large"],
    )
    async def test_a_request_without_an_answer_records_the_kind_of_error(
        self,
        world: World,
        service: Any,
        monkeypatch: pytest.MonkeyPatch,
        url: str,
        handler: Handler,
        kind: str,
    ) -> None:
        _serve(monkeypatch, handler)
        outcome = await _run(
            world,
            service,
            await world.user("alice"),
            _blueprint(_http(url=url, max_response_bytes=1000)),
        )
        assert outcome.status == "failed"
        (row,) = await _records(world, 1)
        assert (row.success, row.error_message) == (False, kind)
        assert row.request_url == url

    async def test_a_request_that_is_not_sent_leaves_no_record(
        self, world: World, service: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _serve(monkeypatch, lambda r: httpx.Response(200))
        outcome = await _run(
            world,
            service,
            await world.user("alice"),
            _blueprint(_http(url="https://api.example.com/{{input.missing}}")),
        )
        assert outcome.status == "failed"
        await asyncio.sleep(0.1)
        assert await _records(world, 0) == []

    async def test_the_items_of_a_batch_are_recorded_under_the_batch_step(
        self, world: World, service: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _serve(monkeypatch, lambda r: httpx.Response(200, text="ok"))
        batch = {
            "id": "batch_1",
            "type": "iteration",
            "position": {"x": 0, "y": 0},
            "data": {
                "items": "{{input.rows}}",
                "step": {
                    "type": "httpRequest",
                    "data": {"url": "https://api.example.com/items/{{item}}"},
                },
            },
        }
        outcome = await _run(world, service, await world.user("alice"), _blueprint(batch))
        assert outcome.status == "completed", outcome.error
        rows = await _records(world, 2)
        assert {row.action_name for row in rows} == {"batch_1"}
        # The item fills in a path segment, so the records do not show it.
        assert [row.request_url for row in rows] == [
            "https://api.example.com/items/***",
            "https://api.example.com/items/***",
        ]


class TestRecordingDoesNotGetInTheWay:
    async def test_a_record_that_cannot_be_written_does_not_fail_the_request(
        self, world: World, service: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _serve(monkeypatch, lambda r: httpx.Response(200, text="ok"))

        def broken(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("no recorder")

        monkeypatch.setattr("fim_one.core.assembly.calls.call_recorder", broken)
        outcome = await _run(
            world,
            service,
            await world.user("alice"),
            _blueprint(_http(url="https://api.example.com/x")),
        )
        assert outcome.status == "completed", outcome.error

    async def test_the_step_does_not_wait_for_the_record(
        self, world: World, service: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The record is written in a task of its own: a database that
        takes its time does not hold the step."""
        from fim_one.core.assembly import calls

        _serve(monkeypatch, lambda r: httpx.Response(200, text="ok"))
        release = asyncio.Event()
        written: list[dict[str, Any]] = []

        def slow_recorder(*_args: Any, **_kwargs: Any) -> Any:
            async def record(**call: Any) -> None:
                await release.wait()
                written.append(call)

            return record

        monkeypatch.setattr(calls, "call_recorder", slow_recorder)
        outcome = await asyncio.wait_for(
            _run(
                world,
                service,
                await world.user("alice"),
                _blueprint(_http(url="https://api.example.com/x")),
            ),
            timeout=10,
        )
        assert outcome.status == "completed", outcome.error
        assert written == []
        release.set()
        for _ in range(100):
            if written:
                break
            await asyncio.sleep(0.01)
        assert [call["request_url"] for call in written] == ["https://api.example.com/x"]


class TestWhereAdministratorsSeeThem:
    async def test_the_call_records_list_shows_them_and_the_statistics_do_not_count_them(
        self, world: World, service: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _serve(monkeypatch, lambda r: httpx.Response(404, text="nope"))
        alice, root = await world.user("alice"), await world.user("root", admin=True)
        outcome = await _run(
            world, service, alice, _blueprint(_http(url="https://api.example.com/x?k=v"))
        )
        await _records(world, 1)

        listed = (await world.call("GET", "/api/admin/call-log?kind=http", by=root)).json()
        (item,) = listed["items"]
        assert (item["action"], item["target_type"], item["outcome"]) == (
            "call.http",
            "http",
            "failed",
        )
        assert item["admin_id"] == alice.id
        assert item["detail"] is None
        assert item["extra"]["request_url"] == "https://api.example.com/x"
        assert item["extra"]["response_status"] == 404
        assert item["extra"]["action_name"] == "http_1"
        assert item["extra"]["workflow_run_id"] == outcome.run_id
        others = (await world.call("GET", "/api/admin/call-log?kind=connector", by=root)).json()
        assert others["items"] == []

        stats = (await world.call("GET", "/api/admin/connector-stats", by=root)).json()
        assert stats["total_calls"] == 0
        assert stats["top_connectors"] == []
