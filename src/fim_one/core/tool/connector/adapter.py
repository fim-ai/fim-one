"""Adapter that converts ConnectorActions into FIM One tools."""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx

from fim_one.core.security import (
    ResponseTooLarge,
    fetch_capped,
    get_safe_async_client,
    validate_url,
)
from fim_one.core.tool.base import BaseTool
from fim_one.core.tool.connector.circuit_breaker import (
    CircuitBreakerRegistry,
    CircuitOpenError,
    get_circuit_breaker_registry,
)
from fim_one.core.tool.connector.semantic_tags import enrich_parameters_schema
from fim_one.core.tool.truncation import truncate_tool_output

logger = logging.getLogger(__name__)

# Response truncation limits (ENV-configurable)
CONNECTOR_RESPONSE_MAX_CHARS = int(
    os.environ.get("CONNECTOR_RESPONSE_MAX_CHARS", "50000")
)
CONNECTOR_RESPONSE_MAX_ITEMS = int(os.environ.get("CONNECTOR_RESPONSE_MAX_ITEMS", "10"))
# An answer longer than this (after decompression) is refused, not read:
# the extract and the truncation above need the whole of it.
CONNECTOR_RESPONSE_MAX_BYTES = 10 * 1024 * 1024


def connector_tool_prefix(connector_name: str) -> str:
    """The part of a tool name that stands for a connector called *connector_name*.

    Lower-cased, every character outside ``a-z0-9`` replaced by ``_``, outer
    underscores dropped. Two connectors whose names differ only in case,
    punctuation or non-ASCII characters therefore get the same prefix; a
    name with no ASCII letter or digit gives ``""``. Every place that names
    a connector's tools goes through this function, and so does the check
    made when connectors are bound to an agent.
    """
    return re.sub(r"[^a-zA-Z0-9]", "_", connector_name.lower()).strip("_")


