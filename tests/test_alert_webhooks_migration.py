"""The ``alert_webhooks`` migration on SQLite and PostgreSQL: up, again, down, up."""

from __future__ import annotations

import importlib
import os
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.engine import make_url

import fim_one
import fim_one.db.models
from fim_one.db.base import Base

_MIGRATION = "fim_one.migrations.versions.t04m5a1b2c3d_alert_webhooks"
_TABLE = "alert_webhooks"
_PG = os.environ.get("FIM_TEST_PG_URL")


def _urls() -> list[Any]:
    return [
        pytest.param("sqlite://", id="sqlite"),
        pytest.param(
            _PG or "",
            id="postgresql",
            marks=pytest.mark.skipif(not _PG, reason="FIM_TEST_PG_URL not set"),
        ),
    ]


@pytest.fixture(params=_urls())
def db(request: pytest.FixtureRequest) -> Iterator[sa.Engine]:
    url = make_url(request.param)
    if url.get_backend_name() == "postgresql":
        url = url.set(drivername="postgresql+psycopg2")
    engine = sa.create_engine(url, future=True)
    schema = None
    if engine.dialect.name == "postgresql":
        schema = f"alert_webhooks_migration_{uuid.uuid4().hex[:12]}"
        with engine.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        engine.dispose()
        engine = sa.create_engine(
            url, future=True, connect_args={"options": f"-csearch_path={schema}"}
        )
    yield engine
    if schema is not None:
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    engine.dispose()


def _migrate(engine: sa.Engine, direction: str) -> None:
    module = importlib.import_module(_MIGRATION)
    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            getattr(module, direction)()
        conn.commit()


def _shape(engine: sa.Engine) -> dict[str, Any]:
    inspector = sa.inspect(engine)
    if not inspector.has_table(_TABLE):
        return {}
    columns = {c["name"]: c for c in inspector.get_columns(_TABLE)}
    return {
        "columns": set(columns),
        "nullable": {name for name, c in columns.items() if c["nullable"]},
        "foreign_keys": inspector.get_foreign_keys(_TABLE),
    }


class TestMigration:
    def test_up_again_down_up(self, db: sa.Engine) -> None:
        _migrate(db, "upgrade")
        shape = _shape(db)
        assert shape["foreign_keys"] == []
        _migrate(db, "upgrade")
        assert _shape(db) == shape
        _migrate(db, "downgrade")
        assert _shape(db) == {}
        _migrate(db, "downgrade")
        _migrate(db, "upgrade")
        assert _shape(db) == shape

    def test_a_row_takes_the_defaults(self, db: sa.Engine) -> None:
        _migrate(db, "upgrade")
        with db.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO alert_webhooks (id, name, url, categories)"
                    " VALUES ('w1', 'Ops', 'x', '[]')"
                )
            )
            row = conn.execute(text("SELECT is_active, created_at FROM alert_webhooks")).one()
        assert bool(row[0]) is True and row[1] is not None


def test_the_model_and_the_migration_agree() -> None:
    engine = sa.create_engine("sqlite://", future=True)
    _migrate(engine, "upgrade")
    migrated = _shape(engine)
    table = Base.metadata.tables[_TABLE]
    assert migrated["columns"] == {c.name for c in table.columns}
    assert migrated["nullable"] == {c.name for c in table.columns if c.nullable}


def test_it_follows_the_previous_head_on_the_single_head() -> None:
    script = ScriptDirectory(str(Path(fim_one.__file__).parent / "migrations"))
    (head,) = script.get_heads()
    assert "t04m5a1b2c3d" in {r.revision for r in script.iterate_revisions(head, "base")}
    revision = script.get_revision("t04m5a1b2c3d")
    assert revision is not None and revision.down_revision == "d3q6a1b2c3d4"


class TestTheCallLogIndex:
    def test_created_on_an_existing_call_log_and_removed_on_downgrade(
        self, db: sa.Engine
    ) -> None:
        with db.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE connector_call_logs (id VARCHAR(36) PRIMARY KEY,"
                    " connector_id VARCHAR(36), created_at TIMESTAMP)"
                )
            )

        def names() -> set[str]:
            return {str(i["name"]) for i in sa.inspect(db).get_indexes("connector_call_logs")}

        _migrate(db, "upgrade")
        assert "ix_connector_call_logs_connector_created" in names()
        _migrate(db, "upgrade")
        _migrate(db, "downgrade")
        assert "ix_connector_call_logs_connector_created" not in names()

    def test_the_model_declares_it(self) -> None:
        table = Base.metadata.tables["connector_call_logs"]
        (index,) = [
            i for i in table.indexes if i.name == "ix_connector_call_logs_connector_created"
        ]
        assert [c.name for c in index.columns] == ["connector_id", "created_at"]
