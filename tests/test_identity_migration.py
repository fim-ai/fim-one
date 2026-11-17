"""Migration ``d3q6a1b2c3d4``: identity providers and external identities.

On SQLite and (with ``FIM_TEST_PG_URL`` pointing at an empty throwaway
database) PostgreSQL: existing bindings and legacy user columns are copied,
a second run copies nothing more, down and up again, and a single head.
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
from fim_one.db.models.identity import builtin_provider_id

pytestmark = pytest.mark.timeout(300)

_PG = os.environ.get("FIM_TEST_PG_URL")
_REVISION = "d3q6a1b2c3d4"
_BEFORE = "d3q6b2c3d4e5"
_MIGRATION = "fim_one.migrations.versions.d3q6a1b2c3d4_identity_providers"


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
    schema = f"idp_{uuid.uuid4().hex[:12]}"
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


def _user(conn: sa.Connection, uid: str, *, oauth: tuple[str, str] | None = None) -> None:
    conn.execute(
        text(
            "INSERT INTO users (id, email, username, password_hash, is_admin, is_active, "
            "onboarding_completed, email_verified, totp_enabled, preferred_language, "
            "tokens_used_this_period, oauth_provider, oauth_id, created_at) VALUES "
            "(:id, :email, :id, 'x', FALSE, TRUE, FALSE, FALSE, FALSE, 'auto', 0, "
            ":provider, :oauth_id, CURRENT_TIMESTAMP)"
        ),
        {
            "id": uid,
            "email": f"{uid}@x.io",
            "provider": oauth[0] if oauth else None,
            "oauth_id": oauth[1] if oauth else None,
        },
    )


def _binding(conn: sa.Connection, uid: str, provider: str, oauth_id: str) -> None:
    conn.execute(
        text(
            "INSERT INTO user_oauth_bindings (id, user_id, provider, oauth_id, email, "
            "display_name, bound_at) VALUES (:id, :uid, :provider, :oauth_id, :email, 'Name', "
            "CURRENT_TIMESTAMP)"
        ),
        {
            "id": str(uuid.uuid4()),
            "uid": uid,
            "provider": provider,
            "oauth_id": oauth_id,
            "email": f"{uid}@x.io",
        },
    )


def _links(url: str) -> set[tuple[str, str, str, str]]:
    engine = sa.create_engine(url)
    try:
        with engine.connect() as conn:
            return {
                (r.user_id, r.provider_type, r.subject, r.source)
                for r in conn.execute(
                    text(
                        "SELECT e.user_id, p.provider_type, e.subject, e.source "
                        "FROM external_identities e JOIN identity_providers p "
                        "ON p.id = e.provider_id"
                    )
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
    ("u-1", "github", "gh-1", "migrated"),
    ("u-1", "feishu", "ou_1", "migrated"),
    ("u-2", "google", "g-2", "migrated"),
    # Legacy columns only, never had a binding row.
    ("u-3", "github", "gh-3", "migrated"),
}


def test_copy_again_down_and_up(database_url: str) -> None:
    _alembic("upgrade", _BEFORE)
    engine = sa.create_engine(database_url)
    with engine.begin() as conn:
        _user(conn, "u-1", oauth=("github", "gh-1"))
        _user(conn, "u-2")
        _user(conn, "u-3", oauth=("github", "gh-3"))
        _user(conn, "u-4")
        _binding(conn, "u-1", "github", "gh-1")
        _binding(conn, "u-1", "feishu", "ou_1")
        _binding(conn, "u-2", "google", "g-2")
    engine.dispose()

    _alembic("upgrade", _REVISION)
    assert _links(database_url) == _EXPECTED

    engine = sa.create_engine(database_url)
    with engine.connect() as conn:
        providers = {
            r.id: (r.provider_type, r.org_id, r.allow_signup, r.email_trusted)
            for r in conn.execute(
                text(
                    "SELECT id, provider_type, org_id, allow_signup, email_trusted "
                    "FROM identity_providers"
                )
            )
        }
        # One instance-wide row per built-in type, under its fixed id.
        assert {pid: row[0] for pid, row in providers.items()} == {
            builtin_provider_id(t): t for t in ("github", "google", "feishu")
        }
        assert all(row[1] is None and row[2] and row[3] for row in providers.values())
        email = conn.execute(
            text("SELECT email FROM external_identities WHERE subject = 'gh-1'")
        ).scalar_one()
        assert email == "u-1@x.io"

    # A link removed after the copy and a binding added to the old table:
    # a second run adds the new one and leaves the rest as it is.
    with engine.begin() as conn:
        _binding(conn, "u-4", "discord", "d-4")
    module = importlib.import_module(_MIGRATION)
    with engine.connect() as conn:
        context = MigrationContext.configure(conn)
        with context.begin_transaction(), Operations.context(context):
            module.upgrade()
        conn.commit()
    engine.dispose()
    assert _links(database_url) == _EXPECTED | {("u-4", "discord", "d-4", "migrated")}

    _alembic("downgrade", _BEFORE)
    assert not {"identity_providers", "external_identities"} & _tables(database_url)
    assert "user_oauth_bindings" in _tables(database_url)
    _alembic("upgrade", "head")
    assert _links(database_url) == _EXPECTED | {("u-4", "discord", "d-4", "migrated")}


def test_a_subject_or_a_user_already_linked_is_left_alone(database_url: str) -> None:
    _alembic("upgrade", _BEFORE)
    engine = sa.create_engine(database_url)
    with engine.begin() as conn:
        _user(conn, "u-1")
        # Legacy columns that disagree with the binding: the binding wins.
        _user(conn, "u-2", oauth=("github", "gh-stale"))
        _binding(conn, "u-1", "github", "gh-1")
        _binding(conn, "u-2", "github", "gh-2")
    engine.dispose()

    _alembic("upgrade", _REVISION)
    assert _links(database_url) == {
        ("u-1", "github", "gh-1", "migrated"),
        ("u-2", "github", "gh-2", "migrated"),
    }


def test_it_is_on_the_single_line() -> None:
    script = ScriptDirectory(str(Path(fim_one.__file__).parent / "migrations"))
    (head,) = script.get_heads()
    revision = script.get_revision(_REVISION)
    assert revision is not None and revision.down_revision == _BEFORE
    assert _REVISION in {r.revision for r in script.iterate_revisions(head, "base")}
