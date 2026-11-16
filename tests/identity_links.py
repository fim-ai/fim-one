"""Test helpers for external identities of the built-in OAuth providers."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.db.models.identity import ExternalIdentity, builtin_provider_id
from fim_one.web.services.identity import ensure_builtin_provider, link_identity


async def link_external(
    session: AsyncSession,
    *,
    user_id: str,
    provider: str,
    subject: str,
    email: str | None = None,
    display_name: str | None = None,
    commit: bool = False,
    **extra: Any,
) -> ExternalIdentity:
    """Link *subject* of built-in *provider* to *user_id*."""
    row = await ensure_builtin_provider(session, provider)
    identity = link_identity(
        session,
        user_id=user_id,
        provider=row,
        subject=subject,
        source="bind",
        email=email,
        display_name=display_name,
        **extra,
    )
    if commit:
        await session.commit()
    else:
        await session.flush()
    return identity


async def external_link_for(
    session: AsyncSession, provider: str, subject: str
) -> ExternalIdentity | None:
    """The link of *subject* at built-in *provider*, if any."""
    return (
        await session.execute(
            select(ExternalIdentity).where(
                ExternalIdentity.provider_id == builtin_provider_id(provider),
                ExternalIdentity.subject == subject,
            )
        )
    ).scalar_one_or_none()
