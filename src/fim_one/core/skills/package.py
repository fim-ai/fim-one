"""Skill packages: a zip holding ``SKILL.md`` and the files it refers to.

``SKILL.md`` starts with a YAML front matter block naming the skill::

    ---
    name: weekly-report
    description: Turn the week's tickets into the Monday report.
    ---
    The instructions, in Markdown.

The rest of the archive (scripts, templates, reference data) is kept with
the skill and handed to the model on request (``read_skill``).

An uploaded archive is untrusted. :func:`parse_package` refuses it, naming
the first problem, when:

- it is not a zip, is encrypted, or is larger than :data:`MAX_ARCHIVE_BYTES`;
- it has more than :data:`MAX_FILES` files, a file over
  :data:`MAX_FILE_BYTES`, more than :data:`MAX_TOTAL_BYTES` unpacked, or a
  member that unpacks to more than :data:`MAX_RATIO` times its packed size
  (a zip bomb); sizes are counted while reading, not taken from the header;
- a path is absolute, has a drive letter, a backslash or a control
  character, climbs out with ``..``, or appears twice (compared after
  Unicode NFC normalization, ignoring case);
- a member is a symbolic link or another non-regular file;
- a file's extension is not in :data:`ALLOWED_EXTENSIONS`, or its content
  starts like a native executable (ELF, a PE file, Mach-O) whatever its
  name. This check only catches a binary uploaded by mistake: nothing in a
  package is executed by the server, and a script runs only in the code
  sandbox;
- ``SKILL.md`` is missing, is not UTF-8, its front matter is longer than
  :data:`MAX_FRONT_MATTER_CHARS` or nested too deeply to parse, or lacks
  ``name`` or ``description`` or exceeds their lengths.

An archive the zip reader cannot read (damaged, an unsupported compression
method) is refused the same way. Nothing in an archive is executed or
extracted to disk.
"""

from __future__ import annotations

import hashlib
import importlib
import io
import stat
import unicodedata
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

# PyYAML ships no type information; it is used through ``safe_load`` only.
yaml: Any = importlib.import_module("yaml")

__all__ = [
    "ALLOWED_EXTENSIONS",
    "MAX_ARCHIVE_BYTES",
    "MAX_FILES",
    "MAX_FILE_BYTES",
    "MAX_RATIO",
    "MAX_TOTAL_BYTES",
    "PackageError",
    "PackageFile",
    "SkillPackage",
    "parse_package",
    "parse_skill_md",
]

MAX_ARCHIVE_BYTES = 5 * 1024 * 1024
MAX_FILES = 100
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_TOTAL_BYTES = 10 * 1024 * 1024
MAX_RATIO = 100
MAX_PATH_CHARS = 255
MAX_NAME_CHARS = 200
MAX_DESCRIPTION_CHARS = 1024
MAX_BODY_CHARS = 100_000
MAX_FRONT_MATTER_CHARS = 8 * 1024

SKILL_FILE = "SKILL.md"

#: File types a package may carry: text, scripts run in the sandbox, and
#: the documents and images a skill uses as templates or references.
ALLOWED_EXTENSIONS: frozenset[str] = frozenset(
    {
        # text and data
        ".md", ".txt", ".json", ".yaml", ".yml", ".toml", ".csv", ".tsv",
        ".xml", ".ini", ".cfg", ".sql", ".html", ".htm", ".css",
        ".j2", ".jinja", ".tmpl", ".tpl",
        # scripts (run inside the code sandbox, never by the server)
        ".py", ".sh", ".js", ".mjs", ".ts",
        # documents and images
        ".pdf", ".docx", ".xlsx", ".pptx",
        ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp",
    }
)

_EXECUTABLE_MAGIC: tuple[bytes, ...] = (
    b"\x7fELF",  # ELF
    b"\xfe\xed\xfa\xce",  # Mach-O 32
    b"\xfe\xed\xfa\xcf",  # Mach-O 64
    b"\xce\xfa\xed\xfe",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",  # Mach-O universal / Java class
)

