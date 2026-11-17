"""Department scopes: what of an organization a member's department reaches.

An organization may limit one of its shared resources, or one of the
platform's models, to some of its departments. A limit is a set of
``org_unit_grants`` rows; no row means the whole organization, which is
what everything had before departments existed. A grant to a department
covers its whole subtree: a member placed in a department, or anywhere
below it, is in scope. A member placed in no department is in scope only
of what is not limited.

Both rules are SQL clauses correlated on the row being filtered, so the
list pages, the use-time rule and the Market apply the same condition
without loading anything first:

- :func:`resource_scope_clause`: a shared resource is in scope of a user
  who is in one of its departments, or when it has none. Added to the
  subscription branch of the visibility clause; an owner always sees their
  own resources.
- :func:`model_scope_clause`: an administrator's model is usable by a user
  unless an organization the user belongs to, whose model limits a platform
  administrator has switched on (``organizations.model_limits_enabled``),
  limits it to departments the user is not in. Organizations only narrow
  what the platform allows: nothing here makes a model usable that was not.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, exists, literal, not_, or_, select
from sqlalchemy.orm import aliased

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

__all__ = [
    "MODEL_CONFIG",
    "SCOPED_RESOURCE_TYPES",
    "model_config_refused",
    "platform_models_selected",
    "model_scope_clause",
    "resource_scope_clause",
    "resource_type_of",
]

#: ``org_unit_grants.subject_type`` of a model configuration.
MODEL_CONFIG = "model_config"

#: Resource kinds that may be limited to departments (knowledge bases are not
#: shareable and so are not among them).
SCOPED_RESOURCE_TYPES: frozenset[str] = frozenset(
    {"agent", "connector", "mcp_server", "skill", "workflow"}
)

_TABLE_TO_TYPE = {
    "agents": "agent",
    "connectors": "connector",
    "mcp_servers": "mcp_server",
    "skills": "skill",
    "workflows": "workflow",
}


def resource_type_of(model: Any) -> str | None:
    """The scoped resource type of an ORM model, or ``None``."""
    return _TABLE_TO_TYPE.get(getattr(model, "__tablename__", "") or "")


def resource_scope_clause(model: Any, resource_type: str, user_id: str) -> Any:
    """WHERE clause: rows of *model* whose department scope includes *user_id*."""
    from fim_one.db.models.organization import OrgMembership, OrgUnit, OrgUnitGrant

    grant = aliased(OrgUnitGrant)
    unlimited = not_(
        exists().where(
            grant.subject_type == resource_type,
            grant.subject_id == model.id,
            grant.org_id == model.org_id,
        )
    )
    g = aliased(OrgUnitGrant)
    granted = aliased(OrgUnit)
    member = aliased(OrgMembership)
    placed = aliased(OrgUnit)
    reached = exists(
        select(g.id)
        .join(granted, granted.id == g.unit_id)
        .join(member, and_(member.org_id == g.org_id, member.user_id == user_id))
        .join(placed, placed.id == member.unit_id)
        .where(
            g.subject_type == resource_type,
            g.subject_id == model.id,
            g.org_id == model.org_id,
            placed.path.like(granted.path.concat("%")),
        )
    )
    return or_(unlimited, reached)


def model_scope_clause(config_id: Any, user_id: str) -> Any:
    """WHERE clause: the model configuration *config_id* is not refused to *user_id*.

    *config_id* is a column or a value. Refused when some organization the
    user belongs to has limited the model to departments and the user's
    department in that organization is in none of them.
    """
    from fim_one.db.models.organization import OrgMembership, OrgUnit, OrgUnitGrant

    from fim_one.db.models.organization import Organization

    member = aliased(OrgMembership)
    limit = aliased(OrgUnitGrant)
    org = aliased(Organization)
    g = aliased(OrgUnitGrant)
    granted = aliased(OrgUnit)
    placed = aliased(OrgUnit)
    limited_here = exists().where(
        limit.org_id == member.org_id,
        limit.subject_type == MODEL_CONFIG,
        limit.subject_id == config_id,
    )
    reached_here = exists(
        select(g.id)
        .join(granted, granted.id == g.unit_id)
        .where(
            placed.id == member.unit_id,
            g.org_id == member.org_id,
            g.subject_type == MODEL_CONFIG,
            g.subject_id == config_id,
            placed.path.like(granted.path.concat("%")),
        )
    )
    # Only an organization a platform administrator allowed to limit models:
    # anyone can create an organization and add anyone to it.
    enabled_here = exists().where(org.id == member.org_id, org.model_limits_enabled == True)  # noqa: E712
    refused_somewhere = exists(
        select(member.id).where(
            member.user_id == user_id, enabled_here, limited_here, not_(reached_here)
        )
    )
    return not_(refused_somewhere)


async def model_config_refused(
    db: AsyncSession, config_id: str, user_ids: Iterable[str | None]
) -> bool:
    """Whether any of *user_ids* is refused the model configuration *config_id*."""
    from fim_one.db.models.organization import OrgUnitGrant

    wanted = [uid for uid in dict.fromkeys(user_ids) if uid]
    if not wanted:
        return False
    # Most models are limited nowhere; one indexed probe answers that.
    any_limit = (
        await db.execute(
            select(OrgUnitGrant.id)
            .where(
                OrgUnitGrant.subject_type == MODEL_CONFIG,
                OrgUnitGrant.subject_id == config_id,
            )
            .limit(1)
        )
    ).first()
    if any_limit is None:
        return False
    for uid in wanted:
        allowed = (
            await db.execute(select(literal(1)).where(model_scope_clause(config_id, uid)))
        ).first()
        if allowed is None:
            return True
    return False


_CONFIG_ID_KEYS = ("model_config_id", "fast_model_config_id")


def _model_keys(name: str) -> set[str]:
    """How a model name is compared: trimmed, case folded, and without a
    known provider's ``provider/`` prefix as well as with it."""
    from fim_one.core.model.openai_compatible import KNOWN_DOMAINS, PATH_PROVIDER_HINTS

    key = name.strip().casefold()
    keys = {key} if key else set()
    prefix, sep, rest = key.partition("/")
    providers = {p.casefold() for p in (*KNOWN_DOMAINS.values(), *PATH_PROVIDER_HINTS.values())}
    if sep and rest and prefix in providers:
        keys.add(rest.strip())
    return keys


