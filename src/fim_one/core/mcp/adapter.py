"""Adapter that wraps an MCP tool definition into the FIM One Tool protocol."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from typing import Any

from fim_one.core.assembly.mcp_address import strip_url_secrets
from fim_one.core.tool.base import BaseTool, progress_reporter
from fim_one.core.tool.time_limit import time_limit_passed
from fim_one.core.tool.truncation import truncate_tool_output

logger = logging.getLogger(__name__)


class MCPCallError(RuntimeError):
    """A call to an MCP tool failed, and its error text had to be rewritten.

    Raised in place of an error whose message quoted a URL with a
    credential in it; the message here is the original's type and text
    with that part cut.
    """

    timed_out = False


class MCPCallTimeoutError(MCPCallError):
    """The server did not answer within the time limit set for it."""

    timed_out = True


# ``REQUEST_TIMEOUT`` of the MCP SDK: the code of the error it raises when a
# call's read timeout passes. mcp 1.x uses the same number.
_REQUEST_TIMEOUT_CODES = frozenset({-32001, 408})

# The recorded error of a call its caller gave up on (Stop, a closed page, a
# cancelled batch). The server did not fail; the hub leaves such calls out.
CANCELLED_MESSAGE = "Cancelled by the caller"
# The recorded error of a call cut off by a time limit of the caller's.
CUT_OFF_MESSAGE = "Timed out: no answer within the caller's time limit"


# What the text of an error result starts with.
ERROR_PREFIX = "[MCP Error] "


@dataclass(frozen=True)
class MCPCallOutcome:
    """What one call of an MCP tool answered.

    ``text`` is what :meth:`MCPToolAdapter.run` returns (an error result
    starts with :data:`ERROR_PREFIX`); ``is_error`` is the server's own
    ``isError`` flag.
    """

    text: str
    is_error: bool

    @property
    def error_text(self) -> str:
        """The error result's text without :data:`ERROR_PREFIX`."""
        return self.text.removeprefix(ERROR_PREFIX)


def _is_request_timeout(exc: BaseException) -> bool:
    """Whether the SDK gave up waiting for the answer.

    The code alone does not say: a server may answer with the same number
    (``-32001`` is also "Session not found"). The SDK's own error says
    "timed out" (mcp 1.x: "Timed out while waiting").
    """
    if "timed out" not in str(exc).lower():
        return False
    error = getattr(exc, "error", None)
    return getattr(error, "code", None) in _REQUEST_TIMEOUT_CODES


# How much of a failed call's output is kept in its record.
_ERROR_MESSAGE_MAX_CHARS = 500
# How much longer than a server's own call limit the agent loop waits, so
# that the SDK's read timeout ends the call first (see ``timeout_seconds``).
_LOOP_GRACE_SECONDS = 5.0


def _sanitize_tool_name(name: str) -> str:
    """Replace characters invalid for Bedrock/OpenAI tool names with underscores.

    Allowed pattern: ``^[a-zA-Z0-9_-]{1,128}``
    """
    return re.sub(r"[^a-zA-Z0-9_-]", "_", name)[:128]


def server_tool_prefix(server_name: str) -> str:
    """The part of a tool name that stands for an MCP server called *server_name*.

    A tool is named ``_sanitize_tool_name(f"{server_name}__{tool}")``, which
    maps character by character, so this is the server's share of it. Two
    servers with the same prefix offer their tools under the same names.
    """
    return _sanitize_tool_name(server_name)


