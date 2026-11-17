"""Migration ``o4a2m5c6p7r8``: OAuth 2 tokens, and the MCP tool controls.

On SQLite and (with ``FIM_TEST_PG_URL`` pointing at an empty throwaway
database) PostgreSQL: up, again, down and up.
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
_REVISION = "o4a2m5c6p7r8"
_BEFORE = "t9o2b3c4d5e6"
_MIGRATION = "fim_one.migrations.versions.o4a2m5c6p7r8_oauth2_and_mcp_tool_controls"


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
    database = f"o4a2_{uuid.uuid4().hex[:12]}"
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


_MCP_COLUMNS = {
    "auth_type",
    "oauth_config",
    "disabled_tools",
    "tool_timeout_seconds",
    "connect_failures",
}


def _shape(url: str) -> dict[str, Any]:
    engine = sa.create_engine(url)
    try:
        inspector = sa.inspect(engine)
        shape: dict[str, Any] = {
            "mcp": _MCP_COLUMNS & {str(c["name"]) for c in inspector.get_columns("mcp_servers")},
            "connector": "oauth_config"
            in {str(c["name"]) for c in inspector.get_columns("connectors")},
            "table": inspector.has_table("oauth_tokens"),
        }
        if shape["table"]:
            shape["indexes"] = {str(i["name"]) for i in inspector.get_indexes("oauth_tokens")}
            shape["fks"] = [
                (fk["referred_table"], (fk.get("options") or {}).get("ondelete"))
                for fk in inspector.get_foreign_keys("oauth_tokens")
            ]
        return shape
    finally:
        engine.dispose()


def _expected(shape: dict[str, Any]) -> None:
    assert shape["mcp"] == _MCP_COLUMNS
    assert shape["connector"] is True
    assert shape["table"] is True
    assert {"ix_oauth_tokens_user_id", "ix_oauth_tokens_resource"} <= shape["indexes"]
    assert [(t, str(d).upper()) for t, d in shape["fks"]] == [("users", "CASCADE")]


def _absent(shape: dict[str, Any]) -> None:
    assert shape == {"mcp": set(), "connector": False, "table": False}


def test_up_again_down_and_up(database_url: str) -> None:
    _alembic("upgrade", _BEFORE)
    _absent(_shape(database_url))

    _alembic("upgrade", _REVISION)
    _expected(_shape(database_url))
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
    _absent(_shape(database_url))
    _alembic("upgrade", "head")
    _expected(_shape(database_url))


def test_existing_servers_read_as_no_oauth_and_no_failures(database_url: str) -> None:
    _alembic("upgrade", _BEFORE)
    engine = sa.create_engine(database_url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO mcp_servers (id, user_id, name, transport, is_active, tool_count, "
                "visibility, allow_fallback, created_at) VALUES ('s1', NULL, 'n', 'sse', TRUE, 0, "
                "'personal', FALSE, CURRENT_TIMESTAMP)"
            )
        )
    _alembic("upgrade", _REVISION)
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT auth_type, connect_failures, disabled_tools FROM mcp_servers")
        ).one()
    engine.dispose()
    assert tuple(row) == ("none", 0, None)
