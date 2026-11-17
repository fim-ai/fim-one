"""Per-conversation workspace for storing large tool outputs and handoff notes.

When a tool produces a response exceeding the configured offload threshold,
the full output is saved to a workspace file and replaced with a truncated
preview in the conversation context.  This prevents large payloads from
polluting the LLM's attention window while keeping the data accessible
via workspace tools (``read_workspace_file``, ``list_workspace_files``).

The workspace is file-based and ephemeral -- no database involvement.
Thread-safety is achieved via a threading lock around file operations.
"""

from __future__ import annotations

__fim_license__ = "FIM-SAL-1.1"
__fim_origin__ = "https://github.com/fim-ai/fim-one"

import json
import logging
import os
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fim_one.core.security import safe_fs

logger = logging.getLogger(__name__)

# Default offload threshold (characters).  Override via env var.
DEFAULT_OFFLOAD_THRESHOLD = int(
    os.environ.get("WORKSPACE_OFFLOAD_THRESHOLD", "8000")
)

# Number of preview characters to include in the truncated result.
_PREVIEW_CHARS = int(os.getenv("WORKSPACE_PREVIEW_CHARS", "2000"))

# Most characters of one tool result saved to the workspace. A longer
# result is saved up to this many, with a line at the end saying so: one
# runaway call does not fill the disk the workspace shares with the sandbox.
MAX_OFFLOAD_CHARS = int(os.getenv("WORKSPACE_OFFLOAD_MAX_CHARS", "10000000"))

# Max age in hours before workspace cleanup deletes files.
_CLEANUP_MAX_HOURS = int(os.getenv("WORKSPACE_CLEANUP_MAX_HOURS", "72"))

# Tools whose output is already workspace content.  Offloading it again
# would loop: read a big file → the excerpt exceeds the threshold → it is
# saved as a NEW workspace file → the model is told to read THAT file →
# repeat until the iteration budget burns out.  Their output is clamped
# instead (see ``maybe_offload``).  Public: the ReAct budget-truncation
# rescue consults it too — re-saving a workspace read is the same loop.
NO_OFFLOAD_TOOLS = frozenset({"read_workspace_file", "list_workspace_files"})

# Subdirectory for files the runtime writes for itself (pre-compaction
# transcripts, handoff notes).  Kept out of the shared tool view so
# file_ops / shell_exec listings only show actual working files.
_INTERNAL_SUBDIR = ".fim_internal"


