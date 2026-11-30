"""Migration ``u1s2r3p4w5h6``: ``users.password_hash`` nullable on SQLite.

A SQLite database built by the migration chain: the column refuses NULL
before, takes it after; rows, columns and indexes of ``users`` are the same
on both sides; a second run changes nothing; a single head.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text

import fim_one

pytestmark = pytest.mark.timeout(300)

_REVISION = "u1s2r3p4w5h6"
_BEFORE = "t05r4a1b2c3d"

_INSERT = (
    "INSERT INTO users (id, email, username, password_hash, is_admin, is_active, "
    "onboarding_completed, created_at) VALUES (:id, :email, :username, :pw, 0, 1, 0, "
    "CURRENT_TIMESTAMP)"
)


def _alembic(direction: str, revision: str) -> None:
    config = Config()
    config.set_main_option("script_location", str(Path(fim_one.__file__).parent / "migrations"))
    getattr(command, direction)(config, revision)


def _shape(engine: sa.Engine) -> tuple[list[str], list[tuple[Any, ...]]]:
    insp = sa.inspect(engine)
    columns = [c["name"] for c in insp.get_columns("users")]
    indexes = sorted(
        (i["name"], tuple(i["column_names"]), bool(i["unique"])) for i in insp.get_indexes("users")
    )
    return columns, indexes


@pytest.fixture
def engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> sa.Engine:
    url = f"sqlite:///{tmp_path / 'fim.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    return sa.create_engine(url)


def test_single_head_after_previous() -> None:
    script = ScriptDirectory(str(Path(fim_one.__file__).parent / "migrations"))
    revision = script.get_revision(_REVISION)
    assert revision is not None and revision.down_revision == _BEFORE
    assert len(script.get_heads()) == 1


def test_null_refused_before_taken_after_and_rows_kept(engine: sa.Engine) -> None:
    _alembic("upgrade", _BEFORE)
    with engine.begin() as conn:
        conn.execute(text(_INSERT), {"id": "u1", "email": "a@x.io", "username": "a", "pw": "h"})
    with pytest.raises(sa.exc.IntegrityError), engine.begin() as conn:
        conn.execute(text(_INSERT), {"id": "u2", "email": "b@x.io", "username": "b", "pw": None})
    before = _shape(engine)

    _alembic("upgrade", _REVISION)

    assert _shape(engine) == before
    with engine.begin() as conn:
        conn.execute(text(_INSERT), {"id": "u2", "email": "b@x.io", "username": "b", "pw": None})
        conn.execute(text("UPDATE users SET password_hash = NULL WHERE id = 'u1'"))
        rows = conn.execute(text("SELECT id, email, password_hash FROM users ORDER BY id")).all()
    assert [tuple(r) for r in rows] == [("u1", "a@x.io", None), ("u2", "b@x.io", None)]


def test_rows_that_refer_to_a_user_are_kept(engine: sa.Engine) -> None:
    """SQLite rebuilds ``users`` for this change. With foreign keys enforced
    on the migration's connection, dropping the old table would delete the
    rows that refer to it; the count of one such table is the same after."""
    _alembic("upgrade", _BEFORE)
    with engine.begin() as conn:
        conn.execute(text(_INSERT), {"id": "u1", "email": "a@x.io", "username": "a", "pw": "h"})
        # Every required column of the child table, whatever it holds by now.
        values: dict[str, Any] = {}
        for col in sa.inspect(conn).get_columns("conversations"):
            if col["nullable"] or col.get("default") is not None:
                continue
            kind = col["type"]
            if isinstance(kind, (sa.Integer, sa.Numeric, sa.Boolean)):
                values[col["name"]] = 0
            elif isinstance(kind, sa.DateTime):
                values[col["name"]] = "2026-01-01 00:00:00"
            else:
                values[col["name"]] = "x"
        values.update(id="c1", user_id="u1")
        names = ", ".join(values)
        conn.execute(
            text(f"INSERT INTO conversations ({names}) VALUES ({', '.join(':' + n for n in values)})"),
            values,
        )
    _alembic("upgrade", _REVISION)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT user_id FROM conversations")).scalars().all() == ["u1"]
        assert conn.execute(text("PRAGMA foreign_key_check")).all() == []


def test_down_and_up_again_keeps_rows_without_a_password(engine: sa.Engine) -> None:
    _alembic("upgrade", _REVISION)
    with engine.begin() as conn:
        conn.execute(text(_INSERT), {"id": "u1", "email": "a@x.io", "username": "a", "pw": None})
    _alembic("downgrade", _BEFORE)
    _alembic("upgrade", _REVISION)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT password_hash FROM users")).scalar() is None
