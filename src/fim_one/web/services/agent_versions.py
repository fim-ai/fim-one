"""Versions of an agent's settings: kept on every save, compared, restored.

A version is a snapshot of :data:`VERSIONED_FIELDS` as a save left them.
Whether the agent is switched on, where it is published and its review
state are not part of it: restoring a version changes what the agent does,
not who can use it. Subscribers of a published agent always use its
current settings.

Secret values in ``model_config_json`` are stored masked (:func:`mask_config`):
values of keys named like a secret (an inline ``api_key``, ``auth``,
``pwd``), the value of a ``{"name": "Authorization", "value": ...}`` pair,
and in a URL the user-info and the query values that look like a key. A
restore puts back the current value at the same place when masking it
gives what the version holds and the endpoint (``base_url``) at that level
is the one the version used; otherwise the value is left out and the owner
enters it again.
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core.security.redact import MASK, is_secret_key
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
    "skill_ids",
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


# Key names that hold a secret besides those :func:`is_secret_key` knows.
_MORE_SECRET_KEYS = frozenset({"auth", "pwd", "passwd", "password", "pass"})
# The keys of a ``{name, value}`` pair that name what the value is.
_PAIR_NAME_KEYS = ("name", "key", "header")
# Query parameters that carry a credential by convention.
_SECRET_QUERY_NAMES = frozenset({"key", "sig", "signature", "code", "auth", "access_token"})
_KEY_LIKE = re.compile(r"^(?=.*[0-9])(?=.*[A-Za-z])[A-Za-z0-9_\-+/=.]{20,}$")


def _secret_key(key: Any) -> bool:
    return isinstance(key, str) and (is_secret_key(key) or key.lower() in _MORE_SECRET_KEYS)


def _mask_url(text: str) -> str:
    """*text* with a URL's user-info and key-like query values masked."""
    try:
        parts = urlsplit(text)
    except ValueError:
        return text
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return text
    netloc = parts.netloc
    if "@" in netloc:
        netloc = f"{MASK}@{netloc.rsplit('@', 1)[1]}"
    query = parts.query
    if query:
        pairs = parse_qsl(query, keep_blank_values=True)
        masked = [
            (
                name,
                MASK
                if value
                and (_secret_key(name) or name.lower() in _SECRET_QUERY_NAMES or _KEY_LIKE.match(value))
                else value,
            )
            for name, value in pairs
        ]
        if masked != pairs:
            query = urlencode(masked, safe="*")
    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))


def mask_config(value: Any) -> Any:
    """A copy of *value* with its secrets masked (see the module docstring)."""
    if isinstance(value, dict):
        pair_name = next(
            (value[k] for k in _PAIR_NAME_KEYS if isinstance(value.get(k), str)), None
        )
        out: dict[Any, Any] = {}
        for key, item in value.items():
            if _secret_key(key) and item not in (None, ""):
                out[key] = MASK
            elif key == "value" and pair_name is not None and _secret_key(pair_name) and item not in (None, ""):
                out[key] = MASK
            else:
                out[key] = mask_config(item)
        return out
    if isinstance(value, list):
        return [mask_config(item) for item in value]
    if isinstance(value, str) and "://" in value:
        return _mask_url(value)
    return value


def agent_snapshot(agent: Agent) -> dict[str, Any]:
    """The versioned fields of *agent* now, secrets masked."""
    values = {field: getattr(agent, field, None) for field in VERSIONED_FIELDS}
    values["model_config_json"] = mask_config(values["model_config_json"])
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

    The agent's row is locked first (PostgreSQL), so two saves of one agent
    number their versions one after the other; where the lock does not
    hold (SQLite), a clash on the number is retried once.
    """
    await db.execute(select(Agent.id).where(Agent.id == agent.id).with_for_update())
    try:
        async with db.begin_nested():
            return await _record_version(
                db, agent, source=source, before=before, restored_from=restored_from
            )
    except IntegrityError:
        async with db.begin_nested():
            return await _record_version(
                db, agent, source=source, before=before, restored_from=restored_from
            )


async def _record_version(
    db: AsyncSession,
    agent: Agent,
    *,
    source: str,
    before: dict[str, Any] | None,
    restored_from: int | None,
) -> AgentVersion | None:
    latest = await latest_version(db, agent.id)
    latest_snapshot: dict[str, Any] | None = latest.snapshot if latest else None
    number = latest.version_number if latest else 0

    if before is not None and before != latest_snapshot:
        number += 1
        db.add(_new_version(agent.id, number, before, latest_snapshot, SOURCE_BASELINE))
        latest_snapshot = before

    snapshot = agent_snapshot(agent)
    if snapshot == latest_snapshot:
        await db.flush()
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
    """*stored* with each masked value replaced by the value at the same place in *current*.

    A value is carried when masking it gives what *stored* holds there, and
    only into a level whose ``base_url`` (masked) is the one *stored* has:
    a key is never sent to another endpoint. A masked value with nothing
    to carry is left out.
    """
    if isinstance(stored, dict):
        here_dict = current if isinstance(current, dict) else {}
        if "base_url" in stored or "base_url" in here_dict:
            if mask_config(here_dict.get("base_url")) != stored.get("base_url"):
                here_dict = {}
        out: dict[str, Any] = {}
        for key, value in stored.items():
            here = here_dict.get(key)
            if isinstance(value, str) and MASK in value:
                if here not in (None, "") and mask_config({key: here}).get(key) == value:
                    out[key] = here
                elif key == "value" and isinstance(here, str) and here:
                    # The value of a {name, value} pair: masked whatever it was.
                    if mask_config({**here_dict, "value": here}).get("value") == value:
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


def restore_values(snapshot: dict[str, Any], agent: Agent) -> dict[str, Any]:
    """The field values that put *agent* back to *snapshot*.

    Masked secrets are filled from the agent's current settings where
    :func:`_carry_secrets` allows, and left out otherwise.
    """
    values = {field: snapshot.get(field) for field in VERSIONED_FIELDS if field in snapshot}
    stored_cfg = values.get("model_config_json")
    if stored_cfg is not None:
        values["model_config_json"] = _carry_secrets(stored_cfg, agent.model_config_json)
    return values


def diff_against(snapshot: dict[str, Any], agent: Agent) -> list[dict[str, Any]]:
    """Field by field, where *snapshot* differs from *agent*'s settings now."""
    current = agent_snapshot(agent)
    return [
        {"field": field, "version": snapshot.get(field), "current": current.get(field)}
        for field in VERSIONED_FIELDS
        if snapshot.get(field) != current.get(field)
    ]
