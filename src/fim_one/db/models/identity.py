"""Identity providers and the identities they vouch for.

An :class:`IdentityProvider` is one outside source of identity: a built-in
OAuth application configured through the environment (GitHub, Google,
Discord, Feishu) or a source an administrator configured (OIDC, CAS, LDAP).
An :class:`ExternalIdentity` links one subject of such a source to one local
user. The local user is the principal; no source is the source of truth.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from fim_one.core.security.encryption import EncryptedString
from fim_one.db.base import Base, TimestampMixin, UUIDPKMixin

if TYPE_CHECKING:
    from .user import User

# Sources whose application credentials come from the environment. Each has
# exactly one row, shared by the whole instance, with a fixed id.
BUILTIN_PROVIDER_TYPES = ("github", "google", "discord", "feishu")

# Sources an administrator configures.
CONFIGURED_PROVIDER_TYPES = ("oidc", "cas", "ldap")

# The source behind one embed key (``embed_keys``): the host system's users.
# Managed through the embed key, never offered for sign-in.
EMBED_PROVIDER_TYPE = "embed"

_BUILTIN_NAMESPACE = uuid.UUID("6f1d3c52-8a0e-4c57-9d5b-0f6f3a4d2e11")


def builtin_provider_id(provider_type: str) -> str:
    """The fixed id of the built-in provider row for *provider_type*."""
    return str(uuid.uuid5(_BUILTIN_NAMESPACE, provider_type))


class IdentityProvider(UUIDPKMixin, TimestampMixin, Base):
    __tablename__ = "identity_providers"

    # The organization the source belongs to; ``None`` serves the instance.
    org_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    provider_type: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    # Endpoints, client id, attribute mapping: nothing secret.
    config: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    # Client secret or bind password.
    secret: Mapped[str | None] = mapped_column(EncryptedString, nullable=True)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=sa.text("TRUE")
    )
    # Whether a first sign-in creates the local account.
    allow_signup: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa.text("FALSE")
    )
    # Whether an address this source reports as verified may be matched to an
    # existing local account. Off: only (provider, subject) links count.
    email_trusted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa.text("FALSE")
    )
    # The digest of what decides who a sign-in is (the address, the directory
    # search) as a platform administrator last let it stand; the accounts
    # linked before a change by anyone else do not sign in through what it
    # points at now. ``None``: never changed since the column exists.
    approved_source: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(36), nullable=True)

    @property
    def is_builtin(self) -> bool:
        return self.id == builtin_provider_id(self.provider_type)

    @property
    def key(self) -> str:
        """What the API calls this source: the type when built in, else the id."""
        return self.provider_type if self.is_builtin else self.id


class ExternalIdentity(UUIDPKMixin, Base):
    __tablename__ = "external_identities"
    __table_args__ = (
        UniqueConstraint("provider_id", "subject", name="uq_external_identity_subject"),
        UniqueConstraint("user_id", "provider_id", name="uq_external_identity_user_provider"),
    )

    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    provider_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("identity_providers.id", ondelete="CASCADE"),
        nullable=False,
    )
    # The source's own identifier for the person within this provider.
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    # A second identifier of the same person that the source keeps the same
    # across its applications (a Feishu ``union_id``), when it has one.
    alt_subject: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    display_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # How the link came to be: ``login``, ``bind``, ``sync`` or ``migrated``.
    source: Mapped[str] = mapped_column(
        String(20), nullable=False, default="login", server_default="login"
    )
    linked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The upstream session of the last sign-in (an OIDC ``sid``, a CAS
    # service ticket): what an upstream-initiated logout names.
    session_ref: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    # The ID token of the last sign-in, handed back to the provider on logout.
    id_token_hint: Mapped[str | None] = mapped_column(EncryptedString, nullable=True)

    user: Mapped[User] = relationship(back_populates="oauth_bindings", lazy="raise")
    identity_provider: Mapped[IdentityProvider] = relationship(lazy="joined")

    @property
    def provider(self) -> str:
        return self.identity_provider.key

    @property
    def provider_name(self) -> str:
        return self.identity_provider.name

    @property
    def provider_type(self) -> str:
        return self.identity_provider.provider_type

    @property
    def bound_at(self) -> datetime:
        return self.linked_at
