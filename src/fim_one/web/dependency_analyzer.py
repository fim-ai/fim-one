"""Dependency analyzer for Market Solutions.

Resolves the dependency tree of a Solution (agent, skill, workflow) and
extracts the credential schemas onboarding asks for.

Two readings of the same tree:

- :func:`resolve_dependencies_for`: what one user gets with a solution.
  Everything shown to a user or subscribed for them comes from here. A
  reference counts only while the owner of the resource that makes it can
  use its target (the rule a running agent or workflow step applies,
  ``core.assembly.visibility.usable_reference_ids``), and a dependency is
  named and handed to the user only when they own it or could subscribe to
  it themselves (``subscribable_clause``). The rest is a number.
- :func:`resolve_solution_dependencies`: every id the solution names,
  unchecked. Only for removing what an earlier subscription installed;
  never shown.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from fim_one.core.assembly.credentials import address_is_private
from fim_one.core.assembly.visibility import (
    ResourceKind,
    model_for,
    subscribable_clause,
    usable_reference_ids,
)
from fim_one.core.workflow.blueprint_v2 import node_type_of, sub_step_of

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

# Sensitive keyword fragments — env/header keys containing these (case-insensitive)
# are treated as secrets and rendered as password fields.
_SECRET_KEYWORDS = {"KEY", "SECRET", "TOKEN", "PASSWORD"}


@dataclass
class ContentDep:
    """Auto-subscribed dependency (KB, Skill) — no user action needed."""

    resource_type: str  # "knowledge_base" | "skill"
    resource_id: str
    resource_name: str
    # Where it is shared, and whether the user the manifest was read for
    # owns it. Not part of the response.
    org_id: str | None = None
    own: bool = False


@dataclass
class ConnectionDep:
    """Dependency requiring credential configuration (Connector, MCP Server)."""

    resource_type: str  # "connector" | "mcp_server"
    resource_id: str
    resource_name: str
    credential_schema: dict[str, Any]  # field definitions for the onboarding form
    allow_fallback: bool = False  # if True, owner's credentials are shared as fallback
    # MCP server only: fallback is off and its address may carry a credential,
    # so only its owner can connect and no credential of the subscriber's helps.
    address_private: bool = False
    # See :class:`ContentDep`.
    org_id: str | None = None
    own: bool = False


@dataclass
class DependencyManifest:
    """Complete dependency manifest for a Solution."""

    content_deps: list[ContentDep] = field(default_factory=list)
    connection_deps: list[ConnectionDep] = field(default_factory=list)
    # References left out of a manifest read for a user: ``type:id`` of what
    # the solution names but its author cannot use, or the user cannot
    # subscribe to. Only their number is disclosed.
    unavailable: set[str] = field(default_factory=set)

    def merge(self, other: DependencyManifest) -> None:
        """Merge another manifest into this one (for recursive resolution)."""
        self.content_deps.extend(other.content_deps)
        self.connection_deps.extend(other.connection_deps)
        self.unavailable |= other.unavailable

    def deduplicate(self) -> None:
        """Remove duplicate dependencies (same resource referenced multiple times)."""
        seen_content: set[str] = set()
        unique_content: list[ContentDep] = []
        for dep in self.content_deps:
            key = f"{dep.resource_type}:{dep.resource_id}"
            if key not in seen_content:
                seen_content.add(key)
                unique_content.append(dep)
        self.content_deps = unique_content

        seen_conn: set[str] = set()
        unique_conn: list[ConnectionDep] = []
        for conn_dep in self.connection_deps:
            key = f"{conn_dep.resource_type}:{conn_dep.resource_id}"
            if key not in seen_conn:
                seen_conn.add(key)
                unique_conn.append(conn_dep)
        self.connection_deps = unique_conn

    def to_dict(self) -> dict[str, Any]:
        """Serialize for API response."""
        return {
            "content_deps": [
                {
                    "resource_type": d.resource_type,
                    "resource_id": d.resource_id,
                    "resource_name": d.resource_name,
                }
                for d in self.content_deps
            ],
            "connection_deps": [
                {
                    "resource_type": d.resource_type,
                    "resource_id": d.resource_id,
                    "resource_name": d.resource_name,
                    "credential_schema": d.credential_schema,
                    "allow_fallback": d.allow_fallback,
                    "address_private": d.address_private,
                }
                for d in self.connection_deps
            ],
            "unavailable": len(self.unavailable),
        }


# ---------------------------------------------------------------------------
# Credential schema extraction
# ---------------------------------------------------------------------------


def extract_connector_credential_schema(connector: Any) -> dict[str, Any]:
    """Extract credential field definitions from a Connector's auth_type.

    Maps ``auth_type`` to the set of credential fields the subscriber must
    provide.  If the connector has a ``base_url``, it is included as an
    optional text field.  Additional keys found in ``auth_config`` are
    merged in as well.
    """
    auth_type: str = getattr(connector, "auth_type", "none") or "none"
    base_url: str | None = getattr(connector, "base_url", None)
    auth_config: dict[str, Any] | None = getattr(connector, "auth_config", None)

    schema: dict[str, dict[str, Any]] = {}

    if auth_type == "bearer":
        schema["api_key"] = {"type": "password", "label": "API Key", "required": True}
    elif auth_type == "basic":
        schema["username"] = {"type": "text", "label": "Username", "required": True}
        schema["password"] = {"type": "password", "label": "Password", "required": True}
    elif auth_type == "api_key":
        schema["api_key"] = {"type": "password", "label": "API Key", "required": True}
    elif auth_type == "oauth2":
        schema["client_id"] = {"type": "text", "label": "Client ID", "required": True}
        schema["client_secret"] = {
            "type": "password",
            "label": "Client Secret",
            "required": True,
        }
    # "none" → empty schema

    # Optional base_url field
    if base_url:
        schema["base_url"] = {
            "type": "text",
            "label": "Base URL",
            "required": False,
            "default": base_url,
        }

    # Incorporate any extra fields from auth_config
    if auth_config and isinstance(auth_config, dict):
        for key, value in auth_config.items():
            if key not in schema:
                is_secret = any(kw in key.upper() for kw in _SECRET_KEYWORDS)
                schema[key] = {
                    "type": "password" if is_secret else "text",
                    "label": key.replace("_", " ").title(),
                    "required": False,
                }

    return schema


def extract_mcp_credential_schema(server: Any) -> dict[str, Any]:
    """Extract credential field definitions from an MCP Server's env/headers config.

    Each key in ``env`` and ``headers`` becomes a credential field.  Keys
    whose names contain secret-like fragments (KEY, SECRET, TOKEN, PASSWORD)
    are rendered as password fields; all others are plain text.
    """
    env: dict[str, Any] | None = getattr(server, "env", None)
    headers: dict[str, Any] | None = getattr(server, "headers", None)

    schema: dict[str, dict[str, Any]] = {}

    if env and isinstance(env, dict):
        for key in env:
            is_secret = any(kw in key.upper() for kw in _SECRET_KEYWORDS)
            schema[key] = {
                "type": "password" if is_secret else "text",
                "label": key.replace("_", " ").title(),
                "required": True,
            }

    if headers and isinstance(headers, dict):
        for key in headers:
            if key not in schema:
                is_secret = any(kw in key.upper() for kw in _SECRET_KEYWORDS)
                schema[key] = {
                    "type": "password" if is_secret else "text",
                    "label": key.replace("_", " ").title(),
                    "required": True,
                }

    return schema


# ---------------------------------------------------------------------------
# Main resolver
# ---------------------------------------------------------------------------

# Node type string → list of (data_field, resource_type) to scan.
# Mirrors _REFERENCE_FIELDS from core/workflow/import_resolver.py but uses
# plain strings instead of the NodeType enum so we can operate on raw
# blueprint dicts without parsing into dataclass objects.
_WORKFLOW_NODE_REFS: dict[str, list[tuple[str, str]]] = {
    "AGENT": [("agent_id", "agent")],
    "CONNECTOR": [("connector_id", "connector")],
    "KNOWLEDGE_RETRIEVAL": [("kb_ids", "knowledge_base")],
    "MCP": [("server_id", "mcp_server")],
}

_KINDS: dict[str, ResourceKind] = {kind.value: kind for kind in ResourceKind}
_CONNECTION_KINDS = frozenset({ResourceKind.CONNECTOR, ResourceKind.MCP_SERVER})


async def _fetch_by_id(model_cls: Any, resource_id: str, db: AsyncSession) -> Any | None:
    """Fetch a single ORM instance by primary key, returning None if missing."""
    result: Any = await db.execute(select(model_cls).where(model_cls.id == resource_id))
    return result.scalar_one_or_none()


def _str_ids(value: Any) -> list[str]:
    """The ids in a field that holds one id or a list of them."""
    items = value if isinstance(value, list) else [value]
    return [item.strip() for item in items if isinstance(item, str) and item.strip()]


class _Walk:
    """One reading of a solution's dependency tree.

    With a *viewer_id* every reference is checked twice before it is named
    or followed: the owner of the resource that makes it must be able to
    use the target, and the viewer must own the target or be able to
    subscribe to it. With none, every id is followed as written.
    """

    def __init__(self, db: AsyncSession, viewer_id: str | None) -> None:
        self.db = db
        self.viewer_id = viewer_id
        self.manifest = DependencyManifest()
        # Solutions already expanded: a skill may name an agent that uses it.
        self._expanded: set[tuple[ResourceKind, str]] = set()
        self._modules: dict[ResourceKind, bool] = {}

    async def _module_on(self, kind: ResourceKind) -> bool:
        if kind not in self._modules:
            from fim_one.web.services.feature_flags import resource_module_enabled

            self._modules[kind] = await resource_module_enabled(self.db, kind.value)
        return self._modules[kind]

    async def _take(self, kind: ResourceKind, ref_id: str, owner_id: str | None) -> Any | None:
        """The row a reference of a resource of *owner_id* leads to, or ``None``.

        ``None`` under a viewer is counted, whatever the reason and whether
        or not the id exists: the count says nothing about a resource.
        """
        model = model_for(kind)
        if self.viewer_id is None:
            return await _fetch_by_id(model, ref_id, self.db)
        row = None
        if owner_id and ref_id in await usable_reference_ids(self.db, kind, owner_id, [ref_id]):
            row = await _fetch_by_id(model, ref_id, self.db)
        if row is not None and kind is not ResourceKind.KNOWLEDGE_BASE:
            # A knowledge base is never subscribed to: it is used on its
            # owner's access, which the check above established.
            if row.user_id != self.viewer_id and not (
                await self._module_on(kind)
                and (
                    await self.db.execute(
                        select(model.id).where(
                            model.id == ref_id, subscribable_clause(model, self.viewer_id)
                        )
                    )
                ).first()
                is not None
            ):
                row = None
        if row is None:
            self.manifest.unavailable.add(f"{kind.value}:{ref_id}")
        return row

    async def _reference(self, kind: ResourceKind, ref_id: str, owner_id: str | None) -> None:
        """Name one reference in the manifest, and follow it when it is a solution."""
        row = await self._take(kind, ref_id, owner_id)
        if row is None:
            return
        org_id = getattr(row, "org_id", None)
        own = self.viewer_id is not None and getattr(row, "user_id", None) == self.viewer_id
        if kind is ResourceKind.KNOWLEDGE_BASE and self.viewer_id is not None and not own:
            # Used on its owner's access: nothing for the viewer to obtain,
            # and not theirs to be told the name of.
            return
        if kind is ResourceKind.CONNECTOR:
            self.manifest.connection_deps.append(
                ConnectionDep(
                    resource_type=kind.value,
                    resource_id=row.id,
                    resource_name=row.name,
                    credential_schema=extract_connector_credential_schema(row),
                    allow_fallback=getattr(row, "allow_fallback", False),
                    org_id=org_id,
                    own=own,
                )
            )
            return
        if kind is ResourceKind.MCP_SERVER:
            self.manifest.connection_deps.append(
                ConnectionDep(
                    resource_type=kind.value,
                    resource_id=row.id,
                    resource_name=row.name,
                    credential_schema=extract_mcp_credential_schema(row),
                    allow_fallback=getattr(row, "allow_fallback", False),
                    address_private=address_is_private(row),
                    org_id=org_id,
                    own=own,
                )
            )
            return
        self.manifest.content_deps.append(
            ContentDep(
                resource_type=kind.value,
                resource_id=row.id,
                resource_name=row.name,
                org_id=org_id,
                own=own,
            )
        )
        await self.expand(kind, row)

    async def expand(self, kind: ResourceKind, row: Any) -> None:
        """Follow what *row* (an agent, a skill or a workflow) references."""
        if (kind, row.id) in self._expanded:
            return
        self._expanded.add((kind, row.id))
        owner_id: str | None = getattr(row, "user_id", None)
        for ref_kind, ref_id in _references_of(kind, row):
            await self._reference(ref_kind, ref_id, owner_id)


def _references_of(kind: ResourceKind, row: Any) -> list[tuple[ResourceKind, str]]:
    """Every ``(kind, id)`` *row* names, in the order the manifest lists them."""
    refs: list[tuple[ResourceKind, str]] = []
    if kind is ResourceKind.AGENT:
        for attr, ref_kind in (
            ("kb_ids", ResourceKind.KNOWLEDGE_BASE),
            ("connector_ids", ResourceKind.CONNECTOR),
            ("skill_ids", ResourceKind.SKILL),
            ("mcp_server_ids", ResourceKind.MCP_SERVER),
        ):
            refs.extend((ref_kind, ref_id) for ref_id in _str_ids(getattr(row, attr, None) or []))
    elif kind is ResourceKind.SKILL:
        # ``resource_refs``: ``{"type": "<resource_type>", "id": "<uuid>", ...}``.
        for ref in getattr(row, "resource_refs", None) or []:
            if not isinstance(ref, dict):
                continue
            named = _SKILL_REF_KINDS.get(str(ref.get("type")))
            ref_id = ref.get("id")
            if named is not None and isinstance(ref_id, str) and ref_id:
                refs.append((named, ref_id))
    elif kind is ResourceKind.WORKFLOW:
        blueprint = getattr(row, "blueprint", None)
        nodes = blueprint.get("nodes", []) if isinstance(blueprint, dict) else []
        for node in nodes:
            if not isinstance(node, dict):
                continue
            data = node.get("data", {})
            if not isinstance(data, dict):
                continue
            resolved_type = node_type_of(node)
            if resolved_type is None:
                continue
            # A step that runs another step depends on what that step uses.
            held = sub_step_of(node)
            if held is not None:
                resolved_type, data = held
            for field_name, resource_type in _WORKFLOW_NODE_REFS.get(resolved_type.value, []):
                refs.extend(
                    (_KINDS[resource_type], ref_id) for ref_id in _str_ids(data.get(field_name))
                )
    return refs


#: The resource types a skill's ``resource_refs`` entry may name.
SKILL_REF_TYPES: tuple[str, ...] = ("connector", "knowledge_base", "mcp_server", "agent")
_SKILL_REF_KINDS: dict[str, ResourceKind] = {t: _KINDS[t] for t in SKILL_REF_TYPES}


async def _resolve(
    solution_type: str, solution_id: str, db: AsyncSession, viewer_id: str | None
) -> DependencyManifest:
    kind = _KINDS.get(solution_type)
    if kind not in (ResourceKind.AGENT, ResourceKind.SKILL, ResourceKind.WORKFLOW):
        logger.warning("Unknown solution type %r for dependency resolution", solution_type)
        return DependencyManifest()
    walk = _Walk(db, viewer_id)
    row = await _fetch_by_id(model_for(kind), solution_id, db)
    if row is not None:
        await walk.expand(kind, row)
    walk.manifest.deduplicate()
    return walk.manifest


async def resolve_dependencies_for(
    solution_type: str,
    solution_id: str,
    db: AsyncSession,
    *,
    viewer_id: str,
) -> DependencyManifest:
    """What *viewer_id* gets with a solution: its dependencies as that user may have them.

    The caller has established that the viewer owns the solution or may
    subscribe to it. Below it, a reference is listed (and followed) only
    when the owner of the resource that makes it can use the target, and
    the viewer owns the target or could subscribe to it directly at this
    moment. Every other reference is counted in ``unavailable`` and nothing
    else of it is returned. A knowledge base is never subscribed to: it is
    listed for the viewer who owns it, and otherwise neither listed nor
    counted while the resource that uses it may.
    """
    return await _resolve(solution_type, solution_id, db, viewer_id)


async def resolve_solution_dependencies(
    solution_type: str,
    solution_id: str,
    db: AsyncSession,
) -> DependencyManifest:
    """Every resource a Solution names, as written, with no access check.

    For removing what a subscription installed (the unsubscribe cascade).
    Not for anything shown to a user or subscribed for them: that is
    :func:`resolve_dependencies_for`.

    Parameters
    ----------
    solution_type:
        One of ``"agent"``, ``"skill"``, ``"workflow"``.
    solution_id:
        The primary-key ID of the solution resource.
    db:
        An async database session.
    """
    return await _resolve(solution_type, solution_id, db, None)
