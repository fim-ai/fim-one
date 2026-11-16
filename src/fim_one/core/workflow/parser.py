"""Blueprint parser — JSON to dataclasses, validation, topological sort."""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Any

from .blueprint_v2 import NODE_TYPES_BY_NAME, node_type_of
from .types import (
    ErrorStrategy,
    NodeType,
    WorkflowBlueprint,
    WorkflowEdgeDef,
    WorkflowNodeDef,
    default_timeout_ms,
)


class BlueprintValidationError(ValueError):
    """Raised when a blueprint fails structural validation."""


@dataclass
class BlueprintWarning:
    """Non-fatal validation issue (blueprint can still be saved/executed)."""

    node_id: str | None
    code: str
    message: str


def resolve_node_type(raw_node: dict[str, Any]) -> NodeType:
    """The engine type of a v2 node; raises for anything else.

    Only v2 type names (``start``, ``llm``, ``conditionBranch`` ...) are
    accepted. Older spellings are rewritten by
    :func:`fim_one.core.workflow.blueprint_v2.upgrade_blueprint` before a
    blueprint is stored.
    """
    node_type = node_type_of(raw_node)
    if node_type is None:
        raise BlueprintValidationError(
            f"Unknown node type: '{raw_node.get('type')}'. "
            f"Valid types: {sorted(NODE_TYPES_BY_NAME)}"
        )
    return node_type


def parse_error_strategy(raw: Any) -> ErrorStrategy:
    """A node's ``error_strategy``; absent means stop the workflow."""
    if raw is None or raw == "":
        return ErrorStrategy.STOP_WORKFLOW
    try:
        return ErrorStrategy(raw)
    except ValueError:
        raise BlueprintValidationError(
            f"Unknown error_strategy: '{raw}'. "
            f"Valid values: {[e.value for e in ErrorStrategy]}"
        ) from None


def parse_blueprint(raw: dict[str, Any]) -> WorkflowBlueprint:
    """Parse a raw blueprint dict into a validated ``WorkflowBlueprint``.

    Performs structural validation:
    - Exactly 1 Start node
    - At least 1 End node
    - All edge references point to valid node IDs
    - No cycles in the graph

    Parameters
    ----------
    raw:
        The raw blueprint JSON (``{nodes, edges, viewport}``).

    Returns
    -------
    WorkflowBlueprint
        Parsed and validated blueprint ready for execution.

    Raises
    ------
    BlueprintValidationError
        If the blueprint fails validation.
    """
    raw_nodes = raw.get("nodes", [])
    raw_edges = raw.get("edges", [])
    viewport = raw.get("viewport", {})

    if not raw_nodes:
        raise BlueprintValidationError("Blueprint has no nodes")

    # Parse nodes
    nodes: list[WorkflowNodeDef] = []
    node_ids: set[str] = set()
    start_count = 0
    end_count = 0

    for n in raw_nodes:
        node_id = n.get("id", "")
        if not node_id:
            raise BlueprintValidationError("Node is missing 'id' field")
        if node_id in node_ids:
            raise BlueprintValidationError(f"Duplicate node ID: '{node_id}'")
        node_ids.add(node_id)

        node_data = n.get("data", {}) or {}
        node_type = resolve_node_type(n)

        if node_type == NodeType.START:
            start_count += 1
        elif node_type == NodeType.END:
            end_count += 1

        error_strategy = parse_error_strategy(node_data.get("error_strategy"))

        # Parse optional per-node timeout
        timeout_ms = parse_timeout_ms(node_data.get("timeout_ms"), node_type)

        nodes.append(
            WorkflowNodeDef(
                id=node_id,
                type=node_type,
                data=node_data,
                position=n.get("position", {}),
                error_strategy=error_strategy,
                timeout_ms=timeout_ms,
            )
        )

    if start_count == 0:
        raise BlueprintValidationError("Blueprint must have exactly 1 Start node")
    if start_count > 1:
        raise BlueprintValidationError(
            f"Blueprint must have exactly 1 Start node, found {start_count}"
        )
    if end_count == 0:
        raise BlueprintValidationError("Blueprint must have at least 1 End node")

    # Parse edges
    edges: list[WorkflowEdgeDef] = []
    for e in raw_edges:
        source = e.get("source", "")
        target = e.get("target", "")
        if not source or not target:
            raise BlueprintValidationError("Edge is missing 'source' or 'target'")
        if source not in node_ids:
            raise BlueprintValidationError(
                f"Edge source '{source}' references unknown node"
            )
        if target not in node_ids:
            raise BlueprintValidationError(
                f"Edge target '{target}' references unknown node"
            )

        source_handle = e.get("sourceHandle")
        target_handle = e.get("targetHandle")
        # Build a collision-safe auto-ID when the edge dict has no explicit ID.
        # Including handles prevents duplicates when multiple edges connect the
        # same source/target pair (e.g. condition nodes with different handles).
        if e.get("id"):
            edge_id = e["id"]
        else:
            sh = source_handle or ""
            th = target_handle or ""
            edge_id = f"{source}:{sh}->{target}:{th}"

        edges.append(
            WorkflowEdgeDef(
                id=edge_id,
                source=source,
                target=target,
                source_handle=source_handle,
                target_handle=target_handle,
            )
        )

    # Cycle detection via topological sort
    _check_no_cycles(nodes, edges)

    return WorkflowBlueprint(nodes=nodes, edges=edges, viewport=viewport)


