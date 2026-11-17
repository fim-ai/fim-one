"""Versions of an agent's settings: kept on every save, compared, restored.

A version is a snapshot of :data:`VERSIONED_FIELDS` as a save left them.
Whether the agent is switched on, where it is published and its review
state are not part of it: restoring a version changes what the agent does,
not who can use it. Subscribers of a published agent always use its
current settings.

Secret values in ``model_config_json`` (an inline ``api_key`` and the like,
see :func:`fim_one.core.security.redact.is_secret_key`) are stored masked.
A restore puts back the current value at the same place, provided the
endpoint (``base_url``) is the one the version used; otherwise the value is
left out and the owner enters it again.
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core.security.redact import MASK, is_secret_key, redact_secrets
from fim_one.db.models import Agent
from fim_one.db.models.agent_version import AgentVersion

# The fields a version holds, in the order a comparison lists them.
VERSIONED_FIELDS: tuple[str, ...] = (
    "name",
    "icon",
    "description",
    "instructions",
    "execution_mode",
    "model_config_json",
    "tool_categories",
    "suggested_prompts",
    "kb_ids",
    "connector_ids",
    "mcp_server_ids",
    "grounding_config",
    "sandbox_config",
    "compact_instructions",
    "confirmation_mode",
    "confirmation_approver_scope",
    "require_confirmation_for_all",
    "approval_channel_id",
    "suggest_followups",
)

# How many versions an agent keeps; the oldest go first.
MAX_VERSIONS = 50

SOURCE_CREATE = "create"
SOURCE_UPDATE = "update"
SOURCE_RESTORE = "restore"
SOURCE_BASELINE = "baseline"
SOURCE_COPY = "copy"


def _plain(value: Any) -> Any:
    """*value* as JSON gives it back, so a fresh snapshot compares equal to a stored one."""
    return json.loads(json.dumps(value, default=str))


def agent_snapshot(agent: Agent) -> dict[str, Any]:
    """The versioned fields of *agent* now, secrets masked."""
    values = {field: getattr(agent, field, None) for field in VERSIONED_FIELDS}
    values["model_config_json"] = redact_secrets(values["model_config_json"])
    snapshot: dict[str, Any] = _plain(values)
    return snapshot


def changed_fields(older: dict[str, Any] | None, newer: dict[str, Any]) -> list[str]:
    """The versioned fields whose values differ between two snapshots."""
    if older is None:
        return []
    return [f for f in VERSIONED_FIELDS if older.get(f) != newer.get(f)]


async def latest_version(db: AsyncSession, agent_id: str) -> AgentVersion | None:
    result = await db.execute(
        select(AgentVersion)
        .where(AgentVersion.agent_id == agent_id)
        .order_by(AgentVersion.version_number.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


def _new_version(
    agent_id: str,
    number: int,
    snapshot: dict[str, Any],
    previous: dict[str, Any] | None,
    source: str,
    restored_from: int | None = None,
) -> AgentVersion:
    return AgentVersion(
        agent_id=agent_id,
        version_number=number,
        snapshot=snapshot,
        source=source,
        restored_from=restored_from,
        changed_fields=changed_fields(previous, snapshot),
    )


async def record_version(
    db: AsyncSession,
    agent: Agent,
    *,
    source: str,
    before: dict[str, Any] | None = None,
    restored_from: int | None = None,
) -> AgentVersion | None:
    """Add a version holding *agent*'s settings now, unless the latest one already does.

    *before* is the snapshot taken before the change being saved. When it
    is not the latest version (the agent was changed by something that
    keeps no versions, such as the builder, or it predates versioning), it
    is kept first as a ``baseline`` version, so the restore list has the
    state the save replaced. The agent must have been flushed (have an id).
    Versions beyond :data:`MAX_VERSIONS` are removed, oldest first.
    """
    latest = await latest_version(db, agent.id)
    latest_snapshot: dict[str, Any] | None = latest.snapshot if latest else None
    number = latest.version_number if latest else 0

    if before is not None and before != latest_snapshot:
        number += 1
        db.add(_new_version(agent.id, number, before, latest_snapshot, SOURCE_BASELINE))
        latest_snapshot = before

    snapshot = agent_snapshot(agent)
    if snapshot == latest_snapshot:
        await _prune(db, agent.id, number)
        return None
    number += 1
    version = _new_version(
        agent.id, number, snapshot, latest_snapshot, source, restored_from=restored_from
    )
    db.add(version)
    await db.flush()
    await _prune(db, agent.id, number)
    return version


async def _prune(db: AsyncSession, agent_id: str, newest: int) -> None:
    await db.execute(
        delete(AgentVersion).where(
            AgentVersion.agent_id == agent_id,
            AgentVersion.version_number <= newest - MAX_VERSIONS,
        )
    )


def _carry_secrets(stored: Any, current: Any) -> Any:
    """*stored* with each masked secret replaced by the value at the same place in *current*.

    A masked value with nothing at that place is left out.
    """
    if isinstance(stored, dict):
        out: dict[str, Any] = {}
        for key, value in stored.items():
            here = current.get(key) if isinstance(current, dict) else None
            if isinstance(key, str) and is_secret_key(key) and value == MASK:
                if here not in (None, "", MASK):
                    out[key] = here
                continue
            out[key] = _carry_secrets(value, here)
        return out
    if isinstance(stored, list):
        return [
            _carry_secrets(item, current[i] if isinstance(current, list) and i < len(current) else None)
            for i, item in enumerate(stored)
        ]
    return stored


def _endpoint(model_config_json: Any) -> str:
    if not isinstance(model_config_json, dict):
        return ""
    return str(model_config_json.get("base_url") or "").strip()


def restore_values(snapshot: dict[str, Any], agent: Agent) -> dict[str, Any]:
    """The field values that put *agent* back to *snapshot*.

    Masked secrets are filled from the agent's current settings when the
    endpoint is unchanged, and left out otherwise.
    """
    values = {field: snapshot.get(field) for field in VERSIONED_FIELDS if field in snapshot}
    stored_cfg = values.get("model_config_json")
    current_cfg = agent.model_config_json
    if stored_cfg is not None:
        same_endpoint = _endpoint(stored_cfg) == _endpoint(current_cfg)
        values["model_config_json"] = _carry_secrets(
            stored_cfg, current_cfg if same_endpoint else None
        )
    return values


def diff_against(snapshot: dict[str, Any], agent: Agent) -> list[dict[str, Any]]:
    """Field by field, where *snapshot* differs from *agent*'s settings now."""
    current = agent_snapshot(agent)
    return [
        {"field": field, "version": snapshot.get(field), "current": current.get(field)}
        for field in VERSIONED_FIELDS
        if snapshot.get(field) != current.get(field)
    ]
