"""One account per address, however many ways it is created at once."""

from __future__ import annotations

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession


async def lock_address(db: AsyncSession, email: str) -> None:
    """Let one transaction at a time create an account for *email*.

    Taken before looking whether the address has an account, by every path
    that then creates one. Held until this session commits or rolls back.
    PostgreSQL: an advisory lock on the address. SQLite: the database's
    write lock, taken by a statement that writes nothing.
    """
    connection = await db.connection()
    if connection.dialect.name == "postgresql":
        key = f"register:{email.lower()}"
        await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0))))
    else:
        await db.execute(text("UPDATE users SET email = email WHERE 1 = 0"))
