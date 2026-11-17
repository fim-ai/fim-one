"""What the model is told in place of a tool result the loop did not get.

Two cases, each a tool message answering its own call:

- :class:`ToolCallStoppedNotice`: the step stops on its first failed call
  (the agent's ``tool_error_policy`` is ``cancel``), so a call that was
  running is cancelled and one that had not started is not run.
- :class:`ToolOutputInlineNotice`: a result too long to show was to be
  saved to the workspace, the save failed, and the start of the result is
  shown instead.

Both are capped: tool names are cut to :data:`MAX_NAME_CHARS`, and the
rendered text never exceeds :data:`MAX_NOTICE_CHARS` plus, for the second,
the excerpt the caller chose to show (bounded by the workspace's offload
threshold).
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = [
    "MAX_NAME_CHARS",
    "MAX_NOTICE_CHARS",
    "ToolCallStoppedNotice",
    "ToolOutputInlineNotice",
]

MAX_NAME_CHARS = 128
MAX_NOTICE_CHARS = 600


def _name(value: str) -> str:
    return value[:MAX_NAME_CHARS]


@dataclass(frozen=True)
class ToolCallStoppedNotice:
    """A call of a step that stops on its first failure, which did not finish."""

    tool_name: str
    failed_tool: str
    started: bool

    def render(self) -> str:
        what = "was cancelled" if self.started else "was not run"
        text = (
            f"Tool '{_name(self.tool_name)}' {what}: '{_name(self.failed_tool)}' "
            "failed in the same step, and this agent stops a step at its first "
            "failed call. Nothing from this call is available; call it again "
            "if you still need it."
        )
        return text[:MAX_NOTICE_CHARS]


@dataclass(frozen=True)
class ToolOutputInlineNotice:
    """A long result shown in part because saving the whole of it failed."""

    shown_chars: int
    total_chars: int

    def render(self, excerpt: str) -> str:
        note = (
            f"[Output cut: showing the first {self.shown_chars} of "
            f"{self.total_chars} chars. The full output could not be saved to "
            "the workspace, so the rest is not available; narrow the call "
            "(a smaller range, a more specific query) to see more.]"
        )[:MAX_NOTICE_CHARS]
        return f"{excerpt}\n\n{note}"
