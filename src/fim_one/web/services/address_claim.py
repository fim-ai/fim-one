"""What the first proof of an address switches off, and the notice about it.

When an emailed code is first accepted for an account whose address was
unproven (``web/api/auth.py``, ``_first_proof_of_address``), whatever the
account had set up to act or send data without its holder present is
switched off. On a deployment with email verification off every account
starts unproven, so the person proving the address is usually the one who
set the account up. Nothing here is lost: each item is switched off by a
flag and can be turned back on, and the account holder is shown a notice
(``users.security_notice``) that lists what was switched off and how.

What the account shared with an organization or the Market (agents,
knowledge bases, skills, workflows) is set back to personal; the notice
keeps where each was shared so that it can be shared there again from the
notice, under the publishing rules in force then. Skills are deactivated
(their content is otherwise added to every chat), and workflows that agents
could run inline are set back to draft until the holder sets them active.

Deleted, because kept they would send the new holder's data to a third
party:

* the account's own stored credentials and OAuth tokens for connectors and
  MCP servers that belong to another user or to an organization. Those are third-party
  tokens of whoever held the account before; kept, they would send the new
  holder's requests to that third party. The holder authorises again.
* the account's subscriptions to resources others published. In a chat
  without an agent every subscribed connector, MCP server, agent, workflow
  and skill is offered to the model, so the holder's messages could reach
  endpoints chosen by those publishers without the holder having chosen
  them. The notice keeps each subscription, and the holder can subscribe
  again from it while the resource is still shared with them.

Memberships of organizations and their roles are left as they are and
listed in the notice.
"""

from __future__ import annotations

import copy
from datetime import datetime
from typing import Any

from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core.assembly.visibility import ResourceKind, visible_clause_for
from fim_one.db.models import User

# How many names the notice lists per kind; the count is always exact.
_NAMES_SHOWN = 50

# The keys of ``security_notice["saved"]`` that can be restored.
RESTORABLE = ("system_instructions", "default_agent")

# Kinds whose sharing is set back to personal, and the ones that can be
# shared again from the notice (knowledge bases can no longer be shared).
SHARED_KINDS = ("agent", "knowledge_base", "skill", "workflow")
RESHAREABLE = ("agent", "skill", "workflow")


def saved_key(resource_type: str, resource_id: str) -> str:
    """The key of one shared item or subscription in ``saved``."""
    return f"{resource_type}:{resource_id}"


def _item(kind: str, rows: list[tuple[str, str | None]], **extra: Any) -> dict[str, Any]:
    return {
        "kind": kind,
        "count": len(rows),
        "items": [{"id": rid, "name": name or rid} for rid, name in rows[:_NAMES_SHOWN]],
        **extra,
    }


def _off(stmt: Any) -> Any:
    return stmt.execution_options(synchronize_session=False)


