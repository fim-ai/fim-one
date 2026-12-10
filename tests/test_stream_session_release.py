"""A handler that streams or waits holds no database connection while it does.

The session of ``Depends(get_session)`` is closed once the response has
been sent in full; a handler that follows a turn or waits for a run gives
its connection back first (``fim_one.db.release_session``). Measured on the
engine's pool, with the application assembled as in production, on SQLite
and (with ``FIM_TEST_PG_URL``) on PostgreSQL.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import text

from fim_one.db import create_session, release_session
from fim_one.db import engine as engine_mod
from fim_one.db.models import SystemSetting, User
from fim_one.db.models.workflow import Workflow
from fim_one.web.api import workflows as wf_api
from fim_one.web.schemas.common import ApiResponse
from fim_one.web.services.feature_flags import SETTING_FEATURE_WORKFLOWS
from fim_one.web.services import chat_turns

from .held_request import HeldRequest
from .test_chat_turns import alice, start, until, usage  # noqa: F401
from .usage.harness import Usage
from .usage.provider import Provider, provider  # noqa: F401

FOLLOWERS = 8


def _pool() -> Any:
    assert engine_mod._engine is not None
    return engine_mod._engine.pool


async def _idle_in_transaction() -> int:
    """Connections of this database left open in a transaction (PostgreSQL)."""
    assert engine_mod._engine is not None
    if engine_mod._engine.dialect.name != "postgresql":
        return 0
    async with create_session() as db:
        return int(
            (
                await db.execute(
                    text(
                        "select count(*) from pg_stat_activity "
                        "where datname = current_database() "
                        "and state = 'idle in transaction' and pid <> pg_backend_pid()"
                    )
                )
            ).scalar_one()
        )


async def _quiet(base: int) -> bool:
    return bool(_pool().checkedout() <= base)


@pytest.mark.usefixtures("nested_checkouts")
class TestFollowingATurn:
    async def test_followers_hold_no_connection(
        self,
        usage: Usage,  # noqa: F811
        provider: Provider,  # noqa: F811
        alice: User,  # noqa: F811
    ) -> None:
        conversation = await usage.conversation(alice)
        provider.hang_at = 3
        turn_id, body = await start(usage, alice, conversation.id)
        await body.aclose()
        await asyncio.wait_for(provider.hung.wait(), 20)
        # The turn's own writes have settled: what is checked out from here
        # on is the followers'.
        await asyncio.sleep(0.5)
        base = _pool().checkedout()

        followers = [
            HeldRequest(
                usage.app,
                "POST",
                "/api/chat/resume",
                {"conversation_id": conversation.id, "cursor": -1, "turn_id": turn_id},
                usage.auth(alice),
            )
            for _ in range(FOLLOWERS)
        ]
        try:
            await until(
                lambda: all(f.saw(b"resume_caught_up") for f in followers),
                "every follower to catch up",
            )
            await until(lambda: _quiet(base), "the followers' connections to be given back")
            # Still following, some keepalive polls later.
            await asyncio.sleep(1.0)
            assert all(not f.task.done() for f in followers)
            assert _pool().checkedout() <= base
            assert await _idle_in_transaction() == 0
            # Someone else is answered while they follow.
            await asyncio.wait_for(
                usage.call(
                    "GET", f"/api/conversations/{conversation.id}/active-turn", by=alice
                ),
                10,
            )
        finally:
            await chat_turns.stop_local_turns(timeout=10)
            for follower in followers:
                await follower.end()

    async def test_replaying_a_finished_turn_holds_no_connection(
        self,
        usage: Usage,  # noqa: F811
        provider: Provider,  # noqa: F811
        alice: User,  # noqa: F811
    ) -> None:
        conversation = await usage.conversation(alice)
        await usage.turn("/api/react", alice, conversation=conversation)
        await usage.settle()
        seen: list[int] = []
        real = release_session

        async def _released(session: Any) -> None:
            await real(session)
            seen.append(_pool().checkedout())

        base = _pool().checkedout()
        with patch("fim_one.web.api.chat.release_session", _released):
            response = await usage.call(
                "POST",
                "/api/chat/resume",
                by=alice,
                json={"conversation_id": conversation.id, "cursor": -1},
            )
        assert "resume_done" in response.text
        # Released before the turn's record was looked for and again before
        # the stream began, not when it ended.
        assert seen == [base, base]


class TestWaitingForAWorkflowRun:
    async def _workflow(self, usage: Usage, owner: User) -> tuple[Workflow, str]:
        wf = Workflow(user_id=owner.id, name="hooked", blueprint={"nodes": [], "edges": []})
        await usage.add(wf, SystemSetting(key=SETTING_FEATURE_WORKFLOWS, value="true"))
        async with create_session() as db:
            answer = await wf_api.generate_workflow_api_key(wf.id, current_user=owner, db=db)
        return wf, str(answer.data["api_key"])

    async def test_trigger_holds_no_connection_while_the_run_goes_on(
        self,
        usage: Usage,  # noqa: F811
        alice: User,  # noqa: F811
    ) -> None:
        wf, key = await self._workflow(usage, alice)
        running = asyncio.Event()
        finish = asyncio.Event()

        async def _slow_run(workflow: Workflow, body: Any) -> ApiResponse:
            # The workflow is read after the session was released.
            assert workflow.id == wf.id and workflow.name == "hooked"
            running.set()
            await finish.wait()
            return ApiResponse(data={"ran": workflow.id})

        base = _pool().checkedout()
        with patch.object(wf_api, "_execute_trigger", _slow_run):
            requests = [
                HeldRequest(
                    usage.app,
                    "POST",
                    path,
                    {"inputs": {}},
                    headers,
                )
                for path, headers in (
                    ("/api/workflows/trigger", {"Authorization": f"Bearer {key}"}),
                    (f"/api/workflows/trigger/{key}", {}),
                )
            ]
            try:
                await asyncio.wait_for(running.wait(), 20)
                await until(lambda: _quiet(base), "the triggers' connections to be given back")
                assert _pool().checkedout() <= base
                assert await _idle_in_transaction() == 0
            finally:
                finish.set()
                for request in requests:
                    await request.end()
        assert [r.status for r in requests] == [200, 200]

    async def test_run_stream_holds_no_connection(
        self,
        usage: Usage,  # noqa: F811
        alice: User,  # noqa: F811
    ) -> None:
        wf, _key = await self._workflow(usage, alice)
        finish = asyncio.Event()

        class _Started:
            run_id = "run-1"

            async def events(self, keepalive: float) -> AsyncIterator[tuple[str, Any]]:
                yield "node_started", {"node_id": "n1"}
                await finish.wait()

        class _Service:
            async def start_run(self, workflow: Workflow, **_kwargs: Any) -> _Started:
                assert workflow.id == wf.id
                return _Started()

        base = _pool().checkedout()
        with patch("fim_one.core.workflow.run_service.get_run_service", lambda: _Service()):
            request = HeldRequest(
                usage.app,
                "POST",
                f"/api/workflows/{wf.id}/run",
                {"inputs": {}},
                usage.auth(alice),
            )
            try:
                await until(lambda: request.saw(b"node_started"), "the stream to start")
                assert _pool().checkedout() <= base
                assert await _idle_in_transaction() == 0
            finally:
                finish.set()
                await request.end()
        assert request.status == 200


class TestPublishedWorkflowInvoke:
    """``/api/v1/workflows/{id}/invoke`` and ``/invoke/stream`` wait for the run.

    Their handlers take no session; the module check declared on their
    router must not leave one open for them either.
    """

    WAITING = 6

    async def _held(self, usage: Usage, alice: User, suffix: str) -> None:  # noqa: F811
        from .test_sync_invoke_lifecycle import _key

        wf = Workflow(user_id=alice.id, name="hooked", blueprint={"nodes": [], "edges": []})
        await usage.add(wf, SystemSetting(key=SETTING_FEATURE_WORKFLOWS, value="true"))
        key = await _key(usage, alice)
        finish = asyncio.Event()
        waiting = 0

        class _Outcome:
            run_id = "run-1"
            status = "completed"
            outputs: dict[str, Any] = {}
            error_code = None
            duration_ms = 1

        class _Started:
            run_id = "run-1"

            async def wait(self) -> _Outcome:
                nonlocal waiting
                waiting += 1
                await finish.wait()
                return _Outcome()

            async def events(self, keepalive: float) -> AsyncIterator[tuple[str, Any]]:
                nonlocal waiting
                waiting += 1
                yield "node_started", {"node_id": "n1"}
                await finish.wait()

        class _Service:
            async def start_run(self, workflow: Workflow, **_kwargs: Any) -> _Started:
                assert workflow.id == wf.id
                return _Started()

            def cancel_run(self, run_id: str, **_kwargs: Any) -> bool:
                return False

        async def _all_waiting() -> bool:
            return waiting == self.WAITING

        base = _pool().checkedout()
        with patch("fim_one.core.workflow.run_service.get_run_service", lambda: _Service()):
            requests = [
                HeldRequest(
                    usage.app,
                    "POST",
                    f"/api/v1/workflows/{wf.id}/{suffix}",
                    {"inputs": {}},
                    key,
                )
                for _ in range(self.WAITING)
            ]
            try:
                await until(_all_waiting, "every invoke to be waiting for its run")
                await until(lambda: _quiet(base), "the invokes' connections to be given back")
                # Still waiting a moment later, and still holding nothing.
                await asyncio.sleep(0.5)
                assert all(not r.task.done() for r in requests)
                assert _pool().checkedout() <= base
                assert await _idle_in_transaction() == 0
            finally:
                finish.set()
                for request in requests:
                    await request.end()
        assert [r.status for r in requests] == [200] * self.WAITING

    async def test_invoke_holds_no_connection_while_the_run_goes_on(
        self,
        usage: Usage,  # noqa: F811
        alice: User,  # noqa: F811
    ) -> None:
        await self._held(usage, alice, "invoke")

    async def test_invoke_stream_holds_no_connection(
        self,
        usage: Usage,  # noqa: F811
        alice: User,  # noqa: F811
    ) -> None:
        await self._held(usage, alice, "invoke/stream")
