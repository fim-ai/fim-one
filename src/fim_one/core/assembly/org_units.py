"""Scopes: what of an organization a member's department, groups and workspaces reach.

An organization may limit one of its shared resources, or one of the
platform's models, to some nodes of its tree. A limit is a set of
``org_unit_grants`` rows; no row means the whole organization, which is
what everything had before departments existed. A member is in scope when
one of the nodes reaches them:

- a department reaches every member placed in it or anywhere below it;
- a workspace or a user group reaches its listed members
  (``org_unit_members``) who are still members of the organization, and
  nobody through the department tree.

A node that is switched off (``is_active``, a node its directory no longer
has) reaches nobody, and still counts as a limit: switching a node off
never opens what was limited to it. A member reached by no node is in
scope only of what is not limited.

Both rules are SQL clauses correlated on the row being filtered, so the
list pages, the use-time rule and the Market apply the same condition
without loading anything first:

- :func:`resource_scope_clause`: a shared resource is in scope of a user
  one of its nodes reaches, or when it has none. Added to the
  subscription branch of the visibility clause; an owner always sees their
  own resources.
- :func:`model_scope_clause`: an administrator's model is usable by a user
  unless an organization the user belongs to, whose model limits a platform
  administrator has switched on (``organizations.model_limits_enabled``),
  limits it to nodes none of which reaches the user. Organizations only narrow
  what the platform allows: nothing here makes a model usable that was not.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, exists, literal, not_, or_, select
from sqlalchemy.orm import aliased

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

__all__ = [
    "LIMITED_MODEL",
    "MODEL_CONFIG",
    "SCOPED_RESOURCE_TYPES",
    "UNKNOWN_MODEL",
    "ModelChoice",
    "check_model_choice",
    "limits_models",
    "model_choice_refused",
    "model_config_refused",
    "model_scope_clause",
    "narrowing_org_ids",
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


def _own_table(value: Any) -> list[Any]:
    """The table or alias a column belongs to, for ``correlate``; empty for a value."""
    table = getattr(value, "table", None)
    return [] if table is None else [table]


def _listed_member_reached(
    subject_type: str, subject_id: Any, org_id: Any, user_id: Any
) -> Any:
    """EXISTS: a grant of *subject* in *org_id* to an active workspace or
    group that lists *user_id*, who is still a member of the organization."""
    from fim_one.db.models.organization import (
        MEMBER_SET_TYPES,
        OrgMembership,
        OrgUnit,
        OrgUnitGrant,
        OrgUnitMember,
    )

    g = aliased(OrgUnitGrant)
    granted = aliased(OrgUnit)
    listed = aliased(OrgUnitMember)
    member = aliased(OrgMembership)
    return exists(
        select(g.id)
        .join(granted, granted.id == g.unit_id)
        .join(listed, and_(listed.unit_id == g.unit_id, listed.user_id == user_id))
        .join(member, and_(member.org_id == g.org_id, member.user_id == user_id))
        .where(
            g.subject_type == subject_type,
            g.subject_id == subject_id,
            g.org_id == org_id,
            granted.is_active == True,  # noqa: E712
            granted.unit_type.in_(MEMBER_SET_TYPES),
        )
        .correlate(*_own_table(subject_id), *_own_table(org_id))
    )


def resource_scope_clause(model: Any, resource_type: str, user_id: Any) -> Any:
    """WHERE clause: rows of *model* whose scope includes *user_id*."""
    from fim_one.db.models.organization import UNIT_DEPARTMENT, OrgMembership, OrgUnit, OrgUnitGrant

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
            granted.is_active == True,  # noqa: E712
            granted.unit_type == UNIT_DEPARTMENT,
            placed.path.like(granted.path.concat("%")),
        )
    )
    listed = _listed_member_reached(resource_type, model.id, model.org_id, user_id)
    return or_(unlimited, reached, listed)


def model_scope_clause(config_id: Any, user_id: str) -> Any:
    """WHERE clause: the model configuration *config_id* is not refused to *user_id*.

    *config_id* is a column or a value. Refused when some organization the
    user belongs to has limited the model to nodes of its tree and none of
    them reaches the user there (see the module's docstring).
    """
    from fim_one.db.models.organization import (
        UNIT_DEPARTMENT,
        Organization,
        OrgMembership,
        OrgUnit,
        OrgUnitGrant,
    )

    member = aliased(OrgMembership)
    limit = aliased(OrgUnitGrant)
    org = aliased(Organization)
    g = aliased(OrgUnitGrant)
    granted = aliased(OrgUnit)
    placed = aliased(OrgUnit)
    # Named, not left to SQLAlchemy: it correlates a subquery only with the
    # query directly around it, and *config_id* is a column two levels out.
    # Left out, each subquery would ask about any model instead of this row's.
    outer = [member, *_own_table(config_id)]
    limited_here = exists(
        select(limit.id)
        .where(
            limit.org_id == member.org_id,
            limit.subject_type == MODEL_CONFIG,
            limit.subject_id == config_id,
        )
        .correlate(*outer)
    )
    reached_here = or_(
        exists(
            select(g.id)
            .join(granted, granted.id == g.unit_id)
            .where(
                placed.id == member.unit_id,
                g.org_id == member.org_id,
                g.subject_type == MODEL_CONFIG,
                g.subject_id == config_id,
                granted.is_active == True,  # noqa: E712
                granted.unit_type == UNIT_DEPARTMENT,
                placed.path.like(granted.path.concat("%")),
            )
            .correlate(*outer)
        ),
        _listed_member_reached(MODEL_CONFIG, config_id, member.org_id, user_id),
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


def _model_key(name: str) -> str:
    """How a model name is compared: NFKC-normalised, trimmed, case folded, every ``xxx/``
    prefix removed (``openrouter/openai/big`` is ``big``) and a ``:latest``
    tag dropped (``llama3:latest`` is ``llama3``)."""
    import unicodedata

    key = unicodedata.normalize("NFKC", name).strip().casefold()
    while "/" in key:
        key = key.split("/", 1)[1].strip()
    if key.endswith(":latest"):
        key = key[: -len(":latest")].strip()
    return key


async def narrowing_org_ids(db: AsyncSession, user_id: str) -> set[str]:
    """The organizations of *user_id* that may narrow what the user can use.

    Anyone can create an organization and add anyone to it, so belonging to
    one gives it no say over what the member already has. An organization
    takes something away from its members (a platform model, a Market
    skill) only once a platform administrator has switched that on for it
    (``organizations.model_limits_enabled``).
    """
    from fim_one.db.models.organization import Organization, OrgMembership

    rows = await db.execute(
        select(OrgMembership.org_id)
        .join(Organization, Organization.id == OrgMembership.org_id)
        .where(
            OrgMembership.user_id == user_id,
            Organization.model_limits_enabled == True,  # noqa: E712
        )
    )
    return set(rows.scalars().all())


async def limits_models(db: AsyncSession, user_id: str) -> bool:
    """Whether an organization of *user_id* has model limits switched on and set.

    Such a user may only name, inline, a model the platform has configured:
    a name the platform does not know cannot be checked against the limits
    (a gateway answers ``llama3`` and ``llama3:latest``, ``azure/…`` and
    ``vertex_ai/…`` alike), so it is refused rather than let through.
    """
    from fim_one.db.models.organization import Organization, OrgMembership, OrgUnitGrant

    row = (
        await db.execute(
            select(OrgMembership.id)
            .join(Organization, Organization.id == OrgMembership.org_id)
            .where(
                OrgMembership.user_id == user_id,
                Organization.model_limits_enabled == True,  # noqa: E712
                exists().where(
                    OrgUnitGrant.org_id == OrgMembership.org_id,
                    OrgUnitGrant.subject_type == MODEL_CONFIG,
                ),
            )
            .limit(1)
        )
    ).first()
    return row is not None


#: :func:`model_choice_refused` answers: an inline name the platform has no
#: configuration of (or more than one), or a configured model limited away
#: from the user.
UNKNOWN_MODEL = "unknown_model"
LIMITED_MODEL = "limited_model"


@dataclass(frozen=True)
class ModelChoice:
    """What :func:`check_model_choice` decided for an agent's model settings."""

    # Why the settings may not be used, or ``None``.
    refused: str | None
    # The settings to store and to build the request from: for a user in an
    # organization with model limits, an inline name is replaced by the one
    # configuration it matched (its ``model_name``, and its ``provider`` when
    # it has one), so what is sent is what was checked.
    settings: Any


async def check_model_choice(
    db: AsyncSession, model_config_json: Any, user_id: str | None
) -> ModelChoice:
    """Check, and where limits apply canonicalise, an agent's model settings for *user_id*.

    The one check behind creating, changing, restoring and copying an agent,
    every run (chat, workflow steps, published invocations) and evaluation
    runs.

    - A user in no organization with model limits: settings unchanged; a
      model selected by id (or matched by an inline name) is still checked
      against limits elsewhere, which apply to nobody here.
    - A user in such an organization: each inline name that goes to the
      platform's endpoint must match exactly one administrator configuration
      (compared as :func:`_model_key` does); none or several is refused. The
      name is replaced by that configuration's own, and the configuration
      is checked against the department limits.
    """
    if not user_id or not isinstance(model_config_json, dict):
        return ModelChoice(None, model_config_json)
    settings: dict[str, Any] = dict(model_config_json)
    ids = [
        value for key in _CONFIG_ID_KEYS if isinstance(value := settings.get(key), str) and value
    ]
    inline = {
        field: key
        for field in ("model_name", "model")
        if isinstance(value := settings.get(field), str) and (key := _model_key(value))
    }
    base_url = settings.get("base_url")
    if isinstance(base_url, str) and base_url.strip():
        inline = {}
    if inline:
        from fim_one.db.models.model_config import ModelConfig

        rows = (
            await db.execute(
                select(ModelConfig.id, ModelConfig.model_name, ModelConfig.provider).where(
                    ModelConfig.user_id.is_(None)
                )
            )
        ).all()
        limited = await limits_models(db, user_id)
        for field, key in inline.items():
            matches = [
                row for row in rows if isinstance(row[1], str) and _model_key(row[1]) == key
            ]
            ids.extend(row[0] for row in matches)
            if not limited:
                continue
            if len(matches) != 1:
                return ModelChoice(UNKNOWN_MODEL, model_config_json)
            _cid, name, provider = matches[0]
            settings[field] = name
            if isinstance(provider, str) and provider.strip():
                settings["provider"] = provider
            else:
                settings.pop("provider", None)
    for config_id in dict.fromkeys(ids):
        if await model_config_refused(db, config_id, [user_id]):
            return ModelChoice(LIMITED_MODEL, model_config_json)
    return ModelChoice(None, settings if inline else model_config_json)


async def model_choice_refused(
    db: AsyncSession, model_config_json: Any, user_id: str | None
) -> str | None:
    """Why *user_id* may not use an agent's model settings, or ``None`` (see
    :func:`check_model_choice`)."""
    return (await check_model_choice(db, model_config_json, user_id)).refused