_TEXT_EXTENSIONS = frozenset(
    {
        ".md", ".txt", ".json", ".yaml", ".yml", ".toml", ".csv", ".tsv",
        ".xml", ".ini", ".cfg", ".sql", ".html", ".htm", ".css",
        ".j2", ".jinja", ".tmpl", ".tpl", ".py", ".sh", ".js", ".mjs", ".ts", ".svg",
    }
)


def _is_executable(data: bytes) -> bool:
    """ELF, Mach-O, or a PE file (``MZ`` whose ``e_lfanew`` points at ``PE\\0\\0``).

    A bare ``MZ`` start is not enough: a text file may begin with it.
    """
    if data.startswith(_EXECUTABLE_MAGIC):
        return True
    if data.startswith(b"MZ") and len(data) >= 0x40:
        offset = int.from_bytes(data[0x3C:0x40], "little")
        return data[offset : offset + 4] == b"PE\0\0"
    return False


class PackageError(ValueError):
    """The archive was refused; ``code`` names why, ``detail`` says where."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class PackageFile:
    path: str
    data: bytes
    sha256: str

    @property
    def size(self) -> int:
        return len(self.data)


@dataclass(frozen=True)
class SkillPackage:
    name: str
    description: str
    body: str
    files: list[PackageFile] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)


def is_text_path(path: str) -> bool:
    """Whether a package file of this name is text the model can be shown."""
    return PurePosixPath(path).suffix.lower() in _TEXT_EXTENSIONS


def parse_skill_md(text: str) -> tuple[dict[str, Any], str]:
    """The front matter and body of a ``SKILL.md``; refuses one without the required fields."""
    if text.startswith("﻿"):
        text = text[1:]
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        raise PackageError("skill_md_no_front_matter", "SKILL.md must start with a '---' line")
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        raise PackageError("skill_md_no_front_matter", "the front matter has no closing '---'")
    front = "".join(lines[1:end])
    if len(front) > MAX_FRONT_MATTER_CHARS:
        raise PackageError(
            "skill_md_front_matter_too_long",
            f"the front matter is longer than {MAX_FRONT_MATTER_CHARS} characters",
        )
    try:
        meta = yaml.safe_load(front) or {}
    except yaml.YAMLError as exc:
        raise PackageError("skill_md_bad_front_matter", f"invalid YAML: {exc}") from exc
    except RecursionError as exc:
        raise PackageError("skill_md_bad_front_matter", "the front matter is nested too deeply") from exc
    if not isinstance(meta, dict):
        raise PackageError("skill_md_bad_front_matter", "the front matter must be a mapping")
    body = "".join(lines[end + 1 :]).strip("\n")

    for key, limit in (("name", MAX_NAME_CHARS), ("description", MAX_DESCRIPTION_CHARS)):
        value = meta.get(key)
        if not isinstance(value, str) or not value.strip():
            raise PackageError("skill_md_missing_field", f"front matter field '{key}' is required")
        if len(value.strip()) > limit:
            raise PackageError(
                "skill_md_field_too_long", f"'{key}' is longer than {limit} characters"
            )
        meta[key] = value.strip()
    if len(body) > MAX_BODY_CHARS:
        raise PackageError(
            "skill_md_too_long", f"the instructions are longer than {MAX_BODY_CHARS} characters"
        )
    return meta, body


def _clean_path(raw: str) -> str:
    if "\\" in raw or any(unicodedata.category(ch) == "Cc" for ch in raw):
        raise PackageError("unsafe_path", raw.encode("unicode_escape").decode("ascii")[:80])
    if raw.startswith("/") or (len(raw) > 1 and raw[1] == ":"):
        raise PackageError("unsafe_path", raw)
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise PackageError("unsafe_path", raw)
    path = unicodedata.normalize("NFC", "/".join(parts))
    if len(path) > MAX_PATH_CHARS:
        raise PackageError("unsafe_path", raw[:80])
    return path


def _read_capped(zf: zipfile.ZipFile, info: zipfile.ZipInfo, limit: int) -> bytes:
    """The member's bytes, refused as soon as more than *limit* come out."""
    out = bytearray()
    with zf.open(info) as fh:
        while True:
            chunk = fh.read(64 * 1024)
            if not chunk:
                break
            out.extend(chunk)
            if len(out) > limit:
                raise PackageError("file_too_large", info.filename)
    return bytes(out)