def _origin(url: str) -> tuple[str, str, int | None] | None:
    """``(scheme, host, port)`` of *url*, or ``None`` when it has none."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if not parts.scheme or not host:
        return None
    return parts.scheme.lower(), host.lower(), port


# ``{{param}}`` in a request body template.
_PLACEHOLDER = re.compile(r"\{\{([^{}]+)\}\}")
# A body field with no value: it is left out of the request.
_OMITTED: Any = object()

# Why a connector call failed (``ConnectorCallOutcome.failure``):
# ``circuit_open``: the circuit breaker refused it, nothing was sent;
# ``refused``: the address was refused before sending (another host, an
# address the outbound policy does not allow);
# ``http_status``: the answer's status was 400 or more (``status``);
# ``too_large``: the answer was larger than the connector may read;
# ``timeout``: no complete answer in time;
# ``network``: the request could not be made (connection refused, DNS ...).
ConnectorFailure = Literal[
    "circuit_open", "refused", "http_status", "too_large", "timeout", "network"
]


@dataclass(frozen=True)
class ConnectorCallOutcome:
    """What one call of a connector action answered.

    ``text`` is exactly what :meth:`ConnectorToolAdapter.run` returns (what
    the model reads). ``failure`` is ``None`` when the call succeeded, else
    why it failed; ``status`` is the HTTP status when an answer came.
    """

    text: str
    failure: ConnectorFailure | None = None
    status: int | None = None

    @property
    def failed(self) -> bool:
        return self.failure is not None


def connector_auth_headers(
    auth_type: str, cfg: dict[str, Any], creds: dict[str, Any], name: str
) -> dict[str, str]:
    """The headers a request of the connector called *name* signs in with.

    The secret comes only from *creds*, which the caller resolved
    (``core/assembly/credentials``). *cfg*, the connector's ``auth_config``,
    supplies the non-secret settings: token prefix, header name.
    """
    headers: dict[str, str] = {}
    if auth_type == "oauth2":
        # The access token of whoever authorized (core/assembly/credentials).
        token = creds.get("token")
        if token:
            headers["Authorization"] = f"Bearer {token}"
    elif auth_type == "bearer":
        token = creds.get("default_token") or creds.get("token")
        if token:
            prefix = cfg.get("token_prefix", "Bearer")
            headers["Authorization"] = f"{prefix} {token}"
        else:
            logger.warning(
                "Bearer connector %s has no resolvable token — sending unauthenticated request",
                name,
            )
    elif auth_type == "api_key":
        header_name = cfg.get("header_name", "X-API-Key")
        key = creds.get("default_api_key") or creds.get("api_key")
        if key:
            headers[header_name] = key
    elif auth_type == "basic":
        username = creds.get("default_username") or creds.get("username") or ""
        password = creds.get("default_password") or creds.get("password") or ""
        if username or password:
            encoded = base64.b64encode(f"{username}:{password}".encode()).decode()
            headers["Authorization"] = f"Basic {encoded}"
    return headers


class ConnectorToolAdapter(BaseTool):
    """Wraps a single ConnectorAction as a BaseTool.

    Tool names use format: ``{connector_name}__{action_name}``
    Category: ``"connector"``
    """

    def __init__(
        self,
        connector_name: str,
        connector_base_url: str,
        connector_auth_type: str,
        connector_auth_config: dict[str, Any] | None,
        action_name: str,
        action_description: str,
        action_method: str,
        action_path: str,
        action_parameters_schema: dict[str, Any] | None,
        action_request_body_template: dict[str, Any] | None,
        action_response_extract: str | None,
        action_requires_confirmation: bool,
        auth_credentials: dict[str, str] | None = None,
        connector_id: str | None = None,
        action_id: str | None = None,
        *,
        # Required, so that building a tool whose calls leave no record is
        # something a caller writes out (``None``), not something it forgets.
        on_call_complete: Callable[..., Awaitable[None]] | None,
    ) -> None:
        safe_connector = connector_tool_prefix(connector_name)
        safe_action = re.sub(r"[^a-zA-Z0-9]", "_", action_name.lower()).strip("_")
        self._name = f"{safe_connector}__{safe_action}"
        self._description = action_description or f"{action_method} {action_path}"
        self._method = action_method.upper()
        self._base_url = connector_base_url.rstrip("/")

        # The host is checked as it is at request time (``run``): an internal
        # host and one that does not resolve are both refused here, with the
        # same message (``UnreachableHostError``; the address goes to the
        # log), so neither builds a tool the other would not.
        validate_url(connector_base_url)

        self._path = action_path
        self._parameters_schema_val = action_parameters_schema or {
            "type": "object",
            "properties": {},
            "required": [],
        }
        self._request_body_template = action_request_body_template
        self._response_extract = action_response_extract
        self._requires_confirmation = action_requires_confirmation
        self._auth_type = connector_auth_type
        self._auth_config = connector_auth_config or {}
        self._auth_credentials = auth_credentials or {}
        self._connector_id = connector_id
        self._action_id = action_id
        self._connector_name_raw = connector_name
        self._action_name_raw = action_name
        self._on_call_complete = on_call_complete

    @property
    def name(self) -> str:
        return self._name

    @property
    def display_name(self) -> str:
        connector = self._connector_name_raw.replace("_", " ").title()
        action = self._action_name_raw.replace("_", " ").title()
        return f"{connector}: {action}"

    @property
    def description(self) -> str:
        return self._description

    @property
    def category(self) -> str:
        return "connector"

    @property
    def requires_confirmation(self) -> bool:
        """True when this action was flagged as sensitive in the action row.

        The ReAct / DAG engines forward this flag into ``HookContext.metadata``
        so that pre-tool-use hooks (e.g. :class:`ApprovalGateHook`) can gate
        the call on human approval.
        """
        return self._requires_confirmation

    @property
    def action_id(self) -> str | None:
        """The originating ConnectorAction row ID, if known."""
        return self._action_id

    @property
    def parameters_schema(self) -> dict[str, Any]:
        return enrich_parameters_schema(self._parameters_schema_val)

    async def run(self, **kwargs: Any) -> str:
        """Execute the HTTP request to the target system and return its text.

        A call that failed is text too (``[HTTP 404] ...``, ``[Timeout] ...``):
        the model reads it and decides. A caller that must tell the two apart
        (a workflow step) uses :meth:`call`.
        """
        return (await self.call(**kwargs)).text

    async def call(self, **kwargs: Any) -> ConnectorCallOutcome:
        """Execute the HTTP request; the text :meth:`run` returns, and whether it failed.

        The call is guarded by a per-connector circuit breaker.  When the
        external service has accumulated too many consecutive failures the
        breaker opens and subsequent calls are rejected immediately with
        a human-readable error instead of hammering the failing service.

        Only server-side failures (5xx, timeouts, connection errors) trip
        the breaker.  Client errors (4xx) are passed through as-is because
        they indicate a problem with the request, not the service.
        """
        # 0. Circuit breaker gate — reject early if service is known-down
        registry = await get_circuit_breaker_registry()
        connector_key = self._connector_id or self._name

        try:
            await registry.check_and_acquire(connector_key)
        except CircuitOpenError as exc:
            logger.warning(
                "Circuit breaker blocked call to connector %s: %s",
                connector_key,
                exc,
            )
            return ConnectorCallOutcome(
                text=(
                    f"[CircuitBreaker] The connector '{self._connector_name_raw}' "
                    f"is temporarily unavailable due to repeated failures. "
                    f"The system will automatically retry after a cooldown period."
                ),
                failure="circuit_open",
            )

        # A body template may name a path parameter too.
        arguments = dict(kwargs)

        # 1. Build URL with path parameters
        path = self._path
        path_params = re.findall(r"\{(\w+)\}", path)
        for param in path_params:
            if param in kwargs:
                value = str(kwargs.pop(param))
                if (
                    "/" in value
                    or "\\" in value
                    or ".." in value
                    or "?" in value
                    or "#" in value
                    or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)
                ):
                    raise ValueError(
                        f"Path parameter '{param}' contains invalid characters."
                    )
                path = path.replace(f"{{{param}}}", value)

        url = f"{self._base_url}{path}"

        # A path parameter fills in a path, never the authority: the request
        # (and the credentials injected below) must go to the host the
        # connector was configured with.
        if _origin(url) != _origin(self._base_url):
            return ConnectorCallOutcome(
                text="[Error] Path parameters may not change the request host.",
                failure="refused",
            )

        try:
            validate_url(url)
        except ValueError as exc:
            # The message says what was refused (as ``http_request`` reports it).
            return ConnectorCallOutcome(text=f"[Error] {exc}", failure="refused")

        # 2. Build headers with auth
        headers: dict[str, str] = {"Accept": "application/json"}
        self._inject_auth(headers)

        # 3. Build request
        query_params: dict[str, Any] = {}
        body: Any = None

        if self._method in ("GET", "DELETE"):
            query_params = {k: v for k, v in kwargs.items() if v is not None}
        else:
            if self._request_body_template:
                body = self._render_template(
                    self._request_body_template,
                    arguments,
                    self._parameters_schema_val.get("properties") or {},
                )
            else:
                body = kwargs if kwargs else None
            headers["Content-Type"] = "application/json"

        # 4. Execute request with call logging
        start_ms = time.monotonic_ns() // 1_000_000
        response_status: int | None = None
        success = False
        error_message: str | None = None
        result = ""
        is_server_failure = False  # tracks whether to trip the breaker

        try:
            async with get_safe_async_client(timeout=30) as client:
                # 30 seconds for the whole exchange, body included.
                resp = await fetch_capped(
                    client,
                    self._method,
                    url,
                    max_bytes=CONNECTOR_RESPONSE_MAX_BYTES,
                    deadline=30,
                    headers=headers,
                    params=query_params if query_params else None,
                    json=body,
                )

                response_status = resp.status_code
                content = resp.text
                if resp.status_code >= 500:
                    # Server error — counts as a circuit-breaker failure
                    is_server_failure = True
                    error_message = content[:500]
                    result = f"[HTTP {resp.status_code}] {content[:2000]}"
                    return ConnectorCallOutcome(
                        text=result, failure="http_status", status=resp.status_code
                    )
                if resp.status_code >= 400:
                    # Client error — NOT a service failure
                    error_message = content[:500]
                    result = f"[HTTP {resp.status_code}] {content[:2000]}"
                    return ConnectorCallOutcome(
                        text=result, failure="http_status", status=resp.status_code
                    )

                success = True

                # Apply response extract (jmespath) if configured
                if self._response_extract and resp.headers.get(
                    "content-type", ""
                ).startswith("application/json"):
                    try:
                        import jmespath  # type: ignore[import-untyped]

                        data = resp.json()
                        extracted = jmespath.search(self._response_extract, data)
                        if extracted is not None:
                            if isinstance(extracted, str):
                                result = extracted
                                return ConnectorCallOutcome(text=result, status=response_status)
                            result = json.dumps(extracted, ensure_ascii=False, indent=2)
                            return ConnectorCallOutcome(text=result, status=response_status)
                    except ImportError:
                        logger.debug(
                            "jmespath not installed — skipping response_extract"
                        )
                    except Exception:
                        pass  # Fall through to raw response

                # Smart truncation for long responses
                content = truncate_tool_output(
                    content,
                    max_chars=CONNECTOR_RESPONSE_MAX_CHARS,
                    max_items=CONNECTOR_RESPONSE_MAX_ITEMS,
                )
                result = content
                return ConnectorCallOutcome(text=result, status=response_status)

        except ResponseTooLarge as exc:
            # Not a failure of the service: the answer is not read.
            error_message = str(exc)
            result = f"[Error] {error_message}"
            return ConnectorCallOutcome(
                text=result, failure="too_large", status=response_status
            )
        except httpx.TimeoutException:
            is_server_failure = True
            error_message = "Request exceeded 30 seconds"
            result = f"[Timeout] {error_message}."
            return ConnectorCallOutcome(text=result, failure="timeout")
        except httpx.RequestError as exc:
            is_server_failure = True
            error_message = f"{type(exc).__name__}: {exc}"
            result = f"[Error] {error_message}"
            return ConnectorCallOutcome(text=result, failure="network")
        finally:
            # 5. Update circuit breaker state
            if is_server_failure:
                await registry.record_failure(connector_key)
            elif success:
                await registry.record_success(connector_key)

            elapsed_ms = time.monotonic_ns() // 1_000_000 - start_ms
            if self._on_call_complete:
                try:
                    await self._on_call_complete(
                        connector_id=self._connector_id,
                        connector_name=self._connector_name_raw,
                        action_id=self._action_id,
                        action_name=self._description,
                        request_method=self._method,
                        request_url=url,
                        response_status=response_status,
                        response_time_ms=elapsed_ms,
                        success=success,
                        error_message=error_message,
                    )
                except Exception:
                    logger.debug("on_call_complete callback failed", exc_info=True)

    def _inject_auth(self, headers: dict[str, str]) -> None:
        """Add the headers this connector signs in with."""
        headers.update(
            connector_auth_headers(
                self._auth_type, self._auth_config, self._auth_credentials, self._name
            )
        )

    @staticmethod
    def _render_template(
        template: dict[str, Any],
        params: dict[str, Any],
        declared: Collection[str] = (),
    ) -> dict[str, Any]:
        """Replace ``{{param}}`` placeholders in body template with actual values.

        A value that is one placeholder becomes the argument itself, with its
        type; inside a longer text the argument is written as text. When the
        call left out a parameter in *declared* (the action's own parameters),
        a field that is only its placeholder is dropped, and a longer text has
        nothing in its place. Any other ``{{...}}`` stays as it is written.
        """

        def text(match: re.Match[str]) -> str:
            name = match.group(1)
            if name not in params and name not in declared:
                return match.group(0)
            value = params.get(name)
            if value is None:
                return ""
            return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)

        def fill(node: Any) -> Any:
            if isinstance(node, dict):
                filled = ((_PLACEHOLDER.sub(text, key), fill(item)) for key, item in node.items())
                return {key: item for key, item in filled if item is not _OMITTED}
            if isinstance(node, list):
                return [item for item in map(fill, node) if item is not _OMITTED]
            if not isinstance(node, str):
                return node
            whole = _PLACEHOLDER.fullmatch(node)
            if whole and whole.group(1) in params:
                return params[whole.group(1)]
            if whole and whole.group(1) in declared:
                return _OMITTED
            return _PLACEHOLDER.sub(text, node)

        result: dict[str, Any] = fill(template)
        return result
