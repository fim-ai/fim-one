"""MCP Server request/response schemas."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

# The transports the MCP client can open.  Anything else could be stored but
# never connected, and no personal credential would fit it.
MCPTransport = Literal["stdio", "sse", "streamable_http"]
# ``oauth2``: each user authorizes with their own account (HTTP transports only).
MCPAuthType = Literal["none", "oauth2"]
# One call may wait from 1 second to an hour.
ToolTimeout = Annotated[int | None, Field(ge=1, le=3600)]
_MAX_DISABLED_TOOLS = 500


def _check_disabled_tools(names: list[str] | None) -> list[str] | None:
    if names is None:
        return None
    cleaned = list(dict.fromkeys(n.strip() for n in names if n and n.strip()))
    if len(cleaned) > _MAX_DISABLED_TOOLS or any(len(n) > 200 for n in cleaned):
        raise ValueError("disabled_tools is too long")
    return cleaned


class MCPServerCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str | None = None
    transport: MCPTransport = "stdio"
    command: str | None = None
    args: list[str] | None = None
    env: dict[str, str] | None = None
    url: str | None = None
    working_dir: str | None = None
    headers: dict[str, str] | None = None
    is_active: bool = True
    # Whether subscribers without their own credentials may fall back to the
    # owner's server-level env/headers. Defaults to False — sharing the owner's
    # credentials is opt-in (the owner can always use them regardless).
    allow_fallback: bool = False
    auth_type: MCPAuthType = "none"
    # Client id / secret and endpoints; all optional for an MCP server (they
    # are discovered). ``fim_one.core.oauth2.config``.
    oauth_config: dict[str, Any] | None = None
    disabled_tools: list[str] | None = None
    tool_timeout_seconds: ToolTimeout = None

    @model_validator(mode="after")
    def validate_transport(self) -> MCPServerCreate:
        if self.transport == "stdio" and not self.command:
            raise ValueError("command is required for stdio transport")
        if self.transport in ("sse", "streamable_http") and not self.url:
            raise ValueError("url is required for sse/streamable_http transport")
        if self.auth_type == "oauth2" and self.transport == "stdio":
            raise ValueError("OAuth is available for SSE and Streamable HTTP servers only")
        return self

    @field_validator("disabled_tools")
    @classmethod
    def _clean_disabled_tools(cls, names: list[str] | None) -> list[str] | None:
        return _check_disabled_tools(names)


class MCPServerUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    transport: MCPTransport | None = None
    command: str | None = None
    args: list[str] | None = None
    env: dict[str, str] | None = None
    url: str | None = None
    working_dir: str | None = None
    headers: dict[str, str] | None = None
    is_active: bool | None = None
    allow_fallback: bool | None = None
    auth_type: MCPAuthType | None = None
    oauth_config: dict[str, Any] | None = None
    disabled_tools: list[str] | None = None
    tool_timeout_seconds: ToolTimeout = None

    # Cleaned where it is parsed, never assigned afterwards: an assignment
    # would count the field as sent, and the update would write it (an
    # unrelated edit used to clear the switched-off tools that way).
    @field_validator("disabled_tools")
    @classmethod
    def _clean_disabled_tools(cls, names: list[str] | None) -> list[str] | None:
        return _check_disabled_tools(names)


class MCPServerResponse(BaseModel):
    id: str
    user_id: str
    name: str
    description: str | None
    transport: str
    command: str | None
    args: list[str] | None
    env: dict[str, str] | None
    url: str | None
    working_dir: str | None
    headers: dict[str, str] | None
    is_active: bool
    tool_count: int
    allow_fallback: bool = True
    # Fallback is off and the URL or the launch arguments carry a credential:
    # nobody but the owner can connect, whatever credential they save.
    address_private: bool = False
    # For the owner, when ``address_private`` locks somebody out: the server
    # is shared, or it is personal and a shared agent or workflow of the
    # owner uses it. ``mcp_server_address_private`` or absent.
    warning: str | None = None
    # With ``warning``: which part of the address counted, never its value.
    # ``url_user_info``, ``url_query``, ``url_fragment``, ``url_path_segment``,
    # ``url_path_parameter``, ``url_token``, ``url_unparseable``, ``arg_name``,
    # ``arg_token``, ``arg_env``, ``arg_connection_string``.
    warning_reasons: list[str] = []
    # Why this stdio server is not started, when it is not: ``stdio_mcp_disabled``
    # (stdio is off on the instance) or ``stdio_mcp_owner_not_admin`` (its
    # owner is not an active system administrator). Absent otherwise.
    stdio_blocked: str | None = None
    forked_from: str | None = None
    my_has_credentials: bool = False
    visibility: str = "personal"
    org_id: str | None = None
    publish_status: str | None = None
    reviewed_by: str | None = None
    reviewed_at: str | None = None
    review_note: str | None = None
    source: str | None = None
    auth_type: str = "none"
    # The owner only: the client and endpoints, never the client secret.
    oauth_config: dict[str, Any] | None = None
    # Whether the caller holds an OAuth token for this server.
    my_oauth_authorized: bool = False
    disabled_tools: list[str] = []
    tool_timeout_seconds: int | None = None
    # Connection attempts in a row that failed (0 once one works).
    connect_failures: int = 0
    created_at: str
    updated_at: str | None


class MCPServerForkRequest(BaseModel):
    """Optional overrides when forking (cloning) an MCP server."""

    name: str | None = None  # Custom name; defaults to "{original} (Copy)"


class MCPMyCredentialStatus(BaseModel):
    has_credentials: bool
    env_keys: list[str] = []  # kept for backwards compat
    env: dict[str, str] = {}  # full env dict for editing
    header_keys: list[str] = []  # header names (SSE / streamable HTTP servers)
    headers: dict[str, str] = {}  # full headers dict for editing


class MCPMyCredentialUpsert(BaseModel):
    env: dict[str, str] | None = None
    headers: dict[str, str] | None = None


class MCPToolInfo(BaseModel):
    name: str
    description: str = ""
    enabled: bool = True


class MCPRegistryImportRequest(BaseModel):
    """An MCP server list to import: the registry's ``server.json``, a registry
    listing (``{"servers": [...]}``) or an ``{"mcpServers": {...}}`` file."""

    document: dict[str, Any] | list[Any]
