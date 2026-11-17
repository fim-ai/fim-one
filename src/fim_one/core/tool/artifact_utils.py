"""Utility functions for tool artifact management."""

from __future__ import annotations

import hashlib
import mimetypes
import os
import uuid
from pathlib import Path

from fim_one.core.security import safe_fs

from .base import Artifact

# Per-session size limits (configurable via env).
MAX_ARTIFACT_SIZE = int(os.environ.get("MAX_ARTIFACT_SIZE", str(10 * 1024 * 1024)))  # 10 MB
MAX_ARTIFACTS_TOTAL = int(os.environ.get("MAX_ARTIFACTS_TOTAL", str(50 * 1024 * 1024)))  # 50 MB

# Runtime bookkeeping files that share the execution directory but are never
# deliverables.  The AgentWorkspace offloads large tool outputs into the same
# shared sandbox dir the exec tools scan (``tool_result_*`` — see
# ``AgentWorkspace.save_tool_output``); a concurrent offload landing during an
# exec run would otherwise be diff-detected as a "new file" and surface as a
# bogus download card.
_NON_ARTIFACT_PREFIXES = ("tool_result_", "transcript_", "HANDOFF_")


# Types a minimal container's ``mimetypes`` table may not know (a slim
# image has no /etc/mime.types, and Python's built-in table lacks the
# Office Open XML types).
FALLBACK_MIMES: dict[str, str] = {
    ".md": "text/markdown",
    ".yaml": "text/yaml",
    ".yml": "text/yaml",
    ".toml": "application/toml",
    ".csv": "text/csv",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".webp": "image/webp",
    ".html": "text/html",
    ".htm": "text/html",
    ".pdf": "application/pdf",
}
# Kept for importers of the old name.
_FALLBACK_MIMES = FALLBACK_MIMES

#: How a deliverable is shown in the browser, by extension.
#: ``document`` / ``spreadsheet`` / ``presentation``: converted on the server
#: to Markdown; ``html``: an isolated frame; ``image``: shown as is
#: (charts are PNG or SVG images); anything else: text or download only.
_KINDS: dict[str, str] = {
    ".docx": "document",
    ".xlsx": "spreadsheet",
    ".pptx": "presentation",
    ".html": "html",
    ".htm": "html",
    ".png": "image",
    ".jpg": "image",
    ".jpeg": "image",
    ".gif": "image",
    ".webp": "image",
    ".svg": "image",
    ".pdf": "pdf",
}

#: Kinds with a server-side preview (``GET …/artifacts/{id}/preview``).
PREVIEW_KINDS = frozenset({"document", "spreadsheet", "presentation", "html", "image"})


def artifact_kind(name: str, mime_type: str = "") -> str:
    """The kind of a file for preview: see :data:`_KINDS`; else ``text`` or ``file``."""
    kind = _KINDS.get(Path(name).suffix.lower())
    if kind:
        return kind
    if mime_type.startswith("text/") or mime_type == "application/json":
        return "text"
    return "file"


def guess_mime(path: str | Path) -> str:
    """The media type of a file name, with :data:`FALLBACK_MIMES` for what ``mimetypes`` misses."""
    suffix = Path(path).suffix.lower()
    if suffix in FALLBACK_MIMES and suffix in (".docx", ".xlsx", ".pptx", ".svg"):
        return FALLBACK_MIMES[suffix]
    mime, _ = mimetypes.guess_type(str(path))
    if mime:
        return mime
    return FALLBACK_MIMES.get(suffix, "application/octet-stream")


def file_sha256(path: Path) -> str:
    """Content hash of a file — used to collapse duplicate registrations
    of the same output (e.g. template_render's ``rendered.html`` plus an
    explicit file save of the identical HTML)."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _guess_mime(path: Path) -> str:
    """Guess MIME type from file extension."""
    return guess_mime(path)


def stored_bytes(artifacts_dir: Path) -> int:
    """The total size of the files in a conversation's artifact directory."""
    total = 0
    try:
        for entry in artifacts_dir.iterdir():
            if entry.is_file() and not entry.is_symlink():
                total += entry.stat().st_size
    except OSError:
        return total
    return total


def list_file_names(directory: Path) -> set[str]:
    """The names of the regular files in *directory*, for a before/after comparison.

    The directory is one sandboxed code writes to: entries are described
    without being followed, so a symlink is not a file, and a directory that
    was swapped for a symlink lists nothing.
    """
    root, parts = safe_fs.anchor_of(directory)
    try:
        return {entry.name for entry in safe_fs.listdir(root, parts) if entry.is_file}
    except OSError:
        return set()


def scan_new_files(directory: Path, before: set[str], artifacts_dir: Path) -> list[Artifact]:
    """Compare directory contents before/after execution, copy new files to *artifacts_dir*.

    Args:
        directory: The execution directory to scan.
        before: Set of filenames that existed before execution.
        artifacts_dir: Destination directory for artifact copies.

    Returns:
        List of Artifact objects for newly created files.
    """
    # The content of *directory* is untrusted: nothing here is followed. A
    # file is copied from the descriptor it was opened with, which must be
    # a regular file below the workspace.
    root, parts = safe_fs.anchor_of(directory)
    after = list_file_names(directory)
    new_files = after - before
    if not new_files:
        return []

    artifacts_dir.mkdir(parents=True, exist_ok=True)
    artifacts: list[Artifact] = []
    # What the conversation already holds counts toward MAX_ARTIFACTS_TOTAL.
    used = stored_bytes(artifacts_dir)

    for filename in sorted(new_files):
        if filename.startswith(_NON_ARTIFACT_PREFIXES):
            continue
        src = directory / filename
        artifact_id = uuid.uuid4().hex[:12]
        stored_name = f"{artifact_id}_{filename}"
        dest = artifacts_dir / stored_name
        room = min(MAX_ARTIFACT_SIZE, MAX_ARTIFACTS_TOTAL - used)
        if room <= 0:
            break
        try:
            size = safe_fs.copy_to(root, (*parts, filename), dest, max_bytes=room)
        except OSError:
            continue
        if size is None:
            continue
        used += size

        # Build path relative to the uploads root (3 levels up from artifacts_dir:
        # uploads / conversations / {id} / artifacts).
        try:
            rel_path = dest.relative_to(artifacts_dir.parent.parent.parent).as_posix()
        except ValueError:
            rel_path = stored_name

        artifacts.append(Artifact(
            name=filename,
            path=rel_path,
            mime_type=_guess_mime(src),
            size=size,
            sha256=file_sha256(dest),
        ))

    return artifacts


def save_content_artifact(
    content: str,
    name: str,
    artifacts_dir: Path,
    mime_type: str = "text/html",
) -> Artifact:
    """Save string content as an artifact file.

    Args:
        content: The text content to save.
        name: Filename for the artifact.
        artifacts_dir: Destination directory.
        mime_type: MIME type of the content.

    Returns:
        An Artifact object describing the saved file.
    """
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    artifact_id = uuid.uuid4().hex[:12]
    stored_name = f"{artifact_id}_{name}"
    dest = artifacts_dir / stored_name
    dest.write_text(content, encoding="utf-8")
    size = dest.stat().st_size

    try:
        rel_path = dest.relative_to(artifacts_dir.parent.parent.parent).as_posix()
    except ValueError:
        rel_path = stored_name

    return Artifact(
        name=name,
        path=rel_path,
        mime_type=mime_type,
        size=size,
        sha256=hashlib.sha256(content.encode("utf-8")).hexdigest(),
    )
