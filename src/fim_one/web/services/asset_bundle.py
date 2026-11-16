"""An agent and what it uses, as one portable file.

:func:`export_agent_bundle` writes an agent together with the skills,
workflows, connectors, MCP servers and knowledge-base definitions it
references into one JSON document; :func:`import_bundle` creates them
again for another user, in another organization or on another instance.

What a bundle never holds:

- a credential. A connector's secret fields, its database connection, an
  MCP server's env and header *values*, a workflow's env var *values* and
  an agent's model endpoint and key stay behind. The names that need a
  value travel, so the importer is told what to configure, and what was
  left out is listed per asset under ``needs_configuration``.
- anything that is not the exporter's own. A referenced asset somebody
  else owns is listed under ``omitted`` (by name when the exporter can see
  it, by type alone when not) and its definition is not written.
- a knowledge base's documents, a workflow's runs, keys and schedule, or
  an id of the instance it came from: assets name each other by a
  reference local to the file.

What an import does: every asset is checked by the rule its own create
endpoint applies (the workflow blueprint schema, the stdio rule for MCP
servers, the address checks), is created as the importer's own, private
and unpublished, and never replaces an existing one: a name the importer
already uses gets ``(imported)`` appended. A bundle that fails a check
creates nothing.

Skills and workflows are modules an administrator can switch off. While
one is off its assets are not written into an export, and a bundle that
holds any is refused (``bundle_module_disabled``): the module's own
endpoints do not exist then either.
"""

from __future__ import annotations

import copy
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from fim_one.core.assembly.mcp_address import (
    launch_args_carry_secret,
    names_a_secret,
    strip_path_secrets,
    strip_url_secrets,
    url_carries_secret,
    value_is_secret_shaped,
)
from fim_one.core.assembly.visibility import resolve_visibility
from fim_one.core.audit import actions
from fim_one.web.audit_events import record_resource
from fim_one.db.models.agent import Agent
from fim_one.db.models.connector import Connector, ConnectorAction
from fim_one.db.models.knowledge_base import KnowledgeBase
from fim_one.db.models.mcp_server import MCPServer
from fim_one.db.models.skill import Skill
from fim_one.db.models.user import User
from fim_one.db.models.workflow import Workflow
from fim_one.web.exceptions import AppError
from fim_one.web.schemas.agent import AgentCreate
from fim_one.web.schemas.connector import ConnectorImportRequest
from fim_one.web.schemas.knowledge_base import KBCreate
from fim_one.web.schemas.mcp_server import MCPServerCreate
from fim_one.web.schemas.skill import SkillCreate
from fim_one.web.services.feature_flags import (
    SETTING_FEATURE_SKILLS,
    SETTING_FEATURE_WORKFLOWS,
    is_feature_enabled,
)

__all__ = [
    "BUNDLE_FORMAT",
    "BUNDLE_VERSION",
    "MAX_BUNDLE_BYTES",
    "MAX_ITEMS",
    "ImportedAsset",
    "ImportResult",
    "export_agent_bundle",
    "import_bundle",
]

BUNDLE_FORMAT = "fim_asset_bundle"
BUNDLE_VERSION = 1
# The size of the file an import accepts, and how many assets of each kind.
MAX_BUNDLE_BYTES = 2 * 1024 * 1024
MAX_ITEMS: dict[str, int] = {
    "skills": 50,
    "workflows": 20,
    "connectors": 50,
    "mcp_servers": 50,
    "knowledge_bases": 50,
}
MAX_ACTIONS_PER_CONNECTOR = 200
MAX_OMITTED = 500

# The keys of an agent's model settings that travel: how tools are offered,
# nothing that names a model, an endpoint, a key or a channel of the source.
_AGENT_MODEL_KEYS = ("skill_tool_mode", "mcp_tool_mode", "connector_tool_mode", "database_tool_mode")

_KINDS: dict[str, Any] = {
    "skill": Skill,
    "workflow": Workflow,
    "connector": Connector,
    "mcp_server": MCPServer,
    "knowledge_base": KnowledgeBase,
}


# ---------------------------------------------------------------------------
# The file
# ---------------------------------------------------------------------------

_Ref = Field(min_length=1, max_length=64)
_Name = Field(min_length=1, max_length=200)


class _Part(BaseModel):
    model_config = ConfigDict(extra="ignore")


class BundleSkillRef(_Part):
    """A resource a skill names: by ``ref`` when it is in the file, by name alone when not."""

    type: str = Field(max_length=30)
    ref: str | None = Field(default=None, max_length=64)
    name: str | None = Field(default=None, max_length=200)
    alias: str | None = Field(default=None, max_length=200)


class BundleSkill(_Part):
    ref: str = _Ref
    name: str = _Name
    description: str | None = None
    content: str = ""
    script: str | None = None
    script_type: Literal["python", "shell"] | None = None
    resource_refs: list[BundleSkillRef] = Field(default_factory=list, max_length=200)