def parse_timeout_ms(raw_timeout: Any, node_type: NodeType) -> int:
    """Return a node's timeout in ms, falling back to its type's default."""
    default = default_timeout_ms(node_type)
    if raw_timeout is None:
        return default
    try:
        timeout_ms = int(raw_timeout)
    except (TypeError, ValueError):
        return default
    return timeout_ms if timeout_ms > 0 else default


def _check_no_cycles(
    nodes: list[WorkflowNodeDef], edges: list[WorkflowEdgeDef]
) -> None:
    """Kahn's algorithm for cycle detection."""
    in_degree: dict[str, int] = {n.id: 0 for n in nodes}
    adjacency: dict[str, list[str]] = defaultdict(list)

    for edge in edges:
        adjacency[edge.source].append(edge.target)
        in_degree[edge.target] = in_degree.get(edge.target, 0) + 1

    queue = deque(nid for nid, deg in in_degree.items() if deg == 0)
    visited_count = 0

    while queue:
        nid = queue.popleft()
        visited_count += 1
        for neighbor in adjacency.get(nid, []):
            in_degree[neighbor] -= 1
            if in_degree[neighbor] == 0:
                queue.append(neighbor)

    if visited_count != len(nodes):
        raise BlueprintValidationError(
            "Blueprint contains a cycle — workflows must be acyclic (DAG)"
        )


def topological_sort(blueprint: WorkflowBlueprint) -> list[str]:
    """Return node IDs in topological execution order.

    Parameters
    ----------
    blueprint:
        A validated workflow blueprint.

    Returns
    -------
    list[str]
        Node IDs ordered so that every node appears after all its predecessors.
    """
    in_degree: dict[str, int] = {n.id: 0 for n in blueprint.nodes}
    adjacency: dict[str, list[str]] = defaultdict(list)

    for edge in blueprint.edges:
        adjacency[edge.source].append(edge.target)
        in_degree[edge.target] = in_degree.get(edge.target, 0) + 1

    queue = deque(
        sorted(nid for nid, deg in in_degree.items() if deg == 0)
    )
    result: list[str] = []

    while queue:
        nid = queue.popleft()
        result.append(nid)
        for neighbor in sorted(adjacency.get(nid, [])):
            in_degree[neighbor] -= 1
            if in_degree[neighbor] == 0:
                queue.append(neighbor)

    return result


