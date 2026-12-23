# ruff: noqa: F811  (the harness fixtures are imported by name)
"""The audit records of publishing: the MCP switch, review webhooks and their
callbacks, workflow runs started through the published API and the task
center, and runs stopped there.

These requests also prove the routes for ``tests/audit/test_route_proofs.py``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import time
import uuid
from collections.abc import AsyncIterator
from itertools import pairwise
from typing import Any

import httpx
import pytest
from sqlalchemy import update

from fim_one.db.models import Agent, ApiKey, User
from fim_one.db.models.organization import Organization
from fim_one.db.models.workflow import Workflow, WorkflowRun
from fim_one.web import alerts
from fim_one.web.alerts import sign
from tests.audit.harness import World, backends, world  # noqa: F401

# No request of these holds one connection while it asks for another (tests/pool_guard.py).
pytestmark = pytest.mark.usefixtures("nested_checkouts")


PLAIN = {
    "schema_version": 2,
    "nodes": [
        {"id": a, "type": t, "position": {"x": 0, "y": 0}, "data": {"type": t.upper()}}
        for a, t in (("start_1", "start"), ("end_1", "end"))
    ],
    "edges": [
        {"id": f"{a}->{b}", "source": a, "target": b} for a, b in pairwise(["start_1", "end_1"])
    ],
    "viewport": {"x": 0, "y": 0, "zoom": 1},
}
HOOK = "https://reviews.example.test/hook"


@pytest.fixture(params=backends())
def audit_backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture()
async def service(world: World, tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    from fim_one.core.workflow import run_service as rs
    from fim_one.core.workflow.rate_limiter import WorkflowRateLimiter

    runs = rs.WorkflowRunService(
        rate_limiter=WorkflowRateLimiter(max_runs_per_minute=100_000, max_concurrent_runs=1000)
    )
    monkeypatch.setattr(rs, "_default_service", runs)
    monkeypatch.setattr("fim_one.core.assembly.sandbox._BASE", tmp_path / "run-sandboxes")
    await world.enable_module("workflows")
    yield runs
    for _ in range(200):
        if not runs.active_run_ids():
            break
        await asyncio.sleep(0.02)


@pytest.fixture
def outbox(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200)

    async def resolve(host: str) -> str:
        return "93.184.216.34"

    monkeypatch.setattr(alerts, "resolve_host", resolve)
    monkeypatch.setattr(
        alerts, "client_factory", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    return sent


async def _key(world: World, user: User) -> dict[str, str]:
    raw = "fim_" + secrets.token_hex(24)
    await world.add(
        ApiKey(
            id=str(uuid.uuid4()),
            user_id=user.id,
            name="k",
            key_prefix=raw[:8],
            key_hash=hashlib.sha256(raw.encode()).hexdigest(),
            scopes="agents:invoke",
            is_active=True,
        )
    )
    return {"Authorization": f"Bearer {raw}"}


async def _workflow(world: World, owner: User) -> Workflow:
    wf = Workflow(
        id="wf-1", user_id=owner.id, name="nightly", blueprint=PLAIN, status="active", is_active=True
    )
    await world.add(wf)
    return wf


def _signed(secret: str, body: dict[str, Any]) -> dict[str, Any]:
    raw = json.dumps(body).encode()
    ts = str(int(time.time()))
    return {
        "content": raw,
        "headers": {
            "Content-Type": "application/json",
            "X-FIM-Timestamp": ts,
            "X-FIM-Signature": sign(secret, ts, raw),
        },
    }


class TestTheMcpSwitch:
    async def test_switching_an_agent_and_a_workflow(self, world: World, service: Any) -> None:
        alice = await world.user("alice")
        agent = Agent(id="a-1", user_id=alice.id, name="Helper", status="draft", is_active=True)
        await world.add(agent)
        await _workflow(world, alice)

        await world.call("PUT", "/api/publishing/agents/a-1", by=alice, json={"mcp_enabled": True})
        await world.call(
            "PUT", "/api/publishing/workflows/wf-1", by=alice, json={"mcp_enabled": True}
        )

        row = await world.one("agent.update", actor=alice, target=("agent", "a-1"))
        assert row.changes == {"mcp_enabled": {"from": False, "to": True}}
        await world.one("workflow.update", actor=alice, target=("workflow", "wf-1"))


class TestTheReviewWebhook:
    async def test_configuring_and_the_decisions_that_come_back(
        self, world: World, outbox: list[httpx.Request]
    ) -> None:
        alice, bob = await world.user("alice"), await world.user("bob")
        org = await world.org("acme", alice, member=bob)
        async with world.factory() as db:
            await db.execute(
                update(Organization).where(Organization.id == org.id).values(review_agents=True)
            )
            await db.commit()
        secret = (
            await world.call(
                "PUT", f"/api/orgs/{org.id}/reviews/webhook", by=alice, json={"url": HOOK}
            )
        ).json()["data"]["secret"]
        (configured,) = await world.events("org.update")
        assert configured.actor_id == alice.id
        # Neither the address nor the secret is in the record.
        assert HOOK not in json.dumps(configured.changes) and secret not in json.dumps(
            configured.changes
        )

        for name in ("first", "second"):
            await world.add(
                Agent(id=f"a-{name}", user_id=bob.id, name=name, status="draft", is_active=True)
            )
            await world.call(
                "POST", f"/api/agents/a-{name}/publish", by=bob,
                json={"scope": "org", "org_id": org.id},
            )
        path = f"/api/review-callbacks/{org.id}"
        for _ in range(200):
            if len(outbox) == 2:
                break
            await asyncio.sleep(0.02)
        sent = {json.loads(r.content)["resource_id"]: json.loads(r.content) for r in outbox}
        for resource_id, decision in (("a-first", "approve"), ("a-second", "reject")):
            body = {
                "delivery_id": sent[resource_id]["delivery_id"],
                "resource_type": "agent",
                "resource_id": resource_id,
                "decision": decision,
            }
            await world.call("POST", path, **_signed(secret, body))
        actions = {(r.resource_id, r.action) for r in await world.reviews()}
        assert {("a-first", "approved"), ("a-second", "rejected")} <= actions

        await world.call("DELETE", f"/api/orgs/{org.id}/reviews/webhook", by=alice)
        assert len(await world.events("org.update")) >= 2


class TestRunsThroughThePublishedApi:
    async def test_starting_retrying_and_stopping(self, world: World, service: Any) -> None:
        alice = await world.user("alice")
        await _workflow(world, alice)
        key = await _key(world, alice)

        sync = (
            await world.call(
                "POST", "/api/v1/workflows/wf-1/invoke", headers=key, json={"inputs": {}}
            )
        ).json()
        await world.call(
            "POST", "/api/v1/workflows/wf-1/invoke/stream", headers=key, json={"inputs": {}}
        )
        await world.call(
            "POST", "/api/v1/workflows/wf-1/invoke/async", headers=key,
            json={"inputs": {}}, expect=202,
        )
        for _ in range(200):
            if not service.active_run_ids():
                break
            await asyncio.sleep(0.02)
        await world.call("POST", f"/api/tasks/{sync['run_id']}/retry", by=alice, expect=202)
        started = await world.events("workflow.run_started")
        assert len(started) == 4
        assert {row.actor_id for row in started} == {alice.id}

        for run_id in ("run-wait-1", "run-wait-2"):
            await world.add(
                WorkflowRun(
                    id=run_id,
                    workflow_id="wf-1",
                    user_id=alice.id,
                    blueprint_snapshot=PLAIN,
                    inputs={},
                    status="waiting",
                    mode="api",
                )
            )
        await world.call("POST", "/api/v1/runs/run-wait-1/cancel", headers=key)
        await world.call("POST", "/api/tasks/run-wait-2/stop", by=alice)
        cancelled = {row.workflow_run_id for row in await world.events("workflow.run_cancelled")}
        assert cancelled == {"run-wait-1", "run-wait-2"}