def parse_package(data: bytes) -> SkillPackage:
    """Check an uploaded archive and read it into a :class:`SkillPackage`."""
    try:
        return _parse_package(data)
    except PackageError:
        raise
    except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, NotImplementedError, OSError) as exc:
        raise PackageError("archive_unreadable", f"{type(exc).__name__}: {exc}"[:200]) from exc


def _parse_package(data: bytes) -> SkillPackage:
    if len(data) > MAX_ARCHIVE_BYTES:
        raise PackageError("archive_too_large", f"over {MAX_ARCHIVE_BYTES} bytes")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, ValueError) as exc:
        raise PackageError("not_a_zip", str(exc)) from exc

    with zf:
        members: list[tuple[str, zipfile.ZipInfo]] = []
        for info in zf.infolist():
            mode = info.external_attr >> 16
            if info.is_dir():
                continue
            if mode and stat.S_ISLNK(mode):
                raise PackageError("symlink_not_allowed", info.filename)
            if mode and stat.S_IFMT(mode) not in (0, stat.S_IFREG):
                raise PackageError("special_file_not_allowed", info.filename)
            if info.flag_bits & 0x1:
                raise PackageError("encrypted_not_allowed", info.filename)
            path = _clean_path(info.filename)
            if path.split("/")[0] == "__MACOSX" or path.rsplit("/", 1)[-1] == ".DS_Store":
                continue
            members.append((path, info))

        if not members:
            raise PackageError("skill_md_missing", "the archive is empty")
        if len(members) > MAX_FILES:
            raise PackageError("too_many_files", f"more than {MAX_FILES} files")

        # A package zipped from its folder has everything under one
        # directory: that directory is the package root.
        roots = {p.split("/", 1)[0] for p, _ in members}
        prefix = ""
        if len(roots) == 1 and all("/" in p for p, _ in members):
            prefix = next(iter(roots)) + "/"

        seen: set[str] = set()
        total = 0
        skill_md: bytes | None = None
        files: list[PackageFile] = []
        for raw_path, info in members:
            path = raw_path[len(prefix) :]
            key = path.casefold()
            if key in seen:
                raise PackageError("duplicate_path", path)
            seen.add(key)
            suffix = PurePosixPath(path).suffix.lower()
            if path != SKILL_FILE and suffix not in ALLOWED_EXTENSIONS:
                raise PackageError("file_type_not_allowed", path)
            if info.file_size > MAX_FILE_BYTES:
                raise PackageError("file_too_large", path)
            content = _read_capped(zf, info, MAX_FILE_BYTES)
            if info.compress_size and len(content) > MAX_RATIO * max(info.compress_size, 1):
                raise PackageError("compression_ratio_too_high", path)
            total += len(content)
            if total > MAX_TOTAL_BYTES:
                raise PackageError("archive_too_large", f"over {MAX_TOTAL_BYTES} bytes unpacked")
            if _is_executable(content):
                raise PackageError("executable_not_allowed", path)
            if path == SKILL_FILE:
                skill_md = content
                continue
            files.append(PackageFile(path, content, hashlib.sha256(content).hexdigest()))

    if skill_md is None:
        raise PackageError("skill_md_missing", f"no {SKILL_FILE} at the package root")
    try:
        text = skill_md.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PackageError("skill_md_not_utf8", str(exc)) from exc
    meta, body = parse_skill_md(text)
    files.sort(key=lambda f: f.path)
    return SkillPackage(
        name=meta["name"],
        description=meta["description"],
        body=body,
        files=files,
        metadata={k: v for k, v in meta.items() if k not in ("name", "description")},
    )
