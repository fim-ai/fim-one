"""Market organisation helpers — the built-in shadow marketplace org."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core.assembly.visibility import MARKET_ORG_ID
from fim_one.db.models.organization import OrgMembership, Organization

__all__ = [
    "MARKET_ORG_ID",
    "MARKET_ORG_SLUG",
    "PLATFORM_ORG_ID",
    "PLATFORM_ORG_SLUG",
    "ensure_market_org",
    "ensure_platform_membership",
    "is_market_org",
]

MARKET_ORG_SLUG = "market"

# Deprecated aliases — kept for backward compatibility with migrations & other modules
PLATFORM_ORG_ID = MARKET_ORG_ID
PLATFORM_ORG_SLUG = MARKET_ORG_SLUG


def is_market_org(org_id: str) -> bool:
    """Return True if *org_id* is the built-in Market organisation.

    The Market org allows any authenticated user to publish without
    a membership check.
    """
    return org_id == MARKET_ORG_ID


async def ensure_market_org(db: AsyncSession, owner_id: str) -> str:
    """Create the Market org if it doesn't exist. Return its ID."""
    result = await db.execute(
        select(Organization).where(Organization.id == MARKET_ORG_ID)
    )
    org = result.scalar_one_or_none()
    if org is None:
        org = Organization(
            id=MARKET_ORG_ID,
            name="Market",
            slug=MARKET_ORG_SLUG,
            description="Marketplace. Admin-managed, no membership required.",
            owner_id=owner_id,
            review_agents=True,
            review_connectors=True,
            review_kbs=True,
            review_mcp_servers=True,
            review_workflows=True,
            review_skills=True,
        )
        db.add(org)
        await db.flush()
        # Add owner as owner member
        await ensure_platform_membership(db, owner_id, role="owner")
    return MARKET_ORG_ID


async def ensure_platform_membership(
    db: AsyncSession, user_id: str, role: str = "member"
) -> None:
    """Add user to Market org if not already a member (idempotent)."""
    existing = await db.execute(
        select(OrgMembership).where(
            OrgMembership.org_id == MARKET_ORG_ID,
            OrgMembership.user_id == user_id,
        )
    )
    if existing.scalar_one_or_none() is None:
        db.add(OrgMembership(org_id=MARKET_ORG_ID, user_id=user_id, role=role))
