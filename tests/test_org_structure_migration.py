"""Migration ``t9o1a2b3c4d5``: departments, custom roles and department scopes.

On SQLite and (with ``FIM_TEST_PG_URL``) PostgreSQL: an existing member
keeps their role and sits in no department, a second run changes nothing,
down and up again, and a single head.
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
_REVISION = "t9o1a2b3c4d5"
_BEFORE = "t08e1a2b3c4d"
_MIGRATION = "fim_one.migrations.versions.t9o1a2b3c4d5_org_structure"
_TABLES = {"org_units", "org_roles", "org_unit_grants"}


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
    schema = f"org_{uuid.uuid4().hex[:12]}"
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
        for uid in ("u-owner", "u-admin", "u-member"):
            conn.execute(
                text(
                    "INSERT INTO users (id, email, username, password_hash, is_admin, is_active, "
                    "onboarding_completed, email_verified, totp_enabled, preferred_language, "
                    "tokens_used_this_period, created_at) VALUES "
                    "(:id, :email, :id, 'x', FALSE, TRUE, FALSE, FALSE, FALSE, 'auto', 0, "
                    "CURRENT_TIMESTAMP)"
                ),
                {"id": uid, "email": f"{uid}@x.io"},
            )
        conn.execute(
            text(
                "INSERT INTO organizations (id, name, slug, owner_id, is_active, created_at) "
                "VALUES ('o-1', 'Acme', 'acme', 'u-owner', TRUE, CURRENT_TIMESTAMP)"
            )
        )
        for uid, role in (("u-owner", "owner"), ("u-admin", "admin"), ("u-member", "member")):
            conn.execute(
                text(
                    "INSERT INTO org_memberships (id, org_id, user_id, role, created_at) "
                    "VALUES (:id, 'o-1', :uid, :role, CURRENT_TIMESTAMP)"
                ),
                {"id": f"m-{uid}", "uid": uid, "role": role},
            )
    engine.dispose()


def _members(url: str) -> set[tuple[str, str, Any, Any]]:
    engine = sa.create_engine(url)
    try:
        with engine.connect() as conn:
            return {
                (r.user_id, r.role, r.role_id, r.unit_id)
                for r in conn.execute(
                    text("SELECT user_id, role, role_id, unit_id FROM org_memberships")
                )
            }
    finally:
        engine.dispose()


def _tables(url: str) -> set[str]:
    engine = sa.create_engine(url)
    try:
        return set(sa.inspect(engine).get_table_names())
    finally:
        engine.dispose()


_EXPECTED = {
    ("u-owner", "owner", None, None),
    ("u-admin", "admin", None, None),
    ("u-member", "member", None, None),
}


def test_members_keep_their_roles_again_down_and_up(database_url: str) -> None:
    _alembic("upgrade", _BEFORE)
    _seed(database_url)

    _alembic("upgrade", _REVISION)
    assert _tables(database_url) >= _TABLES
    assert _members(database_url) == _EXPECTED

    # A second run finds everything in place and changes nothing.
    module = importlib.import_module(_MIGRATION)
    engine = sa.create_engine(database_url)
    with engine.connect() as conn:
        context = MigrationContext.configure(conn)
        with context.begin_transaction(), Operations.context(context):
            module.upgrade()
        conn.commit()
    engine.dispose()
    assert _members(database_url) == _EXPECTED

    engine = sa.create_engine(database_url)
    with engine.connect() as conn:
        # Every existing organization starts with its model limits off.
        assert conn.execute(text("SELECT model_limits_enabled FROM organizations")).scalar_one() in (
            False,
            0,
        )
    engine.dispose()

    _alembic("downgrade", _BEFORE)
    assert not _TABLES & _tables(database_url)
    engine = sa.create_engine(database_url)
    try:
        columns = {c["name"] for c in sa.inspect(engine).get_columns("org_memberships")}
        org_columns = {c["name"] for c in sa.inspect(engine).get_columns("organizations")}
    finally:
        engine.dispose()
    assert not {"role_id", "unit_id"} & columns
    assert "model_limits_enabled" not in org_columns

    _alembic("upgrade", "head")
    assert _members(database_url) == _EXPECTED


def test_it_is_on_the_single_line() -> None:
    script = ScriptDirectory(str(Path(fim_one.__file__).parent / "migrations"))
    (head,) = script.get_heads()
    revision = script.get_revision(_REVISION)
    assert revision is not None and revision.down_revision == _BEFORE
    assert _REVISION in {r.revision for r in script.iterate_revisions(head, "base")}