async def platform_models_selected(db: AsyncSession, model_config_json: Any) -> list[str]:
    """The administrator's model configurations an agent's settings would use.

    The ones selected by id, and, for inline settings that name a model but
    no endpoint of their own (they go to the platform's endpoint with the
    platform's key, whatever ``provider`` they name), every administrator
    configuration whose model name is the same: trimmed, case folded, with
    or without a known provider's ``provider/`` prefix on either side.
    """
    if not isinstance(model_config_json, dict):
        return []
    ids = [
        value
        for key in _CONFIG_ID_KEYS
        if isinstance(value := model_config_json.get(key), str) and value
    ]
    base_url = model_config_json.get("base_url")
    own_endpoint = isinstance(base_url, str) and bool(base_url.strip())
    wanted: set[str] = set()
    if not own_endpoint:
        for field in ("model_name", "model"):
            value = model_config_json.get(field)
            if isinstance(value, str):
                wanted |= _model_keys(value)
    if wanted:
        from fim_one.db.models.model_config import ModelConfig

        rows = (
            await db.execute(
                select(ModelConfig.id, ModelConfig.model_name).where(ModelConfig.user_id.is_(None))
            )
        ).all()
        ids.extend(cid for cid, name in rows if isinstance(name, str) and _model_keys(name) & wanted)
    return list(dict.fromkeys(ids))
