"""Migration ``m4p1u2b3l4s5``: the MCP switches, review webhooks, turn entries.

On SQLite and (with ``FIM_TEST_PG_URL``) a PostgreSQL database of its own:
up, again (as on a database built with ``create_all``), down and up; the
switches default to off for rows that exist before.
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
_REVISION = "m4p1u2b3l4s5"
_BEFORE = "t04m2b1d2a3c"
_MIGRATION = "fim_one.migrations.versions.m4p1u2b3l4s5_publish_and_trigger"
_ADDED = {
    "agents": {"mcp_enabled"},
    "workflows": {"mcp_enabled"},
    "organizations": {
        "review_webhook_url",
        "review_webhook_secret",
        "review_webhook_configured_by",
        "review_webhook_configured_at",
    },
    "chat_turn_runs": {"entry"},
}


_DELIVERIES = "review_webhook_deliveries"
_WITH_DELIVERIES = {
    **_ADDED,
    _DELIVERIES: {"delivery_id", "org_id", "resource_type", "resource_id", "created_at", "used_at"},
}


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
    database = f"m4p1_{uuid.uuid4().hex[:12]}"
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


def _added(url: str) -> dict[str, set[str]]:
    """The added columns of each table, and the deliveries table's under its name."""
    engine = sa.create_engine(url)
    try:
        inspector = sa.inspect(engine)
        found = {
            table: {str(c["name"]) for c in inspector.get_columns(table)} & names
            for table, names in _ADDED.items()
        }
        if inspector.has_table(_DELIVERIES):
            found[_DELIVERIES] = {str(c["name"]) for c in inspector.get_columns(_DELIVERIES)}
        return found
    finally:
        engine.dispose()


def test_up_again_down_and_up(database_url: str) -> None:
    _alembic("upgrade", _BEFORE)
    assert _added(database_url) == {table: set() for table in _ADDED}
    engine = sa.create_engine(database_url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO users (id, username, email, password_hash, is_admin, is_active) "
                "VALUES ('u1', 'u1', 'u1@example.test', 'x', FALSE, TRUE)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO agents (id, user_id, name, execution_mode, status, visibility, "
                "is_active, is_builder, confirmation_mode, confirmation_approver_scope, "
                "require_confirmation_for_all, suggest_followups, created_at) "
                "VALUES ('a1', 'u1', 'A', 'react', 'draft', 'personal', TRUE, FALSE, 'auto', "
                "'initiator', FALSE, FALSE, CURRENT_TIMESTAMP)"
            )
        )
    engine.dispose()

    _alembic("upgrade", _REVISION)
    assert _added(database_url) == _WITH_DELIVERIES
    engine = sa.create_engine(database_url)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT mcp_enabled FROM agents WHERE id = 'a1'")).scalar_one() in (
            False,
            0,
        )
    module = importlib.import_module(_MIGRATION)
    with engine.connect() as conn:
        context = MigrationContext.configure(conn)
        with context.begin_transaction(), Operations.context(context):
            module.upgrade()
        conn.commit()
    engine.dispose()
    assert _added(database_url) == _WITH_DELIVERIES

    _alembic("downgrade", _BEFORE)
    assert _added(database_url) == {table: set() for table in _ADDED}
    _alembic("upgrade", "head")
    assert _added(database_url) == _WITH_DELIVERIES