class BundleWorkflow(_Part):
    ref: str = _Ref
    name: str = _Name
    icon: str | None = None
    description: str | None = None
    blueprint: dict[str, Any]
    input_schema: dict[str, Any] | None = None
    output_schema: dict[str, Any] | None = None
    # Names of the env vars the workflow reads; their values stay behind.
    env_keys: list[str] = Field(default_factory=list, max_length=200)
    needs_configuration: list[str] = Field(default_factory=list, max_length=20)


class BundleAction(_Part):
    # What a workflow step of the file calls the action by.
    ref: str | None = Field(default=None, max_length=64)
    name: str = _Name
    description: str | None = None
    method: str = Field(default="GET", max_length=10)
    path: str = Field(max_length=500)
    parameters_schema: dict[str, Any] | None = None
    request_body_template: dict[str, Any] | None = None
    response_extract: str | None = Field(default=None, max_length=200)
    requires_confirmation: bool = False


class BundleConnector(_Part):
    ref: str = _Ref
    name: str = _Name
    description: str | None = None
    icon: str | None = None
    connector_type: str = Field(pattern=r"^(api|database)$")
    base_url: str | None = Field(default=None, max_length=500)
    auth_type: str = Field(default="none", max_length=20)
    auth_config: dict[str, Any] | None = None
    actions: list[BundleAction] = Field(default_factory=list, max_length=MAX_ACTIONS_PER_CONNECTOR)
    needs_configuration: list[str] = Field(default_factory=list, max_length=20)


class BundleMCPServer(_Part):
    ref: str = _Ref
    name: str = _Name
    description: str | None = None
    transport: Literal["stdio", "sse", "streamable_http"]
    command: str | None = Field(default=None, max_length=500)
    args: list[str] | None = Field(default=None, max_length=100)
    url: str | None = Field(default=None, max_length=500)
    # Names only: the values are the importer's to supply.
    env_keys: list[str] = Field(default_factory=list, max_length=100)
    header_keys: list[str] = Field(default_factory=list, max_length=100)
    needs_configuration: list[str] = Field(default_factory=list, max_length=20)


class BundleKnowledgeBase(_Part):
    ref: str = _Ref
    name: str = _Name
    description: str | None = None
    chunk_strategy: str = "recursive"
    chunk_size: int = 1000
    chunk_overlap: int = 200
    retrieval_mode: str = "hybrid"


class BundleAgent(_Part):
    ref: str = Field(default="agent:1", min_length=1, max_length=64)
    name: str = _Name
    icon: str | None = None
    description: str | None = None
    instructions: str | None = None
    execution_mode: str = "react"
    model_config_json: dict[str, Any] | None = None
    tool_categories: list[str] | None = Field(default=None, max_length=100)
    suggested_prompts: list[str] | None = Field(default=None, max_length=50)
    compact_instructions: str | None = None
    grounding_config: dict[str, Any] | None = None
    confirmation_mode: str = "auto"
    confirmation_approver_scope: str = "initiator"
    require_confirmation_for_all: bool = False
    suggest_followups: bool = False
    skill_refs: list[str] = Field(default_factory=list, max_length=MAX_ITEMS["skills"])
    connector_refs: list[str] = Field(default_factory=list, max_length=MAX_ITEMS["connectors"])
    mcp_server_refs: list[str] = Field(default_factory=list, max_length=MAX_ITEMS["mcp_servers"])
    kb_refs: list[str] = Field(default_factory=list, max_length=MAX_ITEMS["knowledge_bases"])


class BundleOmitted(_Part):
    type: str = Field(max_length=30)
    name: str | None = Field(default=None, max_length=200)


class BundleFile(_Part):
    format: str
    version: int
    exported_at: str | None = Field(default=None, max_length=64)
    agent: BundleAgent
    skills: list[BundleSkill] = Field(default_factory=list, max_length=MAX_ITEMS["skills"])
    workflows: list[BundleWorkflow] = Field(default_factory=list, max_length=MAX_ITEMS["workflows"])
    connectors: list[BundleConnector] = Field(
        default_factory=list, max_length=MAX_ITEMS["connectors"]
    )
    mcp_servers: list[BundleMCPServer] = Field(
        default_factory=list, max_length=MAX_ITEMS["mcp_servers"]
    )
    knowledge_bases: list[BundleKnowledgeBase] = Field(
        default_factory=list, max_length=MAX_ITEMS["knowledge_bases"]
    )
    omitted: list[BundleOmitted] = Field(default_factory=list, max_length=MAX_OMITTED)


# ---------------------------------------------------------------------------
# Keeping secrets out
# ---------------------------------------------------------------------------