async def remove_subscriptions(
    db: AsyncSession, user: User, now: datetime
) -> tuple[dict[str, Any] | None, dict[str, dict[str, Any]]]:
    """Remove *user*'s subscriptions made before *now*.

    Returns the notice's item for them (``None`` when there were none) and
    the entries kept for subscribing again. A caller that also takes the
    account out of an organization calls this first: leaving deletes the
    subscriptions held through it, and their names can be read only while
    the account is a member. Not committed here.
    """
    from fim_one.db.models import Agent, Workflow
    from fim_one.db.models.connector import Connector
    from fim_one.db.models.knowledge_base import KnowledgeBase
    from fim_one.db.models.mcp_server import MCPServer
    from fim_one.db.models.resource_subscription import ResourceSubscription
    from fim_one.db.models.skill import Skill

    subs = (
        await db.execute(
            select(
                ResourceSubscription.id,
                ResourceSubscription.resource_type,
                ResourceSubscription.resource_id,
                ResourceSubscription.org_id,
                ResourceSubscription.source,
            ).where(
                ResourceSubscription.user_id == user.id,
                ResourceSubscription.created_at <= now,
            )
        )
    ).all()
    subs_saved: dict[str, dict[str, Any]] = {}
    item: dict[str, Any] | None = None
    if subs:
        sub_models: dict[str, Any] = {
            "agent": Agent,
            "knowledge_base": KnowledgeBase,
            "skill": Skill,
            "workflow": Workflow,
            "connector": Connector,
            "mcp_server": MCPServer,
        }
        names: dict[tuple[str, str], str] = {}
        for rtype in {r.resource_type for r in subs}:
            sub_model = sub_models.get(rtype)
            if sub_model is None:
                continue
            ids = [r.resource_id for r in subs if r.resource_type == rtype]
            # A row that no longer grants anything (the resource moved to
            # an organization the account is not in) keeps its id in the
            # notice, not the resource's name.
            try:
                kind = ResourceKind(rtype)
            except ValueError:
                continue
            found = await db.execute(
                select(sub_model.id, sub_model.name).where(
                    sub_model.id.in_(ids), await visible_clause_for(db, kind, user.id)
                )
            )
            for rid, name in found.all():
                names[(rtype, rid)] = name
        org_names = await _org_names(db, {r.org_id for r in subs if r.org_id})
        shown: list[dict[str, Any]] = []
        for r in subs:
            entry = {
                "type": r.resource_type,
                "id": r.resource_id,
                "name": names.get((r.resource_type, r.resource_id)) or r.resource_id,
                "org_id": r.org_id,
                "org_name": org_names.get(r.org_id),
                "source": r.source,
            }
            if (r.resource_type, r.resource_id) in names:
                # Offered back only when the row granted something: for one
                # that did not, subscribing again would be refused, and the
                # notice has only an id to offer it under.
                subs_saved[saved_key(r.resource_type, r.resource_id)] = entry
            if len(shown) < _NAMES_SHOWN:
                shown.append(entry)
        await db.execute(
            _off(
                delete(ResourceSubscription).where(
                    ResourceSubscription.id.in_([r.id for r in subs])
                )
            )
        )
        item = {"kind": "subscriptions", "count": len(subs), "items": shown}
    return item, subs_saved