class AgentWorkspace:
    """Per-conversation workspace for storing large tool outputs and handoff notes.

    All file I/O is protected by a threading lock so that concurrent tool
    executions (e.g. parallel native tool calls) do not race on writes.

    The directory is shared with the sandboxed tools (file_ops, shell_exec,
    python_exec) when the caller passes the sandbox's shared ``workspace/``
    directory — one conversation, one filesystem, every tool sees the same
    files (offloaded outputs included).

    Args:
        conversation_id: Unique identifier for the conversation.
        base_dir: Root directory under which per-conversation workspaces
            live.  Ignored when *directory* is given.
        offload_threshold: Character count above which tool output is offloaded.
        directory: Explicit workspace directory.  Pass the conversation's
            shared sandbox ``workspace/`` dir so offloaded files are visible
            to file_ops / shell_exec / python_exec (and inside their Docker
            containers, which mount that dir as ``/workspace``).
    """

    def __init__(
        self,
        conversation_id: str,
        base_dir: str = "data/workspaces",
        offload_threshold: int | None = None,
        directory: Path | None = None,
    ) -> None:
        self._conversation_id = conversation_id
        self._dir = directory if directory is not None else Path(base_dir) / conversation_id
        self._dir.mkdir(parents=True, exist_ok=True)
        # Read-only fallback for conversations whose files were offloaded
        # before the workspace moved into the sandbox directory.
        self._legacy_dir = Path(base_dir) / conversation_id
        self._offload_threshold = (
            offload_threshold
            if offload_threshold is not None
            else DEFAULT_OFFLOAD_THRESHOLD
        )
        self._lock = threading.Lock()

    @property
    def _internal_dir(self) -> Path:
        """Directory for runtime-internal files (transcripts, handoffs)."""
        path = self._dir / _INTERNAL_SUBDIR
        # Created without crossing a symlink: the directory is shared with
        # sandboxed code.
        safe_fs.mkdir(self._dir, (_INTERNAL_SUBDIR,))
        return path

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def conversation_id(self) -> str:
        """The conversation this workspace belongs to."""
        return self._conversation_id

    @property
    def directory(self) -> Path:
        """The workspace directory path."""
        return self._dir

    @property
    def offload_threshold(self) -> int:
        """Character count above which tool output is offloaded."""
        return self._offload_threshold

    # ------------------------------------------------------------------
    # Tool output management
    # ------------------------------------------------------------------

    def save_tool_output(self, tool_name: str, output: str) -> str:
        """Save a large tool output to a workspace file.

        Args:
            tool_name: Name of the tool that produced the output.
            output: The full text output to persist.

        Returns:
            A ``workspace://`` URI pointing to the saved file.
        """
        safe_name = tool_name.replace("/", "_").replace("\\", "_")
        filename = f"tool_result_{safe_name}_{uuid.uuid4().hex[:8]}.txt"
        filepath = self._dir / filename
        with self._lock:
            safe_fs.write_text(self._dir, (filename,), output)
        logger.debug(
            "Saved tool output for '%s' (%d chars) to %s",
            tool_name,
            len(output),
            filepath,
        )
        return f"workspace://{filename}"

    def maybe_offload(self, tool_name: str, output: str) -> str:
        """Offload *output* to workspace if it exceeds the threshold.

        When the output is short enough, it is returned unchanged.

        Args:
            tool_name: Name of the tool that produced the output.
            output: The raw text output.

        Returns:
            Either the original output (if short) or a preview with a
            ``workspace://`` URI reference.  Output from workspace-reading
            tools is clamped instead of re-offloaded — saving it would spawn
            a fresh file pointing back at content that already lives in one,
            and the model would chase that chain forever.
        """
        if len(output) <= self._offload_threshold:
            return output

        if tool_name in NO_OFFLOAD_TOOLS:
            clamped = output[: self._offload_threshold]
            return (
                f"{clamped}\n\n"
                f"[Output clamped — showing {len(clamped)} of {len(output)} "
                "chars. The full content is ALREADY in the workspace file "
                "you just read: call read_workspace_file again with a "
                "narrower start_line/end_line range instead of re-reading "
                "the whole file.]"
            )

        # The preview never shows more than an inline result may hold.
        preview = output[: min(_PREVIEW_CHARS, self._offload_threshold)]
        saved = output
        if MAX_OFFLOAD_CHARS > 0 and len(output) > MAX_OFFLOAD_CHARS:
            saved = (
                output[:MAX_OFFLOAD_CHARS]
                + f"\n\n[Saved the first {MAX_OFFLOAD_CHARS} of {len(output)} chars.]"
            )
        try:
            uri = self.save_tool_output(tool_name, saved)
        except Exception:
            # The result is still the call's: show what fits inline rather
            # than turning a successful call into an error.
            logger.warning(
                "Could not save output of '%s' to the workspace; showing it cut",
                tool_name,
                exc_info=True,
            )
            from fim_one.core.agent.context.tool_notices import ToolOutputInlineNotice

            excerpt = output[: self._offload_threshold]
            return ToolOutputInlineNotice(
                shown_chars=len(excerpt), total_chars=len(output)
            ).render(excerpt)
        # The banner leads and is imperative on purpose: weaker models kept
        # ignoring a trailing "was saved" note and re-fetched the same data
        # page by page for a dozen iterations instead of reading the file.
        return (
            f"[TRUNCATED PREVIEW — the COMPLETE output ({len(output)} chars) "
            f"is already saved to {uri}. Do NOT re-run this call and do NOT "
            "re-fetch the same data in smaller pieces; call "
            f"read_workspace_file on {uri} to get the rest.]\n\n"
            f"{preview}"
        )

    # ------------------------------------------------------------------
    # Transcript snapshots
    # ------------------------------------------------------------------

    def save_transcript(self, messages: list[Any]) -> str:
        """Snapshot the full conversation to a JSONL file before compaction.

        LLM compaction replaces history with a lossy summary; this snapshot
        keeps the original recoverable (the agent can ``read_workspace_file``
        it back, and operators can inspect it).  Each line is one message
        with role, content, and tool-call names.

        Args:
            messages: The message list about to be compacted.  Items are
                duck-typed ``ChatMessage``-likes (role/content/tool_calls).

        Returns:
            A ``workspace://`` URI pointing to the snapshot file.
        """
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        filename = f"transcript_{ts}_{uuid.uuid4().hex[:8]}.jsonl"
        lines: list[str] = []
        for msg in messages:
            content = getattr(msg, "content", None)
            record = {
                "role": getattr(msg, "role", "unknown"),
                "content": content if isinstance(content, str) else "[non-text content]",
            }
            reasoning = getattr(msg, "reasoning_content", None)
            if reasoning:
                record["reasoning"] = reasoning
            tool_calls = getattr(msg, "tool_calls", None)
            if tool_calls:
                record["tool_calls"] = [
                    getattr(tc, "name", "unknown") for tc in tool_calls
                ]
            lines.append(json.dumps(record, ensure_ascii=False))
        filepath = self._dir / _INTERNAL_SUBDIR / filename
        with self._lock:
            safe_fs.write_text(
                self._dir, (_INTERNAL_SUBDIR, filename), "\n".join(lines) + "\n"
            )
        logger.info(
            "Saved pre-compaction transcript (%d messages) to %s",
            len(messages),
            filepath,
        )
        return f"workspace://{filename}"

    # ------------------------------------------------------------------
    # File access
    # ------------------------------------------------------------------

    def read_file(
        self,
        filename: str,
        start_line: int = 0,
        end_line: int | None = None,
    ) -> str:
        """Read a workspace file, optionally a specific line range.

        Args:
            filename: Name of the file within the workspace directory.
            start_line: Zero-based starting line (inclusive).
            end_line: Zero-based ending line (exclusive).  ``None`` means
                read to the end.

        Returns:
            The requested lines joined by newlines.

        Raises:
            FileNotFoundError: If the file does not exist.
            ValueError: If the filename tries to escape the workspace.
        """
        self._validate_filename(filename)
        # The workspace is shared with sandboxed code: a file is read only
        # when it is a regular file reached without crossing a symlink.
        # Runtime-internal files (transcripts, handoffs) live in a
        # subdirectory but are addressed by bare filename in their
        # workspace:// URIs; legacy conversations may still hold files at
        # the pre-merge location.
        text: str | None = None
        with self._lock:
            for root, parts in (
                (self._dir, (filename,)),
                (self._dir, (_INTERNAL_SUBDIR, filename)),
                (self._legacy_dir, (filename,)),
            ):
                try:
                    text = safe_fs.read_text(root, parts)
                    break
                except (FileNotFoundError, NotADirectoryError):
                    continue
                except safe_fs.UnsafePathError as exc:
                    raise ValueError(
                        f"Invalid workspace file (not a regular file): {filename}"
                    ) from exc
        if text is None:
            raise FileNotFoundError(f"Workspace file not found: {filename}")
        lines = text.splitlines()
        if end_line is not None:
            lines = lines[start_line:end_line]
        else:
            lines = lines[start_line:]
        return "\n".join(lines)

    def list_files(self) -> list[dict[str, str | int]]:
        """List all files in the workspace with metadata.

        Returns:
            A list of dicts with ``name``, ``size_bytes``, and
            ``created_at`` (ISO-8601 timestamp).
        """
        files: list[dict[str, str | int]] = []
        with self._lock:
            # Entries are described, never followed: a symlink is not a file.
            for entry in safe_fs.listdir(self._dir):
                if entry.is_file:
                    files.append({
                        "name": entry.name,
                        "size_bytes": entry.size,
                        "created_at": datetime.fromtimestamp(
                            entry.mtime, tz=timezone.utc
                        ).isoformat(),
                    })
        return sorted(files, key=lambda x: str(x["created_at"]), reverse=True)

    # ------------------------------------------------------------------
    # Handoff notes
    # ------------------------------------------------------------------

    def write_handoff(self, summary: str) -> str:
        """Write a structured handoff note for context transitions.

        Handoff notes are timestamped markdown files that can be picked up
        when a conversation is resumed or context is compressed.

        Args:
            summary: Markdown-formatted handoff content.

        Returns:
            A ``workspace://`` URI pointing to the handoff file.
        """
        filename = f"HANDOFF_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.md"
        filepath = self._dir / _INTERNAL_SUBDIR / filename
        with self._lock:
            safe_fs.write_text(self._dir, (_INTERNAL_SUBDIR, filename), summary)
        logger.debug("Wrote handoff note: %s", filepath)
        return f"workspace://{filename}"

    def read_latest_handoff(self) -> str | None:
        """Read the most recent handoff note, if any.

        Returns:
            The handoff content as a string, or ``None`` if no handoff
            notes exist in this workspace.
        """
        def handoffs_in(root: Path, parts: tuple[str, ...]) -> list[str]:
            try:
                entries = safe_fs.listdir(root, parts)
            except OSError:
                return []
            return sorted(
                (
                    e.name
                    for e in entries
                    if e.is_file and e.name.startswith("HANDOFF_") and e.name.endswith(".md")
                ),
                reverse=True,
            )

        with self._lock:
            # Pre-merge conversations wrote handoffs at the workspace root
            # (old dedicated dir); keep them readable.
            for root, parts in (
                (self._dir, (_INTERNAL_SUBDIR,)),
                (self._dir, ()),
                (self._legacy_dir, ()),
            ):
                names = handoffs_in(root, parts)
                if names:
                    try:
                        return safe_fs.read_text(root, (*parts, names[0]))
                    except OSError:
                        continue
            return None

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    def cleanup(self, max_age_hours: int = _CLEANUP_MAX_HOURS) -> int:
        """Delete workspace files older than *max_age_hours*.

        Args:
            max_age_hours: Maximum file age in hours before deletion.

        Returns:
            The number of files deleted.
        """
        import time

        cutoff = time.time() - max_age_hours * 3600
        deleted = 0
        with self._lock:
            for parts in ((), (_INTERNAL_SUBDIR,)):
                try:
                    entries = safe_fs.listdir(self._dir, parts)
                except OSError:
                    continue
                for entry in entries:
                    if entry.is_file and entry.mtime < cutoff:
                        try:
                            safe_fs.unlink(self._dir, (*parts, entry.name))
                        except OSError:
                            continue
                        deleted += 1
                        logger.debug("Cleaned up workspace file: %s", entry.name)
        if deleted:
            logger.info(
                "Workspace cleanup: deleted %d file(s) older than %dh",
                deleted,
                max_age_hours,
            )
        return deleted

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_filename(filename: str) -> None:
        """Ensure a filename does not escape the workspace directory.

        Raises:
            ValueError: If the filename contains path traversal components.
        """
        if ".." in filename or "/" in filename or "\\" in filename:
            raise ValueError(
                f"Invalid workspace filename (path traversal blocked): {filename}"
            )
