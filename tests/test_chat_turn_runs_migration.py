"""Migration ``d3s1c2t3r4n5``: the run records of chat turns.

On SQLite and (with ``FIM_TEST_PG_URL`` pointing at an empty throwaway
database) PostgreSQL: up, again, down and up; the index that keeps a
conversation to one running turn is partial.
"""

from __future__ import annotations

import importlib
import os
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import make_url, text

import fim_one

pytestmark = pytest.mark.timeout(300)

_PG = os.environ.get("FIM_TEST_PG_URL")
_REVISION = "d3s1c2t3r4n5"
_BEFORE = "t9o1a2b3c4d5"
_MIGRATION = "fim_one.migrations.versions.d3s1c2t3r4n5_chat_turn_runs"


def _params() -> list[Any]:
    return [
        pytest.param("sqlite", id="sqlite"),
        pytest.param(
            "postgresql",
            id="postgresql",
            marks=pytest.mark.skipif(not _PG, reason="FIM_TEST_PG_URL not set"),
        ),
    ]


@pytest.fixture(params=_params())
def database_url(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[str]:
    if request.param == "sqlite":
        url = f"sqlite:///{tmp_path / 'fim.db'}"
        monkeypatch.setenv("DATABASE_URL", url)
        yield url
        return
    assert _PG is not None
    base = make_url(_PG).set(drivername="postgresql+psycopg2")
    # A database of its own, not a schema: the timestamp migration on the
    # way up converts what it finds in ``public``, and another test's tables
    # there would be converted in this database's name.
    database = f"d3s1_{uuid.uuid4().hex[:12]}"
    admin = sa.create_engine(base, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{database}"'))
    rendered = base.set(database=database).render_as_string(hide_password=False)
    monkeypatch.setenv("DATABASE_URL", rendered)
    try:
        yield rendered
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)'))
        admin.dispose()


def _alembic(direction: str, revision: str) -> None:
    config = Config()
    config.set_main_option("script_location", str(Path(fim_one.__file__).parent / "migrations"))
    getattr(command, direction)(config, revision)


_TABLE = "chat_turn_runs"


def _shape(url: str) -> dict[str, Any] | None:
    """The table's columns and indexes, and the definition of the partial one."""
    engine = sa.create_engine(url)
    try:
        inspector = sa.inspect(engine)
        if not inspector.has_table(_TABLE):
            return None
        indexes = {str(index["name"]): bool(index["unique"]) for index in inspector.get_indexes(_TABLE)}
        with engine.connect() as conn:
            if engine.dialect.name == "sqlite":
                definition = conn.execute(
                    text("SELECT sql FROM sqlite_master WHERE name = 'uq_chat_turn_runs_one_kept_running'")
                ).scalar_one()
            else:
                definition = conn.execute(
                    text(
                        "SELECT indexdef FROM pg_indexes "
                        "WHERE indexname = 'uq_chat_turn_runs_one_kept_running'"
                    )
                ).scalar_one()
        return {
            "columns": sorted(str(column["name"]) for column in inspector.get_columns(_TABLE)),
            "indexes": indexes,
            # Only running rows: ``WHERE status = 'running'`` (PostgreSQL
            # writes it with casts and parentheses).
            "partial": "WHERE" in str(definition).upper() and "'running'" in str(definition),
        }
    finally:
        engine.dispose()


_COLUMNS = sorted(
    [
        "id",
        "turn_id",
        "conversation_id",
        "user_id",
        "mode",
        "keep_running",
        "status",
        "worker_id",
        "started_at",
        "heartbeat_at",
        "ended_at",
        "error_code",
    ]
)


def _expected(shape: dict[str, Any] | None) -> None:
    assert shape is not None
    assert shape["columns"] == _COLUMNS
    assert shape["indexes"]["uq_chat_turn_runs_one_kept_running"] is True
    assert shape["indexes"]["ix_chat_turn_runs_user_status"] is False
    assert shape["indexes"]["ix_chat_turn_runs_conversation_status"] is False
    assert shape["partial"] is True


def test_up_again_down_and_up(database_url: str) -> None:
    _alembic("upgrade", _BEFORE)
    assert _shape(database_url) is None

    _alembic("upgrade", _REVISION)
    _expected(_shape(database_url))
    # Again, as on a database built with ``create_all``: nothing more to do.
    engine = sa.create_engine(database_url)
    module = importlib.import_module(_MIGRATION)
    with engine.connect() as conn:
        context = MigrationContext.configure(conn)
        with context.begin_transaction(), Operations.context(context):
            module.upgrade()
        conn.commit()
    engine.dispose()
    _expected(_shape(database_url))

    _alembic("downgrade", _BEFORE)
    assert _shape(database_url) is None
    # Up to this revision, not the head: later revisions add columns.
    _alembic("upgrade", _REVISION)
    _expected(_shape(database_url))
