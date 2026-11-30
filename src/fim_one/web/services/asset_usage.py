"""How much a shared asset is reused: subscribers, references, calls.

Nothing is stored for this. The numbers are read from what the platform
already records:

- subscribers: ``resource_subscriptions``;
- references: the agents and skills that name the asset, and the
  workflows with a step that does;
- calls of an agent: the conversations and runs the usage ledger metered
  through it; of a workflow: its runs; of a connector or an MCP server: the
  call log. A skill leaves no record when it is read, so it has no call
  count (``None``, not zero).

Three readers, and what each is given is decided here:

- ``platform``: a platform administrator, every asset and every number.
- ``org``: an administrator of one organization. The assets published to
  that organization, and only the numbers that carry its id: subscriptions
  made in it, calls made through its agents and workflows, references from
  its agents and skills. A workflow run carries no organization, so a
  workflow's runs are counted when one of the organization's members
  started them.
- ``owner``: any user, their own assets, every number. The numbers are
  split by organization only for the organizations the owner is a member
  of; every other organization is merged into one share
  (:class:`OtherOrgs`) that says how many there are and what they add up
  to, not which they are.

Only counts, names and times leave this module; no request, response or
error text of a call does.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import String, cast, distinct, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core.assembly.visibility import subscribable_clause
from fim_one.db.models.agent import Agent
from fim_one.db.models.connector import Connector
from fim_one.db.models.connector_call_log import ConnectorCallLog
from fim_one.db.models.mcp_server import MCPServer
from fim_one.db.models.organization import Organization, OrgMembership
from fim_one.db.models.resource_subscription import ResourceSubscription
from fim_one.db.models.skill import Skill
from fim_one.db.models.usage_ledger import UsageLedger
from fim_one.db.models.user import User
from fim_one.db.models.workflow import Workflow, WorkflowRun, history_run_clause

__all__ = [
    "RESOURCE_TYPES",
    "AssetUsage",
    "AssetUsagePage",
    "OrgUsage",
    "OtherOrgs",
    "UsageScope",
    "list_asset_usage",
]

ScopeKind = Literal["platform", "org", "owner"]

RESOURCE_TYPES: tuple[str, ...] = ("agent", "skill", "workflow", "mcp_server", "connector")

_MODELS: dict[str, Any] = {
    "agent": Agent,
    "skill": Skill,
    "workflow": Workflow,
    "mcp_server": MCPServer,
    "connector": Connector,
}

# The column of an agent that lists the assets of each type it uses.
_AGENT_REF_COLUMNS: dict[str, str] = {
    "connector": "connector_ids",
    "mcp_server": "mcp_server_ids",
    "skill": "skill_ids",
}
# The field of a workflow step that names an asset of each type.
_STEP_REF_FIELDS: dict[str, str] = {
    "connector": "connector_id",
    "mcp_server": "server_id",
    "agent": "agent_id",
}


@dataclass(frozen=True)
class UsageScope:
    """Who is reading: see the module docstring."""

    kind: ScopeKind
    org_id: str | None = None
    user_id: str | None = None


@dataclass
class OrgUsage:
    """One organization's share of an asset's numbers."""

    org_id: str
    org_name: str | None = None
    subscribers: int = 0
    calls: int = 0


@dataclass
class OtherOrgs:
    """The organizations an owner is not a member of, as one share."""

    count: int = 0
    subscribers: int = 0
    calls: int = 0


@dataclass
class AssetUsage:
    resource_type: str
    id: str
    name: str
    owner_id: str | None
    owner_name: str | None
    visibility: str | None
    org_id: str | None
    org_name: str | None
    publish_status: str | None
    subscribers: int = 0
    references: int = 0
    # ``None``: this type of asset leaves no call record.
    calls: int | None = None
    users: int | None = None
    last_used_at: datetime | None = None
    orgs: list[OrgUsage] = field(default_factory=list)
    # Owner scope only: see :class:`OtherOrgs`.
    other_orgs: OtherOrgs | None = None


@dataclass
class AssetUsagePage:
    items: list[AssetUsage]
    total: int


def _member_ids(scope: UsageScope) -> Any:
    """Subquery: the users who are members of the scope's organization."""
    return select(OrgMembership.user_id).where(OrgMembership.org_id == scope.org_id)


