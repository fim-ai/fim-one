"""Asking a human before something runs.

One service creates every request a person has to answer (a tool call that
requires confirmation, a question the agent asks its user), delivers it
either inline in the portal or to a messaging channel, and waits for the
answer. :class:`ApprovalGateHook` is the pre-tool-use hook that calls it for
tool calls.

Delivery, per request (:attr:`ConfirmationSpec.delivery`):

* ``inline_only``: never touches a messaging channel. The request is handed
  to the inline listener the web layer registers
  (``core/hooks/inline_confirmation.py``), which surfaces it in the chat.
* ``channel_only``: posted to the bound channel; refused when no usable
  channel is bound.
* ``auto``: the channel when one is bound and usable, otherwise inline.

A channel is usable when it implements
:class:`~fim_one.core.channels.ApprovalCarrier`; the service never asks
which platform it is. Only the explicitly bound channel is considered: an
approval never borrows the completion-notification channel or some other
channel of the organization.

A workflow approval (``kind="workflow_approval"``) is a request like any
other: assigned to one user (``assignee``) or, unassigned, to the user the
run belongs to (``initiator``). An assignee is named by user id, username
or email and must be an active user who shares an organization with the
run (:func:`validate_assignee`); the row records the user id.

A tool call in a chat with no agent has no agent policy, only the tool's
own flag: a flagged action is confirmed inline by the person chatting
(N2). The hook is built per turn with the conversation so the card reaches
that chat.

Who may decide is fixed when the request is created and written on the row
(``eligible_scope``, ``eligible_user_id``, ``org_id``); changing the agent's
settings afterwards does not move a request in flight. :meth:`may_decide`
reads the row and nothing else, for the portal and for a channel callback
alike. Rows written before the columns existed have no scope and fall back
to the agent's current setting.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast

from sqlalchemy import event as sa_event
from sqlalchemy.orm import object_session

from fim_one.core.agent.hooks import HookContext, HookResult
from fim_one.core.audit import actions
from fim_one.core.audit import writer as audit
from fim_one.core.audit.events import Actor, EventContext
from fim_one.core.audit.refusals import record_refusal
from fim_one.core.channels import ApprovalCarrier, ApprovalRequestSummary, build_channel
from fim_one.core.channels.resolve import resolve_org_channel
from fim_one.core.conversation_events import (
    CONFIRMATION_REQUESTED,
    CONFIRMATION_RESOLVED,
    QUESTION_ANSWERED,
    QUESTION_ASKED,
    record_after_commit,
    record_event_soon,
)
from fim_one.core.hooks.base import PreToolUseHook
from fim_one.core.hooks.inline_confirmation import emit_inline_confirmation
from fim_one.db.models.channel import ConfirmationRequest

from .errors import (
    APPROVAL_ASSIGNEE_NOT_IN_ORG,
    CONFIRMATION_ALREADY_DECIDED,
    CONFIRMATION_FORBIDDEN,
    CONFIRMATION_NOT_FOUND,
    CONFIRMATION_UNDELIVERABLE,
    AssemblyRefusal,
)
from .principal import Binding, Principal, provisional_principal, user_org_ids

__all__ = [
    "DEFAULT_POLL_INTERVAL_SECONDS",
    "DEFAULT_TIMEOUT_SECONDS",
    "ApprovalGateHook",
    "DecidedCallback",
    "ConfirmationService",
    "ConfirmationSpec",
    "Decision",
    "RequiresConfirmationFn",
    "SessionFactory",
    "close_requests_of_runs",
    "confirmation_required",
    "create_approval_gate_hook",
    "record_decision",
    "record_expired",
    "validate_assignee",
]

logger = logging.getLogger(__name__)

# A zero-argument callable returning a fresh session usable as an async
# context manager (``fim_one.db.create_session``). A request is created and
# polled outside any HTTP request's session, which closes when it returns.
SessionFactory = Callable[[], Any]
# Whether the pending tool call is flagged as requiring confirmation.
RequiresConfirmationFn = Callable[[HookContext], Awaitable[bool]]

ConfirmationKind = Literal["confirmation", "user_question", "workflow_approval"]
EligibleScope = Literal["initiator", "agent_owner", "org_members", "assignee"]
Delivery = Literal["auto", "inline_only", "channel_only"]
WaitOutcome = Literal["approve", "reject", "expired"]
Decision = Literal["approve", "reject"]

# Told about every request that has just been decided (the row, already
# committed). May be sync or async.
DecidedCallback = Callable[[Any], Awaitable[None] | None]
_decided_callbacks: list[DecidedCallback] = []

# Scopes that name one eligible user.
_SINGLE_USER_SCOPES = ("initiator", "agent_owner", "assignee")

DEFAULT_TIMEOUT_SECONDS = 120
DEFAULT_POLL_INTERVAL_SECONDS = 1.5

_SCOPE_HINTS: dict[str, str] = {
    "initiator": "Approvable by: the user who started this run.",
    "agent_owner": "Approvable by: the agent owner only.",
    "org_members": "Approvable by: any member of this organization.",
}


@dataclass(frozen=True)
class ConfirmationSpec:
    """Everything needed to put one request before a human."""

    kind: ConfirmationKind
    # Who caused the request: the user chatting, or the user a run belongs to.
    initiator: Principal
    # The agent or workflow the request is raised through, if any.
    binding: Binding | None
    org_id: str | None
    title: str
    description: str | None
    # The tool name and arguments, or the questions asked.
    payload: dict[str, Any]
    # Who may decide. ``initiator``, ``agent_owner`` and ``assignee`` name
    # one user (``eligible_user_id``); ``org_members`` is any member of
    # ``org_id``.
    eligible_scope: EligibleScope
    eligible_user_id: str | None
    delivery: Delivery
    # The channel bound for approvals; considered only when it lies inside
    # the binding's organization.
    channel_id: str | None
    timeout_seconds: float
    conversation_id: str | None = None
    workflow_run_id: str | None = None
    node_id: str | None = None
    # The agent the request is raised under, when there is no full binding
    # to take it from.
    agent_id: str | None = None
    tool_call_id: str | None = None


def confirmation_required(*, tool_flag: bool, agent_require_all: bool) -> bool:
    """Whether a tool call needs a human's go-ahead.

    Either the tool (a connector action) is flagged as requiring
    confirmation, or the agent asks for confirmation on every tool call.
    """
    return tool_flag or agent_require_all


class ConfirmationService:
    """Creates requests, delivers them and waits for their answer."""

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    # ------------------------------------------------------------------
    # Asking
    # ------------------------------------------------------------------

    async def request(self, spec: ConfirmationSpec) -> Any:
        """Record the request and deliver it; returns the ``ConfirmationRequest`` row.

        Raises :class:`AssemblyRefusal` ``confirmation_undeliverable`` when
        the request cannot be put before anyone: ``channel_only`` with no
        usable channel, a channel with no target chat, or a failed send.
        """
        if spec.eligible_scope == "assignee":
            # The assignee may be written as an id, a username or an email;
            # the row records the user it names.
            async with self._session_factory() as session:
                assignee_id = await validate_assignee(
                    session,
                    assignee=spec.eligible_user_id,
                    initiator=spec.initiator,
                    org_id=spec.org_id,
                )
            spec = replace(spec, eligible_user_id=assignee_id)

        channel_row: Any = None
        carrier: ApprovalCarrier | None = None
        if spec.delivery != "inline_only":
            channel_row, carrier = await self._resolve_carrier(spec)

        if carrier is None:
            if spec.delivery == "channel_only":
                raise AssemblyRefusal(
                    CONFIRMATION_UNDELIVERABLE,
                    409,
                    'This agent\'s confirmation mode is "Channel only", but it has no '
                    "approval channel linked, or the linked channel is switched off. "
                    "Choose an active approval channel in the agent's settings, or "
                    "change the confirmation mode.",
                )
            row = await self._create_row(spec, mode="inline", channel_row=None)
            # Best-effort: the listener never raises, and the row is polled
            # whether or not anyone was listening.
            await emit_inline_confirmation(row)
            return row

        target = carrier.approval_target()
        if not target:
            raise AssemblyRefusal(
                CONFIRMATION_UNDELIVERABLE, 409, "Feishu channel has no chat_id configured."
            )

        row = await self._create_row(spec, mode="channel", channel_row=channel_row)
        # The portal shows a read-only card ("sent to <channel>") while the
        # decision is expected in the channel.
        await emit_inline_confirmation(row)

        send_result = await carrier.send_approval(target, _summary_for(spec, row))
        if not send_result.ok:
            raise AssemblyRefusal(
                CONFIRMATION_UNDELIVERABLE,
                502,
                f"Failed to deliver Feishu confirmation card: {send_result.error}",
                {"confirmation_id": row.id},
            )
        return row

    async def _resolve_carrier(self, spec: ConfirmationSpec) -> tuple[Any, ApprovalCarrier | None]:
        """The bound channel row and its adapter, if it can carry approvals."""
        binding = spec.binding
        async with self._session_factory() as session:
            channel_row = await resolve_org_channel(
                session,
                channel_id=spec.channel_id,
                org_id=binding.org_id if binding is not None else None,
                owner_id=binding.owner_id if binding is not None else spec.initiator.user_id,
            )
        if channel_row is None:
            return None, None
        channel = build_channel(channel_row.type, dict(channel_row.config))
        if not isinstance(channel, ApprovalCarrier):
            logger.warning(
                "approval channel %r (type=%r) cannot carry approvals; treating it as unbound",
                getattr(channel_row, "id", None),
                getattr(channel_row, "type", None),
            )
            return None, None
        return channel_row, channel

    async def _create_row(self, spec: ConfirmationSpec, *, mode: str, channel_row: Any) -> Any:
        from fim_one.db.models.channel import ConfirmationRequest

        payload: dict[str, Any] = dict(spec.payload)
        if spec.kind == "confirmation":
            payload.update(
                mode=mode,
                channel_label=str(getattr(channel_row, "name", "") or ""),
                approver_scope=spec.eligible_scope,
                # The inline listener routes a request with no agent by its
                # conversation.
                conversation_id=spec.conversation_id or "",
            )

        agent_id = spec.agent_id
        if agent_id is None and spec.binding is not None and spec.binding.kind == "agent":
            agent_id = spec.binding.id

        row = ConfirmationRequest(
            id=str(uuid.uuid4()),
            tool_call_id=spec.tool_call_id,
            agent_id=agent_id,
            user_id=spec.initiator.user_id or None,
            # One named approver, or NULL when the scope is a group.
            approver_user_id=spec.eligible_user_id,
            eligible_scope=spec.eligible_scope,
            eligible_user_id=spec.eligible_user_id,
            # NULL, never an empty string: the column is a foreign key.
            org_id=spec.org_id or None,
            channel_id=channel_row.id if channel_row is not None else None,
            mode=mode,
            kind=spec.kind,
            status="pending",
            payload=payload,
            expires_at=datetime.now(UTC) + timedelta(seconds=spec.timeout_seconds),
            conversation_id=spec.conversation_id,
            workflow_run_id=spec.workflow_run_id,
            node_id=spec.node_id,
            title=spec.title[:500],
            description=spec.description,
        )
        async with self._session_factory() as session:
            session.add(row)
            await session.commit()
            # Defaults (``created_at``) are read back before the row is
            # handed to a listener outside this session.
            await session.refresh(row)
        _log_requested(row)
        return row

    # ------------------------------------------------------------------
    # Waiting
    # ------------------------------------------------------------------

    async def wait(
        self, confirmation_id: str, *, poll_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS
    ) -> WaitOutcome:
        """Poll the request until it is decided or its time is up.

        A request still pending at its ``expires_at`` is marked ``expired``
        here, so a late click finds it closed.
        """
        from sqlalchemy import select

        from fim_one.db.models.channel import ConfirmationRequest

        while True:
            async with self._session_factory() as session:
                row = (
                    await session.execute(
                        select(ConfirmationRequest).where(ConfirmationRequest.id == confirmation_id)
                    )
                ).scalar_one_or_none()
            if row is None:
                return "expired"
            if row.status in ("approved", "approve"):
                return "approve"
            if row.status in ("rejected", "reject"):
                return "reject"
            if row.status != "pending":
                return "expired"
            if datetime.now(UTC) >= _aware(row.expires_at or row.created_at):
                await self._mark_expired(confirmation_id)
                # Marking only touches a row still pending. A decision that
                # landed in that instant stands: read what the row says now.
                row = await self.get(confirmation_id)
                if row is not None and row.status in ("approved", "approve"):
                    return "approve"
                if row is not None and row.status in ("rejected", "reject"):
                    return "reject"
                return "expired"
            await asyncio.sleep(poll_seconds)

    async def get(self, confirmation_id: str) -> Any:
        """The ``ConfirmationRequest`` row, or ``None``."""
        from sqlalchemy import select

        from fim_one.db.models.channel import ConfirmationRequest

        async with self._session_factory() as session:
            return (
                await session.execute(
                    select(ConfirmationRequest).where(ConfirmationRequest.id == confirmation_id)
                )
            ).scalar_one_or_none()

    async def _mark_expired(self, confirmation_id: str) -> None:
        from sqlalchemy import CursorResult, update

        from fim_one.db.models.channel import ConfirmationRequest

        try:
            async with self._session_factory() as session:
                closed = cast(
                    CursorResult[Any],
                    await session.execute(
                        update(ConfirmationRequest)
                        .where(
                            ConfirmationRequest.id == confirmation_id,
                            ConfirmationRequest.status == "pending",
                        )
                        .values(status="expired", responded_at=datetime.now(UTC))
                    ),
                )
                if (closed.rowcount or 0) == 1:
                    await record_expired(session, [confirmation_id])
                await session.commit()
        except Exception:  # pragma: no cover - defensive
            logger.exception("Failed to mark confirmation %s expired", confirmation_id)

    # ------------------------------------------------------------------
    # Deciding
    # ------------------------------------------------------------------

    async def may_decide(self, db: Any, row: Any, actor: Principal) -> bool:
        """Whether *actor* may decide *row*, by what the row says.

        ``initiator``, ``agent_owner`` and ``assignee`` name one user;
        ``org_members`` is any member of the row's organization. A platform
        administrator may always decide. A row with no scope (written
        before the scope was recorded) is judged by the agent's current
        setting, the rule that applied when it was written.
        """
        if actor.is_admin:
            return True
        scope = row.eligible_scope
        if scope is None:
            return await self._may_decide_by_agent_setting(db, row, actor)
        if scope in _SINGLE_USER_SCOPES:
            return bool(row.eligible_user_id) and row.eligible_user_id == actor.user_id
        if scope == "org_members":
            return bool(row.org_id) and row.org_id in actor.org_ids
        logger.warning("confirmation %s has unknown eligible_scope %r", row.id, scope)
        return False

    async def _may_decide_by_agent_setting(self, db: Any, row: Any, actor: Principal) -> bool:
        from sqlalchemy import select

        from fim_one.db.models.agent import Agent

        if row.kind == "user_question":
            return bool(row.user_id) and row.user_id == actor.user_id
        if not row.agent_id:
            return False
        agent = (
            await db.execute(select(Agent).where(Agent.id == row.agent_id))
        ).scalar_one_or_none()
        if agent is None:
            return False
        scope = str(getattr(agent, "confirmation_approver_scope", "initiator") or "initiator")
        scope = scope.lower()
        if scope == "initiator":
            return bool(row.user_id) and row.user_id == actor.user_id
        if scope == "agent_owner":
            return bool(agent.user_id) and agent.user_id == actor.user_id
        if scope == "org_members":
            return bool(agent.org_id) and agent.org_id in actor.org_ids
        logger.warning("agent %s has unknown confirmation_approver_scope %r", agent.id, scope)
        return False

    async def decide(
        self,
        db: Any,
        *,
        confirmation_id: str,
        actor: Principal,
        decision: Decision,
        note: str | None = None,
        via_channel_id: str | None = None,
        external_actor: str | None = None,
    ) -> Any:
        """Record *actor*'s decision on a pending request; returns the row.

        A decision arriving through a channel (``via_channel_id``) counts
        only for a request that channel carried: a callback's signature
        proves which organization's app sent it, not that the request was
        theirs, so a request sent elsewhere is "not found" to it.

        Raises :class:`AssemblyRefusal`: ``confirmation_not_found`` (404;
        also for a question, which is answered, not decided),
        ``confirmation_already_decided`` (409, ``detail_args["status"]``
        says how; ``expired`` for a request past its deadline, whether or
        not the sweep has closed it) or ``confirmation_forbidden`` (403).
        Two decisions racing for one row: exactly one wins, the other sees
        "already decided".
        """
        from sqlalchemy import select

        from fim_one.db.models.channel import ConfirmationRequest

        row = (
            await db.execute(
                select(ConfirmationRequest).where(ConfirmationRequest.id == confirmation_id)
            )
        ).scalar_one_or_none()
        if row is None or row.kind == "user_question":
            raise AssemblyRefusal(CONFIRMATION_NOT_FOUND, 404, "Confirmation request not found.")
        if via_channel_id is not None and row.channel_id != via_channel_id:
            raise AssemblyRefusal(CONFIRMATION_NOT_FOUND, 404, "Confirmation request not found.")
        if row.status != "pending":
            raise _already_decided(row.status)
        if not await self.may_decide(db, row, actor):
            # Someone tried to decide a request that is not theirs to
            # decide. One record per person and request in ten minutes.
            await record_refusal(
                actions.CONFIRMATION_DECISION_DENIED,
                source=f"{actor.user_id}|{row.id}",
                actor=audit.actor_from_principal(
                    actor, label=await _label_of_user(db, actor.user_id)
                ),
                org_id=row.org_id,
                target_type="confirmation",
                target_id=row.id,
                detail=(
                    f"kind={row.kind}; "
                    f"via={'channel' if via_channel_id is not None else 'portal'}"
                ),
            )
            raise AssemblyRefusal(
                CONFIRMATION_FORBIDDEN,
                403,
                "You are not authorised to respond to this confirmation.",
            )

        async def _audit() -> None:
            await _record_closure(
                db,
                row,
                actions.CONFIRMATION_APPROVE if decision == "approve" else actions.CONFIRMATION_REJECT,
                actor=audit.actor_from_principal(
                    actor, label=await _label_of_user(db, actor.user_id)
                ),
                via="channel" if via_channel_id is not None else "portal",
            )

        final_status, newly_applied, _payload = await record_decision(
            db,
            confirmation_id=confirmation_id,
            decision=decision,
            decided_by=actor.user_id,
            external_actor=external_actor,
            note=note,
            before_commit=_audit,
        )
        if final_status is None:
            raise AssemblyRefusal(CONFIRMATION_NOT_FOUND, 404, "Confirmation request not found.")
        if not newly_applied:
            raise _already_decided(final_status)
        await db.refresh(row)
        await _notify_decided(row)
        return row

    @staticmethod
    def on_decided(callback: DecidedCallback) -> Callable[[], None]:
        """Call *callback* with the row each time :meth:`decide` decides one.

        For whatever was waiting on the request without polling it (a
        suspended workflow run). The callback runs in the process that took
        the decision, after the decision is committed; it is told once per
        request, because only one ``decide`` wins. It should hand long work
        to a background task: the person deciding waits for it. An
        exception it raises is logged and does not undo the decision.
        A request that expires is not announced here.

        Registration is process-wide. Returns a function that removes it.
        """
        _decided_callbacks.append(callback)

        def remove() -> None:
            if callback in _decided_callbacks:
                _decided_callbacks.remove(callback)

        return remove

    async def pending_for(self, db: Any, actor: Principal, *, kind: str | None = None) -> list[Any]:
        """Pending requests *actor* may decide, newest first.

        By the row only: an administrator sees those naming them like
        anyone else, not everything.
        """
        from sqlalchemy import select

        from fim_one.db.models.channel import ConfirmationRequest

        stmt = select(ConfirmationRequest).where(
            ConfirmationRequest.status == "pending", _eligible_clause(actor)
        )
        if kind is not None:
            stmt = stmt.where(ConfirmationRequest.kind == kind)
        result = await db.execute(stmt.order_by(ConfirmationRequest.created_at.desc()))
        return list(result.scalars().all())

    async def count_pending_for(
        self,
        db: Any,
        actor: Principal,
        *,
        kinds: tuple[str, ...] | None = None,
        of_workflow_runs: bool = False,
    ) -> int:
        """How many open requests *actor* may decide, counted by the database.

        The rule of :meth:`pending_for`, without loading a row: for a
        badge that is asked for often. A request past its deadline is not
        counted, whether or not the sweep has closed it. *of_workflow_runs*
        counts only requests a workflow run waits on.
        """
        from sqlalchemy import func, or_, select

        from fim_one.db.models.channel import ConfirmationRequest

        stmt = select(func.count()).where(
            ConfirmationRequest.status == "pending",
            _eligible_clause(actor),
            or_(
                ConfirmationRequest.expires_at.is_(None),
                ConfirmationRequest.expires_at > datetime.now(UTC),
            ),
        )
        if kinds is not None:
            stmt = stmt.where(ConfirmationRequest.kind.in_(kinds))
        if of_workflow_runs:
            stmt = stmt.where(ConfirmationRequest.workflow_run_id.is_not(None))
        return int((await db.execute(stmt)).scalar_one())


def _eligible_clause(actor: Principal) -> Any:
    """SQL for "the row says *actor* may decide it" (what ``may_decide``
    reads off a row with a scope, minus the administrator's bypass)."""
    from sqlalchemy import and_, or_

    from fim_one.db.models.channel import ConfirmationRequest

    return or_(
        and_(
            ConfirmationRequest.eligible_scope.in_(_SINGLE_USER_SCOPES),
            ConfirmationRequest.eligible_user_id == actor.user_id,
        ),
        and_(
            ConfirmationRequest.eligible_scope == "org_members",
            ConfirmationRequest.org_id.in_(sorted(actor.org_ids)),
        ),
    )


async def validate_assignee(
    db: Any,
    *,
    assignee: str | None,
    initiator: Principal,
    org_id: str | None,
) -> str:
    """The id of the user *assignee* names; refuses one the run cannot have.

    *assignee* is a user id, a username or an email address (the address
    regardless of case) and must name exactly one active user; with email
    verification on, an address names only an account that has proven it. With the
    workflow in an organization (*org_id*), that user must be a member of
    it. A workflow with no organization is personal: the assignee must
    share an organization with the user the run belongs to, and a user in
    no organization can assign only to themself. Raises
    :class:`AssemblyRefusal` ``approval_assignee_not_in_org`` (400).
    """
    from sqlalchemy import func, or_, select

    from fim_one.db.models.user import User

    def refuse(reason: str) -> AssemblyRefusal:
        return AssemblyRefusal(
            APPROVAL_ASSIGNEE_NOT_IN_ORG,
            400,
            f"Approval assignee {assignee!r} {reason}",
            {"assignee": assignee or ""},
        )

    name = (assignee or "").strip()
    if not name:
        raise refuse("is empty")
    rows = (
        await db.execute(
            select(User.id, User.username, User.email, User.email_verified)
            .where(
                User.is_active.is_(True),
                or_(
                    User.id == name,
                    User.username == name,
                    func.lower(User.email) == name.lower(),
                ),
            )
            .order_by(User.created_at.asc(), User.id.asc())
        )
    ).all()
    if not rows:
        raise refuse("is not an active user")
    # An id or a user name is one account.  An address can be held by two
    # (an unproven one is never merged with a sign-in that proves it): it
    # then names the account whose address is proven.
    exact = [row for row in rows if name in (row[0], row[1])]
    if exact:
        candidates = exact
    else:
        proven = [row for row in rows if row[3]]
        if not proven:
            # With email verification on, an address names only an account
            # that has proven it.
            from fim_one.core.security.address_proof import address_proof_required

            if await address_proof_required(db):
                raise refuse("is not an active user")
        candidates = proven[:1] if proven else rows
    if len({row[0] for row in candidates}) > 1:
        raise refuse("matches more than one user")
    user_id = str(candidates[0][0])
    assignee_orgs = set(await user_org_ids(db, user_id))
    if org_id:
        if org_id not in assignee_orgs:
            raise refuse("is not a member of the workflow's organization")
    elif initiator.org_ids:
        if not assignee_orgs & initiator.org_ids:
            raise refuse("shares no organization with the user running the workflow")
    elif user_id != initiator.user_id:
        raise refuse("cannot be assigned by a user outside any organization")
    return user_id


async def close_requests_of_runs(db: Any, run_ids: Any) -> int:
    """Close the pending requests of workflow runs that are being deleted.

    A request names its run without a foreign key, so deleting the run
    leaves the row behind; still pending, it would stay in its approver's
    list with nothing to approve. *run_ids* is a list of run ids or a
    ``select`` of them. Called before the delete, in the caller's
    transaction (the caller commits). Returns how many were closed.
    """
    from sqlalchemy import update

    closed = (
        await db.execute(
            update(ConfirmationRequest)
            .where(
                ConfirmationRequest.workflow_run_id.in_(run_ids),
                ConfirmationRequest.status == "pending",
            )
            .values(status="expired", responded_at=datetime.now(UTC))
            .returning(
                ConfirmationRequest.id,
                ConfirmationRequest.kind,
                ConfirmationRequest.conversation_id,
            )
            .execution_options(synchronize_session=False)
        )
    ).all()
    for confirmation_id, kind, conversation_id in closed:
        _log_expired(db, str(confirmation_id), str(kind), conversation_id)
    return len(closed)


# ---------------------------------------------------------------------------
# The conversation's event log
# ---------------------------------------------------------------------------


def _conversation_of(row: Any) -> str | None:
    """The conversation a request was raised in, if it was raised in one."""
    payload = row.payload if isinstance(row.payload, dict) else {}
    found = row.conversation_id or payload.get("conversation_id")
    return str(found) if found else None


def _log_requested(row: Any) -> None:
    """Log a request that was just stored, in the conversation it names.

    Here and not where the card is put on a stream: a stream is found by
    agent and user, which two conversations of one user share.
    """
    payload = row.payload if isinstance(row.payload, dict) else {}
    expires_at = _aware(row.expires_at).isoformat() if row.expires_at else None
    if row.kind == "user_question":
        record_event_soon(
            _conversation_of(row),
            QUESTION_ASKED,
            {
                "question_id": row.id,
                "questions": payload.get("questions") or [],
                "timeout_at": expires_at,
                "agent_id": row.agent_id,
            },
        )
        return
    record_event_soon(
        _conversation_of(row),
        CONFIRMATION_REQUESTED,
        {
            "confirmation_id": row.id,
            "kind": row.kind,
            "tool_name": payload.get("tool_name"),
            "arguments": payload.get("tool_args"),
            "title": row.title,
            "mode": row.mode,
            "channel_label": payload.get("channel_label") or None,
            "approver_scope": row.eligible_scope,
            "timeout_at": expires_at,
            "agent_id": row.agent_id,
        },
    )


def _log_expired(db: Any, confirmation_id: str, kind: str, conversation_id: str | None) -> None:
    """Log, once *db* commits, that a request was closed with nobody deciding it.

    The one place every way of expiring a request reports to: the audit
    record of an expiry (:func:`record_expired`), the requests of a
    deleted workflow run (:func:`close_requests_of_runs`), and a row whose
    ``status`` is set on the object (:func:`_status_set`).
    """
    if kind == "user_question":
        record_after_commit(
            db,
            conversation_id,
            QUESTION_ANSWERED,
            {"question_id": confirmation_id, "status": "expired", "answers": {}, "notes": {}},
        )
        return
    record_after_commit(
        db,
        conversation_id,
        CONFIRMATION_RESOLVED,
        {
            "confirmation_id": confirmation_id,
            "status": "expired",
            "decided_by": None,
            "kind": kind,
        },
    )


def _status_set(target: Any, value: Any, oldvalue: Any, _initiator: Any) -> None:
    """A pending request set to ``expired`` on its object, not by an ``UPDATE``.

    The ask_user_question tool and the Approval Playground close their own
    request this way when its time is up. Runs inside the assignment: a
    failure here is logged and never stops the status from being set.
    """
    if value != "expired" or oldvalue != "pending":
        return
    try:
        session = object_session(target)
        if session is not None:
            _log_expired(session, str(target.id), str(target.kind), _conversation_of(target))
    except Exception:
        logger.warning(
            "Could not log the expiry of confirmation request %s",
            getattr(target, "id", None),
            exc_info=True,
        )


sa_event.listen(ConfirmationRequest.status, "set", _status_set)


# ---------------------------------------------------------------------------
# The audit record of how a request ended
# ---------------------------------------------------------------------------


async def _label_of_user(db: Any, user_id: str | None) -> str | None:
    """The username or email of *user_id*, for the record of what they decided."""
    if not user_id:
        return None
    from sqlalchemy import select

    from fim_one.db.models.user import User

    found = (
        await db.execute(select(User.username, User.email).where(User.id == user_id))
    ).one_or_none()
    return (found[0] or found[1]) if found is not None else None


async def _record_closure(db: Any, row: Any, action: str, *, actor: Actor, via: str) -> None:
    """Add the audit event for *row* ending as *action* to *db*; the caller commits.

    The event outlives the request row, which goes with its channel or its
    organization. It says who decided, which kind of request it was, the
    tool or the workflow step it was about, and where the decision was
    made; the arguments of the call stay on the request, for the approver.
    A question the agent asked its user is answered, not decided: none is
    recorded for it.
    """
    if row.kind == "user_question":
        return
    payload = row.payload if isinstance(row.payload, dict) else {}
    if payload.get("test_mode"):
        # A card sent from the channel's Approval Playground: the tool name
        # on it is free text the tester typed and nothing was approved.
        # Recorded as a test of the channel, never as a decision.
        results = {
            actions.CONFIRMATION_APPROVE: "approved",
            actions.CONFIRMATION_REJECT: "rejected",
            actions.CONFIRMATION_EXPIRE: "expired",
        }
        await audit.record(
            actions.CHANNEL_TEST_APPROVAL,
            actor=actor,
            org_id=row.org_id,
            target_type="channel",
            target_id=row.channel_id,
            outcome="failed" if action == actions.CONFIRMATION_EXPIRE else "success",
            detail=f"test card {results.get(action, action)}; via={via}",
            db=db,
        )
        return
    about = payload.get("tool_name") if row.kind == "confirmation" else row.node_id
    await audit.record(
        action,
        actor=actor,
        org_id=row.org_id,
        target_type="confirmation",
        target_id=row.id,
        target_label=str(about) if about else None,
        detail=f"kind={row.kind}; via={via}",
        context=EventContext(
            conversation_id=row.conversation_id,
            workflow_run_id=row.workflow_run_id,
            agent_id=row.agent_id,
        ),
        db=db,
    )


async def record_expired(db: Any, confirmation_ids: Any) -> None:
    """Add the audit events for requests nobody decided in time; the caller commits.

    Call it for the ids a conditional ``UPDATE ... WHERE status='pending'``
    has just closed, in the same transaction.
    """
    ids = [str(confirmation_id) for confirmation_id in confirmation_ids]
    if not ids:
        return
    from sqlalchemy import select

    from fim_one.db.models.channel import ConfirmationRequest

    rows = (
        await db.execute(
            select(ConfirmationRequest)
            .where(ConfirmationRequest.id.in_(ids))
            .execution_options(populate_existing=True)
        )
    ).scalars()
    for row in rows:
        await _record_closure(
            db,
            row,
            actions.CONFIRMATION_EXPIRE,
            actor=audit.system_actor("confirmation expiry"),
            via="timeout",
        )
        _log_expired(db, str(row.id), str(row.kind), _conversation_of(row))


async def _notify_decided(row: Any) -> None:
    for callback in list(_decided_callbacks):
        try:
            result = callback(row)
            if result is not None:
                await result
        except Exception:
            logger.exception(
                "on_decided callback failed for confirmation %s", getattr(row, "id", None)
            )


def _already_decided(status: str) -> AssemblyRefusal:
    return AssemblyRefusal(
        CONFIRMATION_ALREADY_DECIDED,
        409,
        f"Confirmation is already {status}.",
        {"status": status},
    )


async def record_decision(
    db: Any,
    *,
    confirmation_id: str,
    decision: Decision,
    decided_by: str | None = None,
    external_actor: str | None = None,
    note: str | None = None,
    before_commit: Callable[[], Awaitable[None]] | None = None,
) -> tuple[str | None, bool, dict[str, Any] | None]:
    """Flip a pending row to ``approved`` / ``rejected`` and say whether this call did it.

    Authorisation is the caller's business (:meth:`ConfirmationService.decide`);
    this is the write. A conditional ``UPDATE ... WHERE status='pending'``
    lets concurrent deciders race cleanly on SQLite and PostgreSQL alike:
    one update changes the row, the rest see a rowcount of zero. The
    condition includes the deadline: a row still pending past its
    ``expires_at`` is not decided but marked ``expired``.

    *before_commit* runs when this call decided the row, before the commit
    that makes the decision durable: the audit record of a decision is
    written there, so the two are stored together or not at all.

    Returns ``(final_status, newly_applied, payload)``: ``(None, False,
    None)`` when there is no such row.
    """
    from sqlalchemy import CursorResult, or_, select, update

    from fim_one.db.models.channel import ConfirmationRequest

    now = datetime.now(UTC)
    values: dict[str, Any] = {
        "status": "approved" if decision == "approve" else "rejected",
        "responded_at": now,
        "decided_by_user_id": decided_by,
        "decision_note": note,
    }
    if decided_by is not None:
        # The column that said who may decide now says who did; readers of
        # the API response rely on it.
        values["approver_user_id"] = decided_by
    if external_actor is not None:
        values["responded_by_open_id"] = external_actor

    result = cast(
        CursorResult[Any],
        await db.execute(
            update(ConfirmationRequest)
            .where(
                ConfirmationRequest.id == confirmation_id,
                ConfirmationRequest.status == "pending",
                or_(
                    ConfirmationRequest.expires_at.is_(None),
                    ConfirmationRequest.expires_at > now,
                ),
            )
            .values(**values)
            # The criteria are for the database: evaluated against objects
            # in the session, a zone-less SQLite timestamp does not compare
            # with ``now``.
            .execution_options(synchronize_session=False)
        ),
    )
    newly_applied = (result.rowcount or 0) == 1
    if newly_applied:
        if before_commit is not None:
            await before_commit()
    else:
        # Still pending past its deadline: the sweep has not reached it
        # yet. It is closed here, so the caller reads "expired".
        late = cast(
            CursorResult[Any],
            await db.execute(
                update(ConfirmationRequest)
                .where(
                    ConfirmationRequest.id == confirmation_id,
                    ConfirmationRequest.status == "pending",
                    ConfirmationRequest.expires_at <= now,
                )
                .values(status="expired", responded_at=now)
                .execution_options(synchronize_session=False)
            ),
        )
        if (late.rowcount or 0) == 1:
            await record_expired(db, [confirmation_id])
    await db.commit()

    row = (
        await db.execute(
            select(ConfirmationRequest)
            .where(ConfirmationRequest.id == confirmation_id)
            # The updates above bypassed the session; read what they wrote.
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if row is None:
        return (None, False, None)
    payload = dict(row.payload) if isinstance(row.payload, dict) else None
    if newly_applied:
        # After the commit, and written in the background: the decision
        # stands whether or not the conversation's log takes the entry, and
        # *db* holds a connection again (the read above), which must not
        # wait here for a second one.
        record_event_soon(
            _conversation_of(row),
            CONFIRMATION_RESOLVED,
            {
                "confirmation_id": confirmation_id,
                "status": str(row.status),
                "decided_by": decided_by,
                "kind": str(row.kind),
            },
        )
    return (str(row.status), newly_applied, payload)


def _aware(moment: datetime) -> datetime:
    """SQLite hands timestamps back without a zone; they are stored in UTC."""
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _summary_for(spec: ConfirmationSpec, row: Any) -> ApprovalRequestSummary:
    """What a channel is asked to show for *row*."""
    args = spec.payload.get("tool_args") or {}
    try:
        preview = json.dumps(args, ensure_ascii=False, indent=2)
    except Exception:
        preview = str(args)
    return ApprovalRequestSummary(
        confirmation_id=str(row.id),
        title=spec.title,
        summary=spec.description or "",
        tool_name=str(spec.payload.get("tool_name") or "unknown"),
        tool_args_preview=preview,
        approver_hint=_SCOPE_HINTS.get(spec.eligible_scope),
    )


# ---------------------------------------------------------------------------
# The pre-tool-use gate
# ---------------------------------------------------------------------------


async def _default_requires_confirmation(context: HookContext) -> bool:
    """Honor ``context.metadata['requires_confirmation']``.

    The agent loop fills it from the connector action's flag before it runs
    the hooks.
    """
    meta = context.metadata or {}
    return bool(meta.get("requires_confirmation"))


class ApprovalGateHook(PreToolUseHook):
    """Block a tool call until someone allowed to has approved it.

    Per call:

    1. Load the agent named by ``context.agent_id``, if there is one.
    2. Nothing to do unless the action is flagged as requiring confirmation
       or the agent requires it for every call (:func:`confirmation_required`).
    3. Ask through :class:`ConfirmationService`, with the agent's
       ``confirmation_mode`` as the delivery, its ``approval_channel_id`` as
       the channel and its ``confirmation_approver_scope`` as who may decide.
       With no agent: inline, decided by the user chatting.
    4. Wait. Approved: the tool runs. Rejected, expired or undeliverable:
       the call is blocked and the reason is returned to the model.
    """

    name = "approval_gate"
    description = (
        "Before running a tool flagged requires_confirmation, asks for "
        "approval inline in the portal or in the agent's approval channel "
        "(per the agent's confirmation_mode) and blocks until a human responds."
    )
    priority = 10  # Run early: rate limiters and loggers can come after.

    def __init__(
        self,
        *,
        session_factory: SessionFactory,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
        requires_confirmation_fn: RequiresConfirmationFn | None = None,
        callback_base_url: str | None = None,
        conversation_id: str | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._service = ConfirmationService(session_factory)
        # The chat the hook serves, for routing a card the agent loop's
        # context does not place.
        self._conversation_id = conversation_id
        self._timeout_seconds = timeout_seconds
        self._poll_interval_seconds = poll_interval_seconds
        self._requires_confirmation_fn = requires_confirmation_fn or _default_requires_confirmation
        # The public URL of this instance, shown on the card so an approver
        # can get back to the portal.
        self._callback_base_url = (
            callback_base_url or os.getenv("BACKEND_URL") or os.getenv("FRONTEND_URL") or ""
        ).rstrip("/")

    def should_trigger(self, context: HookContext) -> bool:
        """Always: the real decision needs the database and is made in ``execute``."""
        return True

    async def execute(self, context: HookContext) -> HookResult:
        try:
            action_requires = await self._requires_confirmation_fn(context)
        except Exception:  # pragma: no cover - defensive
            logger.exception("requires_confirmation_fn raised; skipping gate")
            return HookResult()

        # No agent means a chat with no agent bound: there is no per-agent
        # policy, so only the tool's own flag counts, and the person
        # chatting confirms inline.
        if not context.agent_id:
            if not action_requires:
                return HookResult()
            spec = self._spec_without_agent(context)
        else:
            async with self._session_factory() as session:
                agent_row = await self._load_agent(session, context.agent_id)
            if agent_row is None:
                return HookResult(
                    allow=False,
                    error=(
                        f"Tool requires confirmation but agent {context.agent_id!r} was not found."
                    ),
                    side_effects=["approval_gate: agent not found"],
                )
            if not confirmation_required(
                tool_flag=action_requires,
                agent_require_all=bool(getattr(agent_row, "require_confirmation_for_all", False)),
            ):
                return HookResult()
            spec = self._spec_for(context, agent_row)

        try:
            row = await self._service.request(spec)
        except AssemblyRefusal as refusal:
            return HookResult(
                allow=False,
                error=refusal.detail,
                side_effects=[f"approval_gate: {refusal.error_code}"],
            )

        try:
            outcome = await self._service.wait(row.id, poll_seconds=self._poll_interval_seconds)
        except asyncio.CancelledError:
            # The call was cancelled while it waited (its turn stopped, or a
            # sibling failed under the ``cancel`` policy): close the request,
            # so a later click finds it expired rather than approving a call
            # that will never run. Shielded: the cancel must not cut it short.
            try:
                await asyncio.shield(self._service._mark_expired(str(row.id)))
            except Exception:
                # The cancel is what the caller must see, not this.
                logger.exception("Could not close confirmation %s on cancel", row.id)
            raise
        return self._result_for(str(row.id), outcome, mode=str(row.mode))

    def _spec_without_agent(self, context: HookContext) -> ConfirmationSpec:
        """A flagged action in a chat with no agent: the person chatting confirms."""
        metadata = context.metadata or {}
        tool_call_id = metadata.get("tool_call_id")
        return ConfirmationSpec(
            kind="confirmation",
            initiator=provisional_principal(context.user_id or ""),
            binding=None,
            org_id=None,
            title="FIM One — Approval Required",
            description="\n".join(self._summary_lines()),
            payload={
                "tool_name": context.tool_name,
                "tool_args": context.tool_args or {},
            },
            eligible_scope="initiator",
            eligible_user_id=context.user_id,
            delivery="inline_only",
            channel_id=None,
            timeout_seconds=self._timeout_seconds,
            conversation_id=context.conversation_id or self._conversation_id,
            tool_call_id=str(tool_call_id) if tool_call_id else None,
        )

    def _summary_lines(self) -> list[str]:
        lines = [
            "**FIM One is requesting approval to run a sensitive tool.**",
            "",
            "Approve only if you expect this action right now.",
        ]
        if self._callback_base_url:
            lines.append(f"\nPortal: {self._callback_base_url}")
        return lines

    def _spec_for(self, context: HookContext, agent_row: Any) -> ConfirmationSpec:
        metadata = context.metadata or {}
        agent_org: str | None = getattr(agent_row, "org_id", None)
        raw_org = metadata.get("org_id")
        org_id = raw_org if isinstance(raw_org, str) and raw_org else agent_org

        scope = str(
            getattr(agent_row, "confirmation_approver_scope", "initiator") or "initiator"
        ).lower()
        owner_id: str | None = getattr(agent_row, "user_id", None)
        eligible_user_id: str | None = None
        if scope == "initiator":
            eligible_user_id = context.user_id
        elif scope == "agent_owner":
            eligible_user_id = owner_id

        mode = str(getattr(agent_row, "confirmation_mode", "auto") or "auto").strip().lower()
        delivery: Delivery = (
            cast(Delivery, mode) if mode in ("inline_only", "channel_only") else "auto"
        )

        tool_call_id = metadata.get("tool_call_id")
        return ConfirmationSpec(
            kind="confirmation",
            initiator=provisional_principal(context.user_id or ""),
            binding=Binding(
                kind="agent",
                id=str(context.agent_id),
                owner_id=owner_id or "",
                org_id=agent_org,
            ),
            org_id=org_id,
            title="FIM One — Approval Required",
            description="\n".join(self._summary_lines()),
            payload={
                "tool_name": context.tool_name,
                "tool_args": context.tool_args or {},
            },
            # A value outside the known scopes is recorded as it stands, and
            # nobody is eligible under it.
            eligible_scope=cast(EligibleScope, scope),
            eligible_user_id=eligible_user_id,
            delivery=delivery,
            channel_id=getattr(agent_row, "approval_channel_id", None),
            timeout_seconds=self._timeout_seconds,
            conversation_id=context.conversation_id or self._conversation_id,
            agent_id=context.agent_id,
            tool_call_id=str(tool_call_id) if tool_call_id else None,
        )

    def _result_for(self, confirmation_id: str, outcome: WaitOutcome, *, mode: str) -> HookResult:
        if outcome == "approve":
            return HookResult(
                allow=True,
                side_effects=[f"approval_gate: approved ({mode}, id={confirmation_id})"],
            )
        if outcome == "reject":
            return HookResult(
                allow=False,
                error="Tool call was rejected by an operator.",
                side_effects=[f"approval_gate: rejected ({mode}, id={confirmation_id})"],
            )
        return HookResult(
            allow=False,
            error=(f"Tool call timed out waiting for confirmation after {self._timeout_seconds}s."),
            side_effects=[f"approval_gate: expired ({mode}, id={confirmation_id})"],
        )

    async def _load_agent(self, session: Any, agent_id: str) -> Any:
        from sqlalchemy import select

        from fim_one.db.models.agent import Agent

        result = await session.execute(select(Agent).where(Agent.id == agent_id).limit(1))
        return result.scalar_one_or_none()


def create_approval_gate_hook(
    *,
    session_factory: SessionFactory,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
    requires_confirmation_fn: RequiresConfirmationFn | None = None,
    callback_base_url: str | None = None,
    conversation_id: str | None = None,
) -> ApprovalGateHook:
    """A configured :class:`ApprovalGateHook`."""
    return ApprovalGateHook(
        session_factory=session_factory,
        timeout_seconds=timeout_seconds,
        poll_interval_seconds=poll_interval_seconds,
        requires_confirmation_fn=requires_confirmation_fn,
        callback_base_url=callback_base_url,
        conversation_id=conversation_id,
    )
