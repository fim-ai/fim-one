"""Node types an instance can switch off.

Human Intervention (approval) nodes wait by polling inside the server
process: a restart loses the wait, and the wait counts against the run's
time limit. Until approvals are reworked into a durable pause, an instance
accepts the node only when ``WORKFLOW_HUMAN_INTERVENTION_ENABLED`` is set.

With the switch off:

- a blueprint containing the node is refused wherever one is written
  (:func:`disabled_node_errors` gives the field-level errors);
- workflows stored earlier still load, so their author can remove the node;
- a run of such a workflow is refused before it starts
  (:func:`has_disabled_node`).

HTTP Request steps send requests to addresses the workflow's author
chooses. An instance that does not want that sets
``WORKFLOW_HTTP_REQUEST_ENABLED=false`` (the step is on by default). The
step is then refused wherever a blueprint is written, on the canvas or
held by a Batch or Loop step, and a workflow stored earlier still runs up
to the step, which fails saying why (:data:`HTTP_REQUEST_DISABLED_DETAIL`).
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from typing import Any

from .blueprint_v2 import node_type_of, sub_step_of
from .types import NodeType, WorkflowNodeDef

ENV_HUMAN_INTERVENTION = "WORKFLOW_HUMAN_INTERVENTION_ENABLED"
ENV_HTTP_REQUEST = "WORKFLOW_HTTP_REQUEST_ENABLED"

#: Error code of both the save-time and the run-start refusal.
HUMAN_INTERVENTION_DISABLED = "human_intervention_disabled"
#: Error code of the save-time refusal of an HTTP Request step.
HTTP_REQUEST_DISABLED = "http_request_disabled"

HUMAN_INTERVENTION_DISABLED_DETAIL = (
    "This workflow contains a Human Intervention step, which is switched off "
    "on this instance. Remove the step, or ask an administrator to enable it."
)
#: What an HTTP Request step fails with when it is reached while switched off.
HTTP_REQUEST_DISABLED_DETAIL = (
    "HTTP Request steps are switched off on this instance; the request was not "
    "sent. Remove the step, or ask an administrator to enable it."
)

_ON = ("1", "true", "yes", "on")
_OFF = ("0", "false", "no", "off")


def human_intervention_enabled() -> bool:
    """Whether this instance accepts Human Intervention nodes (default: no)."""
    return os.environ.get(ENV_HUMAN_INTERVENTION, "").strip().lower() in _ON


def http_request_enabled() -> bool:
    """Whether this instance accepts HTTP Request steps (default: yes)."""
    return os.environ.get(ENV_HTTP_REQUEST, "").strip().lower() not in _OFF


def disabled_node_errors(blueprint: Any) -> list[dict[str, Any]]:
    """Field-level errors for switched-off nodes in a v2 blueprint dict.

    Same entry shape as ``BlueprintSchemaError.errors`` (``loc``,
    ``node_id``, ``message``) plus the node's ``label`` and the refusal's
    ``code``. Empty when every node type in the blueprint is enabled.
    """
    if not isinstance(blueprint, dict):
        return []
    no_approvals = not human_intervention_enabled()
    no_http = not http_request_enabled()
    if not (no_approvals or no_http):
        return []
    nodes = blueprint.get("nodes")
    errors: list[dict[str, Any]] = []
    for index, node in enumerate(nodes if isinstance(nodes, list) else []):
        node_type = node_type_of(node)
        held = sub_step_of(node)
        if no_approvals and node_type == NodeType.HUMAN_INTERVENTION:
            code, loc, what = HUMAN_INTERVENTION_DISABLED, "type", "Human Intervention step"
        elif no_http and node_type == NodeType.HTTP_REQUEST:
            code, loc, what = HTTP_REQUEST_DISABLED, "type", "HTTP Request step"
        elif no_http and held is not None and held[0] == NodeType.HTTP_REQUEST:
            code, loc = HTTP_REQUEST_DISABLED, "data.step.type"
            what = "The HTTP Request step held by"
        else:
            continue
        data = node.get("data")
        label = (data.get("label") if isinstance(data, dict) else None) or node.get("id")
        errors.append(
            {
                "loc": f"nodes.{index}.{loc}",
                "node_id": node.get("id"),
                "label": label,
                "code": code,
                "message": f"{what} '{label}' is switched off on this instance",
            }
        )
    return errors


def has_disabled_node(nodes: Iterable[WorkflowNodeDef]) -> bool:
    """Whether a parsed blueprint contains a node a run is refused for.

    Only Human Intervention: a switched-off HTTP Request step does not
    stop the run from starting, it fails when the run reaches it.
    """
    if human_intervention_enabled():
        return False
    return any(node.type == NodeType.HUMAN_INTERVENTION for node in nodes)