def _calls_by_org_query(
    resource_type: str, since: datetime, scope: UsageScope, only: Any | None = None
) -> Any | None:
    """``(resource_id, org_id, calls, users, last_used_at)`` per asset and organization.

    ``org_id`` is empty for what ran with no organization. ``None`` for a
    type that leaves no call record. *only* (a subquery of asset ids)
    limits the records read to those assets: an owner's handful, not every
    record of the period.
    """
    if resource_type == "agent":
        query: Any = (
            select(
                UsageLedger.agent_id.label("resource_id"),
                UsageLedger.org_id.label("org_id"),
                func.count(distinct(UsageLedger.source_id)).label("calls"),
                func.count(distinct(UsageLedger.user_id)).label("users"),
                func.max(UsageLedger.created_at).label("last_used_at"),
            )
            .where(
                UsageLedger.agent_id.is_not(None),
                UsageLedger.kind == "usage",
                UsageLedger.created_at >= since,
            )
            .group_by(UsageLedger.agent_id, UsageLedger.org_id)
        )
        if scope.kind == "org":
            query = query.where(UsageLedger.org_id == scope.org_id)
        if only is not None:
            query = query.where(UsageLedger.agent_id.in_(only))
        return query
    if resource_type == "workflow":
        # A run does not name an organization; its workflow does. For an
        # organization, the runs counted are those its members started: a
        # workflow run by its owner before it was published there, or by
        # subscribers of another organization, is not this one's number.
        query = (
            select(
                WorkflowRun.workflow_id.label("resource_id"),
                Workflow.org_id.label("org_id"),
                func.count(WorkflowRun.id).label("calls"),
                func.count(distinct(WorkflowRun.user_id)).label("users"),
                func.max(WorkflowRun.created_at).label("last_used_at"),
            )
            .join(Workflow, Workflow.id == WorkflowRun.workflow_id)
            .where(WorkflowRun.created_at >= since, history_run_clause())
            .group_by(WorkflowRun.workflow_id, Workflow.org_id)
        )
        if scope.kind == "org":
            query = query.where(WorkflowRun.user_id.in_(_member_ids(scope)))
        if only is not None:
            query = query.where(WorkflowRun.workflow_id.in_(only))
        return query
    if resource_type in ("connector", "mcp_server"):
        column = (
            ConnectorCallLog.connector_id
            if resource_type == "connector"
            else ConnectorCallLog.mcp_server_id
        )
        query = (
            select(
                column.label("resource_id"),
                ConnectorCallLog.org_id.label("org_id"),
                func.count(ConnectorCallLog.id).label("calls"),
                func.count(distinct(ConnectorCallLog.user_id)).label("users"),
                func.max(ConnectorCallLog.created_at).label("last_used_at"),
            )
            .where(column.is_not(None), ConnectorCallLog.created_at >= since)
            .group_by(column, ConnectorCallLog.org_id)
        )
        if scope.kind == "org":
            query = query.where(ConnectorCallLog.org_id == scope.org_id)
        if only is not None:
            query = query.where(column.in_(only))
        return query
    return None


