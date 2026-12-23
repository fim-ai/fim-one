"""Workflow blueprint v2: the one contract between the canvas and the engine.

A v2 blueprint is ``{schema_version: 2, nodes, edges, viewport, variables?}``.
Each node is ``{id, type, position, data}`` where ``type`` is the editor's
React Flow key (``start``, ``llm``, ``conditionBranch`` ...) and ``data`` is
validated by that type's model below. The engine (``parser.py``,
``nodes.py``) reads only these names.

Older blueprints spelled node types three ways (``conditionBranch``,
``CONDITION_BRANCH``, a ``data.type`` with ``custom`` on the node) and used
field aliases (``prompt``, ``query``, ``kb_id``, ``knowledge_base_id``,
``action``). :func:`upgrade_blueprint` rewrites those into v2. It is used
by the one-time data migration and at the API boundary (save, import,
templates); nothing downstream accepts the old spellings.

The TypeScript types in ``frontend/src/types/workflow-blueprint.generated.ts``
are generated from these models by ``scripts/gen_workflow_types.py``.
"""

from __future__ import annotations

import copy
import re
from typing import Annotated, Any, Final, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
)

from .limits import (
    AGGREGATOR_MAX_SOURCES,
    BATCH_MAX_CONCURRENCY,
    HTTP_DEFAULT_RESPONSE_BYTES,
    HTTP_DEFAULT_TIMEOUT_SECONDS,
    HTTP_MAX_HEADERS,
    HTTP_MAX_RESPONSE_BYTES,
    HTTP_MAX_TIMEOUT_SECONDS,
    HTTP_RESERVED_HEADERS,
    INTENT_MAX_DESCRIPTION_CHARS,
    INTENT_MAX_INSTRUCTIONS_CHARS,
    INTENT_MAX_INTENTS,
    INTENT_MAX_NAME_CHARS,
    LOOP_DEFAULT_ITERATIONS,
    LOOP_MAX_ITERATIONS,
    TEXT_MAX_CHARS,
)
from .types import NodeType
from .variable_store import VARIABLE_REFERENCE

SCHEMA_VERSION: Final = 2

# v2 node type name (the editor's React Flow key) for every engine node type.
NODE_TYPE_NAMES: dict[NodeType, str] = {
    NodeType.START: "start",
    NodeType.END: "end",
    NodeType.LLM: "llm",
    NodeType.CONDITION_BRANCH: "conditionBranch",
    NodeType.AGENT: "agent",
    NodeType.KNOWLEDGE_RETRIEVAL: "knowledgeRetrieval",
    NodeType.CONNECTOR: "connector",
    NodeType.HUMAN_INTERVENTION: "humanIntervention",
    NodeType.MCP: "mcp",
    NodeType.HTTP_REQUEST: "httpRequest",
    NodeType.ITERATION: "iteration",
    NodeType.VARIABLE_AGGREGATOR: "variableAggregator",
    NodeType.TEXT_PROCESS: "textProcess",
    NodeType.INTENT_CLASSIFIER: "intentClassifier",
    NodeType.LOOP: "loop",
}
NODE_TYPES_BY_NAME: dict[str, NodeType] = {v: k for k, v in NODE_TYPE_NAMES.items()}


def node_type_of(raw_node: Any) -> NodeType | None:
    """The engine type of a v2 node dict, or ``None`` if it is not one."""
    if not isinstance(raw_node, dict):
        return None
    name = raw_node.get("type")
    return NODE_TYPES_BY_NAME.get(name) if isinstance(name, str) else None


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class NodeDataBase(BaseModel):
    """Fields every node may carry. Unknown keys (editor-only state such as
    ``note`` or ``collapsed``) are kept as they are."""

    model_config = ConfigDict(extra="allow")

    label: str | None = None
    output_variable: str | None = None
    error_strategy: Literal["stop_workflow", "continue", "fail_branch"] = "stop_workflow"
    timeout_ms: int | None = Field(default=None, gt=0)
    retry_count: int = Field(default=0, ge=0)
    retry_delay_ms: int = Field(default=1000, ge=0)


