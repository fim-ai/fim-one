"""A request holds at most one pooled connection at a time.

A handler that keeps its request session's connection checked out while it
opens a second session waits for a connection that only requests like
itself could give back: once as many of them arrive together as the pool
has connections, each holds one, none gets a second, and every request of
the instance waits out the pool's timeout. Measured against the assembled
application on a pool of :data:`POOL` connections, on SQLite and (with
``FIM_TEST_PG_URL``) on PostgreSQL.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from typing import Any

import pytest
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import select
from starlette.requests import Request

from fim_one.db import create_session, end_read, init_db, shutdown_db
from fim_one.db import engine as engine_mod
from fim_one.db.models import User
from fim_one.web.auth import get_current_user, get_current_user_optional
from fim_one.web.services import chat_turns

from .held_request import HeldRequest
from .test_chat_turns import alice, start, until, usage  # noqa: F401
from .usage.harness import Usage
from .usage.provider import Provider, provider  # noqa: F401

# Nothing here holds one connection while it asks for another (tests/pool_guard.py).
# The waits below are longer than the suite-wide 30s cap: a nested checkout
# waits out POOL_TIMEOUT, and that timeout has to sit well above a noisy runner.
pytestmark = [
    pytest.mark.usefixtures("nested_checkouts"),
    pytest.mark.timeout(90),
]

# The pool's connections, overflow included, and how long a checkout waits.
POOL = 4
# CI runners have taken ~3.7s for the unrelated request below; a nested
# checkout still waits out this timeout, so the two stay distinguishable.
POOL_TIMEOUT = 12.0
# More requests at once than the pool has connections.
SIMULTANEOUS = POOL + 3
# An unrelated request is answered well inside the pool's timeout.
PROMPT_SECONDS = POOL_TIMEOUT / 2


@pytest.fixture
async def small_pool(
    usage: Usage,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[Usage]:
    """The application's engine rebuilt on the same database with a pool of :data:`POOL`."""
    real = engine_mod.create_async_engine

    def _small(url: Any, **kwargs: Any) -> Any:
        kwargs.update(pool_size=POOL - 1, max_overflow=1, pool_timeout=POOL_TIMEOUT)
        return real(url, **kwargs)

    monkeypatch.setattr(engine_mod, "create_async_engine", _small)
    await shutdown_db()
    await init_db()
    yield usage


class TestSimultaneousResume:
    @pytest.mark.parametrize("named", [True, False], ids=["turn_id", "running_turn"])
    async def test_more_followers_than_connections_arrive_together(
        self,
        small_pool: Usage,
        provider: Provider,  # noqa: F811
        alice: User,  # noqa: F811
        named: bool,
    ) -> None:
        app = small_pool
        conversation = await app.conversation(alice)
        provider.hang_at = 3
        turn_id, body = await start(app, alice, conversation.id)
        await body.aclose()
        await asyncio.wait_for(provider.hung.wait(), 20)
        # The turn's own writes have settled.
        await asyncio.sleep(0.5)

        payload: dict[str, Any] = {"conversation_id": conversation.id, "cursor": -1}
        if named:
            payload["turn_id"] = turn_id
        followers = [
            HeldRequest(app.app, "POST", "/api/chat/resume", payload, app.auth(alice))
            for _ in range(SIMULTANEOUS)
        ]
        try:
            # Someone else's request, sent while the followers establish.
            began = time.monotonic()
            await asyncio.wait_for(
                app.call("GET", "/api/conversations", by=alice), POOL_TIMEOUT * 3
            )
            took = time.monotonic() - began
            await until(
                lambda: all(f.status is not None for f in followers),
                "every follower to be answered",
                timeout=POOL_TIMEOUT * 4,
            )
            assert [f.status for f in followers] == [200] * SIMULTANEOUS
            await until(
                lambda: all(f.saw(b"resume_caught_up") for f in followers),
                "every follower to catch up",
            )
            assert took < PROMPT_SECONDS, f"an unrelated request waited {took:.1f}s"
        finally:
            await chat_turns.stop_local_turns(timeout=10)
            for follower in followers:
                await follower.end()


def _checked_out() -> int:
    assert engine_mod._engine is not None
    return int(engine_mod._engine.pool.checkedout())  # type: ignore[attr-defined]


def _request(app: Usage, user: User) -> tuple[Request, HTTPAuthorizationCredentials]:
    scope = {"type": "http", "method": "GET", "path": "/api/me", "headers": [], "state": {}}
    return Request(scope), HTTPAuthorizationCredentials(
        scheme="Bearer", credentials=app.token(user)
    )


class TestDependenciesLeaveNoConnectionHeld:
    """A dependency that reads on the request's session gives the connection back."""

    @pytest.mark.parametrize("dependency", [get_current_user, get_current_user_optional])
    async def test_authentication(
        self,
        usage: Usage,  # noqa: F811
        alice: User,  # noqa: F811
        dependency: Any,
    ) -> None:
        request, credentials = _request(usage, alice)
        async with create_session() as db:
            base = _checked_out()
            user = await dependency(request, credentials, db)
            assert user.id == alice.id
            assert _checked_out() == base
            # The user is still the session's: the handler changes and commits it.
            assert user in db
            user.display_name = "Alice"
            await db.commit()
        async with create_session() as db:
            stored = (await db.execute(select(User).where(User.id == alice.id))).scalar_one()
            assert stored.display_name == "Alice"

    async def test_changes_waiting_on_the_session_are_left_alone(
        self,
        usage: Usage,  # noqa: F811
        alice: User,  # noqa: F811
    ) -> None:
        async with create_session() as db:
            user = (await db.execute(select(User).where(User.id == alice.id))).scalar_one()
            user.display_name = "not yet"
            await end_read(db)
            # Still the caller's transaction: nothing was committed for it.
            assert db.in_transaction()
            await db.rollback()
        async with create_session() as db:
            stored = (await db.execute(select(User).where(User.id == alice.id))).scalar_one()
            assert stored.display_name != "not yet"

    async def test_a_handler_with_a_session_of_its_own_gets_by_on_one_connection(
        self,
        small_pool: Usage,
        alice: User,  # noqa: F811
    ) -> None:
        """Authenticated routes that read on a session of their own, arriving together."""
        app = small_pool
        conversation = await app.conversation(alice)
        began = time.monotonic()
        answers = await asyncio.wait_for(
            asyncio.gather(
                *[
                    app.call(
                        "GET",
                        f"/api/conversations/{conversation.id}/artifacts",
                        by=alice,
                        expect=(200, 500),
                    )
                    for _ in range(SIMULTANEOUS)
                ],
                return_exceptions=True,
            ),
            POOL_TIMEOUT * 4,
        )
        took = time.monotonic() - began
        assert [getattr(a, "status_code", a) for a in answers] == [200] * SIMULTANEOUS
        assert took < PROMPT_SECONDS, f"the requests waited {took:.1f}s for connections"