class MCPToolAdapter(BaseTool):
    """Wraps a single MCP tool into the FIM One ``Tool`` protocol.

    Tool names are prefixed with the server name to avoid collisions when
    multiple MCP servers expose tools with the same name:
    ``"{server_name}__{tool_name}"``.

    Parameters
    ----------
    server_name:
        Unique identifier of the MCP server this tool belongs to.
    tool_def:
        Dictionary with ``name``, ``description``, and ``inputSchema`` keys
        as returned by the MCP ``tools/list`` endpoint.
    call_fn:
        An async callable that sends ``tools/call`` to the MCP server.
        Signature: ``(tool_name: str, arguments: dict) -> CallToolResult``.
    """

    def __init__(
        self,
        server_name: str,
        tool_def: dict[str, Any],
        call_fn: Callable[..., Coroutine[Any, Any, Any]],
    ) -> None:
        self._server_name = server_name  # original, for display_name
        self._name = _sanitize_tool_name(f"{server_name}__{tool_def['name']}")
        self._description = tool_def.get("description", "")
        self._schema: dict[str, Any] = tool_def.get(
            "inputSchema", {"type": "object", "properties": {}}
        )
        self._original_name: str = tool_def["name"]
        self._read_only = tool_def.get("readOnly") is True
        self._call_fn = call_fn
        self._on_call_complete: Callable[..., Awaitable[None]] | None = None
        self._server_id: str | None = None
        self._timeout_seconds: float | None = None

    def limit_call_time(self, seconds: float | None) -> None:
        """Give each call at most *seconds* to answer (``None``: no limit of its own).

        Passed to the SDK as the request's read timeout, so a call that runs
        past it fails with the SDK's timeout error and is recorded as failed.
        """
        usable = isinstance(seconds, (int, float)) and not isinstance(seconds, bool)
        self._timeout_seconds = float(seconds) if usable and seconds and seconds > 0 else None

    @property
    def timeout_seconds(self) -> float | None:
        """How long the agent loop waits for one call: the server's own limit.

        Without it the loop's backstop (``REACT_TOOL_TIMEOUT``) applies, and
        a server limit above the backstop would never be reached. The loop
        waits a little longer than the SDK's read timeout, so that a call
        running past the limit fails in the SDK and is recorded as failed,
        rather than being cancelled from outside first.
        """
        if self._timeout_seconds is None:
            return None
        return self._timeout_seconds + _LOOP_GRACE_SECONDS

    def record_calls(
        self,
        on_call_complete: Callable[..., Awaitable[None]],
        *,
        server_id: str | None,
    ) -> None:
        """Report every call this tool makes to *on_call_complete*.

        Set by whoever connected the server for a user's run. The adapter is
        the one place a call passes through whichever way the tool is
        offered (on its own, behind the ``mcp`` meta-tool, from a workflow
        step), so the record is taken here.
        """
        self._on_call_complete = on_call_complete
        self._server_id = server_id

    # ------------------------------------------------------------------
    # Tool protocol
    # ------------------------------------------------------------------

    @property
    def name(self) -> str:
        return self._name

    @property
    def display_name(self) -> str:
        action = self._original_name.replace("_", " ").title()
        return f"{self._server_name}: {action}"

    @property
    def original_name(self) -> str:
        """The tool's name on its server, as ``tools/list`` gave it."""
        return self._original_name

    @property
    def category(self) -> str:
        return "mcp"

    @property
    def read_only(self) -> bool:
        """What the server declared (``readOnlyHint``); a write when it did not."""
        return self._read_only

    @property
    def max_retries(self) -> int | None:
        """Never retried: ``readOnlyHint`` is the server's own claim, trusted
        to run calls side by side but not to run one twice."""
        return 0

    @property
    def description(self) -> str:
        return self._description or ""

    @property
    def parameters_schema(self) -> dict[str, Any]:
        return self._schema

    async def run(self, **kwargs: Any) -> str:
        """Call the MCP server's ``tools/call`` endpoint and extract text.

        An error result is text too (``[MCP Error] ...``): the model reads
        it and decides. A caller that must tell the two apart (a workflow
        step) uses :meth:`call`.
        """
        return (await self.call(**kwargs)).text

    async def call(self, **kwargs: Any) -> MCPCallOutcome:
        """Call the tool; its text and whether the server reported an error (``isError``).

        A call that raises (the server cannot be reached, the call timed
        out) raises here too. Either way the call is recorded.
        """
        started = time.monotonic_ns()
        success = False
        error_message: str | None = None
        try:
            call_kwargs: dict[str, Any] = {}
            if self._timeout_seconds is not None:
                call_kwargs["read_timeout_seconds"] = self._timeout_seconds
            reporter = progress_reporter()
            if reporter is not None:
                _report = reporter

                async def _on_progress(
                    progress: float, total: float | None, message: str | None
                ) -> None:
                    fraction = progress / total if total else None
                    _report(message, fraction)

                call_kwargs["progress_callback"] = _on_progress
            result = await self._call_fn(self._original_name, kwargs, **call_kwargs)
            output = self._extract_text(result)
            success = not _result_is_error(result)
            if not success:
                # An error result can quote the address it failed at.
                output = strip_url_secrets(output) or ""
                error_message = output[:_ERROR_MESSAGE_MAX_CHARS]
            return MCPCallOutcome(text=truncate_tool_output(output), is_error=not success)
        except asyncio.CancelledError:
            error_message = CUT_OFF_MESSAGE if time_limit_passed() else CANCELLED_MESSAGE
            raise
        except Exception as exc:
            # Whoever called is shown this text (the model, the chat, a
            # workflow step) and may not be the server's owner; the error
            # of an HTTP transport names the server's URL, credential
            # included. Every way a tool is offered passes through here.
            text = str(exc)
            safe = strip_url_secrets(text) or ""
            error_message = f"{type(exc).__name__}: {safe}"[:_ERROR_MESSAGE_MAX_CHARS]
            if _is_request_timeout(exc):
                raise MCPCallTimeoutError(f"{type(exc).__name__}: {safe}") from None
            if safe == text:
                raise
            # The original is not chained: its message is what was cut.
            raise MCPCallError(f"{type(exc).__name__}: {safe}") from None
        finally:
            if self._on_call_complete is not None:
                try:
                    # Named like a database call (``db://name/action``). The
                    # server's real URL is not recorded: it can carry a secret.
                    # A call its caller stopped is not one of the server's
                    # failures, so it raises no alert about them.
                    given_up = error_message == CANCELLED_MESSAGE
                    await self._on_call_complete(
                        mcp_server_id=self._server_id,
                        connector_name=self._server_name,
                        action_name=self._original_name,
                        request_method="MCP",
                        request_url=f"mcp://{self._server_name}/{self._original_name}",
                        response_time_ms=(time.monotonic_ns() - started) // 1_000_000,
                        success=success,
                        error_message=error_message,
                        **({"alert_on_failure": False} if given_up else {}),
                    )
                except Exception:
                    logger.debug("on_call_complete callback failed", exc_info=True)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_text(result: Any) -> str:
        """Extract a plain-text string from an MCP ``CallToolResult``.

        The result object exposes:
        - ``content``: a list of content items (each with ``.type`` and
          ``.text`` for text items, or ``.data`` for binary items).
        - ``is_error`` (mcp 2.x) or ``isError`` (mcp 1.x): whether the
          call failed.
        """
        parts: list[str] = []
        for item in result.content:
            if hasattr(item, "text"):
                parts.append(item.text)
            elif hasattr(item, "data"):
                parts.append(f"[{item.type}: {len(item.data)} bytes]")
        output = "\n".join(parts)
        if _result_is_error(result):
            output = f"{ERROR_PREFIX}{output}"
        return output

    def __repr__(self) -> str:
        return f"MCPToolAdapter(name={self._name!r}, original={self._original_name!r})"


def _result_is_error(result: Any) -> bool:
    """Read the MCP tool-error flag across sdk 1.x and 2.x spellings."""
    if hasattr(result, "is_error"):
        return bool(result.is_error)
    return bool(getattr(result, "isError", False))
