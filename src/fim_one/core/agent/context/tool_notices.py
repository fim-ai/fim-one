"""What the model is told in place of a tool result the loop did not get.

Two cases, each a tool message answering its own call:

- :class:`ToolCallStoppedNotice`: the step stops on its first failed call
  (the agent's ``tool_error_policy`` is ``cancel``), so a call that was
  running is cancelled and one that had not started is not run.
- :class:`ToolOutputInlineNotice`: a result too long to show was to be
  saved to the workspace, the save failed, and the start of the result is
  shown instead.
- :class:`ToolOutputSavedNotice`: a result too long to show was saved to
  the workspace (whole, or up to the workspace's cap), and a preview is
  shown under a banner that says where it is.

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
    "ToolOutputSavedNotice",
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


@dataclass(frozen=True)
class ToolOutputSavedNotice:
    """A long result saved to the workspace, shown as a banner and a preview."""

    uri: str
    total_chars: int
    saved_chars: int

    def render(self, preview: str) -> str:
        uri = self.uri[:MAX_NAME_CHARS * 2]
        # The banner leads and is imperative on purpose: weaker models kept
        # ignoring a trailing "was saved" note and re-fetched the same data
        # page by page for a dozen iterations instead of reading the file.
        if self.saved_chars >= self.total_chars:
            banner = (
                f"[TRUNCATED PREVIEW — the COMPLETE output ({self.total_chars} chars) "
                f"is already saved to {uri}. Do NOT re-run this call and do NOT "
                "re-fetch the same data in smaller pieces; call "
                f"read_workspace_file on {uri} to get the rest.]"
            )
        else:
            banner = (
                f"[TRUNCATED PREVIEW — the first {self.saved_chars} of "
                f"{self.total_chars} chars are saved to {uri}; the rest was not "
                f"kept. Call read_workspace_file on {uri} for the saved part; "
                "for the rest, narrow the call (a smaller range, a more "
                "specific query).]"
            )
        return f"{banner[:MAX_NOTICE_CHARS]}\n\n{preview}"
