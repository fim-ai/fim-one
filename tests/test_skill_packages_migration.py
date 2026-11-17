"""Migration ``t05r4a1b2c3d``: skill packages, versions, rollout and switches.

On SQLite and (with ``FIM_TEST_PG_URL``) PostgreSQL: an existing skill
keeps working (no files, no canary, switched on), the new tables take rows,
down and up again, and a single head.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import make_url, text

import fim_one

pytestmark = pytest.mark.timeout(300)

_PG = os.environ.get("FIM_TEST_PG_URL")
_REVISION = "t05r4a1b2c3d"
_BEFORE = "t11g4a1b2c3d"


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
    schema = f"skpkg_{uuid.uuid4().hex[:12]}"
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


def test_single_head_after_previous() -> None:
    script = ScriptDirectory(str(Path(fim_one.__file__).parent / "migrations"))
    revision = script.get_revision(_REVISION)
    assert revision is not None and revision.down_revision == _BEFORE
    assert len(script.get_heads()) == 1


def test_existing_skill_survives_and_tables_work(database_url: str) -> None:
    _alembic("upgrade", _BEFORE)
    engine = sa.create_engine(database_url)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO users (id, email, password_hash, is_admin, is_active) "
                    "VALUES ('u1', 'u1@example.test', '', FALSE, TRUE)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO skills (id, user_id, name, content, visibility, is_active, status, created_at) "
                    "VALUES ('s1', 'u1', 'old', 'text', 'personal', TRUE, 'draft', CURRENT_TIMESTAMP)"
                )
            )
        _alembic("upgrade", _REVISION)
        _alembic("upgrade", _REVISION)  # a second run changes nothing
        with engine.begin() as conn:
            row = conn.execute(
                text("SELECT files, canary_version, canary_percent, platform_enabled FROM skills")
            ).one()
            assert row[0] is None and row[1] is None and row[2] == 0 and bool(row[3]) is True
            conn.execute(
                text(
                    "INSERT INTO skill_versions (id, skill_id, version_number, snapshot, source) "
                    "VALUES ('v1', 's1', 1, '{}', 'create')"
                )
            )
            created = conn.execute(text("SELECT created_at FROM skill_versions")).scalar_one()
            assert created is not None
        _alembic("downgrade", _BEFORE)
        names = set(sa.inspect(engine).get_table_names())
        assert not names & {"skill_versions", "skill_blobs", "skill_org_settings"}
        _alembic("upgrade", _REVISION)
        names = set(sa.inspect(engine).get_table_names())
        assert {"skill_versions", "skill_blobs", "skill_org_settings"} <= names
    finally:
        engine.dispose()
