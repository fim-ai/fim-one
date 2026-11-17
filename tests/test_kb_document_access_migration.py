"""Migration ``t04m2b1d2a3c``: who may retrieve a knowledge base document.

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
_REVISION = "t04m2b1d2a3c"
_BEFORE = "t04m7a1b2c3d"
_MIGRATION = "fim_one.migrations.versions.t04m2b1d2a3c_kb_document_access_scope"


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
    schema = f"t04m2b_{uuid.uuid4().hex[:12]}"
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


def _has_column(url: str) -> bool:
    engine = sa.create_engine(url)
    try:
        return "access_scope" in {c["name"] for c in sa.inspect(engine).get_columns("kb_documents")}
    finally:
        engine.dispose()


def test_up_again_down_and_up(database_url: str) -> None:
    _alembic("upgrade", _BEFORE)
    assert not _has_column(database_url)

    _alembic("upgrade", _REVISION)
    assert _has_column(database_url)
    engine = sa.create_engine(database_url)
    # Again, as on a database built with ``create_all``: nothing more to do.
    module = importlib.import_module(_MIGRATION)
    with engine.connect() as conn:
        context = MigrationContext.configure(conn)
        with context.begin_transaction(), Operations.context(context):
            module.upgrade()
        conn.commit()
    engine.dispose()
    assert _has_column(database_url)

    _alembic("downgrade", _BEFORE)
    assert not _has_column(database_url)
    _alembic("upgrade", "head")
    assert _has_column(database_url)


def test_it_follows_the_previous_head_and_the_model_declares_it() -> None:
    from alembic.script import ScriptDirectory

    from fim_one.db.base import Base

    script = ScriptDirectory(str(Path(fim_one.__file__).parent / "migrations"))
    (head,) = script.get_heads()
    assert _REVISION in {r.revision for r in script.iterate_revisions(head, "base")}
    revision = script.get_revision(_REVISION)
    assert revision is not None and revision.down_revision == _BEFORE
    column = Base.metadata.tables["kb_documents"].c["access_scope"]
    assert column.nullable and isinstance(column.type, sa.JSON)
