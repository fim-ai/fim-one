"""Migration ``t9o2b3c4d5e6``: user groups, workspaces and directory sync.

On SQLite and (with ``FIM_TEST_PG_URL``) PostgreSQL: an existing department
stays active and local, a second run changes nothing, down and up again,
and a single head.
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
from alembic.script import ScriptDirectory
from sqlalchemy import make_url, text

import fim_one

pytestmark = pytest.mark.timeout(300)

_PG = os.environ.get("FIM_TEST_PG_URL")
_REVISION = "t9o2b3c4d5e6"
_BEFORE = "t04m7a1b2c3d"
_MIGRATION = "fim_one.migrations.versions.t9o2b3c4d5e6_org_groups_workspaces"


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
    schema = f"orggrp_{uuid.uuid4().hex[:12]}"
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


def _seed(url: str) -> None:
    engine = sa.create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO users (id, email, username, password_hash, is_admin, is_active, "
                "onboarding_completed, email_verified, totp_enabled, preferred_language, "
                "tokens_used_this_period, created_at) VALUES "
                "('u-owner', 'o@x.io', 'u-owner', 'x', FALSE, TRUE, FALSE, FALSE, FALSE, 'auto', 0, "
                "CURRENT_TIMESTAMP)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO organizations (id, name, slug, owner_id, is_active, created_at) "
                "VALUES ('o-1', 'Acme', 'acme', 'u-owner', TRUE, CURRENT_TIMESTAMP)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO org_units (id, org_id, name, unit_type, path, depth, created_at) "
                "VALUES ('d-1', 'o-1', 'Eng', 'department', '/d-1/', 1, CURRENT_TIMESTAMP)"
            )
        )
    engine.dispose()


def _units(url: str) -> set[tuple[Any, ...]]:
    engine = sa.create_engine(url)
    try:
        with engine.connect() as conn:
            return {
                (r.id, r.name, bool(r.is_active), r.external_provider_id, r.external_id)
                for r in conn.execute(
                    text(
                        "SELECT id, name, is_active, external_provider_id, external_id "
                        "FROM org_units"
                    )
                )
            }
    finally:
        engine.dispose()


def _inspect(url: str) -> tuple[set[str], set[str], set[str]]:
    engine = sa.create_engine(url)
    try:
        inspector = sa.inspect(engine)
        tables = set(inspector.get_table_names())
        columns = {c["name"] for c in inspector.get_columns("org_units")}
        indexes = {i["name"] or "" for i in inspector.get_indexes("org_units")}
        return tables, columns, indexes
    finally:
        engine.dispose()


_EXPECTED = {("d-1", "Eng", True, None, None)}


def test_departments_stay_active_and_local_again_down_and_up(database_url: str) -> None:
    _alembic("upgrade", _BEFORE)
    _seed(database_url)

    _alembic("upgrade", _REVISION)
    tables, columns, indexes = _inspect(database_url)
    assert "org_unit_members" in tables
    assert {"is_active", "external_provider_id", "external_id"} <= columns
    assert "uq_org_units_external" in indexes
    assert _units(database_url) == _EXPECTED

    module = importlib.import_module(_MIGRATION)
    engine = sa.create_engine(database_url)
    with engine.connect() as conn:
        context = MigrationContext.configure(conn)
        with context.begin_transaction(), Operations.context(context):
            module.upgrade()
        conn.commit()
    engine.dispose()
    assert _units(database_url) == _EXPECTED

    # One node per (organization, provider, kind, external id).
    engine = sa.create_engine(database_url)
    with engine.begin() as conn:
        insert = text(
            "INSERT INTO org_units (id, org_id, name, unit_type, path, depth, is_active, "
            "external_provider_id, external_id, created_at) VALUES "
            "(:id, 'o-1', 'G', 'group', :path, 1, TRUE, 'p-1', 'g-1', CURRENT_TIMESTAMP)"
        )
        conn.execute(insert, {"id": "g-a", "path": "/g-a/"})
    with pytest.raises(sa.exc.IntegrityError), engine.begin() as conn:
        conn.execute(insert, {"id": "g-b", "path": "/g-b/"})
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM org_units WHERE id = 'g-a'"))
    engine.dispose()

    _alembic("downgrade", _BEFORE)
    tables, columns, indexes = _inspect(database_url)
    assert "org_unit_members" not in tables
    assert not {"is_active", "external_provider_id", "external_id"} & columns
    assert "uq_org_units_external" not in indexes

    _alembic("upgrade", "head")
    assert _units(database_url) == _EXPECTED


def test_it_is_on_the_single_line() -> None:
    script = ScriptDirectory(str(Path(fim_one.__file__).parent / "migrations"))
    (head,) = script.get_heads()
    revision = script.get_revision(_REVISION)
    assert revision is not None and revision.down_revision == _BEFORE
    assert _REVISION in {r.revision for r in script.iterate_revisions(head, "base")}
