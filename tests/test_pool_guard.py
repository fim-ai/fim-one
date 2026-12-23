"""The guard that finds a task holding one pooled connection while it takes another."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from .pool_guard import KNOWN, Nested, watch
from .pool_guard_sample import handlers

# The sample handlers stand in for the application.
_ROOT = str(Path(handlers.__file__).resolve().parent)


@pytest.fixture
async def maker(tmp_path: Any) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'guard.db'}", pool_size=3)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


class TestNestedCheckout:
    async def test_a_second_checkout_while_holding_one_is_found(
        self, maker: async_sessionmaker[AsyncSession]
    ) -> None:
        with watch(_ROOT) as seen:
            await handlers.nested(maker)
        assert len(seen.found) == 1
        found = seen.found[0]
        assert found.held.startswith("pool_guard_sample/handlers.py:")
        assert found.held.endswith(" nested") and found.asked.endswith(" nested")
        assert found.held != found.asked
        assert "while holding" in seen.describe()

    @pytest.mark.parametrize(
        "handler",
        [handlers.released_first, handlers.one_after_another, handlers.side_by_side],
    )
    async def test_one_connection_at_a_time_is_not(
        self, maker: async_sessionmaker[AsyncSession], handler: Any
    ) -> None:
        with watch(_ROOT) as seen:
            await handler(maker)
        assert seen.found == []

    async def test_a_session_the_test_holds_is_not_the_applications(
        self, maker: async_sessionmaker[AsyncSession]
    ) -> None:
        with watch(_ROOT) as seen:
            async with maker() as mine:
                await mine.execute(text("select 1"))
                await handlers.read(maker)
        assert seen.found == []

    async def test_nothing_is_recorded_once_the_watch_ends(
        self, maker: async_sessionmaker[AsyncSession]
    ) -> None:
        with watch(_ROOT) as seen:
            await handlers.read(maker)
        await handlers.nested(maker)
        assert seen.found == []


class TestFixture:
    async def test_the_fixture_watches_the_application_tree(
        self, nested_checkouts: Any, maker: async_sessionmaker[AsyncSession]
    ) -> None:
        # The sample handlers are not under ``src/fim_one``: nothing to report.
        await handlers.nested(maker)
        assert nested_checkouts.found == []
        assert nested_checkouts.root.endswith("src/fim_one")


class TestKnown:
    def test_a_site_fixed_elsewhere_is_reported_but_does_not_fail(self) -> None:
        place, function = KNOWN[0]
        known = Nested(held="fim_one/web/api/chat.py:1 f", asked=f"{place}:424 {function}")
        other = Nested(held="fim_one/web/api/chat.py:1 f", asked=f"{place}:424 something_else")
        assert known.known and not other.known
