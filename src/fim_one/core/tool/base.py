"""Tool protocol and base class definitions."""

from __future__ import annotations

from abc import abstractmethod
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class Tool(Protocol):
    """Protocol that all tools must implement."""

    @property
    def name(self) -> str:
        """Unique tool name."""
        ...

    @property
    def description(self) -> str:
        """Human-readable description for LLM."""
        ...

    @property
    def category(self) -> str:
        """Tool category for grouping and filtering."""
        ...

    @property
    def display_name(self) -> str:
        """Human-friendly display name."""
        ...

    @property
    def parameters_schema(self) -> dict[str, Any]:
        """JSON Schema for tool parameters."""
        ...

    @property
    def cacheable(self) -> bool:
        """Whether results can be cached across DAG steps.

        Whitelist approach: only tools that explicitly opt in (True) are
        cached.  Default is False — safe for side-effectful or
        non-deterministic tools.
        """
        ...

    @property
    def timeout_seconds(self) -> float | None:
        """Wall-clock limit the agent loop enforces around :meth:`run`.

        ``None`` defers to the loop's own backstop.
        """
        ...

    async def run(self, **kwargs: Any) -> str:
        """Execute the tool and return string result."""
        ...


class BaseTool:
    """Convenience base class implementing the Tool protocol."""

    @property
    def name(self) -> str:
        raise NotImplementedError

    @property
    def description(self) -> str:
        raise NotImplementedError

    @property
    def category(self) -> str:
        return "general"

    @property
    def display_name(self) -> str:
        return self.name.replace("_", " ").title()

    @property
    def parameters_schema(self) -> dict[str, Any]:
        return {"type": "object", "properties": {}, "required": []}

    @property
    def cacheable(self) -> bool:
        """Whether results can be cached across DAG steps.

        Whitelist approach: defaults to False (not cached).  Override to
        True in read-only / idempotent tool subclasses.
        """
        return False

    @property
    def supports_background(self) -> bool:
        """Whether this tool may be dispatched as a background task.

        Whitelist approach: defaults to False.  Override to True in
        potentially slow tools (sandboxed code execution, long-running
        external calls) so the ReAct loop can offer a ``run_in_background``
        option — the model gets a task id immediately and a notification
        with the result when the tool finishes.
        """
        return False

    @property
    def read_only(self) -> bool:
        """Whether a call only reads: no side effect, safe to run twice.

        The agent loop runs read-only calls of one step side by side and
        may retry one that raised; every other call runs on its own, in
        the order the model gave, and is never retried. Defaults to
        :attr:`cacheable` (a cacheable tool is read-only by definition);
        anything else counts as a write until it says otherwise.
        """
        return self.cacheable

    @property
    def max_retries(self) -> int | None:
        """How many times the loop retries a read-only call that raised.

        ``None`` (the default) takes the deployment's setting
        (``REACT_TOOL_RETRIES``). Ignored for a tool that is not
        :attr:`read_only`: a write is never retried.
        """
        return None

    @property
    def timeout_seconds(self) -> float | None:
        """Wall-clock limit the agent loop enforces around :meth:`run`.

        ``None`` (the default) means the loop applies its own backstop.
        Override with a larger value in tools that legitimately run longer
        than it; the loop's default sits above every builtin's internal
        limit so it never preempts a tool's own, finer-grained timeout.

        Note this bounds how long the *loop* waits, which is what keeps a
        turn from wedging.  A tool doing blocking work in a worker thread
        may keep that thread busy after the wait is abandoned.
        """
        return None

    def availability(self) -> tuple[bool, str | None]:
        """Return (is_available, reason_if_not).

        Override in tools that require external configuration (API keys, etc.)
        to surface a meaningful message in the tool catalog UI.
        """
        return True, None

    @abstractmethod
    async def run(self, **kwargs: Any) -> str:
        ...


@dataclass
class Artifact:
    """A file produced by a tool execution."""

    name: str       # e.g. "report.html"
    path: str       # server-relative path under uploads root
    mime_type: str   # e.g. "text/html"
    size: int        # bytes
    sha256: str = ""  # content hash — lets the UI collapse duplicate registrations


@dataclass
class ToolResult:
    """Rich result from a tool execution.

    Tools can return either a plain ``str`` (backward-compatible) or a
    ``ToolResult`` for rich content with artifacts.
    """

    content: str                                # text output (what LLM sees)
    content_type: str = "text"                  # "text" | "html" | "markdown" | "json"
    artifacts: list[Artifact] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Progress of a running call
# ---------------------------------------------------------------------------

# ``(message, fraction)``: what the call is doing now, and how far along it
# is from 0 to 1 when it knows. Set by the agent loop around one call.
ProgressReporter = Callable[[str | None, float | None], None]

_PROGRESS: ContextVar[ProgressReporter | None] = ContextVar("fim_tool_progress", default=None)


def set_progress_reporter(reporter: ProgressReporter | None) -> Any:
    """Make *reporter* receive :func:`report_progress` from the current task.

    Returns the token to pass to :func:`reset_progress_reporter`.
    """
    return _PROGRESS.set(reporter)


def reset_progress_reporter(token: Any) -> None:
    """Undo :func:`set_progress_reporter`."""
    _PROGRESS.reset(token)


def progress_reporter() -> ProgressReporter | None:
    """The reporter of the call running in this task, or ``None``."""
    return _PROGRESS.get()


def report_progress(message: str | None = None, fraction: float | None = None) -> None:
    """Tell whoever runs this tool call how it is getting on.

    A tool calls this from inside :meth:`BaseTool.run`; outside a call the
    agent loop watches (a workflow step, a test) it does nothing. Never
    raises.
    """
    reporter = _PROGRESS.get()
    if reporter is None:
        return
    try:
        reporter(message, fraction)
    except Exception:  # pragma: no cover - a reporter must not break the tool
        pass