def validate_blueprint(blueprint: WorkflowBlueprint) -> list[BlueprintWarning]:
    """Return non-fatal warnings about a parsed blueprint.

    These don't prevent saving or execution but indicate potential problems:
    - Disconnected nodes (no incoming or outgoing edges)
    - End node unreachable from Start
    - Condition/classifier nodes with no conditions defined
    - Nodes with empty required fields
    """
    warnings: list[BlueprintWarning] = []
    node_index = {n.id: n for n in blueprint.nodes}

    # Build in/out edge sets
    has_incoming: set[str] = set()
    has_outgoing: set[str] = set()
    for edge in blueprint.edges:
        has_outgoing.add(edge.source)
        has_incoming.add(edge.target)

    # Check disconnected nodes
    for node in blueprint.nodes:
        if node.type == NodeType.START:
            if node.id not in has_outgoing:
                warnings.append(BlueprintWarning(
                    node_id=node.id,
                    code="start_no_outgoing",
                    message="Start node has no outgoing connections",
                ))
        elif node.type == NodeType.END:
            if node.id not in has_incoming:
                warnings.append(BlueprintWarning(
                    node_id=node.id,
                    code="end_no_incoming",
                    message="End node has no incoming connections",
                ))
        else:
            if node.id not in has_incoming and node.id not in has_outgoing:
                warnings.append(BlueprintWarning(
                    node_id=node.id,
                    code="disconnected_node",
                    message=f"Node '{node.id}' has no connections",
                ))

    # Check reachability: Start → End via BFS
    start_node = next((n for n in blueprint.nodes if n.type == NodeType.START), None)
    end_nodes = {n.id for n in blueprint.nodes if n.type == NodeType.END}
    if start_node and end_nodes:
        adjacency: dict[str, list[str]] = defaultdict(list)
        for edge in blueprint.edges:
            adjacency[edge.source].append(edge.target)

        # BFS from start
        reachable: set[str] = set()
        queue = deque([start_node.id])
        while queue:
            nid = queue.popleft()
            if nid in reachable:
                continue
            reachable.add(nid)
            for neighbor in adjacency.get(nid, []):
                queue.append(neighbor)

        unreachable_ends = end_nodes - reachable
        for end_id in unreachable_ends:
            warnings.append(BlueprintWarning(
                node_id=end_id,
                code="end_unreachable",
                message=f"End node '{end_id}' is not reachable from Start",
            ))

    # Node-specific checks
    for node in blueprint.nodes:
        if node.type == NodeType.CONDITION_BRANCH:
            conditions = node.data.get("conditions", [])
            if not conditions:
                warnings.append(BlueprintWarning(
                    node_id=node.id,
                    code="empty_conditions",
                    message="Condition branch has no conditions defined",
                ))
        elif node.type == NodeType.LLM:
            prompt = node.data.get("prompt_template", "")
            if not prompt:
                warnings.append(BlueprintWarning(
                    node_id=node.id,
                    code="empty_prompt",
                    message="LLM node has no prompt template",
                ))
        elif node.type == NodeType.HUMAN_INTERVENTION:
            prompt_msg = node.data.get("prompt_message", "")
            if not prompt_msg:
                warnings.append(BlueprintWarning(
                    node_id=node.id,
                    code="empty_prompt_message",
                    message="Human intervention node has no review prompt",
                ))
        elif node.type == NodeType.HTTP_REQUEST:
            if not str(node.data.get("url") or "").strip():
                warnings.append(BlueprintWarning(
                    node_id=node.id,
                    code="missing_url",
                    message="HTTP Request node has no URL",
                ))
        elif node.type == NodeType.ITERATION:
            if not str(node.data.get("items") or "").strip():
                warnings.append(BlueprintWarning(
                    node_id=node.id,
                    code="missing_items",
                    message="Batch node has no list to work through",
                ))
            if not isinstance(node.data.get("step"), dict):
                warnings.append(BlueprintWarning(
                    node_id=node.id,
                    code="missing_step",
                    message="Batch node has no step to run for each item",
                ))
        elif node.type == NodeType.VARIABLE_AGGREGATOR:
            if not node.data.get("sources"):
                warnings.append(BlueprintWarning(
                    node_id=node.id,
                    code="missing_sources",
                    message="Variable Aggregator node has no variables to read",
                ))
        elif node.type == NodeType.TEXT_PROCESS:
            if not str(node.data.get("input") or "").strip():
                warnings.append(BlueprintWarning(
                    node_id=node.id,
                    code="missing_input",
                    message="Text node has no input",
                ))
        elif node.type == NodeType.INTENT_CLASSIFIER:
            if not node.data.get("intents"):
                warnings.append(BlueprintWarning(
                    node_id=node.id,
                    code="empty_intents",
                    message="Intent node has no intents defined",
                ))
            if not str(node.data.get("query_template") or "").strip():
                warnings.append(BlueprintWarning(
                    node_id=node.id,
                    code="empty_query",
                    message="Intent node has no text to classify",
                ))
        elif node.type == NodeType.LOOP:
            if not isinstance(node.data.get("step"), dict):
                warnings.append(BlueprintWarning(
                    node_id=node.id,
                    code="missing_step",
                    message="Loop node has no step to run",
                ))
        elif node.type == NodeType.MCP:
            if not node.data.get("server_id"):
                warnings.append(BlueprintWarning(
                    node_id=node.id,
                    code="missing_server_id",
                    message="MCP node has no server selected",
                ))
            if not node.data.get("tool_name"):
                warnings.append(BlueprintWarning(
                    node_id=node.id,
                    code="missing_tool_name",
                    message="MCP node has no tool selected",
                ))

    return warnings