def _users_query(
    resource_type: str, since: datetime, scope: UsageScope, only: Any | None = None
) -> Any | None:
    """``(resource_id, users)``: distinct callers of each asset over all organizations."""
    if resource_type == "agent":
        query: Any = (
            select(
                UsageLedger.agent_id.label("resource_id"),
                func.count(distinct(UsageLedger.user_id)).label("users"),
            )
            .where(
                UsageLedger.agent_id.is_not(None),
                UsageLedger.kind == "usage",
                UsageLedger.created_at >= since,
            )
            .group_by(UsageLedger.agent_id)
        )
        if scope.kind == "org":
            query = query.where(UsageLedger.org_id == scope.org_id)
        if only is not None:
            query = query.where(UsageLedger.agent_id.in_(only))
        return query
    if resource_type == "workflow":
        query = (
            select(
                WorkflowRun.workflow_id.label("resource_id"),
                func.count(distinct(WorkflowRun.user_id)).label("users"),
            )
            .where(WorkflowRun.created_at >= since, history_run_clause())
            .group_by(WorkflowRun.workflow_id)
        )
        if scope.kind == "org":
            query = query.where(WorkflowRun.user_id.in_(_member_ids(scope)))
        if only is not None:
            query = query.where(WorkflowRun.workflow_id.in_(only))
        return query
    if resource_type in ("connector", "mcp_server"):
        column = (
            ConnectorCallLog.connector_id
            if resource_type == "connector"
            else ConnectorCallLog.mcp_server_id
        )
        query = (
            select(
                column.label("resource_id"),
                func.count(distinct(ConnectorCallLog.user_id)).label("users"),
            )
            .where(column.is_not(None), ConnectorCallLog.created_at >= since)
            .group_by(column)
        )
        if scope.kind == "org":
            query = query.where(ConnectorCallLog.org_id == scope.org_id)
        if only is not None:
            query = query.where(column.in_(only))
        return query
    return None


def _subscriptions_query(resource_type: str, scope: UsageScope, only: Any | None = None) -> Any:
    """``(resource_id, org_id, subscribers)`` per asset and organization.

    Only subscriptions that still grant access are counted: the holder
    could subscribe to the asset now (``subscribable_clause``, the rule the
    visibility clause applies). A row left behind after the asset was
    unpublished or moved, or after its holder left the organization, is not
    a subscriber. The organization is the one the asset is shared in now.
    """
    model = _MODELS[resource_type]
    query = (
        select(
            ResourceSubscription.resource_id.label("resource_id"),
            model.org_id.label("org_id"),
            func.count(ResourceSubscription.id).label("subscribers"),
        )
        .join(model, model.id == ResourceSubscription.resource_id)
        .where(
            ResourceSubscription.resource_type == resource_type,
            subscribable_clause(model, ResourceSubscription.user_id),
        )
        .group_by(ResourceSubscription.resource_id, model.org_id)
    )
    if scope.kind == "org":
        query = query.where(model.org_id == scope.org_id)
    if only is not None:
        query = query.where(ResourceSubscription.resource_id.in_(only))
    return query


def _id_list(value: Any) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _mentions(column: Any, ids: set[str]) -> Any:
    """Rows whose JSON *column* has one of *ids* in its text: a filter the database applies.

    Coarse on purpose (``c1`` is in ``c10``); the caller reads the rows it
    returns and counts exactly. It keeps the rows read to those that can
    name a listed asset instead of every agent, skill or workflow there is.
    """
    text = cast(column, String)
    return or_(*(text.contains(i, autoescape=True) for i in sorted(ids)))


def _step_names(blueprint: Any, field_name: str) -> set[str]:
    """The ids the steps of *blueprint* hold in *field_name*."""
    nodes = blueprint.get("nodes") if isinstance(blueprint, dict) else None
    named: set[str] = set()
    for node in nodes if isinstance(nodes, list) else []:
        data = node.get("data") if isinstance(node, dict) else None
        value = data.get(field_name) if isinstance(data, dict) else None
        if isinstance(value, str) and value:
            named.add(value)
    return named


