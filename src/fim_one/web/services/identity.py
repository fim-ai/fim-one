"""Linking outside identities to local users.

One table, ``external_identities``, answers "which local user is this
subject of that source" for sign-in, for chat-platform callbacks and for
directory sync. This module is the only place that reads or writes it.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Select, delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.db.models.identity import (
    BUILTIN_PROVIDER_TYPES,
    CONFIGURED_PROVIDER_TYPES,
    ExternalIdentity,
    IdentityProvider,
    builtin_provider_id,
)
from fim_one.db.models.oauth_binding import UserOAuthBinding
from fim_one.db.models.user import User

_BUILTIN_NAMES = {
    "github": "GitHub",
    "google": "Google",
    "discord": "Discord",
    "feishu": "Feishu",
}


async def ensure_builtin_provider(db: AsyncSession, provider_type: str) -> IdentityProvider:
    """The instance-wide row of a provider configured through the environment.

    Created on first use. Two requests creating it at once end with the one
    row: its id is fixed, so the second insert is refused and re-read.
    """
    if provider_type not in BUILTIN_PROVIDER_TYPES:
        raise ValueError(f"Not a built-in identity provider: {provider_type}")
    provider_id = builtin_provider_id(provider_type)
    provider = await db.get(IdentityProvider, provider_id)
    if provider is not None:
        return provider
    try:
        async with db.begin_nested():
            provider = IdentityProvider(
                id=provider_id,
                org_id=None,
                name=_BUILTIN_NAMES[provider_type],
                provider_type=provider_type,
                # Sign-up through these follows the instance's registration
                # mode; an address counts only when the provider vouches for it.
                allow_signup=True,
                email_trusted=True,
            )
            db.add(provider)
    except IntegrityError:
        provider = await db.get(IdentityProvider, provider_id)
        if provider is None:
            raise
    return provider


# The settings that decide whom a provider's answer names: who gives it, and
# for a directory where and by what the person is looked up.
_SOURCE_KEYS: dict[str, tuple[str, ...]] = {
    "oidc": ("issuer",),
    "cas": ("server_url",),
    "ldap": (
        "server_url",
        "start_tls",
        "user_base_dn",
        "user_filter",
        "subject_attr",
        "username_attr",
    ),
}


def source_digest(provider_type: str, config: dict[str, Any] | None) -> str:
    """A digest of the settings that decide who a sign-in through the provider is."""
    config = config or {}
    named = [provider_type, *(str(config.get(k) or "") for k in _SOURCE_KEYS.get(provider_type, ()))]
    return hashlib.sha256(json.dumps(named).encode("utf-8")).hexdigest()


def source_approved(provider: IdentityProvider) -> bool:
    """Whether the accounts linked to *provider* may sign in through it.

    Not after someone other than a platform administrator pointed it
    somewhere else, until one of them approves that or the change is undone:
    whoever runs the new address could name any linked account.
    """
    return provider.approved_source is None or provider.approved_source == source_digest(
        provider.provider_type, provider.config
    )


async def find_identity(
    db: AsyncSession, provider_id: str, subject: str
) -> ExternalIdentity | None:
    """The link of *subject* at *provider_id*, if one exists."""
    return (
        await db.execute(
            select(ExternalIdentity).where(
                ExternalIdentity.provider_id == provider_id,
                ExternalIdentity.subject == subject,
            )
        )
    ).scalar_one_or_none()


async def identity_of_user(
    db: AsyncSession, user_id: str, provider_id: str
) -> ExternalIdentity | None:
    """The link *user_id* has at *provider_id*, if one exists."""
    return (
        await db.execute(
            select(ExternalIdentity).where(
                ExternalIdentity.user_id == user_id,
                ExternalIdentity.provider_id == provider_id,
            )
        )
    ).scalar_one_or_none()


def link_identity(
    db: AsyncSession,
    *,
    user_id: str,
    provider: IdentityProvider,
    subject: str,
    source: str,
    email: str | None = None,
    display_name: str | None = None,
    alt_subject: str | None = None,
) -> ExternalIdentity:
    """Add a link to the session; the caller flushes or commits."""
    identity = ExternalIdentity(
        user_id=user_id,
        provider_id=provider.id,
        subject=subject,
        alt_subject=alt_subject,
        email=email,
        display_name=(display_name or None) and str(display_name)[:100],
        source=source,
        linked_at=datetime.now(UTC),
    )
    identity.identity_provider = provider
    db.add(identity)
    return identity


async def remove_legacy_bindings(
    db: AsyncSession, user_id: str, provider_type: str | None = None
) -> None:
    """Drop the user's rows of the superseded ``user_oauth_bindings`` table.

    Called wherever a link is removed, so that a re-run of the copy from the
    old table cannot bring the link back.
    """
    stmt = delete(UserOAuthBinding).where(UserOAuthBinding.user_id == user_id)
    if provider_type is not None:
        stmt = stmt.where(UserOAuthBinding.provider == provider_type)
    await db.execute(stmt.execution_options(synchronize_session=False))


async def provider_holding(db: AsyncSession, user: User) -> ExternalIdentity | None:
    """The link through which a configured provider holds *user*'s account.

    An account is held when the only ways into it are providers an
    administrator configured (OIDC, CAS, LDAP): it has no local password and
    no link to a built-in social sign-in. That is what a provider's first
    sign-in creates. The provider is the one that says whether the person
    may still sign in, so a held account signs in through it only: no
    password by the password-less shortcut, no social sign-in linked or
    matched by address, no session renewed, and no emailed sign-in code or
    password by emailed code (with one exception, below). It
    stops being held when whoever manages the provider removes the link, or
    when an administrator sets a password for it. (A link to a configured
    provider is never removed by the account, held or not; see
    ``unbind_oauth``.)

    The exception: while the address is unproven and every link is to an
    organization's provider, the first emailed code accepted for it hands
    the account to whoever holds the address, and takes away what the
    provider gave: the link, and the membership of the provider's
    organization (``_first_proof_of_address`` in ``web/api/auth.py``).

    ``None`` for an account that is not held: one with a password, with a
    social sign-in, or with no link at all.
    """
    if user.password_hash is not None:
        return None
    links = list(
        (
            await db.execute(
                select(ExternalIdentity)
                .where(ExternalIdentity.user_id == user.id)
                .order_by(ExternalIdentity.linked_at.asc(), ExternalIdentity.id.asc())
            )
        )
        .scalars()
        .all()
    )
    if not links or any(link.provider_type not in CONFIGURED_PROVIDER_TYPES for link in links):
        return None
    return links[0]


def end_local_sessions(user: User, *, issues_session: bool = False) -> None:
    """Every session of *user* stops working: access tokens and the refresh token.

    A sign-out, whoever asked for it, and what a change of password or an
    administrator switching the account off does. API keys are left as they
    are; when the sessions end because a provider no longer stands behind
    the account, use :func:`end_provider_access` instead.

    With *issues_session* the caller goes on to issue a session in the same
    request (``start_session``). Tokens carry their issue time in whole
    seconds and one issued in the second of the cut-off counts as older, so
    the cut-off is then set one second earlier.
    """
    from fim_one.web.auth import invalidate_login_sessions

    now = datetime.now(UTC)
    invalidate_login_sessions(
        user,
        now=now.replace(microsecond=0) - timedelta(seconds=1) if issues_session else now,
    )


async def end_provider_access(
    db: AsyncSession, who: Sequence[str] | Select[Any], *, now: datetime | None = None
) -> int:
    """End what the accounts *who* hold because a provider let them in.

    For when the relationship with an identity provider ends, not for a
    sign-out: the link is removed, the provider is deleted, a directory
    sync finds the person gone. The sessions end (as
    :func:`end_local_sessions`), and the accounts' personal API keys are
    deactivated: a key is a way in the provider cannot close, and it was
    made in a session the provider opened. Keys are kept, not deleted; they
    show as disabled to the account and to administrators, and either can
    switch one back on.

    *who* is a list of user ids or a select of them. Returns how many keys
    were deactivated, for the caller's audit entry. Not committed.
    """
    from fim_one.db.models.api_key import ApiKey

    await db.execute(
        update(User)
        .where(User.id.in_(who))
        .values(
            refresh_token=None,
            refresh_token_expires_at=None,
            session_generation=User.session_generation + 1,
            tokens_invalidated_at=now or datetime.now(UTC),
        )
        .execution_options(synchronize_session="fetch")
    )
    result = await db.execute(
        update(ApiKey)
        .where(ApiKey.user_id.in_(who), ApiKey.is_active.is_(True))
        .values(is_active=False)
        .execution_options(synchronize_session="fetch")
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def drop_org_membership(db: AsyncSession, org_id: str, user_id: str) -> str | None:
    """Take *user_id* out of *org_id* with what hangs off the membership.

    The subscriptions and per-user credentials held through the
    organization, the workspaces, groups and department that listed the
    member, and the membership row with its role. Returns the role the
    member had, or ``None`` when there was no membership. The organization's
    owner is not removed: ownership is transferred first. Not committed.
    """
    from fim_one.db.models.organization import OrgMembership
    from fim_one.web.api.market import reclaim_org_subscriptions
    from fim_one.web.api.org_structure import _lock_org
    from fim_one.web.services.directory_sync import drop_listings

    # One after the other with changes of placements and listings, and with
    # a directory sync, which reads memberships to decide who it lists.
    await _lock_org(db, org_id)
    membership = (
        await db.execute(
            select(OrgMembership).where(
                OrgMembership.org_id == org_id, OrgMembership.user_id == user_id
            )
        )
    ).scalar_one_or_none()
    if membership is None or membership.role == "owner":
        return None
    role = str(membership.role)
    await reclaim_org_subscriptions(db, user_id=user_id, org_id=org_id)
    await drop_listings(db, org_id, user_id)
    await db.delete(membership)
    return role
