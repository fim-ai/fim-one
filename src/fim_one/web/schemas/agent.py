"""Agent request/response schemas."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from fim_one.core.agent.tuning import max_iterations_limit


class AgentCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    icon: str | None = None
    description: str | None = None
    instructions: str | None = None
    model_config_json: dict[str, Any] | None = None
    tool_categories: list[str] | None = None
    suggested_prompts: list[str] | None = None
    kb_ids: list[str] | None = None
    connector_ids: list[str] | None = None
    mcp_server_ids: list[str] | None = None
    grounding_config: dict[str, Any] | None = None
    sandbox_config: dict[str, Any] | None = None
    execution_mode: Literal["react", "dag", "auto"] = "react"
    compact_instructions: str | None = None
    is_active: bool = True
    confirmation_mode: Literal["auto", "inline_only", "channel_only"] = "auto"
    confirmation_approver_scope: Literal[
        "initiator", "agent_owner", "org_members"
    ] = "initiator"
    require_confirmation_for_all: bool = False
    approval_channel_id: str | None = None
    suggest_followups: bool = False


class AgentUpdate(BaseModel):
    name: str | None = None
    icon: str | None = None
    description: str | None = None
    instructions: str | None = None
    model_config_json: dict[str, Any] | None = None
    tool_categories: list[str] | None = None
    suggested_prompts: list[str] | None = None
    kb_ids: list[str] | None = None
    connector_ids: list[str] | None = None
    mcp_server_ids: list[str] | None = None
    grounding_config: dict[str, Any] | None = None
    sandbox_config: dict[str, Any] | None = None
    execution_mode: Literal["react", "dag", "auto"] | None = None
    compact_instructions: str | None = None
    is_active: bool | None = None
    confirmation_mode: Literal["auto", "inline_only", "channel_only"] | None = None
    confirmation_approver_scope: Literal[
        "initiator", "agent_owner", "org_members"
    ] | None = None
    require_confirmation_for_all: bool | None = None
    approval_channel_id: str | None = None
    suggest_followups: bool | None = None


class AgentResponse(BaseModel):
    id: str
    user_id: str
    name: str
    icon: str | None
    description: str | None
    instructions: str | None
    model_config_json: dict[str, Any] | None
    tool_categories: list[str] | None
    suggested_prompts: list[str] | None
    kb_ids: list[str] | None
    connector_ids: list[str] | None
    mcp_server_ids: list[str] | None
    grounding_config: dict[str, Any] | None
    sandbox_config: dict[str, Any] | None
    execution_mode: str
    status: str
    published_at: str | None
    is_active: bool = True
    is_builder: bool = False
    compact_instructions: str | None = None
    visibility: str = "personal"
    org_id: str | None = None
    publish_status: str | None = None
    reviewed_by: str | None = None
    reviewed_at: str | None = None
    review_note: str | None = None
    forked_from: str | None = None
    source: str | None = None
    confirmation_mode: str = "auto"
    confirmation_approver_scope: str = "initiator"
    require_confirmation_for_all: bool = False
    approval_channel_id: str | None = None
    suggest_followups: bool = False
    # The most tool rounds an agent of this deployment may set.
    max_iterations_limit: int = Field(default_factory=max_iterations_limit)
    created_at: str
    updated_at: str | None


class AgentForkRequest(BaseModel):
    """Optional overrides when forking (cloning) an agent."""

    name: str | None = None  # Custom name; defaults to "{original} (Copy)"


class AgentCopyToOrgRequest(BaseModel):
    """Copy an agent of the caller's into an organization they belong to."""

    org_id: str = Field(min_length=1, max_length=36)
    name: str | None = Field(default=None, max_length=200)
    # The departments the copy is published to; empty or null: the whole organization.
    unit_ids: list[str] | None = Field(None, max_length=50)


class AgentVersionSummary(BaseModel):
    id: str
    version_number: int
    source: str
    restored_from: int | None = None
    changed_fields: list[str] = []
    created_at: str


class AgentVersionDiff(BaseModel):
    field: str
    version: Any = None
    current: Any = None


class AgentVersionDetail(AgentVersionSummary):
    snapshot: dict[str, Any]
    diff: list[AgentVersionDiff]


class AICreateAgentRequest(BaseModel):
    instruction: str = Field(min_length=1, max_length=5000)


class AIRefineAgentRequest(BaseModel):
    instruction: str = Field(min_length=1, max_length=2000)
    history: list[dict[str, Any]] = Field(default_factory=list)


class AICreateAgentResult(BaseModel):
    agent: AgentResponse
    message: str = ""
    message_key: str = ""
    message_args: dict[str, Any] = {}


class AIRefineAgentResult(BaseModel):
    agent: AgentResponse
    modified_fields: list[str] = []
    message: str = ""
    message_key: str = ""
    message_args: dict[str, Any] = {}