async def _references(
    db: AsyncSession, resource_type: str, ids: set[str], scope: UsageScope
) -> dict[str, int]:
    """How many agents, skills and workflows name each asset of *ids*.

    An agent names connectors, MCP servers and skills in its lists; a skill
    names any asset in its references; a workflow names a connector, an
    MCP server or an agent in a step, and counts once however many of its
    steps do. For an organization, only what is published to it counts.
    """
    counts: dict[str, int] = dict.fromkeys(ids, 0)
    if not ids:
        return counts

    agent_column = _AGENT_REF_COLUMNS.get(resource_type)
    if agent_column is not None:
        column = getattr(Agent, agent_column)
        agents = select(column).where(column.is_not(None), _mentions(column, ids))
        if scope.kind == "org":
            agents = agents.where(Agent.org_id == scope.org_id)
        for (value,) in (await db.execute(agents)).all():
            for ref in set(_id_list(value)) & ids:
                counts[ref] += 1

    skills = select(Skill.id, Skill.resource_refs).where(
        Skill.resource_refs.is_not(None), _mentions(Skill.resource_refs, ids)
    )
    if scope.kind == "org":
        skills = skills.where(Skill.org_id == scope.org_id)
    for skill_id, refs in (await db.execute(skills)).all():
        named = {
            str(entry.get("id"))
            for entry in (refs if isinstance(refs, list) else [])
            if isinstance(entry, dict) and entry.get("type") == resource_type
        }
        for named_id in named & ids:
            if named_id != skill_id:
                counts[named_id] += 1

    step_field = _STEP_REF_FIELDS.get(resource_type)
    if step_field is not None:
        workflows = select(Workflow.blueprint).where(
            Workflow.blueprint.is_not(None), _mentions(Workflow.blueprint, ids)
        )
        if scope.kind == "org":
            workflows = workflows.where(Workflow.org_id == scope.org_id)
        for (blueprint,) in (await db.execute(workflows)).all():
            for named_id in _step_names(blueprint, step_field) & ids:
                counts[named_id] += 1
    return counts


