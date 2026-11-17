"""Migration ``t04m7a1b2c3d``: the turn on a ledger row, and the indexes turn traces read by.

On SQLite and (with ``FIM_TEST_PG_URL`` pointing at an empty throwaway
database) PostgreSQL: up, again, down and up, and a single head.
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
_REVISION = "t04m7a1b2c3d"
_BEFORE = "d3s1c2t3r4n5"
_MIGRATION = "fim_one.migrations.versions.t04m7a1b2c3d_turn_traces"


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
    schema = f"t04m7_{uuid.uuid4().hex[:12]}"
    admin = sa.create_engine(base)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    rendered = base.update_query_dict({"options": f"-csearch_path={schema}"}).render_as_string(
        hide_password=False
    )
    monkeypatch.setenv("DATABASE_URL", rendered)
    try:
        yield rendered
    finally:
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def _alembic(direction: str, revision: str) -> None:
    config = Config()
    config.set_main_option("script_location", str(Path(fim_one.__file__).parent / "migrations"))
    getattr(command, direction)(config, revision)


_INDEXES = {
    ("usage_ledger", "ix_usage_ledger_turn"): ["turn_id"],
    ("conversation_events", "ix_conversation_events_turn_type"): ["turn_id", "type"],
    ("conversation_events", "ix_conversation_events_type_created"): ["type", "created_at"],
}


def _indexed(url: str) -> dict[tuple[str, str], list[str]]:
    """The columns of each of the indexes that is there."""
    engine = sa.create_engine(url)
    try:
        inspector = sa.inspect(engine)
        return {
            (table, str(index["name"])): [str(column) for column in index["column_names"]]
            for table in {table for table, _ in _INDEXES}
            for index in inspector.get_indexes(table)
            if (table, index["name"]) in _INDEXES
        }
    finally:
        engine.dispose()


def _has_turn_column(url: str) -> bool:
    engine = sa.create_engine(url)
    try:
        return "turn_id" in {c["name"] for c in sa.inspect(engine).get_columns("usage_ledger")}
    finally:
        engine.dispose()


def test_up_again_down_and_up(database_url: str) -> None:
    _alembic("upgrade", _BEFORE)
    assert _indexed(database_url) == {}
    assert not _has_turn_column(database_url)

    _alembic("upgrade", _REVISION)
    assert _indexed(database_url) == _INDEXES
    assert _has_turn_column(database_url)
    # Again, as on a database built with ``create_all``: nothing more to do.
    engine = sa.create_engine(database_url)
    module = importlib.import_module(_MIGRATION)
    with engine.connect() as conn:
        context = MigrationContext.configure(conn)
        with context.begin_transaction(), Operations.context(context):
            module.upgrade()
        conn.commit()
    engine.dispose()
    assert _indexed(database_url) == _INDEXES

    _alembic("downgrade", _BEFORE)
    assert _indexed(database_url) == {}
    assert not _has_turn_column(database_url)
    _alembic("upgrade", "head")
    assert _indexed(database_url) == _INDEXES
    assert _has_turn_column(database_url)


def test_it_follows_the_previous_head_and_the_models_declare_them() -> None:
    from alembic.script import ScriptDirectory

    from fim_one.db.base import Base

    script = ScriptDirectory(str(Path(fim_one.__file__).parent / "migrations"))
    (head,) = script.get_heads()
    assert _REVISION in {r.revision for r in script.iterate_revisions(head, "base")}
    revision = script.get_revision(_REVISION)
    assert revision is not None and revision.down_revision == _BEFORE
    declared = {
        (table.name, str(index.name)): [column.name for column in index.columns]
        for table in Base.metadata.tables.values()
        for index in table.indexes
    }
    for key, columns in _INDEXES.items():
        assert declared[key] == columns