_UUID = re.compile(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
# The keys a list of name/value pairs (headers, form fields) names an entry by.
_PAIR_NAME_KEYS = ("key", "name")


def _scrub(value: Any, *, keep_ids: bool = False) -> tuple[Any, bool]:
    """*value* with the strings that hold a secret emptied; whether any was.

    A string is emptied when the key it sits under is named after a secret
    (``api_key``, ``Authorization``), when it is the ``value`` of a
    name/value pair so named (``{"key": "Authorization", "value": …}``),
    when it is a URL that carries a credential, or when it is shaped like a
    token. A ``{{variable}}`` is a reference, not a value, and stays. With
    *keep_ids* a bare UUID stays as well: in a workflow blueprint that is
    how a step names the resource it uses.
    """

    def is_secret(key: str | None, text: str) -> bool:
        if not text or "{{" in text:
            return False
        if keep_ids and _UUID.fullmatch(text):
            return False
        if key is not None and names_a_secret(key):
            return True
        if "://" in text and url_carries_secret(text):
            return True
        return value_is_secret_shaped(text)

    def walk(node: Any, key: str | None) -> tuple[Any, bool]:
        if isinstance(node, str):
            return ("", True) if is_secret(key, node) else (node, False)
        if isinstance(node, dict):
            # ``{"key": "Authorization", "value": …}``: the entry is named by
            # one field and holds its value in another.
            pair_name = (
                next((node[k] for k in _PAIR_NAME_KEYS if isinstance(node.get(k), str)), None)
                if "value" in node
                else None
            )
            changed = False
            out: dict[Any, Any] = {}
            for k, v in node.items():
                under = k if isinstance(k, str) else None
                if pair_name is not None and k in _PAIR_NAME_KEYS:
                    # The name of the entry, not a value kept under ``key``.
                    under = None
                elif pair_name is not None and k == "value" and names_a_secret(pair_name):
                    under = pair_name
                out[k], hit = walk(v, under)
                changed = changed or hit
            return out, changed
        if isinstance(node, list):
            items = [walk(v, key) for v in node]
            return [v for v, _ in items], any(hit for _, hit in items)
        return node, False

    return walk(value, None)


def _replace_ids(value: Any, mapping: dict[str, str]) -> Any:
    """*value* with every string that is a key of *mapping* replaced by what it maps to."""
    if isinstance(value, str):
        return mapping.get(value, value)
    if isinstance(value, dict):
        return {k: _replace_ids(v, mapping) for k, v in value.items()}
    if isinstance(value, list):
        return [_replace_ids(v, mapping) for v in value]
    return value


def _str_ids(value: Any) -> list[str]:
    return [v for v in value if isinstance(v, str) and v] if isinstance(value, list) else []


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------


@dataclass
class _Collected:
    """The ids an export has met, per kind, in the order met."""

    ids: dict[str, list[str]] = field(default_factory=lambda: {kind: [] for kind in _KINDS})

    def add(self, kind: str, resource_id: Any) -> None:
        if kind in self.ids and isinstance(resource_id, str) and resource_id:
            if resource_id not in self.ids[kind]:
                self.ids[kind].append(resource_id)


def _connector_part(connector: Connector, ref: str) -> dict[str, Any]:
    from fim_one.web.api.connectors import _strip_sensitive_auth_config

    needs: list[str] = []
    if connector.auth_type and connector.auth_type != "none":
        needs.append("credentials")
    if connector.type == "database":
        needs.append("db_config")

    base_url = connector.base_url
    if base_url and url_carries_secret(base_url):
        base_url = strip_url_secrets(base_url)
        needs.append("base_url")
    auth_config, scrubbed = _scrub(
        _strip_sensitive_auth_config(connector.auth_type, connector.auth_config)
    )
    if scrubbed and "credentials" not in needs:
        needs.append("credentials")

    action_parts: list[dict[str, Any]] = []
    actions_scrubbed = False
    for position, action in enumerate(connector.actions or [], start=1):
        path = action.path
        if url_carries_secret(f"https://host{path if path.startswith('/') else '/' + path}"):
            path = strip_path_secrets(path) or ""
            actions_scrubbed = True
        schema, hit_schema = _scrub(action.parameters_schema)
        template, hit_template = _scrub(action.request_body_template)
        actions_scrubbed = actions_scrubbed or hit_schema or hit_template
        action_parts.append(
            {
                "ref": f"{ref}:action:{position}",
                "name": action.name,
                "description": action.description,
                "method": action.method,
                "path": path,
                "parameters_schema": schema,
                "request_body_template": template,
                "response_extract": action.response_extract,
                "requires_confirmation": bool(action.requires_confirmation),
            }
        )
    if actions_scrubbed:
        needs.append("actions")

    return {
        "ref": ref,
        "name": connector.name,
        "description": connector.description,
        "icon": connector.icon,
        "connector_type": connector.type,
        "base_url": base_url,
        "auth_type": connector.auth_type,
        "auth_config": auth_config or None,
        "actions": action_parts,
        "needs_configuration": needs,
    }


def _mcp_part(server: MCPServer, ref: str) -> dict[str, Any]:
    needs: list[str] = []
    env_keys = sorted(server.env) if isinstance(server.env, dict) else []
    header_keys = sorted(server.headers) if isinstance(server.headers, dict) else []
    if env_keys:
        needs.append("env")
    if header_keys:
        needs.append("headers")
    url = server.url
    if url and url_carries_secret(url):
        url = strip_url_secrets(url)
        needs.append("url")
    args: list[str] | None = [str(a) for a in server.args] if isinstance(server.args, list) else None
    if args and launch_args_carry_secret(args):
        args = None
        needs.append("args")
    return {
        "ref": ref,
        "name": server.name,
        "description": server.description,
        "transport": server.transport,
        "command": server.command,
        "args": args,
        "url": url,
        "env_keys": env_keys,
        "header_keys": header_keys,
        "needs_configuration": needs,
    }


async def export_agent_bundle(
    db: AsyncSession,
    user: User,
    agent_id: str,
    *,
    workflow_ids: list[str] | None = None,
) -> dict[str, Any]:
    """The bundle of *user*'s agent *agent_id*, as the document to download.

    *workflow_ids* adds workflows to carry with it (an agent does not name
    workflows itself; a skill of it may). Only the agent's owner may export
    it: 403 ``export_denied`` for an agent the user can see but does not
    own, 404 ``agent_not_found`` for one they cannot.
    """
    from fim_one.core.workflow.run_service import decrypt_workflow_env
    from fim_one.web.dependency_analyzer import resolve_solution_dependencies

    agent = (await db.execute(select(Agent).where(Agent.id == agent_id))).scalar_one_or_none()
    if agent is not None and agent.user_id != user.id:
        clause, _, _ = await resolve_visibility(Agent, user.id, "agent", db)
        visible = (
            await db.execute(select(Agent.id).where(Agent.id == agent_id, clause))
        ).scalar_one_or_none()
        if visible is None:
            agent = None
    if agent is None:
        raise AppError("agent_not_found", status_code=404)
    if agent.user_id != user.id:
        raise AppError(
            "export_denied", status_code=403, detail="Only the owner can export this resource"
        )

    skills_on = await is_feature_enabled(db, SETTING_FEATURE_SKILLS)
    workflows_on = await is_feature_enabled(db, SETTING_FEATURE_WORKFLOWS)

    found = _Collected()
    for sid in _str_ids(agent.skill_ids) if skills_on else []:
        found.add("skill", sid)
    for cid in _str_ids(agent.connector_ids):
        found.add("connector", cid)
    for mid in _str_ids(agent.mcp_server_ids):
        found.add("mcp_server", mid)
    for kid in _str_ids(agent.kb_ids):
        found.add("knowledge_base", kid)
    for wid in (workflow_ids or []) if workflows_on else []:
        found.add("workflow", wid)

    # The exporter's skills that are bound to the agent from their side.
    bound_skills = (
        (
            await db.execute(
                select(Skill.id, Skill.resource_refs).where(
                    Skill.user_id == user.id, Skill.resource_refs.is_not(None)
                )
            )
        ).all()
        if skills_on
        else []
    )
    for skill_id, bound in bound_skills:
        if any(
            isinstance(r, dict) and r.get("type") == "agent" and r.get("id") == agent.id
            for r in (bound if isinstance(bound, list) else [])
        ):
            found.add("skill", skill_id)

    async def owned(kind: str, options: tuple[Any, ...] = ()) -> dict[str, Any]:
        ids = found.ids[kind]
        if not ids:
            return {}
        model = _KINDS[kind]
        rows = (
            await db.execute(
                select(model).options(*options).where(model.id.in_(ids), model.user_id == user.id)
            )
        ).scalars()
        return {row.id: row for row in rows}

    # Skills first, then the workflows they and the caller name, then what
    # those workflows use: each step can add to the kinds after it.
    skills = await owned("skill")
    for skill in skills.values():
        for ref in skill.resource_refs or []:
            if isinstance(ref, dict) and (workflows_on or ref.get("type") != "workflow"):
                found.add(str(ref.get("type")), ref.get("id"))
    workflows = await owned("workflow")
    for workflow in workflows.values():
        manifest = await resolve_solution_dependencies("workflow", workflow.id, db)
        for connection in manifest.connection_deps:
            found.add(connection.resource_type, connection.resource_id)
        for content in manifest.content_deps:
            found.add(content.resource_type, content.resource_id)
    connectors = await owned("connector", (selectinload(Connector.actions),))
    servers = await owned("mcp_server")
    kbs = await owned("knowledge_base")
    included: dict[str, dict[str, Any]] = {
        "skill": skills,
        "workflow": workflows,
        "connector": connectors,
        "mcp_server": servers,
        "knowledge_base": kbs,
    }

    # What is referenced and not the exporter's own: named only when they can see it.
    omitted: list[dict[str, Any]] = []
    for kind, model in _KINDS.items():
        missing = [i for i in found.ids[kind] if i not in included[kind]]
        if not missing:
            continue
        clause, _, _ = await resolve_visibility(model, user.id, kind, db)
        names = dict(
            (await db.execute(select(model.id, model.name).where(model.id.in_(missing), clause)))
            .tuples()
            .all()
        )
        omitted.extend({"type": kind, "name": names.get(i)} for i in missing)

    # A reference local to the file for everything that travels.
    refs: dict[str, str] = {agent.id: "agent:1"}
    for kind, rows in included.items():
        for position, resource_id in enumerate(
            [i for i in found.ids[kind] if i in rows], start=1
        ):
            refs[resource_id] = f"{kind}:{position}"
    # A workflow step names a connector's action by id as well.
    for connector in connectors.values():
        for position, action in enumerate(connector.actions or [], start=1):
            refs[action.id] = f"{refs[connector.id]}:action:{position}"

    def carried(kind: str, ids: Any) -> list[str]:
        return [refs[i] for i in _str_ids(ids) if i in included[kind]]

    model_config = agent.model_config_json if isinstance(agent.model_config_json, dict) else {}
    agent_part = {
        "ref": refs[agent.id],
        "name": agent.name,
        "icon": agent.icon,
        "description": agent.description,
        "instructions": agent.instructions,
        "execution_mode": agent.execution_mode,
        "model_config_json": {k: model_config[k] for k in _AGENT_MODEL_KEYS if k in model_config}
        or None,
        "tool_categories": agent.tool_categories,
        "suggested_prompts": agent.suggested_prompts,
        "compact_instructions": agent.compact_instructions,
        "grounding_config": agent.grounding_config,
        "confirmation_mode": agent.confirmation_mode,
        "confirmation_approver_scope": agent.confirmation_approver_scope,
        "require_confirmation_for_all": bool(agent.require_confirmation_for_all),
        "suggest_followups": bool(agent.suggest_followups),
        "skill_refs": [refs[i] for i in found.ids["skill"] if i in skills],
        "connector_refs": carried("connector", agent.connector_ids),
        "mcp_server_refs": carried("mcp_server", agent.mcp_server_ids),
        "kb_refs": carried("knowledge_base", agent.kb_ids),
    }

    skill_parts: list[dict[str, Any]] = []
    for skill_id in found.ids["skill"]:
        skill = skills.get(skill_id)
        if skill is None:
            continue
        skill_refs: list[dict[str, Any]] = []
        for ref in skill.resource_refs or []:
            if not isinstance(ref, dict):
                continue
            entry: dict[str, Any] = {
                "type": ref.get("type"),
                "name": ref.get("name"),
                "alias": ref.get("alias"),
            }
            if ref.get("id") in refs:
                entry["ref"] = refs[ref["id"]]
            skill_refs.append(entry)
        skill_parts.append(
            {
                "ref": refs[skill.id],
                "name": skill.name,
                "description": skill.description,
                "content": skill.content,
                "script": skill.script,
                "script_type": skill.script_type,
                "resource_refs": skill_refs,
            }
        )

    workflow_parts: list[dict[str, Any]] = []
    for workflow_id in found.ids["workflow"]:
        workflow = workflows.get(workflow_id)
        if workflow is None:
            continue
        blueprint, blueprint_scrubbed = _scrub(
            copy.deepcopy(workflow.blueprint or {}), keep_ids=True
        )
        env_keys = sorted(decrypt_workflow_env(workflow))
        workflow_needs = (["env"] if env_keys else []) + (["steps"] if blueprint_scrubbed else [])
        workflow_parts.append(
            {
                "ref": refs[workflow.id],
                "name": workflow.name,
                "icon": workflow.icon,
                "description": workflow.description,
                "blueprint": _replace_ids(blueprint, refs),
                "input_schema": workflow.input_schema,
                "output_schema": workflow.output_schema,
                "env_keys": env_keys,
                "needs_configuration": workflow_needs,
            }
        )

    return {
        "format": BUNDLE_FORMAT,
        "version": BUNDLE_VERSION,
        "exported_at": datetime.now(UTC).isoformat(),
        "agent": agent_part,
        "skills": skill_parts,
        "workflows": workflow_parts,
        "connectors": [
            _connector_part(connectors[i], refs[i])
            for i in found.ids["connector"]
            if i in connectors
        ],
        "mcp_servers": [
            _mcp_part(servers[i], refs[i]) for i in found.ids["mcp_server"] if i in servers
        ],
        "knowledge_bases": [
            {
                "ref": refs[i],
                "name": kbs[i].name,
                "description": kbs[i].description,
                "chunk_strategy": kbs[i].chunk_strategy,
                "chunk_size": kbs[i].chunk_size,
                "chunk_overlap": kbs[i].chunk_overlap,
                "retrieval_mode": kbs[i].retrieval_mode,
            }
            for i in found.ids["knowledge_base"]
            if i in kbs
        ],
        "omitted": omitted,
    }


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------


@dataclass
class ImportedAsset:
    type: str
    id: str
    name: str
    # The name in the file, when the importer already had one by that name.
    renamed_from: str | None = None
    needs_configuration: list[str] = field(default_factory=list)


@dataclass
class ImportResult:
    agent_id: str
    created: list[ImportedAsset]
    warnings: list[str]
    omitted: list[dict[str, Any]]


def _invalid(detail: str) -> AppError:
    return AppError(
        "bundle_invalid", status_code=422, detail=detail, detail_args={"reason": detail}
    )


def _parse(raw: Any) -> BundleFile:
    """*raw* as a bundle of a version this instance reads, or the refusal."""
    if not isinstance(raw, dict) or raw.get("format") != BUNDLE_FORMAT:
        raise AppError(
            "bundle_invalid_format",
            status_code=400,
            detail="This file is not a FIM One asset bundle.",
        )
    version = raw.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or not 1 <= version <= BUNDLE_VERSION:
        raise AppError(
            "bundle_unsupported_version",
            status_code=400,
            detail=(
                f"This bundle is version {version!r}; this instance reads versions "
                f"1 to {BUNDLE_VERSION}."
            ),
            detail_args={"version": str(version), "supported": str(BUNDLE_VERSION)},
        )
    try:
        return BundleFile.model_validate(raw)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first["loc"])
        raise _invalid(f"{where}: {first['msg']}") from None