async def list_asset_usage(
    db: AsyncSession,
    *,
    scope: UsageScope,
    resource_type: str,
    since: datetime,
    resource_id: str | None = None,
    search: str | None = None,
    offset: int = 0,
    limit: int = 20,
) -> AssetUsagePage:
    """The assets of *resource_type* that *scope* may read, most called first."""
    if resource_type not in _MODELS:
        raise ValueError(f"unknown resource type: {resource_type}")
    if scope.kind == "org" and not scope.org_id:
        raise ValueError("an org scope names its organization")
    if scope.kind == "owner" and not scope.user_id:
        raise ValueError("an owner scope names its user")
    model = _MODELS[resource_type]

    conditions: list[Any] = []
    if scope.kind == "org":
        conditions.append(model.org_id == scope.org_id)
    elif scope.kind == "owner":
        conditions.append(model.user_id == scope.user_id)
    if resource_id:
        conditions.append(model.id == resource_id)
    if search:
        escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        conditions.append(model.name.ilike(f"%{escaped}%", escape="\\"))

    total = (
        await db.execute(select(func.count()).select_from(model).where(*conditions))
    ).scalar_one()

    # An owner reads a handful of assets, and a single asset is asked for
    # by id: the records are read for those, not for the whole period.
    only: Any | None = None
    if scope.kind == "owner" or resource_id:
        only = select(model.id).where(*conditions)

    subs_by_org = _subscriptions_query(resource_type, scope, only).subquery()
    subs = (
        select(
            subs_by_org.c.resource_id,
            func.sum(subs_by_org.c.subscribers).label("subscribers"),
        )
        .group_by(subs_by_org.c.resource_id)
        .subquery()
    )
    subscribers = func.coalesce(subs.c.subscribers, 0)

    calls_query = _calls_by_org_query(resource_type, since, scope, only)
    stmt = select(
        model.id,
        model.name,
        model.user_id,
        model.visibility,
        model.org_id,
        model.publish_status,
        subscribers.label("subscribers"),
    ).outerjoin(subs, subs.c.resource_id == model.id)
    order: list[Any] = []
    if calls_query is not None:
        calls_by_org = calls_query.subquery()
        calls = (
            select(
                calls_by_org.c.resource_id,
                func.sum(calls_by_org.c.calls).label("calls"),
                func.max(calls_by_org.c.last_used_at).label("last_used_at"),
            )
            .group_by(calls_by_org.c.resource_id)
            .subquery()
        )
        stmt = stmt.add_columns(
            func.coalesce(calls.c.calls, 0).label("calls"),
            calls.c.last_used_at.label("last_used_at"),
        ).outerjoin(calls, calls.c.resource_id == model.id)
        order.append(func.coalesce(calls.c.calls, 0).desc())
    order += [subscribers.desc(), model.id]
    rows = (
        await db.execute(stmt.where(*conditions).order_by(*order).offset(offset).limit(limit))
    ).all()

    ids = {row.id for row in rows}
    items: dict[str, AssetUsage] = {}
    for row in rows:
        items[row.id] = AssetUsage(
            resource_type=resource_type,
            id=row.id,
            name=row.name,
            owner_id=row.user_id,
            owner_name=None,
            visibility=row.visibility,
            org_id=row.org_id,
            org_name=None,
            publish_status=row.publish_status,
            subscribers=int(row.subscribers or 0),
            calls=int(row.calls or 0) if calls_query is not None else None,
            users=0 if calls_query is not None else None,
            last_used_at=row.last_used_at if calls_query is not None else None,
        )
    if not ids:
        return AssetUsagePage(items=[], total=total)

    # Per-organization shares of the listed assets.
    shares: dict[tuple[str, str], OrgUsage] = {}

    def share(asset_id: str, org_id: str) -> OrgUsage:
        key = (asset_id, org_id)
        if key not in shares:
            shares[key] = OrgUsage(org_id=org_id)
            items[asset_id].orgs.append(shares[key])
        return shares[key]

    by_org = _subscriptions_query(resource_type, scope).where(
        ResourceSubscription.resource_id.in_(ids)
    )
    for asset_id, org_id, count in (await db.execute(by_org)).all():
        share(asset_id, org_id).subscribers = int(count)

    if calls_query is not None:
        sub = calls_query.subquery()
        for asset_id, org_id, count in (
            await db.execute(
                select(sub.c.resource_id, sub.c.org_id, sub.c.calls).where(
                    sub.c.resource_id.in_(ids), sub.c.org_id.is_not(None)
                )
            )
        ).all():
            share(asset_id, org_id).calls = int(count)
        users_query = _users_query(resource_type, since, scope, only)
        if users_query is not None:
            users = users_query.subquery()
            for asset_id, count in (
                await db.execute(
                    select(users.c.resource_id, users.c.users).where(
                        users.c.resource_id.in_(ids)
                    )
                )
            ).all():
                items[asset_id].users = int(count)

    for asset_id, count in (await _references(db, resource_type, ids, scope)).items():
        items[asset_id].references = count

    # An owner is told which organizations use an asset only for those the
    # owner is a member of. Anybody can create an organization, and one
    # with a single member names its caller; the rest are one share.
    if scope.kind == "owner":
        own_orgs = set(
            (
                await db.execute(
                    select(OrgMembership.org_id).where(OrgMembership.user_id == scope.user_id)
                )
            ).scalars()
        )
        for item in items.values():
            others = [o for o in item.orgs if o.org_id not in own_orgs]
            item.orgs = [o for o in item.orgs if o.org_id in own_orgs]
            item.other_orgs = OtherOrgs(
                count=len(others),
                subscribers=sum(o.subscribers for o in others),
                calls=sum(o.calls for o in others),
            )

    # Names. An owner is not told who else there is.
    org_ids = {i.org_id for i in items.values() if i.org_id} | {
        o.org_id for i in items.values() for o in i.orgs
    }
    org_names: dict[str, str] = {}
    if org_ids:
        org_names = {
            oid: name
            for oid, name in (
                await db.execute(
                    select(Organization.id, Organization.name).where(Organization.id.in_(org_ids))
                )
            ).all()
        }
    owner_names: dict[str, str] = {}
    owner_ids = {i.owner_id for i in items.values() if i.owner_id}
    if owner_ids and scope.kind != "owner":
        owner_names = {
            uid: username or email
            for uid, username, email in (
                await db.execute(
                    select(User.id, User.username, User.email).where(User.id.in_(owner_ids))
                )
            ).all()
        }
    for item in items.values():
        item.org_name = org_names.get(item.org_id or "")
        item.owner_name = owner_names.get(item.owner_id or "")
        for org in item.orgs:
            org.org_name = org_names.get(org.org_id)
        item.orgs.sort(key=lambda o: (-o.calls, -o.subscribers, o.org_id))

    return AssetUsagePage(items=list(items.values()), total=total)
