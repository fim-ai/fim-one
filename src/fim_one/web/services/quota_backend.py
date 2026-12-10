"""The numbers behind the assembly layer's quota check.

``core.assembly.quota`` decides the order of the checks and the refusal
codes; this module answers its three questions from the billing tables and
the admin settings, which only the web layer can read. Registered at
start-up by :func:`fim_one.web.services.assembly_ports.register_assembly_ports`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from fim_one.web.services.quota_window import calendar_month_window

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

# The key of an ``org_token.create`` audit record's ``changes`` that names
# the account the token acts through.
ORG_TOKEN_ACCOUNT_KEY = "account_id"

__all__ = [
    "ORG_TOKEN_ACCOUNT_KEY",
    "WebQuotaBackend",
    "next_month_reset",
    "org_token_accounts_of",
    "org_token_pool",
    "reset_at",
    "unentitled",
    "usage_and_cap",
    "window_usage",
]


async def window_usage(session: AsyncSession, user_id: str) -> tuple[int, datetime]:
    """``(tokens used in the current quota window, when it resets)``.

    What counts against a user's quota is what the usage ledger holds
    against them since the window began: every model call made on their
    account, from chat, workflow runs billed to them (trigger keys and
    schedules included), the AI-assisted builders, KB and DB chat and
    evaluation runs, whether the turn or run finished, failed or was
    abandoned. The ledger is append-only, so the figure never goes down
    within a window: deleting a conversation, a run or a workflow does not
    give anything back. The enforced number and the one the usage card
    shows are both this.

    Usage belongs to the window it was recorded in, not to the window its
    conversation was created in.

    The window is billing-aligned: paid users reset on their subscription's
    monthly anniversary, free users on the calendar month. Resolution falls
    back to the calendar month on failure.
    """
    from fim_one.core.usage.ledger import used_by_users_since
    from fim_one.web.services.quota_window import resolve_quota_window

    window_start, window_reset = await resolve_quota_window(session, user_id)
    accounts = [user_id, *await org_token_accounts_of(session, user_id)]
    used = await used_by_users_since(session, window_start, user_ids=accounts)
    return max(sum(used.values()), 0), window_reset


async def org_token_accounts_of(session: AsyncSession, creator_id: str) -> list[str]:
    """The accounts of the organization tokens *creator_id* created, deleted ones included.

    What a token spends is recorded on its own account and counted against
    the quota of the member who created it. The accounts of their live
    tokens come from ``org_tokens``. A deleted token's row and account are
    gone, and its ledger rows stay: its account is named by the audit
    record of its creation (``account_id``, written with the token in one
    transaction), so deleting a token and creating another gives nothing
    back. Audit records are kept for at least 180 days, far longer than a
    quota window.
    """
    from sqlalchemy import select

    from fim_one.core.audit import actions
    from fim_one.db.models.audit_log import AuditLog
    from fim_one.db.models.org_token import OrgToken

    accounts = set(
        (
            await session.execute(
                select(OrgToken.service_user_id).where(OrgToken.created_by == creator_id)
            )
        ).scalars()
    )
    recorded = await session.execute(
        select(AuditLog.changes).where(
            AuditLog.actor_id == creator_id,
            AuditLog.action == actions.ORG_TOKEN_CREATE,
            AuditLog.outcome == "success",
        )
    )
    for (changes,) in recorded.all():
        change = changes.get(ORG_TOKEN_ACCOUNT_KEY) if isinstance(changes, dict) else None
        account = change.get("to") if isinstance(change, dict) else None
        if isinstance(account, str) and account:
            accounts.add(account)
    accounts.discard(creator_id)
    return sorted(accounts)


async def org_token_pool(session: AsyncSession, account_id: str) -> tuple[str, list[str]] | None:
    """For the account of an organization token: its creator, and the
    accounts of every live token that member created (this one included).

    ``None`` for any other account and for a token whose creator was
    deleted. These accounts spend one quota, so what is limited per payer
    (the turns running at once) is counted over all of them.
    """
    from sqlalchemy import select

    from fim_one.db.models.org_token import OrgToken

    creator_id = (
        await session.execute(
            select(OrgToken.created_by).where(OrgToken.service_user_id == account_id)
        )
    ).scalar_one_or_none()
    if not creator_id:
        return None
    accounts = (
        await session.execute(
            select(OrgToken.service_user_id).where(OrgToken.created_by == creator_id)
        )
    ).scalars()
    return str(creator_id), sorted({account_id, *accounts})


@dataclass(frozen=True)
class _TokenPayer:
    """Who pays for an organization token's account, and the token's own cap."""

    creator_id: str
    # The cap a platform administrator set on the token's account, if any.
    own_cap: int | None


async def _org_token_payer(session: AsyncSession, user_id: str) -> _TokenPayer | None:
    """Whose quota *user_id* spends when it is an organization token's account.

    ``None`` for any other account. Refuses (403
    ``org_token_creator_inactive``) when the member who created the token
    was deleted or is switched off: nobody's quota is left to spend, until
    an organization administrator creates the token anew.
    """
    from sqlalchemy import select

    from fim_one.core.assembly.errors import ORG_TOKEN_CREATOR_INACTIVE, AssemblyRefusal
    from fim_one.db.models import User
    from fim_one.db.models.org_token import OrgToken

    found = (
        await session.execute(
            select(OrgToken.created_by, User.token_quota)
            .join(User, User.id == OrgToken.service_user_id)
            .where(OrgToken.service_user_id == user_id)
        )
    ).one_or_none()
    if found is None:
        return None
    creator_id, own_quota = found
    creator_active = False
    if creator_id:
        creator_active = bool(
            (
                await session.execute(select(User.is_active).where(User.id == creator_id))
            ).scalar_one_or_none()
        )
    if not creator_active:
        raise AssemblyRefusal(
            ORG_TOKEN_CREATOR_INACTIVE,
            403,
            "The member who created this organization token no longer has an active "
            "account, so there is no token quota for it to use. An organization "
            "administrator can delete the token and create a new one.",
        )
    return _TokenPayer(
        creator_id=str(creator_id),
        own_cap=int(own_quota) if own_quota is not None and own_quota > 0 else None,
    )


async def usage_and_cap(user_id: str) -> tuple[int, int]:
    """``(tokens used this window, effective cap)`` for *user_id*.

    The cap is the one chain in ``quota_enforcer.get_user_quota_by_id``:
    admin override, then the plan (only while the instance sells access by
    plan), then the system default. The usage card reads the same function,
    and its "used" figure is :func:`window_usage`, as here.
    A cap of ``0`` means no cap; usage is then not summed and reads ``0``.

    The usage of a user includes what the organization tokens they created
    consumed (:func:`org_token_accounts_of`). For the account of an
    organization token the answer is its creator's usage and cap: a token
    has no quota of its own to spend, so minting tokens mints no quota. A
    cap a platform administrator set on the token's account
    (``users.token_quota`` above 0) applies as well, over the token's own
    usage; of the two, the one that leaves less is returned. A token whose
    creator was deleted or is switched off is refused
    (``org_token_creator_inactive``).
    A failed lookup raises: the caller refuses, it does not let the run
    through on a guess.
    """
    from fim_one.db import create_session
    from fim_one.web.services.quota_enforcer import get_user_quota_by_id

    async with create_session() as session:
        payer = await _org_token_payer(session, user_id)
        cap = await get_user_quota_by_id(
            payer.creator_id if payer is not None else user_id, session
        )
        # ``None`` is unlimited. ``0`` is a user with no plan where access
        # is sold by plan: that refusal is :func:`unentitled`'s to make.
        bounds: list[tuple[int, int]] = []
        if cap is not None and cap > 0:
            monthly_tokens, _reset_at = await window_usage(
                session, payer.creator_id if payer is not None else user_id
            )
            bounds.append((monthly_tokens, int(cap)))
        if payer is not None and payer.own_cap is not None:
            # The token's own cap, over what the token itself consumed in
            # its creator's window.
            from fim_one.core.usage.ledger import used_since
            from fim_one.web.services.quota_window import resolve_quota_window

            window_start, _reset = await resolve_quota_window(session, payer.creator_id)
            bounds.append((await used_since(session, user_id, window_start), payer.own_cap))
        if not bounds:
            return (0, 0)
        # Whichever leaves less: that is what the next call may consume.
        return min(bounds, key=lambda bound: bound[1] - bound[0])


async def unentitled(user_id: str) -> bool:
    """``paid_only`` and the user has neither a plan nor an admin override."""
    from fim_one.db import create_session
    from fim_one.web.services.quota_enforcer import is_user_unentitled

    async with create_session() as session:
        # An organization token is entitled when its creator is.
        payer = await _org_token_payer(session, user_id)
        return await is_user_unentitled(
            payer.creator_id if payer is not None else user_id, session
        )


def next_month_reset() -> datetime:
    """The first day of next calendar month, 00:00 UTC."""
    return calendar_month_window(datetime.now(UTC))[1]


async def reset_at(user_id: str) -> datetime:
    """When *user_id*'s usage window next resets.

    Billing-aligned (see :func:`usage_and_cap`); the calendar-month boundary
    when the window cannot be resolved.
    """
    from fim_one.db import create_session
    from fim_one.web.services.quota_window import resolve_quota_window

    try:
        async with create_session() as session:
            payer = await _org_token_payer(session, user_id)
            _start, reset = await resolve_quota_window(
                session, payer.creator_id if payer is not None else user_id
            )
        return reset
    except Exception:
        return next_month_reset()


class WebQuotaBackend:
    """``core.assembly.quota.QuotaBackend`` over this module's functions.

    The functions are looked up when called, so a test that replaces one of
    them replaces it for the registered backend too.
    """

    async def usage_and_cap(self, user_id: str) -> tuple[int, int]:
        return await usage_and_cap(user_id)

    async def unentitled(self, user_id: str) -> bool:
        return await unentitled(user_id)

    async def reset_at(self, user_id: str) -> datetime:
        return await reset_at(user_id)
