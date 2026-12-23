"""The published API, the MCP endpoint and the task center.

The application runs as it is assembled for production, with the model
provider of the usage tests in place of the network (every model call
answers "pong" and bills a fixed amount), on SQLite and (with
``FIM_TEST_PG_URL``) PostgreSQL. An agent is called through
``/api/v1/agents/{id}/invoke`` (sync, stream, async), a workflow through
``/api/v1/workflows/{id}/invoke``, both as tools of ``/api/mcp`` (with the
MCP SDK's own client), and the runs are found again in ``/api/tasks``.
"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
import uuid
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from fim_one.db import create_session
from fim_one.db.models import ApiKey, ChatTurnRun, Conversation, User
from fim_one.db.models.workflow import Workflow, WorkflowRun

from .test_chat_turns import alice, until, usage  # noqa: F401
from .usage.harness import Usage, events
from .usage.provider import Provider, provider  # noqa: F401

# No request of these holds one connection while it asks for another (tests/pool_guard.py).
pytestmark = [pytest.mark.timeout(120), pytest.mark.usefixtures("nested_checkouts")]


async def _key(usage: Usage, user: User, scopes: str | None = "agents:invoke") -> str:  # noqa: F811
    raw = "fim_" + secrets.token_hex(24)
    await usage.add(
        ApiKey(
            id=str(uuid.uuid4()),
            user_id=user.id,
            name="published",
            key_prefix=raw[:8],
            key_hash=hashlib.sha256(raw.encode()).hexdigest(),
            scopes=scopes,
            is_active=True,
        )
    )
    return raw


def _bearer(raw: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {raw}"}


async def _workflow(usage: Usage, owner: User, **fields: Any) -> Workflow:  # noqa: F811
    from fim_one.db.models import SystemSetting

    from .usage.test_entry_matrix import ONE_STEP

    async with create_session() as db:
        found = (
            await db.execute(
                select(SystemSetting).where(SystemSetting.key == "feature.workflows")
            )
        ).scalar_one_or_none()
    if found is None:
        await usage.add(SystemSetting(key="feature.workflows", value="true"))
    row = Workflow(
        id=str(uuid.uuid4()),
        user_id=owner.id,
        name=fields.pop("name", "Pong flow"),
        blueprint=ONE_STEP,
        status="active",
        is_active=fields.pop("is_active", True),
        **fields,
    )
    await usage.add(row)
    return row


@pytest.fixture
async def service(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Any:
    """The run service with its limits out of the way."""
    from fim_one.core.workflow import run_service as rs
    from fim_one.core.workflow.rate_limiter import WorkflowRateLimiter

    svc = rs.WorkflowRunService(
        rate_limiter=WorkflowRateLimiter(max_runs_per_minute=100_000, max_concurrent_runs=1000)
    )
    monkeypatch.setattr(rs, "_default_service", svc)
    monkeypatch.setattr("fim_one.core.assembly.sandbox._BASE", tmp_path / "run-sandboxes")
    yield svc
    for _ in range(200):
        if not svc.active_run_ids():
            break
        await asyncio.sleep(0.02)


# ---------------------------------------------------------------------------
# Agents
# ---------------------------------------------------------------------------


class TestARefusedCall:
    async def test_leaves_nothing_for_a_later_turn_to_wait_for(
        self,
        usage: Usage,
        alice: User,
        provider: Provider,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from fim_one.web.exceptions import AppError
        from fim_one.web.services import chat_turns

        async def refuse(*_args: Any, **_kwargs: Any) -> None:
            raise AppError("turn_already_running", status_code=409)

        agent = await usage.agent(alice)
        key = await _key(usage, alice)
        monkeypatch.setattr("fim_one.web.services.published_runs._refuse_early", refuse)
        await usage.call(
            "POST",
            f"/api/v1/agents/{agent.id}/invoke/async",
            json={"input": "say pong"},
            headers=_bearer(key),
            expect=409,
        )
        assert chat_turns._PREPARING == []


class TestAgentInvoke:
    async def test_sync_invoke_answers_and_records_the_call_as_api(
        self, usage: Usage, alice: User, provider: Provider  # noqa: F811
    ) -> None:
        agent = await usage.agent(alice)
        key = await _key(usage, alice)
        response = await usage.call(
            "POST",
            f"/api/v1/agents/{agent.id}/invoke",
            json={"input": "say pong"},
            headers=_bearer(key),
        )
        body = response.json()
        assert body["status"] == "completed", body
        # The test provider's one reply, which the agent takes as its answer.
        assert '"answer": "pong"' in body["answer"]
        assert body["run_id"]
        async with create_session() as db:
            conv = (
                await db.execute(
                    select(Conversation).where(Conversation.id == body["conversation_id"])
                )
            ).scalar_one()
            record = (
                await db.execute(
                    select(ChatTurnRun).where(ChatTurnRun.turn_id == body["run_id"])
                )
            ).scalar_one()
        assert (conv.user_id, conv.agent_id) == (alice.id, agent.id)
        assert (record.entry, record.keep_running, record.status) == ("api", False, "completed")
        rows = await usage.rows()
        assert rows and {r.entry for r in rows if r.source_type == "conversation"} <= {
            "api",
            "background",
        }
        assert any(r.entry == "api" for r in rows)
        assert {r.user_id for r in rows} == {alice.id}
        assert sum(r.total_tokens for r in rows) == provider.billed

    async def test_continuing_a_conversation_keeps_it(
        self, usage: Usage, alice: User, provider: Provider  # noqa: F811
    ) -> None:
        agent = await usage.agent(alice)
        key = await _key(usage, alice)
        first = (
            await usage.call(
                "POST", f"/api/v1/agents/{agent.id}/invoke",
                json={"input": "say pong"}, headers=_bearer(key),
            )
        ).json()
        second = (
            await usage.call(
                "POST", f"/api/v1/agents/{agent.id}/invoke",
                json={"input": "again", "conversation_id": first["conversation_id"]},
                headers=_bearer(key),
            )
        ).json()
        assert second["conversation_id"] == first["conversation_id"]
        assert second["status"] == "completed"

    async def test_stream_sends_the_chat_events(
        self, usage: Usage, alice: User, provider: Provider  # noqa: F811
    ) -> None:
        agent = await usage.agent(alice)
        key = await _key(usage, alice)
        response = await usage.call(
            "POST",
            f"/api/v1/agents/{agent.id}/invoke/stream",
            json={"input": "say pong"},
            headers=_bearer(key),
        )
        names = [name for name, _ in events(response.text)]
        assert "done" in names and names[-1] == "end"
        assert response.headers["x-turn-id"]
        assert response.headers["x-conversation-id"]

    async def test_async_submit_runs_without_the_connection(
        self, usage: Usage, alice: User, provider: Provider  # noqa: F811
    ) -> None:
        agent = await usage.agent(alice)
        key = await _key(usage, alice)
        response = await usage.call(
            "POST",
            f"/api/v1/agents/{agent.id}/invoke/async",
            json={"input": "say pong"},
            headers=_bearer(key),
            expect=202,
        )
        submitted = response.json()
        run_id = submitted["run_id"]
        assert submitted["status"] == "running"
        assert submitted["status_url"] == f"/api/v1/runs/{run_id}"

        async def finished() -> bool:
            status = (
                await usage.call("GET", f"/api/v1/runs/{run_id}", headers=_bearer(key))
            ).json()
            return bool(status["status"] != "running")

        await until(finished, "the async turn to finish")
        status = (await usage.call("GET", f"/api/v1/runs/{run_id}", headers=_bearer(key))).json()
        assert (status["kind"], status["status"]) == ("agent", "completed")
        assert '"answer": "pong"' in status["answer"]
        async with create_session() as db:
            record = (
                await db.execute(select(ChatTurnRun).where(ChatTurnRun.turn_id == run_id))
            ).scalar_one()
        assert (record.entry, record.keep_running) == ("api", True)
        # Ended: nothing to stop.
        await usage.call(
            "POST", f"/api/v1/runs/{run_id}/cancel", headers=_bearer(key), expect=409
        )

    async def test_a_key_without_the_scope_is_refused(
        self, usage: Usage, alice: User, provider: Provider  # noqa: F811
    ) -> None:
        agent = await usage.agent(alice)
        chat_only = await _key(usage, alice, "chat")
        await usage.call(
            "POST",
            f"/api/v1/agents/{agent.id}/invoke",
            json={"input": "say pong"},
            headers=_bearer(chat_only),
            expect=403,
        )
        unrestricted = await _key(usage, alice, None)
        await usage.call(
            "POST",
            f"/api/v1/agents/{agent.id}/invoke",
            json={"input": "say pong"},
            headers=_bearer(unrestricted),
        )
        await usage.call(
            "POST", f"/api/v1/agents/{agent.id}/invoke", json={"input": "x"}, expect=401
        )

    async def test_an_agent_the_caller_cannot_use_is_refused_and_leaves_nothing(
        self, usage: Usage, alice: User, provider: Provider  # noqa: F811
    ) -> None:
        bob = await usage.user("bob")
        private = await usage.agent(bob)
        key = await _key(usage, alice)
        response = await usage.call(
            "POST",
            f"/api/v1/agents/{private.id}/invoke",
            json={"input": "say pong"},
            headers=_bearer(key),
            expect=(403, 404),
        )
        assert response.status_code in (403, 404)
        async with create_session() as db:
            conversations = (
                await db.execute(select(Conversation).where(Conversation.user_id == alice.id))
            ).scalars().all()
        assert conversations == []
        assert provider.calls == 0

    async def test_someone_elses_run_is_not_found(
        self, usage: Usage, alice: User, provider: Provider  # noqa: F811
    ) -> None:
        agent = await usage.agent(alice)
        key = await _key(usage, alice)
        body = (
            await usage.call(
                "POST", f"/api/v1/agents/{agent.id}/invoke",
                json={"input": "say pong"}, headers=_bearer(key),
            )
        ).json()
        bob = await usage.user("bob")
        bob_key = await _key(usage, bob)
        await usage.call(
            "GET", f"/api/v1/runs/{body['run_id']}", headers=_bearer(bob_key), expect=404
        )


# ---------------------------------------------------------------------------
# Workflows
# ---------------------------------------------------------------------------


class TestWorkflowInvoke:
    async def test_the_workflows_switch_closes_every_way_to_start_a_run(
        self, usage: Usage, alice: User, provider: Provider, service: Any  # noqa: F811
    ) -> None:
        from sqlalchemy import func, update

        from fim_one.db.models import SystemSetting

        wf = await _workflow(usage, alice, mcp_enabled=True)
        key = await _key(usage, alice)
        base = f"/api/v1/workflows/{wf.id}/invoke"
        run = (
            await usage.call("POST", base, json={"inputs": {}}, headers=_bearer(key))
        ).json()
        assert run["status"] == "completed", run

        async def switch(value: str) -> None:
            async with create_session() as db:
                await db.execute(
                    update(SystemSetting)
                    .where(SystemSetting.key == "feature.workflows")
                    .values(value=value)
                )
                await db.commit()

        async def runs() -> int:
            async with create_session() as db:
                return int(
                    await db.scalar(select(func.count()).select_from(WorkflowRun)) or 0
                )

        await switch("false")
        for suffix in ("", "/stream", "/async"):
            for auth in ({"headers": _bearer(key)}, {"by": alice}):
                refused = await usage.call(
                    "POST", base + suffix, json={"inputs": {}}, expect=404, **auth
                )
                assert refused.json()["detail"] == "module_disabled"
        refused = await usage.call(
            "POST", f"/api/tasks/{run['run_id']}/retry", by=alice, expect=404
        )
        assert refused.json()["detail"] == "module_disabled"
        assert await runs() == 1

        await switch("true")
        again = await usage.call(
            "POST", f"/api/tasks/{run['run_id']}/retry", by=alice, expect=202
        )
        assert again.json()["data"]["kind"] == "workflow_run"

    async def test_sync_invoke_runs_it_as_the_caller_in_api_mode(
        self, usage: Usage, alice: User, provider: Provider, service: Any  # noqa: F811
    ) -> None:
        wf = await _workflow(usage, alice)
        key = await _key(usage, alice)
        body = (
            await usage.call(
                "POST", f"/api/v1/workflows/{wf.id}/invoke",
                json={"inputs": {}}, headers=_bearer(key),
            )
        ).json()
        assert body["status"] == "completed", body
        assert body["kind"] == "workflow"
        async with create_session() as db:
            run = (
                await db.execute(select(WorkflowRun).where(WorkflowRun.id == body["run_id"]))
            ).scalar_one()
        assert (run.user_id, run.mode) == (alice.id, "api")
        rows = await usage.rows(source_type="workflow_run")
        assert rows and {r.entry for r in rows} == {"api"}

    async def test_async_and_status(
        self, usage: Usage, alice: User, provider: Provider, service: Any  # noqa: F811
    ) -> None:
        wf = await _workflow(usage, alice)
        key = await _key(usage, alice)
        submitted = (
            await usage.call(
                "POST", f"/api/v1/workflows/{wf.id}/invoke/async",
                json={"inputs": {}}, headers=_bearer(key), expect=202,
            )
        ).json()

        async def finished() -> bool:
            status = (
                await usage.call(
                    "GET", f"/api/v1/runs/{submitted['run_id']}", headers=_bearer(key)
                )
            ).json()
            return bool(status["status"] not in ("running", "pending"))

        await until(finished, "the async run to finish")
        status = (
            await usage.call("GET", f"/api/v1/runs/{submitted['run_id']}", headers=_bearer(key))
        ).json()
        assert (status["kind"], status["status"]) == ("workflow", "completed")

    async def test_stream(
        self, usage: Usage, alice: User, provider: Provider, service: Any  # noqa: F811
    ) -> None:
        wf = await _workflow(usage, alice)
        key = await _key(usage, alice)
        response = await usage.call(
            "POST", f"/api/v1/workflows/{wf.id}/invoke/stream",
            json={"inputs": {}}, headers=_bearer(key),
        )
        names = [name for name, _ in events(response.text)]
        assert names[0] == "run_started" and names[-1] == "end"

    async def test_a_switched_off_workflow_is_refused(
        self, usage: Usage, alice: User, provider: Provider, service: Any  # noqa: F811
    ) -> None:
        wf = await _workflow(usage, alice, is_active=False)
        key = await _key(usage, alice)
        await usage.call(
            "POST", f"/api/v1/workflows/{wf.id}/invoke",
            json={"inputs": {}}, headers=_bearer(key), expect=403,
        )


# ---------------------------------------------------------------------------
# MCP
# ---------------------------------------------------------------------------


async def _rpc(usage: Usage, key: str, method: str, params: Any = None, **kw: Any) -> Any:  # noqa: F811
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        message["params"] = params
    return await usage.call("POST", "/api/mcp", json=message, headers=_bearer(key), **kw)


class TestMcpEndpoint:
    async def test_lists_only_switched_on_agents_and_workflows(
        self, usage: Usage, alice: User, provider: Provider, service: Any  # noqa: F811
    ) -> None:
        shown = await usage.agent(alice, name="Shown helper", mcp_enabled=True)
        await usage.agent(alice, name="Hidden")
        flow = await _workflow(
            usage,
            alice,
            mcp_enabled=True,
            input_schema={"type": "object", "properties": {"city": {"type": "string"}}},
        )
        key = await _key(usage, alice)
        tools = (await _rpc(usage, key, "tools/list")).json()["result"]["tools"]
        by_title = {t["title"]: t for t in tools}
        assert set(by_title) == {"Shown helper", "Pong flow"}
        assert by_title["Shown helper"]["inputSchema"]["required"] == ["input"]
        assert by_title["Pong flow"]["inputSchema"]["properties"] == {"city": {"type": "string"}}
        assert by_title["Shown helper"]["name"].startswith("agent_shown_helper_")
        assert shown.id.replace("-", "")[:8] in by_title["Shown helper"]["name"]
        assert flow.id.replace("-", "")[:8] in by_title["Pong flow"]["name"]

    async def test_calls_an_agent_and_a_workflow(
        self, usage: Usage, alice: User, provider: Provider, service: Any  # noqa: F811
    ) -> None:
        await usage.agent(alice, name="Helper", mcp_enabled=True)
        await _workflow(usage, alice, mcp_enabled=True)
        key = await _key(usage, alice)
        tools = (await _rpc(usage, key, "tools/list")).json()["result"]["tools"]
        names = {t["title"]: t["name"] for t in tools}
        agent_call = (
            await _rpc(
                usage, key, "tools/call",
                {"name": names["Helper"], "arguments": {"input": "say pong"}},
            )
        ).json()["result"]
        assert agent_call["isError"] is False
        assert '"answer": "pong"' in agent_call["content"][0]["text"]
        flow_call = (
            await _rpc(usage, key, "tools/call", {"name": names["Pong flow"], "arguments": {}})
        ).json()["result"]
        assert flow_call["isError"] is False, flow_call
        rows = await usage.rows()
        assert "mcp" in {r.entry for r in rows}
        assert {r.entry for r in rows if r.source_type == "workflow_run"} == {"mcp"}

    async def test_protocol_details(
        self, usage: Usage, alice: User, provider: Provider  # noqa: F811
    ) -> None:
        key = await _key(usage, alice)
        init = (
            await _rpc(usage, key, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
        ).json()["result"]
        assert init["protocolVersion"] == "2025-06-18"
        assert "tools" in init["capabilities"]
        note = await usage.call(
            "POST", "/api/mcp",
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers=_bearer(key), expect=202,
        )
        assert note.content == b""
        unknown = (await _rpc(usage, key, "resources/list")).json()
        assert unknown["error"]["code"] == -32601
        missing = (
            await _rpc(usage, key, "tools/call", {"name": "nope", "arguments": {}})
        ).json()
        assert missing["error"]["code"] == -32602
        await usage.call("GET", "/api/mcp", headers=_bearer(key), expect=405)
        await usage.call(
            "POST", "/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers=_bearer(await _key(usage, alice, "chat")), expect=403,
        )

    async def test_a_tool_past_the_listing_cap_can_still_be_called(
        self, usage: Usage, alice: User, provider: Provider, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        from fim_one.web.api import mcp_server

        monkeypatch.setattr(mcp_server, "MAX_TOOLS", 1)
        await usage.agent(alice, name="Alpha", mcp_enabled=True)
        beta = await usage.agent(alice, name="Beta", mcp_enabled=True)
        key = await _key(usage, alice)
        listed = (await _rpc(usage, key, "tools/list")).json()["result"]["tools"]
        assert [t["title"] for t in listed] == ["Alpha"]
        name = mcp_server.tool_name("agent", "Beta", beta.id)
        called = (
            await _rpc(usage, key, "tools/call", {"name": name, "arguments": {"input": "hi"}})
        ).json()["result"]
        assert called["isError"] is False

    async def test_an_unknown_run_is_not_found(
        self, usage: Usage, alice: User, provider: Provider  # noqa: F811
    ) -> None:
        key = await _key(usage, alice)
        await usage.call("POST", "/api/v1/runs/nope/cancel", headers=_bearer(key), expect=404)

    async def test_the_sdk_client_connects_lists_and_calls(
        self, usage: Usage, alice: User, provider: Provider  # noqa: F811
    ) -> None:
        import httpx2
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        await usage.agent(alice, name="Helper", mcp_enabled=True)
        key = await _key(usage, alice)
        client = httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=usage.app),
            base_url="http://test",
            headers=_bearer(key),
            timeout=60,
        )
        async with client:
            async with streamable_http_client("http://test/api/mcp", http_client=client) as streams:
                read, write = streams[0], streams[1]
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    listed = await session.list_tools()
                    assert [t.title for t in listed.tools] == ["Helper"]
                    result = await session.call_tool(
                        listed.tools[0].name, {"input": "say pong"}
                    )
        assert not result.is_error
        assert '"answer": "pong"' in str(getattr(result.content[0], "text", ""))


# ---------------------------------------------------------------------------
# Publishing settings
# ---------------------------------------------------------------------------


class TestPublishingSettings:
    async def test_owner_switches_mcp_on_and_others_cannot(
        self, usage: Usage, alice: User, provider: Provider  # noqa: F811
    ) -> None:
        agent = await usage.agent(alice)
        got = (await usage.call("GET", f"/api/publishing/agents/{agent.id}", by=alice)).json()
        assert got["data"] == {"mcp_enabled": False, "embed_keys": []}
        put = await usage.call(
            "PUT", f"/api/publishing/agents/{agent.id}", by=alice, json={"mcp_enabled": True}
        )
        assert put.json()["data"]["mcp_enabled"] is True
        bob = await usage.user("bob")
        await usage.call(
            "PUT", f"/api/publishing/agents/{agent.id}", by=bob,
            json={"mcp_enabled": False}, expect=404,
        )
        # A key, even an unrestricted one, does not reach the portal's settings
        # unless unrestricted; a scoped one never does.
        scoped = await _key(usage, alice)
        await usage.call(
            "GET", f"/api/publishing/agents/{agent.id}", headers=_bearer(scoped), expect=403
        )


# ---------------------------------------------------------------------------
# Task center
# ---------------------------------------------------------------------------


class TestTaskCenter:
    async def test_lists_async_turns_and_workflow_runs_and_retries(
        self, usage: Usage, alice: User, provider: Provider, service: Any  # noqa: F811
    ) -> None:
        agent = await usage.agent(alice)
        key = await _key(usage, alice)
        wf = await _workflow(usage, alice)
        turn = (
            await usage.call(
                "POST", f"/api/v1/agents/{agent.id}/invoke/async",
                json={"input": "say pong"}, headers=_bearer(key), expect=202,
            )
        ).json()
        run = (
            await usage.call(
                "POST", f"/api/v1/workflows/{wf.id}/invoke",
                json={"inputs": {}}, headers=_bearer(key),
            )
        ).json()

        async def turn_done() -> bool:
            async with create_session() as db:
                status = (
                    await db.execute(
                        select(ChatTurnRun.status).where(ChatTurnRun.turn_id == turn["run_id"])
                    )
                ).scalar_one()
            return bool(status != "running")

        await until(turn_done, "the turn to finish")

        listed = (await usage.call("GET", "/api/tasks", by=alice)).json()
        by_id = {item["id"]: item for item in listed["items"]}
        assert by_id[turn["run_id"]]["trigger"] == "api"
        assert by_id[turn["run_id"]]["kind"] == "chat_turn"
        assert by_id[run["run_id"]]["trigger"] == "api"
        assert by_id[run["run_id"]]["kind"] == "workflow_run"
        assert listed["total"] == 2

        scheduled = (await usage.call("GET", "/api/tasks?group=scheduled", by=alice)).json()
        assert scheduled["items"] == []

        retried = (
            await usage.call("POST", f"/api/tasks/{run['run_id']}/retry", by=alice, expect=202)
        ).json()["data"]
        assert retried["kind"] == "workflow_run" and retried["id"] != run["run_id"]

        again = (
            await usage.call("POST", f"/api/tasks/{turn['run_id']}/retry", by=alice, expect=202)
        ).json()["data"]
        assert again["kind"] == "chat_turn"
        assert again["conversation_id"] == turn["conversation_id"]

        async def retried_done() -> bool:
            async with create_session() as db:
                status = (
                    await db.execute(
                        select(ChatTurnRun.status).where(ChatTurnRun.turn_id == again["id"])
                    )
                ).scalar_one()
            return bool(status != "running")

        await until(retried_done, "the retried turn to finish")
        bob = await usage.user("bob")
        await usage.call("POST", f"/api/tasks/{run['run_id']}/retry", by=bob, expect=404)
        await usage.call("POST", f"/api/tasks/{run['run_id']}/stop", by=alice, expect=409)

    async def test_stop_a_running_background_turn(
        self, usage: Usage, alice: User, provider: Provider, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        agent = await usage.agent(alice)
        key = await _key(usage, alice)
        gate = asyncio.Event()
        original = provider.acompletion

        async def slow(**kwargs: Any) -> Any:
            # The agent loop's streamed call waits; the calls made before
            # the turn is admitted (classification) do not.
            if kwargs.get("stream"):
                await gate.wait()
            return await original(**kwargs)

        monkeypatch.setattr("litellm.acompletion", slow)
        turn = (
            await usage.call(
                "POST", f"/api/v1/agents/{agent.id}/invoke/async",
                json={"input": "say pong"}, headers=_bearer(key), expect=202,
            )
        ).json()
        listed = (await usage.call("GET", "/api/tasks?group=async", by=alice)).json()
        item = next(i for i in listed["items"] if i["id"] == turn["run_id"])
        assert item["can_stop"] is True and item["status"] == "running"
        await usage.call("POST", f"/api/tasks/{turn['run_id']}/stop", by=alice)
        gate.set()
        status = (
            await usage.call("GET", f"/api/v1/runs/{turn['run_id']}", headers=_bearer(key))
        ).json()
        assert status["status"] == "cancelled"


class TestTaskPages:
    async def test_every_task_is_on_one_page_across_both_tables(
        self, usage: Usage, alice: User  # noqa: F811
    ) -> None:
        from datetime import UTC, datetime, timedelta

        workflow = await _workflow(usage, alice)
        conversation = await usage.conversation(alice)
        t0 = datetime(2026, 1, 1, tzinfo=UTC)
        await usage.add(
            *(
                WorkflowRun(
                    id=f"run-{i:02d}",
                    workflow_id=workflow.id,
                    user_id=alice.id,
                    blueprint_snapshot={},
                    status="completed",
                    mode="api",
                    started_at=t0 + timedelta(minutes=2 * i),
                )
                for i in range(6)
            ),
            *(
                ChatTurnRun(
                    turn_id=f"turn-{i:02d}",
                    conversation_id=conversation.id,
                    user_id=alice.id,
                    entry="api",
                    mode="react",
                    status="completed",
                    started_at=t0 + timedelta(minutes=2 * i + 1),
                    heartbeat_at=t0,
                    worker_id="w",
                )
                for i in range(6)
            ),
        )
        expected = [f"{kind}-{i:02d}" for i in reversed(range(6)) for kind in ("turn", "run")]

        pages = [
            (await usage.call("GET", f"/api/tasks?size=5&page={n}", by=alice)).json()
            for n in (1, 2, 3, 4)
        ]

        assert [len(p["items"]) for p in pages] == [5, 5, 2, 0]
        assert [item["id"] for p in pages for item in p["items"]] == expected
        assert {(p["total"], p["pages"]) for p in pages} == {(12, 3)}
        scheduled = (await usage.call("GET", "/api/tasks?group=scheduled", by=alice)).json()
        assert (scheduled["total"], scheduled["items"]) == (0, [])
