"""PostgreSQL databases of their own for tests, and an empty one for migrations.

With ``FIM_TEST_PG_URL`` set, every test that uses PostgreSQL shares one
server. :func:`own_pg_database` gives a test a database of its own on it,
created for the test and dropped afterwards, so nothing the test builds is
left in the shared database's ``public`` schema.

Tests that run the Alembic chain need a database, not a schema, of their
own: on the way up, ``l2n4p6r8t901`` (and ``m5o7q9s1u234`` after it) list
the timestamp columns of the ``public`` schema and alter each table by its
bare name. Run in a schema of its own, the migration finds another test's
tables in ``public`` and fails to alter them under its own ``search_path``.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy import URL, make_url, text


@contextmanager
def own_pg_database(prefix: str) -> Iterator[URL]:
    """A new database on the ``FIM_TEST_PG_URL`` server; its URL (psycopg2 driver)."""
    pg = os.environ.get("FIM_TEST_PG_URL")
    assert pg is not None, "FIM_TEST_PG_URL not set"
    base = make_url(pg).set(drivername="postgresql+psycopg2")
    database = f"{prefix}_{uuid.uuid4().hex[:12]}"
    admin = sa.create_engine(base, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{database}"'))
        try:
            yield base.set(database=database)
        finally:
            # FORCE: a connection the test left open does not keep it.
            with admin.connect() as conn:
                conn.execute(text(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)'))
    finally:
        admin.dispose()


def migration_database(
    backend: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prefix: str
) -> Iterator[str]:
    """Yield an empty database's URL, also set as ``DATABASE_URL`` for Alembic.

    SQLite: a file under ``tmp_path``. PostgreSQL: :func:`own_pg_database`.
    """
    if backend == "sqlite":
        url = f"sqlite:///{tmp_path / 'fim.db'}"
        monkeypatch.setenv("DATABASE_URL", url)
        yield url
        return
    with own_pg_database(prefix) as database:
        rendered = database.render_as_string(hide_password=False)
        monkeypatch.setenv("DATABASE_URL", rendered)
        yield rendered
