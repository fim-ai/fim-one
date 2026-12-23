"""Connector request/response schemas."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


def _check_base_url_scheme(v: str | None) -> str | None:
    """Reject a connector base_url that is not plain http(s)."""
    if v is None:
        return v
    from urllib.parse import urlparse

    parsed = urlparse(v)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Only http and https schemes are allowed for base_url")
    return v


def _not_null(value: Any) -> Any:
    """Refuse a field sent as null whose column always holds a value.

    Runs only for a field that was sent; leaving it out keeps it unchanged.
    """
    if value is None:
        raise ValueError("must not be null; leave the field out to keep it unchanged")
    return value


# --- Action Schemas ---


class ActionCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str | None = None
    method: str = "GET"
    path: str = Field(min_length=1, max_length=500)
    parameters_schema: dict[str, Any] | None = None
    request_body_template: dict[str, Any] | None = None
    response_extract: str | None = None
    requires_confirmation: bool = False


class ActionUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    method: str | None = None
    path: str | None = None
    parameters_schema: dict[str, Any] | None = None
    request_body_template: dict[str, Any] | None = None
    response_extract: str | None = None
    requires_confirmation: bool | None = None

    _no_null = field_validator("name", "method", "path", "requires_confirmation")(_not_null)


class ActionResponse(BaseModel):
    id: str
    connector_id: str
    name: str
    description: str | None
    method: str
    path: str
    parameters_schema: dict[str, Any] | None
    request_body_template: dict[str, Any] | None
    response_extract: str | None
    requires_confirmation: bool
    created_at: str
    updated_at: str | None


# --- OpenAPI Import ---


class OpenAPIImportRequest(BaseModel):
    """Accepts an OpenAPI spec via one of three input modes."""

    spec: dict[str, Any] | None = None
    spec_url: str | None = None
    spec_raw: str | None = None
    replace_existing: bool = False


# --- Connector Schemas ---


class ConnectorCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str | None = None
    icon: str | None = None
    type: str = Field(default="api", pattern=r"^(api|database)$")
    base_url: str | None = Field(default=None, max_length=500)
    auth_type: str = Field(default="none", min_length=1)
    auth_config: dict[str, Any] | None = None
    db_config: dict[str, Any] | None = None
    # With ``auth_type == "oauth2"``: client id / secret and endpoints
    # (``fim_one.core.oauth2.config``).
    oauth_config: dict[str, Any] | None = None
    is_active: bool = True
    # Whether subscribers without their own credentials may fall back to the
    # owner's default credential. Defaults to False — sharing the owner's token
    # is opt-in, not the default (the owner can always use it regardless).
    allow_fallback: bool = False

    @field_validator("base_url")
    @classmethod
    def validate_base_url_scheme(cls, v: str | None) -> str | None:
        return _check_base_url_scheme(v)


class ConnectorUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    icon: str | None = None
    type: str | None = Field(default=None, pattern=r"^(api|database)$")
    base_url: str | None = None
    auth_type: str | None = Field(default=None, min_length=1)
    auth_config: dict[str, Any] | None = None
    db_config: dict[str, Any] | None = None
    oauth_config: dict[str, Any] | None = None
    allow_fallback: bool | None = None
    is_active: bool | None = None

    _no_null = field_validator("name", "type", "auth_type", "is_active")(_not_null)

    @field_validator("base_url")
    @classmethod
    def validate_base_url_scheme(cls, v: str | None) -> str | None:
        return _check_base_url_scheme(v)


class ConnectorResponse(BaseModel):
    id: str
    user_id: str
    name: str
    description: str | None
    icon: str | None
    type: str
    base_url: str | None
    auth_type: str
    auth_config: dict[str, Any] | None
    db_config: dict[str, Any] | None = None
    # The owner only: the OAuth client and endpoints, never the client secret.
    oauth_config: dict[str, Any] | None = None
    is_official: bool
    forked_from: str | None
    version: int
    is_active: bool = True
    visibility: str = "personal"
    org_id: str | None = None
    allow_fallback: bool = True
    has_default_credentials: bool = False
    publish_status: str | None = None
    reviewed_by: str | None = None
    reviewed_at: str | None = None
    review_note: str | None = None
    source: str | None = None
    actions: list[ActionResponse]
    created_at: str
    updated_at: str | None


# --- AI Action Schemas ---


class AIGenerateActionsRequest(BaseModel):
    instruction: str = Field(min_length=1, max_length=2000)
    context: str | None = Field(default=None, max_length=10000)


class AIRefineActionRequest(BaseModel):
    instruction: str = Field(min_length=1, max_length=2000)
    action_id: str | None = None
    history: list[dict[str, Any]] = Field(default_factory=list)


class AIActionResult(BaseModel):
    created: list[ActionResponse] = []
    updated: list[ActionResponse] = []
    deleted: list[str] = []
    failed: list[str] = []
    connector_updated: ConnectorResponse | None = None
    message: str = ""
    message_key: str = ""
    message_args: dict[str, Any] = {}


class AICreateConnectorRequest(BaseModel):
    instruction: str = Field(min_length=1, max_length=5000)
    history: list[dict[str, Any]] = Field(default_factory=list)


class AICreateConnectorResult(BaseModel):
    connector: ConnectorResponse
    message: str = ""
    message_key: str = ""
    message_args: dict[str, Any] = {}


class ConnectorForkRequest(BaseModel):
    """Optional overrides when forking (cloning) a connector."""

    name: str | None = None  # Custom name; defaults to "{original} (Copy)"


class CredentialUpsertRequest(BaseModel):
    token: str | None = None
    api_key: str | None = None
    username: str | None = None
    password: str | None = None


class MyCredentialStatus(BaseModel):
    has_credentials: bool
    auth_type: str
    allow_fallback: bool


# --- Export / Import ---


class ActionExportData(BaseModel):
    """Portable action representation for export (no IDs or timestamps)."""

    name: str
    description: str | None = None
    method: str = "GET"
    path: str
    parameters_schema: dict[str, Any] | None = None
    request_body_template: dict[str, Any] | None = None
    response_extract: str | None = None
    requires_confirmation: bool = False


class ConnectorExportMeta(BaseModel):
    """Metadata envelope for exported connector JSON."""

    exported_at: str
    version: str = "1.0"
    source: str = "fim-one"


class ConnectorExportData(BaseModel):
    """Portable connector representation for export.

    Includes configuration but excludes ownership, credentials, and
    internal identifiers so the file can be safely shared.
    """

    name: str
    description: str | None = None
    icon: str | None = None
    connector_type: str
    base_url: str | None = None
    auth_type: str = "none"
    auth_config: dict[str, Any] | None = None
    # The OAuth client's endpoints and id; never its secret.
    oauth_config: dict[str, Any] | None = None
    actions: list[ActionExportData] = []
    _meta: ConnectorExportMeta

    model_config = ConfigDict(populate_by_name=True)


class ConnectorImportRequest(BaseModel):
    """Request body for importing a connector from exported JSON."""

    name: str = Field(min_length=1, max_length=200)
    description: str | None = None
    icon: str | None = None
    connector_type: str = Field(pattern=r"^(api|database)$")
    base_url: str | None = None
    auth_type: str = "none"
    auth_config: dict[str, Any] | None = None
    oauth_config: dict[str, Any] | None = None
    actions: list[ActionExportData] = Field(default_factory=list)
    _meta: dict[str, Any] | None = None

    @field_validator("auth_type")
    @classmethod
    def blank_auth_type_is_none(cls, v: str) -> str:
        """Files exported from a connector that had lost its type hold ""."""
        return v or "none"

    @field_validator("base_url")
    @classmethod
    def validate_base_url_scheme(cls, v: str | None) -> str | None:
        return _check_base_url_scheme(v)


class ConnectorImportResult(BaseModel):
    """Response from a connector import operation."""

    connector: ConnectorResponse
    warnings: list[str] = Field(default_factory=list)


# How many connectors one batch export or import may hold.
MAX_BATCH_CONNECTORS = 100


class ConnectorBatchExportRequest(BaseModel):
    """Which of the caller's connectors to export; none named exports them all."""

    connector_ids: list[str] | None = Field(default=None, max_length=MAX_BATCH_CONNECTORS)


class ConnectorBatchImportRequest(BaseModel):
    """Connectors to import at once, as a batch export wrote them."""

    connectors: list[ConnectorImportRequest] = Field(
        min_length=1, max_length=MAX_BATCH_CONNECTORS
    )


# --- Config Import ---


class ConnectorFromConfigRequest(BaseModel):
    """Accept a YAML or JSON connector config as raw text."""

    config: str = Field(min_length=1, max_length=100000)
    format: str = Field(default="auto", pattern=r"^(auto|yaml|json)$")