class _Names:
    """Names the importer already uses, per kind, and the next free one."""

    def __init__(self) -> None:
        self._taken: dict[str, set[str]] = {}

    async def load(self, db: AsyncSession, kind: str, model: Any, user_id: str) -> None:
        rows = await db.execute(select(model.name).where(model.user_id == user_id))
        self._taken[kind] = {name for (name,) in rows.all()}

    def free(self, kind: str, name: str) -> str:
        taken = self._taken.setdefault(kind, set())
        candidate, attempt = name, 1
        while candidate in taken:
            suffix = " (imported)" if attempt == 1 else f" (imported {attempt})"
            candidate = name[: 200 - len(suffix)] + suffix
            attempt += 1
        taken.add(candidate)
        return candidate


async def import_bundle(db: AsyncSession, user: User, raw: Any) -> ImportResult:
    """Create what the bundle *raw* holds as *user*'s own. Commits once, or not at all."""
    from fim_one.core.security.encryption import encrypt_credential
    from fim_one.core.security.mcp import validate_stdio_command
    from fim_one.core.workflow import parse_blueprint, resolve_blueprint_references
    from fim_one.web.api.agents import _validate_distinct_tool_names
    from fim_one.web.api.connectors import _split_auth_config
    from fim_one.web.api.mcp_servers import _enforce_stdio_policy, _validate_mcp_url
    from fim_one.web.api.workflows import ensure_assignees_valid, normalize_blueprint

    bundle = _parse(raw)
    for held, setting, module in (
        (bundle.skills, SETTING_FEATURE_SKILLS, "Skills"),
        (bundle.workflows, SETTING_FEATURE_WORKFLOWS, "Workflows"),
    ):
        if held and not await is_feature_enabled(db, setting):
            raise AppError(
                "bundle_module_disabled",
                status_code=400,
                detail=(
                    f"This bundle holds {module.lower()} and the {module} module is switched "
                    "off on this instance. Ask an administrator to switch it on."
                ),
                detail_args={"module": module},
            )

    # Every reference is local to the file: unique, and pointing at a part of it.
    new_ids: dict[str, str] = {bundle.agent.ref: str(uuid.uuid4())}
    parts: dict[str, list[Any]] = {
        "skill": list(bundle.skills),
        "workflow": list(bundle.workflows),
        "connector": list(bundle.connectors),
        "mcp_server": list(bundle.mcp_servers),
        "knowledge_base": list(bundle.knowledge_bases),
    }
    kind_of: dict[str, str] = {bundle.agent.ref: "agent"}
    for kind, items in parts.items():
        for item in items:
            if item.ref in new_ids:
                raise _invalid(f"reference {item.ref!r} is used twice")
            new_ids[item.ref] = str(uuid.uuid4())
            kind_of[item.ref] = kind
    for conn in bundle.connectors:
        for bundle_action in conn.actions:
            if bundle_action.ref is None:
                continue
            if bundle_action.ref in new_ids:
                raise _invalid(f"reference {bundle_action.ref!r} is used twice")
            new_ids[bundle_action.ref] = str(uuid.uuid4())
            kind_of[bundle_action.ref] = "connector_action"

    def resolve(refs: list[str], kind: str, where: str) -> list[str]:
        out: list[str] = []
        for ref in refs:
            if kind_of.get(ref) != kind:
                raise _invalid(f"{where} names {ref!r}, which is not a {kind} of this bundle")
            if new_ids[ref] not in out:
                out.append(new_ids[ref])
        return out

    connector_ids = resolve(bundle.agent.connector_refs, "connector", "agent.connector_refs")
    mcp_server_ids = resolve(bundle.agent.mcp_server_refs, "mcp_server", "agent.mcp_server_refs")
    kb_ids = resolve(bundle.agent.kb_refs, "knowledge_base", "agent.kb_refs")
    skill_ids = resolve(bundle.agent.skill_refs, "skill", "agent.skill_refs")

    names = _Names()
    await names.load(db, "agent", Agent, user.id)
    for kind, model in _KINDS.items():
        await names.load(db, kind, model, user.id)

    created: list[ImportedAsset] = []
    warnings: list[str] = []

    async def add(
        kind: str, action: str, audit_type: str, row: Any, original: str, needs: list[str]
    ) -> None:
        db.add(row)
        await record_resource(db, user, action, audit_type, row, detail="imported from a bundle")
        created.append(
            ImportedAsset(
                type=kind,
                id=row.id,
                name=row.name,
                renamed_from=original if row.name != original else None,
                needs_configuration=needs,
            )
        )

    def checked(model: type[BaseModel], where: str, **values: Any) -> Any:
        try:
            return model(**values)
        except ValidationError as exc:
            first = exc.errors()[0]
            loc = ".".join(str(part) for part in first["loc"])
            raise _invalid(f"{where}{'.' + loc if loc else ''}: {first['msg']}") from None

    # -- knowledge bases: the definition, no documents ---------------------------
    for kb in bundle.knowledge_bases:
        body = checked(
            KBCreate,
            f"knowledge base {kb.name!r}",
            name=names.free("knowledge_base", kb.name),
            description=kb.description,
            chunk_strategy=kb.chunk_strategy,
            chunk_size=kb.chunk_size,
            chunk_overlap=kb.chunk_overlap,
            retrieval_mode=kb.retrieval_mode,
        )
        await add(
            "knowledge_base",
            actions.KB_CREATE,
            "kb",
            KnowledgeBase(
                id=new_ids[kb.ref],
                user_id=user.id,
                name=body.name,
                description=body.description,
                chunk_strategy=body.chunk_strategy,
                chunk_size=body.chunk_size,
                chunk_overlap=body.chunk_overlap,
                retrieval_mode=body.retrieval_mode,
                status="active",
            ),
            kb.name,
            ["documents"],
        )

    # -- connectors: no credential, whatever the file says -----------------------
    for conn in bundle.connectors:
        body = checked(
            ConnectorImportRequest,
            f"connector {conn.name!r}",
            name=names.free("connector", conn.name),
            description=conn.description,
            icon=conn.icon,
            connector_type=conn.connector_type,
            base_url=conn.base_url,
            auth_type=conn.auth_type,
            auth_config=conn.auth_config,
            actions=[a.model_dump() for a in conn.actions],
        )
        # No credential comes in with a bundle, whatever was written into the file.
        clean_auth_config, _ = _scrub(_split_auth_config(body.auth_type, body.auth_config)[0])
        needs = [n for n in conn.needs_configuration if n in ("base_url", "actions")]
        if body.auth_type and body.auth_type != "none":
            needs.append("credentials")
        if body.connector_type == "database":
            needs.append("db_config")
        elif not body.base_url and "base_url" not in needs:
            needs.append("base_url")
        connector = Connector(
            id=new_ids[conn.ref],
            user_id=user.id,
            name=body.name,
            description=body.description,
            icon=body.icon,
            type=body.connector_type,
            base_url=body.base_url,
            auth_type=body.auth_type,
            auth_config=clean_auth_config or None,
            status="draft",
        )
        await add("connector", actions.CONNECTOR_CREATE, "connector", connector, conn.name, needs)
        for action, source in zip(body.actions, conn.actions, strict=True):
            db.add(
                ConnectorAction(
                    id=new_ids[source.ref] if source.ref is not None else str(uuid.uuid4()),
                    connector_id=connector.id,
                    name=action.name,
                    description=action.description,
                    method=action.method,
                    path=action.path,
                    parameters_schema=action.parameters_schema,
                    request_body_template=action.request_body_template,
                    response_extract=action.response_extract,
                    requires_confirmation=action.requires_confirmation,
                )
            )

    # -- MCP servers: the create endpoint's rules, and no env or header value -----
    for srv in bundle.mcp_servers:
        body = checked(
            MCPServerCreate,
            f"MCP server {srv.name!r}",
            name=names.free("mcp_server", srv.name),
            description=srv.description,
            transport=srv.transport,
            command=srv.command,
            args=srv.args,
            url=srv.url,
            env=dict.fromkeys(srv.env_keys, "") or None,
            headers=dict.fromkeys(srv.header_keys, "") or None,
        )
        _enforce_stdio_policy(body.transport, user)
        _validate_mcp_url(body.transport, body.url)
        if body.transport == "stdio" and body.command:
            try:
                validate_stdio_command(body.command)
            except ValueError as exc:
                raise AppError(
                    "stdio_command_not_allowed", status_code=400, detail=str(exc)
                ) from exc
        needs = [n for n in srv.needs_configuration if n in ("url", "args")]
        if body.env:
            needs.append("env")
        if body.headers:
            needs.append("headers")
        await add(
            "mcp_server",
            actions.MCP_SERVER_CREATE,
            "mcp_server",
            MCPServer(
                id=new_ids[srv.ref],
                user_id=user.id,
                name=body.name,
                description=body.description,
                transport=body.transport,
                command=body.command,
                args=body.args,
                env=body.env,
                url=body.url,
                headers=body.headers,
                # Switched off until it is configured: an agent would only fail on it.
                is_active=not needs,
                allow_fallback=False,
            ),
            srv.name,
            needs,
        )
    await db.flush()

    # -- the agent ----------------------------------------------------------------
    model_config = bundle.agent.model_config_json or {}
    agent_body = checked(
        AgentCreate,
        "agent",
        name=names.free("agent", bundle.agent.name),
        icon=bundle.agent.icon,
        description=bundle.agent.description,
        instructions=bundle.agent.instructions,
        model_config_json={k: model_config[k] for k in _AGENT_MODEL_KEYS if k in model_config}
        or None,
        tool_categories=bundle.agent.tool_categories,
        suggested_prompts=bundle.agent.suggested_prompts,
        kb_ids=kb_ids or None,
        connector_ids=connector_ids or None,
        mcp_server_ids=mcp_server_ids or None,
        grounding_config=bundle.agent.grounding_config,
        execution_mode=bundle.agent.execution_mode,
        compact_instructions=bundle.agent.compact_instructions,
        confirmation_mode=bundle.agent.confirmation_mode,
        confirmation_approver_scope=bundle.agent.confirmation_approver_scope,
        require_confirmation_for_all=bundle.agent.require_confirmation_for_all,
        suggest_followups=bundle.agent.suggest_followups,
    )
    await _validate_distinct_tool_names(
        db, connector_ids=agent_body.connector_ids, mcp_server_ids=agent_body.mcp_server_ids
    )
    agent = Agent(
        id=new_ids[bundle.agent.ref],
        user_id=user.id,
        name=agent_body.name,
        icon=agent_body.icon,
        description=agent_body.description,
        instructions=agent_body.instructions,
        model_config_json=agent_body.model_config_json,
        tool_categories=agent_body.tool_categories,
        suggested_prompts=agent_body.suggested_prompts,
        kb_ids=agent_body.kb_ids,
        connector_ids=agent_body.connector_ids,
        mcp_server_ids=agent_body.mcp_server_ids,
        skill_ids=skill_ids or None,
        grounding_config=agent_body.grounding_config,
        execution_mode=agent_body.execution_mode,
        compact_instructions=agent_body.compact_instructions,
        confirmation_mode=agent_body.confirmation_mode,
        confirmation_approver_scope=agent_body.confirmation_approver_scope,
        require_confirmation_for_all=agent_body.require_confirmation_for_all,
        suggest_followups=agent_body.suggest_followups,
        status="draft",
    )
    await add("agent", actions.AGENT_CREATE, "agent", agent, bundle.agent.name, [])

    # -- skills ---------------------------------------------------------------------
    for sk in bundle.skills:
        stored_refs: list[dict[str, Any]] = []
        for ref in sk.resource_refs:
            entry: dict[str, Any] = {"type": ref.type, "name": ref.name, "alias": ref.alias}
            if ref.ref is not None:
                if kind_of.get(ref.ref) != ref.type:
                    raise _invalid(
                        f"skill {sk.name!r} names {ref.ref!r}, which is not a {ref.type} "
                        "of this bundle"
                    )
                entry["id"] = new_ids[ref.ref]
            else:
                warnings.append(
                    f"Skill '{sk.name}' names {ref.type} '{ref.name or ''}', which is not "
                    "in the bundle."
                )
            stored_refs.append(entry)
        skill_body = checked(
            SkillCreate,
            f"skill {sk.name!r}",
            name=names.free("skill", sk.name),
            description=sk.description,
            content=sk.content,
            script=sk.script,
            script_type=sk.script_type,
            resource_refs=stored_refs or None,
        )
        await add(
            "skill",
            actions.SKILL_CREATE,
            "skill",
            Skill(
                id=new_ids[sk.ref],
                user_id=user.id,
                name=skill_body.name,
                description=skill_body.description,
                content=skill_body.content,
                script=skill_body.script,
                script_type=skill_body.script_type,
                is_active=True,
                resource_refs=skill_body.resource_refs,
                status="draft",
            ),
            sk.name,
            [],
        )
    await db.flush()

    # -- workflows: the blueprint goes through what every saved blueprint does ------
    for wf in bundle.workflows:
        if not (wf.blueprint or {}).get("nodes"):
            raise AppError(
                "import_invalid_blueprint",
                status_code=400,
                detail=f"Workflow '{wf.name}' has no steps.",
            )
        blueprint = normalize_blueprint(_replace_ids(wf.blueprint, new_ids))
        await ensure_assignees_valid(db, blueprint, user=user, org_id=None)
        try:
            parsed = parse_blueprint(blueprint)
        except Exception:
            raise AppError(
                "import_invalid_blueprint",
                status_code=400,
                detail=f"Workflow '{wf.name}' has a blueprint that cannot be read.",
            ) from None
        resolution = await resolve_blueprint_references(parsed, db, user.id)
        warnings.extend(f"Workflow '{wf.name}': {w}" for w in resolution.warnings)
        needs = (["env"] if wf.env_keys else []) + (
            ["steps"] if "steps" in wf.needs_configuration else []
        )
        workflow = Workflow(
            id=new_ids[wf.ref],
            user_id=user.id,
            name=names.free("workflow", wf.name),
            icon=wf.icon,
            description=wf.description,
            blueprint=blueprint,
            input_schema=wf.input_schema,
            output_schema=wf.output_schema,
            status="draft",
        )
        if wf.env_keys:
            workflow.env_vars_blob = encrypt_credential(dict.fromkeys(wf.env_keys, ""))
        await add("workflow", actions.WORKFLOW_CREATE, "workflow", workflow, wf.name, needs)

    for item in bundle.omitted:
        warnings.append(
            f"The bundle was exported without a {item.type}"
            + (f" named '{item.name}'" if item.name else "")
            + " that its owner could not include."
        )

    await db.commit()
    return ImportResult(
        agent_id=agent.id,
        created=created,
        warnings=warnings,
        omitted=[o.model_dump() for o in bundle.omitted],
    )
