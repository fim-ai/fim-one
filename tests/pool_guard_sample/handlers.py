"""Handlers that use sessions the ways ``tests/test_pool_guard.py`` tells apart."""

from __future__ import annotations

import asyncio
from typing import Any

from sqlalchemy import text

_ONE = text("select 1")


async def nested(maker: Any) -> None:
    """Holds one session's connection while a second session takes another."""
    async with maker() as first:
        await first.execute(_ONE)
        async with maker() as second:
            await second.execute(_ONE)


async def released_first(maker: Any) -> None:
    """Gives the first connection back before the second session is used."""
    async with maker() as first:
        await first.execute(_ONE)
        await first.close()
        async with maker() as second:
            await second.execute(_ONE)
        await first.execute(_ONE)


async def one_after_another(maker: Any) -> None:
    for _ in range(2):
        async with maker() as session:
            await session.execute(_ONE)


async def read(maker: Any) -> None:
    async with maker() as session:
        await session.execute(_ONE)


async def side_by_side(maker: Any) -> None:
    """Two tasks, one connection each: neither waits for a second."""
    await asyncio.gather(read(maker), read(maker))