class StartVariable(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str
    type: str = "string"
    default_value: Any = None
    required: bool = False
    description: str | None = None


class StartNodeData(NodeDataBase):
    variables: list[StartVariable] = Field(default_factory=list)
    # Check a run's inputs against ``variables`` before any step starts and
    # hand them on in their declared types (``core/workflow/run_inputs.py``).
    # Off for workflows saved before the switch existed.
    validate_inputs: bool = False
    input_schema: dict[str, Any] | None = None


class EndNodeData(NodeDataBase):
    output_mapping: dict[str, str] = Field(default_factory=dict)
    output_schema: dict[str, Any] | None = None


class LLMNodeData(NodeDataBase):
    prompt_template: str = ""
    system_prompt: str = ""
    temperature: float | None = None
    max_tokens: int | None = Field(default=None, gt=0)


class BranchCondition(BaseModel):
    """One branch. Its edge leaves the node on handle ``condition-{id}``."""

    model_config = ConfigDict(extra="allow")

    id: str
    label: str = ""
    expression: str | None = None
    variable: str | None = None
    operator: str | None = None
    value: Any = None
    llm_prompt: str | None = None


class ConditionBranchNodeData(NodeDataBase):
    mode: Literal["expression", "llm"] = "expression"
    conditions: list[BranchCondition] = Field(default_factory=list)
    default_handle: str = "source-default"
    default_branch_label: str | None = None
    llm_prompt: str | None = None


class AgentNodeData(NodeDataBase):
    agent_id: str = ""
    prompt_template: str = ""


class KnowledgeRetrievalNodeData(NodeDataBase):
    kb_ids: list[str] = Field(default_factory=list)
    query_template: str = ""
    top_k: int = Field(default=5, gt=0)


class ConnectorNodeData(NodeDataBase):
    """``action_id`` is the id of one of an API connector's actions. For a
    database connector it names the operation: ``list_tables``,
    ``describe_table`` (``parameters.table_name``) or ``query``
    (``parameters.sql``)."""

    connector_id: str = ""
    action_id: str = ""
    parameters: dict[str, Any] = Field(default_factory=dict)


class HumanInterventionNodeData(NodeDataBase):
    title: str = "Approval required"
    description: str = ""
    prompt_message: str = ""
    assignee: str = ""
    timeout_hours: float = Field(default=24.0, gt=0)
    poll_interval_seconds: float = Field(default=5.0, gt=0)


class MCPNodeData(NodeDataBase):
    server_id: str = ""
    tool_name: str = ""
    parameters: dict[str, Any] = Field(default_factory=dict)


# A header whose name says it carries a secret. Its value may not be
# written into the blueprint as plain text: it has to come from a variable
# (``{{env.API_TOKEN}}``, an input), so the secret is stored encrypted with
# the workflow's environment variables, or supplied by whoever runs it.
_SECRET_HEADER_NAME = re.compile(
    r"(?:^|[-_])(?:auth|authorization|cookie|token|secret|password|passwd|credentials?"
    r"|signature|apikey)(?:$|[-_])|api[-_]?key|access[-_]?key|auth[-_]?key|secret[-_]?key",
    re.IGNORECASE,
)
_HEADER_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
# The password of a URL's user-info (``//user:password@host``). Only in the
# address itself: a URL quoted in the path or the query is not looked at.
# The user-info runs to the last ``@`` before the path, as HTTP clients
# read it, and the password from its first ``:``.
_URL_PASSWORD = re.compile(r"^[^/?#]*://[^/?#:]*:([^/?#]*)@")


def is_secret_header(name: str) -> bool:
    """Whether a header of this name is taken to carry a secret."""
    return bool(_SECRET_HEADER_NAME.search(name))


class HttpHeader(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    value: str = ""

    @field_validator("name")
    @classmethod
    def _name_is_a_header_name(cls, name: str) -> str:
        if not _HEADER_NAME.fullmatch(name):
            raise ValueError("is not a valid HTTP header name")
        if name.lower() in HTTP_RESERVED_HEADERS:
            raise ValueError(
                f"the '{name}' header is set by the step itself (from the address and "
                "the body) and may not be given"
            )
        return name

    @field_validator("value")
    @classmethod
    def _secret_comes_from_a_variable(cls, value: str, info: ValidationInfo) -> str:
        if "\r" in value or "\n" in value:
            raise ValueError("may not contain a line break")
        name = info.data.get("name")
        if (
            isinstance(name, str)
            and is_secret_header(name)
            and value.strip()
            and not VARIABLE_REFERENCE.search(value)
        ):
            raise ValueError(
                f"the '{name}' header carries a secret and may not be saved as plain "
                "text: store the secret as a workflow environment variable and refer "
                "to it, for example {{env.API_TOKEN}}"
            )
        return value


class HttpRequestNodeData(NodeDataBase):
    """One HTTP request. ``url``, header values and ``body`` are templates."""

    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"] = "GET"
    url: str = ""
    headers: list[HttpHeader] = Field(default_factory=list, max_length=HTTP_MAX_HEADERS)
    body: str = ""
    timeout_seconds: float = Field(
        default=HTTP_DEFAULT_TIMEOUT_SECONDS, gt=0, le=HTTP_MAX_TIMEOUT_SECONDS
    )
    max_response_bytes: int = Field(
        default=HTTP_DEFAULT_RESPONSE_BYTES, gt=0, le=HTTP_MAX_RESPONSE_BYTES
    )
    follow_redirects: bool = True
    # A 4xx or 5xx answer fails the step (so its retries and error strategy
    # apply). Off: the answer is the step's output whatever its status.
    fail_on_error_status: bool = True

    @field_validator("headers")
    @classmethod
    def _each_header_once(cls, headers: list[HttpHeader]) -> list[HttpHeader]:
        seen: set[str] = set()
        for header in headers:
            if header.name.lower() in seen:
                raise ValueError(
                    f"the '{header.name}' header is given more than once (header names "
                    "are not case-sensitive)"
                )
            seen.add(header.name.lower())
        return headers

    @field_validator("url")
    @classmethod
    def _url_is_http(cls, url: str) -> str:
        written = url.strip()
        # The password itself has to come from a variable: a variable for
        # the user name beside a password typed in does not make it one.
        password = _URL_PASSWORD.match(written)
        if password and password.group(1) and not VARIABLE_REFERENCE.search(password.group(1)):
            raise ValueError(
                "may not contain a password as plain text: store it as a workflow "
                "environment variable and refer to it, for example {{env.API_PASSWORD}}"
            )
        if not written or written.startswith("{{"):
            return url
        if not written.lower().startswith(("http://", "https://")):
            raise ValueError("must start with http:// or https://")
        return url


# -- Steps that run another step ----------------------------------------------
#
# A Batch step holds the one step it runs for each item, as ``{type, data}``
# with the data model of that step type. Steps that wait for a person, that
# branch, or that hold a step themselves cannot be held.


class _SubStepBase(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LLMSubStep(_SubStepBase):
    type: Literal["llm"]
    data: LLMNodeData = Field(default_factory=LLMNodeData)


class AgentSubStep(_SubStepBase):
    type: Literal["agent"]
    data: AgentNodeData = Field(default_factory=AgentNodeData)


class KnowledgeRetrievalSubStep(_SubStepBase):
    type: Literal["knowledgeRetrieval"]
    data: KnowledgeRetrievalNodeData = Field(default_factory=KnowledgeRetrievalNodeData)


class ConnectorSubStep(_SubStepBase):
    type: Literal["connector"]
    data: ConnectorNodeData = Field(default_factory=ConnectorNodeData)


class MCPSubStep(_SubStepBase):
    type: Literal["mcp"]
    data: MCPNodeData = Field(default_factory=MCPNodeData)


class HttpRequestSubStep(_SubStepBase):
    type: Literal["httpRequest"]
    data: HttpRequestNodeData = Field(default_factory=HttpRequestNodeData)


SubStep = Annotated[
    LLMSubStep
    | AgentSubStep
    | KnowledgeRetrievalSubStep
    | ConnectorSubStep
    | MCPSubStep
    | HttpRequestSubStep,
    Field(discriminator="type"),
]

# v2 type names a step that runs another step may hold.
SUB_STEP_TYPES: Final = (
    "llm",
    "agent",
    "knowledgeRetrieval",
    "connector",
    "mcp",
    "httpRequest",
)


class IterationNodeData(NodeDataBase):
    """Run ``step`` once for each item of a list.

    ``items`` is a reference to the list (``{{start_1.rows}}``). Inside the
    step, ``{{item}}`` is the current item (``{{item.name}}`` a field of
    it) and ``{{index}}`` its position, from 0.
    """

    items: str = ""
    step: SubStep | None = None
    concurrency: int = Field(default=1, ge=1, le=BATCH_MAX_CONCURRENCY)
    # ``stop``: the first item that fails fails the step. ``skip``: the
    # item is left out, its error recorded, and the rest go on.
    on_item_error: Literal["stop", "skip"] = "stop"


class LoopCondition(BaseModel):
    """When a Loop step stops before its last round.

    ``variable`` is ``output`` (what the step returned this round), a path
    into it (``output.done``) or any variable of the run.
    """

    model_config = ConfigDict(extra="forbid")

    variable: str = "output"
    operator: Literal[
        "==", "!=", ">", "<", ">=", "<=", "contains", "not_contains", "is_empty", "is_not_empty"
    ] = "=="
    value: Any = ""


class LoopNodeData(NodeDataBase):
    """Run ``step`` again and again, at most ``max_iterations`` times.

    Inside the step, ``{{index}}`` is the round, from 0, and
    ``{{previous}}`` what the step returned the round before (empty in the
    first). With ``until``, the loop stops after the first round whose
    output meets the condition.
    """

    step: SubStep | None = None
    max_iterations: int = Field(default=LOOP_DEFAULT_ITERATIONS, ge=1, le=LOOP_MAX_ITERATIONS)
    until: LoopCondition | None = None


def sub_step_of(raw_node: Any) -> tuple[NodeType, dict[str, Any]] | None:
    """The step a v2 node dict holds: its engine type and data, or ``None``."""
    if node_type_of(raw_node) not in (NodeType.ITERATION, NodeType.LOOP):
        return None
    data = raw_node.get("data")
    step = data.get("step") if isinstance(data, dict) else None
    if not isinstance(step, dict):
        return None
    step_type = NODE_TYPES_BY_NAME.get(step.get("type") or "")
    step_data = step.get("data")
    if step_type is None or step.get("type") not in SUB_STEP_TYPES:
        return None
    return step_type, step_data if isinstance(step_data, dict) else {}


_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class AggregatorSource(BaseModel):
    """One variable to take: a reference (``{{llm_1.output}}``) and, for
    ``object`` mode, the key its value is put under."""

    model_config = ConfigDict(extra="forbid")

    name: str = ""
    variable: str = ""


class VariableAggregatorNodeData(NodeDataBase):
    """Bring the outputs of several branches together.

    - ``first``: the first source that has a value (after a branch, the
      variable of whichever branch ran);
    - ``list``: the values of the sources that have one, in order;
    - ``object``: every source under its ``name`` (``None`` without a value).
    """

    mode: Literal["first", "list", "object"] = "first"
    sources: list[AggregatorSource] = Field(
        default_factory=list, max_length=AGGREGATOR_MAX_SOURCES
    )

    @field_validator("sources")
    @classmethod
    def _object_keys_are_names(
        cls, sources: list[AggregatorSource], info: ValidationInfo
    ) -> list[AggregatorSource]:
        if info.data.get("mode") != "object":
            return sources
        seen: set[str] = set()
        for source in sources:
            if not _NAME.fullmatch(source.name):
                raise ValueError(
                    "in object mode every variable needs a name of letters, digits and "
                    f"underscores, not starting with a digit (got '{source.name}')"
                )
            if source.name in seen:
                raise ValueError(f"the name '{source.name}' is used twice")
            seen.add(source.name)
        return sources


class TextProcessNodeData(NodeDataBase):
    """Work on text without a model.

    ``input`` is a template. ``template`` returns it filled in; ``split``
    cuts it at ``separator`` into a list; ``join`` takes a reference to a
    list and joins it with ``separator``; ``replace`` swaps every ``search``
    for ``replacement`` (plain text, not a pattern); ``truncate`` keeps the
    first ``max_length`` characters; ``json_parse`` reads it as JSON. In
    ``separator``, ``\\n`` and ``\\t`` stand for a line break and a tab.
    """

    operation: Literal["template", "split", "join", "replace", "truncate", "json_parse"] = (
        "template"
    )
    input: str = ""
    separator: str = ""
    search: str = ""
    replacement: str = ""
    max_length: int | None = Field(default=None, gt=0, le=TEXT_MAX_CHARS)


class Intent(BaseModel):
    """One intent. Its edge leaves the node on handle ``intent-{id}``."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    name: str = Field(default="", max_length=INTENT_MAX_NAME_CHARS)
    description: str = Field(default="", max_length=INTENT_MAX_DESCRIPTION_CHARS)


class IntentClassifierNodeData(NodeDataBase):
    """Have the model say which of the listed intents a text expresses.

    The run goes on along the chosen intent's handle, or along
    ``source-default`` when the model names none of them.
    """

    query_template: str = ""
    intents: list[Intent] = Field(default_factory=list, max_length=INTENT_MAX_INTENTS)
    instructions: str = Field(default="", max_length=INTENT_MAX_INSTRUCTIONS_CHARS)

    @field_validator("intents")
    @classmethod
    def _ids_are_unique(cls, intents: list[Intent]) -> list[Intent]:
        seen: set[str] = set()
        for intent in intents:
            if intent.id in seen:
                raise ValueError(f"the intent id '{intent.id}' is used twice")
            seen.add(intent.id)
        return intents


class Position(BaseModel):
    model_config = ConfigDict(extra="allow")

    x: float = 0.0
    y: float = 0.0


class _NodeBase(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str = Field(min_length=1)
    position: Position = Field(default_factory=Position)


class StartNode(_NodeBase):
    type: Literal["start"]
    data: StartNodeData = Field(default_factory=StartNodeData)


class EndNode(_NodeBase):
    type: Literal["end"]
    data: EndNodeData = Field(default_factory=EndNodeData)


class LLMNode(_NodeBase):
    type: Literal["llm"]
    data: LLMNodeData = Field(default_factory=LLMNodeData)


class ConditionBranchNode(_NodeBase):
    type: Literal["conditionBranch"]
    data: ConditionBranchNodeData = Field(default_factory=ConditionBranchNodeData)


class AgentNode(_NodeBase):
    type: Literal["agent"]
    data: AgentNodeData = Field(default_factory=AgentNodeData)


class KnowledgeRetrievalNode(_NodeBase):
    type: Literal["knowledgeRetrieval"]
    data: KnowledgeRetrievalNodeData = Field(default_factory=KnowledgeRetrievalNodeData)


class ConnectorNode(_NodeBase):
    type: Literal["connector"]
    data: ConnectorNodeData = Field(default_factory=ConnectorNodeData)


class HumanInterventionNode(_NodeBase):
    type: Literal["humanIntervention"]
    data: HumanInterventionNodeData = Field(default_factory=HumanInterventionNodeData)


class MCPNode(_NodeBase):
    type: Literal["mcp"]
    data: MCPNodeData = Field(default_factory=MCPNodeData)


class HttpRequestNode(_NodeBase):
    type: Literal["httpRequest"]
    data: HttpRequestNodeData = Field(default_factory=HttpRequestNodeData)


class IterationNode(_NodeBase):
    type: Literal["iteration"]
    data: IterationNodeData = Field(default_factory=IterationNodeData)


class TextProcessNode(_NodeBase):
    type: Literal["textProcess"]
    data: TextProcessNodeData = Field(default_factory=TextProcessNodeData)


class IntentClassifierNode(_NodeBase):
    type: Literal["intentClassifier"]
    data: IntentClassifierNodeData = Field(default_factory=IntentClassifierNodeData)


class LoopNode(_NodeBase):
    type: Literal["loop"]
    data: LoopNodeData = Field(default_factory=LoopNodeData)


class VariableAggregatorNode(_NodeBase):
    type: Literal["variableAggregator"]
    data: VariableAggregatorNodeData = Field(default_factory=VariableAggregatorNodeData)


WorkflowNodeV2 = Annotated[
    StartNode
    | EndNode
    | LLMNode
    | ConditionBranchNode
    | AgentNode
    | KnowledgeRetrievalNode
    | ConnectorNode
    | HumanInterventionNode
    | MCPNode
    | HttpRequestNode
    | IterationNode
    | VariableAggregatorNode
    | TextProcessNode
    | IntentClassifierNode
    | LoopNode,
    Field(discriminator="type"),
]

# Node model for every v2 type name; used by tests and the type generator.
NODE_MODELS: dict[str, type[_NodeBase]] = {
    "start": StartNode,
    "end": EndNode,
    "llm": LLMNode,
    "conditionBranch": ConditionBranchNode,
    "agent": AgentNode,
    "knowledgeRetrieval": KnowledgeRetrievalNode,
    "connector": ConnectorNode,
    "humanIntervention": HumanInterventionNode,
    "mcp": MCPNode,
    "httpRequest": HttpRequestNode,
    "iteration": IterationNode,
    "variableAggregator": VariableAggregatorNode,
    "textProcess": TextProcessNode,
    "intentClassifier": IntentClassifierNode,
    "loop": LoopNode,
}


class WorkflowEdgeV2(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str = Field(min_length=1)
    source: str = Field(min_length=1)
    target: str = Field(min_length=1)
    sourceHandle: str | None = None  # noqa: N815 — React Flow's key
    targetHandle: str | None = None  # noqa: N815 — React Flow's key


class Viewport(BaseModel):
    """Where the canvas is panned and zoomed to. Saved on its own whenever
    the view moves, so it is held to its shape: three finite numbers and
    nothing else."""

    model_config = ConfigDict(extra="forbid")

    x: float = Field(default=0.0, ge=-1e7, le=1e7, allow_inf_nan=False)
    y: float = Field(default=0.0, ge=-1e7, le=1e7, allow_inf_nan=False)
    zoom: float = Field(default=1.0, ge=0.01, le=10.0, allow_inf_nan=False)


class BlueprintV2(BaseModel):
    model_config = ConfigDict(extra="allow")

    schema_version: Literal[2] = SCHEMA_VERSION
    nodes: list[WorkflowNodeV2] = Field(default_factory=list)
    edges: list[WorkflowEdgeV2] = Field(default_factory=list)
    viewport: Viewport = Field(default_factory=Viewport)
    variables: list[dict[str, Any]] | None = None


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


class BlueprintSchemaError(ValueError):
    """A blueprint does not match the v2 schema.

    ``errors`` lists ``{"loc": "nodes.2.data.top_k", "node_id": "kb_1",
    "message": ...}`` entries, one per invalid field.
    """

    def __init__(self, errors: list[dict[str, Any]]) -> None:
        super().__init__("; ".join(f"{e['loc']}: {e['message']}" for e in errors))
        self.errors = errors


def validate_blueprint_v2(raw: dict[str, Any]) -> BlueprintV2:
    """Validate a v2 blueprint dict; raise :class:`BlueprintSchemaError`."""
    try:
        return BlueprintV2.model_validate(raw)
    except ValidationError as exc:
        raise BlueprintSchemaError(_field_errors(raw, exc)) from None


def _field_errors(raw: dict[str, Any], exc: ValidationError) -> list[dict[str, Any]]:
    nodes = raw.get("nodes") if isinstance(raw, dict) else None
    errors: list[dict[str, Any]] = []
    for err in exc.errors():
        loc = list(err["loc"])
        # Drop the discriminator tag pydantic inserts after the list index.
        if len(loc) > 2 and loc[0] == "nodes" and loc[2] in NODE_MODELS:
            loc.pop(2)
        # And the one after a held step: ``data.step.llm.data`` -> ``data.step.data``.
        for at in range(len(loc) - 1, 0, -1):
            if loc[at - 1] == "step" and loc[at] in SUB_STEP_TYPES:
                loc.pop(at)
        node_id: str | None = None
        index = loc[1] if len(loc) > 1 and loc[0] == "nodes" else None
        if (
            isinstance(index, int)
            and isinstance(nodes, list)
            and index < len(nodes)
            and isinstance(nodes[index], dict)
        ):
            node_id = nodes[index].get("id")
        errors.append(
            {
                "loc": ".".join(str(part) for part in loc),
                "node_id": node_id,
                "message": err["msg"],
            }
        )
    return errors


def normalize_for_save(raw: dict[str, Any]) -> dict[str, Any]:
    """Upgrade *raw* to v2, validate it, return the dict to store.

    Raises :class:`BlueprintSchemaError` with field-level errors.
    """
    upgraded = upgrade_blueprint(raw)
    validate_blueprint_v2(upgraded)
    return upgraded


# ---------------------------------------------------------------------------
# Upgrade (v1 spellings -> v2). Frozen: the data migration depends on it.
# ---------------------------------------------------------------------------

_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")

# Field aliases older blueprints used, per node type: alias -> v2 name.
_ALIASES: dict[NodeType, dict[str, str]] = {
    NodeType.LLM: {"prompt": "prompt_template"},
    NodeType.AGENT: {"query": "prompt_template", "prompt": "prompt_template"},
    NodeType.KNOWLEDGE_RETRIEVAL: {"query": "query_template"},
    NodeType.CONNECTOR: {"action": "action_id"},
}
_ERROR_STRATEGIES = {"stop_workflow", "continue", "fail_branch"}


def _legacy_type(raw: Any) -> NodeType | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    if raw in NODE_TYPES_BY_NAME:
        return NODE_TYPES_BY_NAME[raw]
    normalized = (
        _CAMEL_BOUNDARY.sub("_", raw.strip()).upper().replace("-", "_").replace(" ", "_")
    )
    try:
        return NodeType(normalized)
    except ValueError:
        return None


def _upgrade_node(node: dict[str, Any]) -> dict[str, Any]:
    data = node.get("data")
    data = dict(data) if isinstance(data, dict) else {}
    node_type = _legacy_type(data.get("type")) or _legacy_type(node.get("type"))
    if node_type is None:
        return node  # left for validation to report
    data.pop("type", None)

    for alias, name in _ALIASES.get(node_type, {}).items():
        if alias in data:
            value = data.pop(alias)
            if not data.get(name):
                data[name] = value

    if node_type == NodeType.KNOWLEDGE_RETRIEVAL:
        kb_ids = data.get("kb_ids", [])
        # A non-list kb_ids is left as it is, for validation to report.
        if isinstance(kb_ids, list):
            kb_ids = list(kb_ids)
            for alias in ("kb_id", "knowledge_base_id"):
                single = data.pop(alias, None)
                if isinstance(single, str) and single and single not in kb_ids:
                    kb_ids.append(single)
            data["kb_ids"] = kb_ids

    strategy = data.get("error_strategy")
    if strategy is not None:
        norm = str(strategy).strip().lower().replace("-", "_")
        if norm in _ERROR_STRATEGIES:
            data["error_strategy"] = norm
        else:
            data.pop("error_strategy")

    if "timeout_ms" in data:
        try:
            timeout = int(data["timeout_ms"])
        except (TypeError, ValueError):
            timeout = 0
        if timeout > 0:
            data["timeout_ms"] = timeout
        else:
            data.pop("timeout_ms")

    out = {**node, "type": NODE_TYPE_NAMES[node_type], "data": data}
    out.setdefault("position", {"x": 0, "y": 0})
    return out


def _upgrade_edge(edge: dict[str, Any]) -> dict[str, Any]:
    out = dict(edge)
    for snake, camel in (("source_handle", "sourceHandle"), ("target_handle", "targetHandle")):
        if snake in out:
            value = out.pop(snake)
            if out.get(camel) is None:
                out[camel] = value
    if not out.get("id"):
        sh = out.get("sourceHandle") or ""
        th = out.get("targetHandle") or ""
        out["id"] = f"{out.get('source', '')}:{sh}->{out.get('target', '')}:{th}"
    return out


def upgrade_blueprint(raw: Any) -> dict[str, Any]:
    """Rewrite any older blueprint spelling into v2. Idempotent; never raises.

    Nodes whose type cannot be recognised are left untouched so that
    validation reports them.
    """
    if not isinstance(raw, dict):
        return {"schema_version": SCHEMA_VERSION, "nodes": [], "edges": [], "viewport": {}}
    bp = copy.deepcopy(raw)
    nodes = bp.get("nodes")
    edges = bp.get("edges")
    bp["nodes"] = [
        _upgrade_node(n) if isinstance(n, dict) else n
        for n in (nodes if isinstance(nodes, list) else [])
    ]
    bp["edges"] = [
        _upgrade_edge(e) if isinstance(e, dict) else e
        for e in (edges if isinstance(edges, list) else [])
    ]
    if not isinstance(bp.get("viewport"), dict):
        bp["viewport"] = {"x": 0, "y": 0, "zoom": 1}
    bp["schema_version"] = SCHEMA_VERSION
    return bp


def is_v2(raw: Any) -> bool:
    return isinstance(raw, dict) and raw.get("schema_version") == SCHEMA_VERSION
