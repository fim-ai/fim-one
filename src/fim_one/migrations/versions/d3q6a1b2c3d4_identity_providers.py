"""Identity providers and external identities

Two tables replace ``user_oauth_bindings`` and the ``users.oauth_provider``
/ ``users.oauth_id`` pair as the record of who a third-party subject is:

- ``identity_providers``: one row per source of identity. The built-in
  OAuth applications (GitHub, Google, Discord, Feishu) get one
  instance-wide row each, with an id derived from the type.
- ``external_identities``: (provider, subject) -> local user.

Every existing binding is copied over, then every legacy
``users.oauth_provider`` / ``oauth_id`` pair that has no binding. A subject
or a (user, provider) pair that is already there is left alone, so the copy
is safe to run again. The old table and columns are kept and no longer read.

Downgrade drops the two tables; links made after the upgrade are lost, the
old table still holds what it held.

Revision ID: d3q6a1b2c3d4
Revises: c2p5a1b2c3d4
Create Date: 2026-11-17
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from alembic import op

from fim_one.migrations.helpers import index_exists, table_exists, table_has_column

revision: str = "d3q6a1b2c3d4"
down_revision: str | None = "c2p5a1b2c3d4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Same namespace as ``fim_one.db.models.identity.builtin_provider_id``.
_BUILTIN_NAMESPACE = uuid.UUID("6f1d3c52-8a0e-4c57-9d5b-0f6f3a4d2e11")
_BUILTIN_NAMES = {
    "github": "GitHub",
    "google": "Google",
    "discord": "Discord",
    "feishu": "Feishu",
}

_providers = sa.table(
    "identity_providers",
    sa.column("id", sa.String),
    sa.column("org_id", sa.String),
    sa.column("name", sa.String),
    sa.column("provider_type", sa.String),
    sa.column("is_active", sa.Boolean),
    sa.column("allow_signup", sa.Boolean),
    sa.column("email_trusted", sa.Boolean),
    sa.column("created_at", sa.DateTime(timezone=True)),
)
_identities = sa.table(
    "external_identities",
    sa.column("id", sa.String),
    sa.column("user_id", sa.String),
    sa.column("provider_id", sa.String),
    sa.column("subject", sa.String),
    sa.column("email", sa.String),
    sa.column("display_name", sa.String),
    sa.column("source", sa.String),
    sa.column("linked_at", sa.DateTime(timezone=True)),
)
_bindings = sa.table(
    "user_oauth_bindings",
    sa.column("user_id", sa.String),
    sa.column("provider", sa.String),
    sa.column("oauth_id", sa.String),
    sa.column("email", sa.String),
    sa.column("display_name", sa.String),
    sa.column("bound_at", sa.DateTime(timezone=True)),
)
_users = sa.table(
    "users",
    sa.column("id", sa.String),
    sa.column("oauth_provider", sa.String),
    sa.column("oauth_id", sa.String),
    sa.column("created_at", sa.DateTime(timezone=True)),
)


def _provider_id(provider_type: str) -> str:
    return str(uuid.uuid5(_BUILTIN_NAMESPACE, provider_type))


def _create_tables(bind: sa.Connection) -> None:
    if not table_exists(bind, "identity_providers"):
        op.create_table(
            "identity_providers",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "org_id",
                sa.String(36),
                sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                nullable=True,
            ),
            sa.Column("name", sa.String(100), nullable=False),
            sa.Column("provider_type", sa.String(20), nullable=False),
            sa.Column("config", sa.JSON(), nullable=True),
            sa.Column("secret", sa.Text(), nullable=True),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("TRUE")),
            sa.Column(
                "allow_signup", sa.Boolean(), nullable=False, server_default=sa.text("FALSE")
            ),
            sa.Column(
                "email_trusted", sa.Boolean(), nullable=False, server_default=sa.text("FALSE")
            ),
            sa.Column("created_by", sa.String(36), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("(CURRENT_TIMESTAMP)"),
            ),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        )
    if not index_exists(bind, "identity_providers", "ix_identity_providers_org_id"):
        op.create_index("ix_identity_providers_org_id", "identity_providers", ["org_id"])
    if not index_exists(bind, "identity_providers", "ix_identity_providers_provider_type"):
        op.create_index(
            "ix_identity_providers_provider_type", "identity_providers", ["provider_type"]
        )

    if not table_exists(bind, "external_identities"):
        op.create_table(
            "external_identities",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "user_id",
                sa.String(36),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "provider_id",
                sa.String(36),
                sa.ForeignKey("identity_providers.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("subject", sa.String(255), nullable=False),
            sa.Column("alt_subject", sa.String(255), nullable=True),
            sa.Column("email", sa.String(255), nullable=True),
            sa.Column("display_name", sa.String(100), nullable=True),
            sa.Column("source", sa.String(20), nullable=False, server_default="login"),
            sa.Column(
                "linked_at",
                sa.DateTime(timezone=True),
                server_default=sa.text("(CURRENT_TIMESTAMP)"),
            ),
            sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("session_ref", sa.String(255), nullable=True),
            sa.Column("id_token_hint", sa.Text(), nullable=True),
            sa.UniqueConstraint("provider_id", "subject", name="uq_external_identity_subject"),
            sa.UniqueConstraint(
                "user_id", "provider_id", name="uq_external_identity_user_provider"
            ),
        )
    if not index_exists(bind, "external_identities", "ix_external_identities_user_id"):
        op.create_index("ix_external_identities_user_id", "external_identities", ["user_id"])
    if not index_exists(bind, "external_identities", "ix_external_identities_session_ref"):
        op.create_index(
            "ix_external_identities_session_ref", "external_identities", ["session_ref"]
        )
    if not index_exists(bind, "external_identities", "ix_external_identities_alt_subject"):
        op.create_index(
            "ix_external_identities_alt_subject", "external_identities", ["alt_subject"]
        )


def _copy_links(bind: sa.Connection) -> None:
    """Copy bindings, then legacy user columns, skipping what is already linked."""
    rows: list[dict[str, Any]] = []
    if table_exists(bind, "user_oauth_bindings"):
        for r in bind.execute(
            sa.select(
                _bindings.c.user_id,
                _bindings.c.provider,
                _bindings.c.oauth_id,
                _bindings.c.email,
                _bindings.c.display_name,
                _bindings.c.bound_at,
            ).order_by(_bindings.c.bound_at, _bindings.c.user_id)
        ):
            rows.append(
                {
                    "user_id": r.user_id,
                    "provider": r.provider,
                    "subject": r.oauth_id,
                    "email": r.email,
                    "display_name": r.display_name,
                    "linked_at": r.bound_at,
                }
            )
    if table_exists(bind, "users") and table_has_column(bind, "users", "oauth_provider"):
        for r in bind.execute(
            sa.select(
                _users.c.id, _users.c.oauth_provider, _users.c.oauth_id, _users.c.created_at
            )
            .where(_users.c.oauth_provider.isnot(None), _users.c.oauth_id.isnot(None))
            .order_by(_users.c.created_at, _users.c.id)
        ):
            rows.append(
                {
                    "user_id": r.id,
                    "provider": r.oauth_provider,
                    "subject": r.oauth_id,
                    "email": None,
                    "display_name": None,
                    "linked_at": r.created_at,
                }
            )
    rows = [row for row in rows if row["provider"] and row["subject"]]
    if not rows:
        return

    now = datetime.now(UTC)
    known_providers = {found.id for found in bind.execute(sa.select(_providers.c.id))}
    for provider_type in sorted({row["provider"] for row in rows}):
        provider_id = _provider_id(provider_type)
        if provider_id in known_providers:
            continue
        bind.execute(
            _providers.insert().values(
                id=provider_id,
                org_id=None,
                name=_BUILTIN_NAMES.get(provider_type, provider_type),
                provider_type=provider_type,
                is_active=True,
                allow_signup=True,
                email_trusted=True,
                created_at=now,
            )
        )

    taken_subjects: set[tuple[str, str]] = set()
    taken_users: set[tuple[str, str]] = set()
    for found in bind.execute(
        sa.select(_identities.c.provider_id, _identities.c.subject, _identities.c.user_id)
    ):
        taken_subjects.add((found.provider_id, found.subject))
        taken_users.add((found.user_id, found.provider_id))

    for row in rows:
        provider_id = _provider_id(row["provider"])
        if (provider_id, row["subject"]) in taken_subjects:
            continue
        if (row["user_id"], provider_id) in taken_users:
            continue
        taken_subjects.add((provider_id, row["subject"]))
        taken_users.add((row["user_id"], provider_id))
        bind.execute(
            _identities.insert().values(
                id=str(uuid.uuid4()),
                user_id=row["user_id"],
                provider_id=provider_id,
                subject=row["subject"],
                email=row["email"],
                display_name=row["display_name"],
                source="migrated",
                linked_at=row["linked_at"] or now,
            )
        )


def upgrade() -> None:
    bind = op.get_bind()
    _create_tables(bind)
    _copy_links(bind)


def downgrade() -> None:
    bind = op.get_bind()
    if table_exists(bind, "external_identities"):
        op.drop_table("external_identities")
    if table_exists(bind, "identity_providers"):
        op.drop_table("identity_providers")
