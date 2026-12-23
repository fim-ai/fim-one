"""merge the session generation branch with the organization and publishing branch

Revision ID: m9e1r3g5e712
Revises: g4c0e2f7a813, u1s2r3p4w5h6
Create Date: 2026-12-23
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "m9e1r3g5e712"
down_revision: tuple[str, str] = ("g4c0e2f7a813", "u1s2r3p4w5h6")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