async def switch_off_earlier_setup(
    db: AsyncSession,
    user: User,
    now: datetime,
    *,
    sign_in: dict[str, Any],
    subscriptions: tuple[dict[str, Any] | None, dict[str, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Switch off what *user* set up before *now*; store and return the notice.

    *sign_in* says which ways in were closed by the caller (password, second
    factor, provider bindings, API keys); it goes into the notice as given.
    *subscriptions* is what :func:`remove_subscriptions` returned, when the
    caller had to run it first; otherwise it is run here.
    Not committed here.
    """
    from fim_one.core.assembly.confirmation import close_requests_of_runs
    from fim_one.core.assembly.model_endpoint import (
        has_custom_model_endpoint,
        user_endpoint_config_ids,
    )
    from fim_one.db.models import Agent, Workflow, WorkflowRun
    from fim_one.db.models.channel import Channel, ConfirmationRequest
    from fim_one.db.models.connector import Connector
    from fim_one.db.models.connector_credential import ConnectorCredential
    from fim_one.db.models.mcp_server import MCPServer
    from fim_one.db.models.mcp_server_credential import MCPServerCredential
    from fim_one.db.models.model_config import ModelConfig
    from fim_one.db.models.oauth_token import OAuthToken
    from fim_one.db.models.organization import Organization, OrgMembership

    items: list[dict[str, Any]] = []

    # Workflows: schedules off; webhook and trigger key suspended, kept.
    workflows = (
        await db.execute(
            select(
                Workflow.id,
                Workflow.name,
                Workflow.schedule_enabled,
                Workflow.webhook_url,
                Workflow.api_key_hash,
            ).where(Workflow.user_id == user.id, Workflow.created_at <= now)
        )
    ).all()
    scheduled = [(w.id, w.name) for w in workflows if w.schedule_enabled]
    reachable = [(w.id, w.name) for w in workflows if w.webhook_url or w.api_key_hash]
    if scheduled:
        await db.execute(
            _off(
                update(Workflow)
                .where(Workflow.id.in_([wid for wid, _ in scheduled]))
                .values(schedule_enabled=False)
            )
        )
        items.append(_item("workflow_schedules", scheduled))
    if reachable:
        await db.execute(
            _off(
                update(Workflow)
                .where(Workflow.id.in_([wid for wid, _ in reachable]))
                .values(access_suspended_at=now)
            )
        )
        items.append(_item("workflow_access", reachable))

    # Agents: custom model endpoint deactivated; completion notices off.
    agents = list(
        (
            await db.scalars(
                select(Agent).where(
                    Agent.user_id == user.id,
                    Agent.model_config_json.is_not(None),
                    Agent.created_at <= now,
                )
            )
        ).all()
    )
    user_endpoints = await user_endpoint_config_ids(db, [a.model_config_json for a in agents])
    custom: list[tuple[str, str | None]] = []
    notifying: list[tuple[str, str | None]] = []
    for agent in agents:
        cfg = agent.model_config_json
        if agent.is_active and has_custom_model_endpoint(cfg, user_endpoints):
            agent.is_active = False
            custom.append((agent.id, agent.name))
        on_complete = (
            (cfg.get("notifications") or {}).get("on_complete")
            if isinstance(cfg, dict) and isinstance(cfg.get("notifications"), dict)
            else None
        )
        if isinstance(on_complete, dict) and on_complete.get("enabled"):
            # A new value, so the JSON column is seen as changed; the
            # channel stays named and only the switch is turned off.
            changed = copy.deepcopy(cfg)
            changed["notifications"]["on_complete"]["enabled"] = False
            agent.model_config_json = changed
            notifying.append((agent.id, agent.name))
    if custom:
        items.append(_item("agents_custom_endpoint", custom))
    if notifying:
        items.append(_item("agent_notifications", notifying))

    model_configs = (
        await db.execute(
            select(ModelConfig.id, ModelConfig.name).where(
                ModelConfig.user_id == user.id,
                ModelConfig.is_active.is_(True),
                ModelConfig.base_url.is_not(None),
                ModelConfig.base_url != "",
                ModelConfig.created_at <= now,
            )
        )
    ).all()
    if model_configs:
        await db.execute(
            _off(
                update(ModelConfig)
                .where(ModelConfig.id.in_([r.id for r in model_configs]))
                .values(is_active=False)
            )
        )
        items.append(_item("model_configs", [(r.id, r.name) for r in model_configs]))

    for kind, model, owner in (
        ("connectors", Connector, Connector.user_id),
        ("mcp_servers", MCPServer, MCPServer.user_id),
        ("channels", Channel, Channel.created_by),
    ):
        rows = (
            await db.execute(
                select(model.id, model.name).where(
                    owner == user.id, model.is_active.is_(True), model.created_at <= now
                )
            )
        ).all()
        if rows:
            await db.execute(
                _off(update(model).where(model.id.in_([r.id for r in rows])).values(is_active=False))
            )
            items.append(_item(kind, [(r.id, r.name) for r in rows]))

    # Own skills: their content is added to every chat; deactivated.
    from fim_one.db.models.skill import Skill

    skills = (
        await db.execute(
            select(Skill.id, Skill.name).where(
                Skill.user_id == user.id, Skill.is_active.is_(True), Skill.created_at <= now
            )
        )
    ).all()
    if skills:
        await db.execute(
            _off(
                update(Skill)
                .where(Skill.id.in_([r.id for r in skills]))
                .values(is_active=False)
            )
        )
        items.append(_item("skills", [(r.id, r.name) for r in skills]))

    # Own workflows agents could run inline (``status == "active"``): back to
    # draft, which agents do not run; the holder sets them active again.
    inline = (
        await db.execute(
            select(Workflow.id, Workflow.name).where(
                Workflow.user_id == user.id,
                Workflow.status == "active",
                Workflow.created_at <= now,
            )
        )
    ).all()
    if inline:
        await db.execute(
            _off(
                update(Workflow)
                .where(Workflow.id.in_([r.id for r in inline]))
                .values(status="draft")
            )
        )
        items.append(_item("workflows_inline", [(r.id, r.name) for r in inline]))

    # Shared with an organization or the Market: back to personal, as an
    # unpublish does; where each was shared is kept for sharing it again.
    from fim_one.db.models.knowledge_base import KnowledgeBase

    shared_models: dict[str, Any] = {
        "agent": Agent, "knowledge_base": KnowledgeBase, "skill": Skill, "workflow": Workflow,
    }
    shared_rows: list[tuple[str, Any]] = []
    for rtype in SHARED_KINDS:
        model = shared_models[rtype]
        rows = (
            await db.execute(
                select(
                    model.id, model.name, model.visibility, model.org_id, model.publish_status
                ).where(
                    model.user_id == user.id,
                    model.visibility != "personal",
                    model.created_at <= now,
                )
            )
        ).all()
        if not rows:
            continue
        values: dict[str, Any] = {"visibility": "personal", "org_id": None, "publish_status": None}
        if hasattr(model, "published_at"):
            values["published_at"] = None
        if rtype in ("agent", "skill"):
            values["status"] = "draft"
        await db.execute(
            _off(update(model).where(model.id.in_([r.id for r in rows])).values(**values))
        )
        shared_rows.extend((rtype, r) for r in rows)
    # The review trail records each, as it does for an unpublish.
    if shared_rows:
        from fim_one.web.api.reviews import log_review_event

        for rtype, r in shared_rows:
            if r.org_id:
                await log_review_event(
                    db,
                    org_id=r.org_id,
                    resource_type=rtype,
                    resource_id=r.id,
                    resource_name=r.name or r.id,
                    action="unpublished",
                    actor=user,
                    note="Set back to personal when the account's email address was verified",
                )
    shared_saved: dict[str, dict[str, Any]] = {}
    if shared_rows:
        org_names = await _org_names(db, {r.org_id for _, r in shared_rows if r.org_id})
        shown: list[dict[str, Any]] = []
        for rtype, r in shared_rows:
            entry = {
                "type": rtype,
                "id": r.id,
                "name": r.name or r.id,
                "visibility": r.visibility,
                "org_id": r.org_id,
                "org_name": org_names.get(r.org_id) if r.org_id else None,
                "publish_status": r.publish_status,
            }
            if rtype in RESHAREABLE and r.visibility == "org" and r.org_id:
                shared_saved[saved_key(rtype, r.id)] = entry
            if len(shown) < _NAMES_SHOWN:
                shown.append(entry)
        items.append({"kind": "shared", "count": len(shared_rows), "items": shown})

    # Subscriptions to what others published: removed, kept in the notice.
    if subscriptions is None:
        subscriptions = await remove_subscriptions(db, user, now)
    subs_item, subs_saved = subscriptions
    if subs_item is not None:
        items.append(subs_item)

    # The account's credentials stored on others' tools: deleted.
    removed: list[tuple[str, str | None]] = []
    for cred, tool, link in (
        (ConnectorCredential, Connector, ConnectorCredential.connector_id),
        (MCPServerCredential, MCPServer, MCPServerCredential.server_id),
    ):
        foreign_tools = select(tool.id).where(
            or_(tool.user_id.is_(None), tool.user_id != user.id, tool.org_id.is_not(None))
        )
        cred_rows = (
            await db.execute(
                select(cred.id, tool.id, tool.name)
                .join(tool, tool.id == link)
                .where(cred.user_id == user.id, cred.created_at <= now, link.in_(foreign_tools))
            )
        ).all()
        if cred_rows:
            await db.execute(_off(delete(cred).where(cred.id.in_([r[0] for r in cred_rows]))))
            removed.extend((r[1], r[2]) for r in cred_rows)
    # Its OAuth tokens for others' tools are the same kind of credential. A
    # token whose tool is gone goes too: nothing is left to say whose it was.
    for rtype, tool in (("connector", Connector), ("mcp_server", MCPServer)):
        own_tools = select(tool.id).where(tool.user_id == user.id, tool.org_id.is_(None))
        token_rows = (
            await db.execute(
                select(OAuthToken.id, OAuthToken.resource_id, tool.name)
                .outerjoin(tool, tool.id == OAuthToken.resource_id)
                .where(
                    OAuthToken.user_id == user.id,
                    OAuthToken.resource_type == rtype,
                    OAuthToken.created_at <= now,
                    OAuthToken.resource_id.not_in(own_tools),
                )
            )
        ).all()
        if token_rows:
            await db.execute(
                _off(delete(OAuthToken).where(OAuthToken.id.in_([r[0] for r in token_rows])))
            )
            listed = {rid for rid, _ in removed}
            removed.extend((r[1], r[2]) for r in token_rows if r[1] not in listed)
    if removed:
        items.append(_item("credentials_removed", removed))

    # Runs and requests the account started and that are still open.
    open_runs = select(WorkflowRun.id).where(
        WorkflowRun.user_id == user.id,
        WorkflowRun.status.in_(("pending", "running", "waiting")),
        WorkflowRun.created_at <= now,
    )
    run_ids = list((await db.scalars(open_runs)).all())
    if run_ids:
        # A run executing in another process sees the mark at its next
        # heartbeat and stops, as with a cancel from the run page.
        await db.execute(
            _off(
                update(WorkflowRun)
                .where(WorkflowRun.id.in_(run_ids))
                .values(
                    status="cancelled",
                    error="Cancelled when the account's email address was verified",
                    completed_at=now,
                    suspend_state=None,
                    waiting_on=None,
                    queued_at=None,
                )
            )
        )
        await close_requests_of_runs(db, run_ids)
        items.append({"kind": "runs_cancelled", "count": len(run_ids), "items": []})
    requests = list(
        (
            await db.scalars(
                select(ConfirmationRequest.id).where(
                    ConfirmationRequest.user_id == user.id,
                    ConfirmationRequest.status == "pending",
                    ConfirmationRequest.created_at <= now,
                )
            )
        ).all()
    )
    if requests:
        await db.execute(
            _off(
                update(ConfirmationRequest)
                .where(ConfirmationRequest.id.in_(requests))
                .values(status="expired", responded_at=now)
            )
        )
        items.append({"kind": "requests_closed", "count": len(requests), "items": []})

    # Memberships are listed, not changed.
    memberships = (
        await db.execute(
            select(Organization.id, Organization.name, OrgMembership.role, Organization.owner_id)
            .join(OrgMembership, OrgMembership.org_id == Organization.id)
            .where(OrgMembership.user_id == user.id)
        )
    ).all()
    if memberships:
        items.append(
            {
                "kind": "memberships",
                "count": len(memberships),
                "items": [
                    {"id": oid, "name": name, "role": "owner" if owner_id == user.id else role}
                    for oid, name, role, owner_id in memberships[:_NAMES_SHOWN]
                ],
            }
        )

    # Kept in the notice, restorable from it.
    previous = user.security_notice if isinstance(user.security_notice, dict) else {}
    saved = dict(previous.get("saved") or {})
    if user.system_instructions:
        saved["system_instructions"] = user.system_instructions
        user.system_instructions = None
    if user.default_agent_id:
        saved["default_agent"] = user.default_agent_id
        user.default_agent_id = None
    if shared_saved:
        saved["shared"] = {**(saved.get("shared") or {}), **shared_saved}
    if subs_saved:
        saved["subscriptions"] = {**(saved.get("subscriptions") or {}), **subs_saved}

    notice = {
        "at": now.isoformat(),
        "sign_in": sign_in,
        "items": items,
        "saved": saved,
        "dismissed_at": None,
    }
    user.security_notice = notice
    return notice


async def _org_names(db: AsyncSession, org_ids: set[str]) -> dict[str, str]:
    from fim_one.db.models.organization import Organization

    if not org_ids:
        return {}
    rows = await db.execute(
        select(Organization.id, Organization.name).where(Organization.id.in_(list(org_ids)))
    )
    return {oid: name for oid, name in rows.all()}


def notice_for_display(user: User) -> dict[str, Any] | None:
    """The notice as ``/api/auth/me`` returns it; ``None`` once dismissed.

    The saved values are not repeated: only which of them can be restored
    (``restorable``), and the ``type:id`` keys of the shared items and the
    subscriptions that can still be put back. A subscription that granted
    nothing when it was removed is listed in ``items`` and not kept.
    """
    notice = user.security_notice
    if not isinstance(notice, dict) or notice.get("dismissed_at"):
        return None
    saved = notice.get("saved") or {}
    return {
        "at": notice.get("at"),
        "sign_in": notice.get("sign_in") or {},
        "items": notice.get("items") or [],
        "restorable": [key for key in RESTORABLE if saved.get(key)],
        "restorable_shared": sorted(saved.get("shared") or {}),
        "restorable_subscriptions": sorted(saved.get("subscriptions") or {}),
    }


async def turned_back_on(db: AsyncSession, user: User) -> list[str]:
    """``kind:id`` of the notice's items that are switched on again now.

    Read from the rows themselves, so an item turned on from its own page
    counts as well, and one switched off again afterwards does not. Only
    the kinds the notice offers a switch for; an item that no longer exists
    is not listed.
    """
    notice = user.security_notice
    if not isinstance(notice, dict) or notice.get("dismissed_at"):
        return []
    from fim_one.db.models import Agent, Workflow
    from fim_one.db.models.api_key import ApiKey
    from fim_one.db.models.channel import Channel
    from fim_one.db.models.connector import Connector
    from fim_one.db.models.mcp_server import MCPServer
    from fim_one.db.models.skill import Skill

    ids: dict[str, list[str]] = {}
    for item in notice.get("items") or []:
        if isinstance(item, dict) and isinstance(item.get("items"), list):
            ids[str(item.get("kind"))] = [
                str(i["id"]) for i in item["items"] if isinstance(i, dict) and i.get("id")
            ]
    sign_in = notice.get("sign_in")
    keys = sign_in.get("api_keys") if isinstance(sign_in, dict) else None
    if isinstance(keys, list):
        ids["api_keys"] = [str(k["id"]) for k in keys if isinstance(k, dict) and k.get("id")]

    checks: tuple[tuple[str, Any, Any, Any], ...] = (
        ("workflow_access", Workflow, Workflow.user_id, Workflow.access_suspended_at.is_(None)),
        ("workflows_inline", Workflow, Workflow.user_id, Workflow.status == "active"),
        ("agents_custom_endpoint", Agent, Agent.user_id, Agent.is_active.is_(True)),
        ("connectors", Connector, Connector.user_id, Connector.is_active.is_(True)),
        ("mcp_servers", MCPServer, MCPServer.user_id, MCPServer.is_active.is_(True)),
        ("channels", Channel, Channel.created_by, Channel.is_active.is_(True)),
        ("skills", Skill, Skill.user_id, Skill.is_active.is_(True)),
        ("api_keys", ApiKey, ApiKey.user_id, ApiKey.is_active.is_(True)),
    )
    on: list[str] = []
    for kind, model, owner, is_on in checks:
        wanted = ids.get(kind)
        if not wanted:
            continue
        rows = await db.scalars(
            select(model.id).where(model.id.in_(wanted), owner == user.id, is_on)
        )
        on.extend(f"{kind}:{rid}" for rid in rows.all())
    return sorted(on)


async def put_back(db: AsyncSession, user: User, item: str, entry: dict[str, Any]) -> str | None:
    """Share again, or subscribe again to, one *entry* the notice kept.

    *item* is ``shared`` or ``subscription``. The ordinary publish or
    subscribe step is taken, with every check it makes now (membership,
    review, the module being on, the resource still being shared). Returns
    ``None`` when done (committed), or the error code that refused it, with
    the session rolled back.
    """
    from fastapi import HTTPException

    from fim_one.core.assembly.errors import AssemblyRefusal
    from fim_one.web.api import market
    from fim_one.web.exceptions import AppError

    rtype = str(entry.get("type") or "")
    rid = str(entry.get("id") or "")
    org_id = str(entry.get("org_id") or "")
    try:
        if item == "subscription":
            await market.subscribe_resource(
                market.SubscribeRequest(resource_type=rtype, resource_id=rid, org_id=org_id),
                current_user=user,
                db=db,
            )
            return None
        if rtype not in RESHAREABLE or not org_id:
            return "resource_not_shareable"
        if not await market._module_enabled(rtype, db):
            return "resource_not_found"
        from fim_one.web.schemas.common import PublishRequest

        # No scope named: the department scope the item had there is kept
        # (setting it back to personal did not remove it).
        body = PublishRequest(scope="org", org_id=org_id, unit_ids=None)
        if rtype == "agent":
            from fim_one.web.api.agents import publish_agent

            await publish_agent(rid, body, current_user=user, db=db)
        elif rtype == "skill":
            from fim_one.web.api.skills import publish_skill

            await publish_skill(rid, body, current_user=user, db=db)
        else:
            from fim_one.web.api.workflows import publish_workflow

            await publish_workflow(rid, body, current_user=user, db=db)
        return None
    except (AppError, AssemblyRefusal) as refusal:
        await db.rollback()
        return str(refusal.error_code)
    except HTTPException as refusal:
        # Membership checks (``require_org_member``) answer with a plain
        # HTTP error; the reason is named from it.
        await db.rollback()
        return _http_refusal_reason(refusal)


def _http_refusal_reason(refusal: Any) -> str:
    """An error code for an ``HTTPException`` raised by a publish or subscribe step."""
    detail = refusal.detail if isinstance(refusal.detail, str) else ""
    if refusal.status_code == 403:
        return "not_org_member" if "member" in detail.lower() else "forbidden"
    if refusal.status_code == 404:
        return "resource_not_found"
    return "refused"

