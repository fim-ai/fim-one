"""Skills as the model sees them.

Three fragments, each with hard caps:

- :class:`SkillCatalog`: the names and short descriptions of the skills a
  turn may use, appended to the system instructions (progressive mode).
- :class:`SkillInline`: the skills' instructions themselves (inline mode),
  each cut to :data:`INLINE_SKILL_CHARS` and all of them to
  :data:`INLINE_TOTAL_CHARS`; what was cut is said, and ``read_skill``
  pages through the rest.
- :class:`SkillDocument`: one skill as ``read_skill`` returns it, a page of
  at most :data:`READ_PAGE_CHARS` characters, followed by the list of the
  package's files; or one attached text file, also paged.

The character caps keep every fragment under 10,000 tokens even for text
that tokenizes at one token per character.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from fim_one.core.skills.runtime import SkillView

__all__ = [
    "CATALOG_MAX_SKILLS",
    "CATALOG_TOTAL_CHARS",
    "INLINE_SKILL_CHARS",
    "INLINE_TOTAL_CHARS",
    "READ_PAGE_CHARS",
    "SkillCatalog",
    "SkillDocument",
    "SkillInline",
]

CATALOG_MAX_SKILLS = 100
CATALOG_DESC_CHARS = 120
CATALOG_DESC_MAX_CHARS = 500
CATALOG_NAME_CHARS = 200
CATALOG_TOTAL_CHARS = 8000
INLINE_SKILL_CHARS = 3000
INLINE_TOTAL_CHARS = 9000
READ_PAGE_CHARS = 9000
READ_MAX_FILES_LISTED = 60
READ_PATH_CHARS = 120


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


@dataclass(frozen=True)
class SkillCatalog:
    skills: Sequence[SkillView]
    # Characters of each description shown, at most CATALOG_DESC_MAX_CHARS.
    desc_chars: int = CATALOG_DESC_CHARS

    def render(self) -> str:
        if not self.skills:
            return ""
        lines = [
            "\n\n## Available Skills",
            "Call read_skill(name) to load full content before executing any of these:",
        ]
        used = sum(len(line) + 1 for line in lines)
        shown = 0
        for view in self.skills[:CATALOG_MAX_SKILLS]:
            desc = _cut(
                view.description or "", max(10, min(self.desc_chars, CATALOG_DESC_MAX_CHARS))
            )
            stub = f"- **{_cut(view.name, CATALOG_NAME_CHARS)}**" + (f": {desc}" if desc else "")
            if used + len(stub) + 1 > CATALOG_TOTAL_CHARS - 80:
                break
            lines.append(stub)
            used += len(stub) + 1
            shown += 1
        rest = len(self.skills) - shown
        if rest > 0:
            lines.append(f"- ({rest} more skills not listed)")
        return "\n".join(lines)


@dataclass(frozen=True)
class SkillInline:
    skills: Sequence[SkillView]

    def render(self) -> str:
        if not self.skills:
            return ""
        parts = ["\n\n## Skills (inline)"]
        used = len(parts[0])
        omitted = 0
        for view in self.skills:
            block = [f"\n### {_cut(view.name, CATALOG_NAME_CHARS)}"]
            if view.description:
                block.append(_cut(view.description, CATALOG_DESC_CHARS * 4))
            body = view.content
            if view.script and view.script_type:
                body += f"\n\n```{view.script_type}\n{view.script}\n```"
            if len(body) > INLINE_SKILL_CHARS:
                body = (
                    body[:INLINE_SKILL_CHARS]
                    + f"\n[cut at {INLINE_SKILL_CHARS} characters; "
                    + "call read_skill(name) for the full text]"
                )
            block.append(body)
            for ref in view.resource_refs[:20]:
                block.append(
                    f'- {ref.get("alias", "")}: {ref.get("type", "unknown")} "{ref.get("name", "")}"'
                )
            text = "\n".join(block)
            if used + len(text) > INLINE_TOTAL_CHARS:
                omitted += 1
                continue
            parts.append(text)
            used += len(text) + 1
        if omitted:
            parts.append(
                f"\n({omitted} more skills not shown; call read_skill(name) to load one)"
            )
        return "\n".join(parts)


@dataclass(frozen=True)
class SkillDocument:
    """One page of a skill's instructions, or of one of its attached text files."""

    skill: SkillView
    offset: int = 0
    path: str | None = None
    file_text: str | None = None

    def _full_text(self) -> str:
        if self.path is not None:
            return self.file_text or ""
        out = self.skill.content
        if self.skill.script and self.skill.script_type:
            out += f"\n\n--- Script ({self.skill.script_type}) ---\n{self.skill.script}"
        if self.skill.resource_refs:
            out += "\n\n--- Resource References ---"
            for ref in self.skill.resource_refs[:50]:
                out += (
                    f'\n- {ref.get("alias", "")}: {ref.get("type", "unknown")} "{ref.get("name", "")}"'
                )
        return out

    def render(self) -> str:
        text = self._full_text()
        start = max(0, min(self.offset, len(text)))
        page = text[start : start + READ_PAGE_CHARS]
        end = start + len(page)
        out = page
        if end < len(text):
            args = f'name="{self.skill.name}"'
            if self.path is not None:
                args += f', path="{self.path}"'
            out += (
                f"\n\n[{len(text) - end} more characters; "
                f"call read_skill({args}, offset={end}) for the next part]"
            )
        if self.path is None and self.offset == 0 and self.skill.files:
            out += "\n\n--- Files ---"
            for entry in self.skill.files[:READ_MAX_FILES_LISTED]:
                out += f'\n- {_cut(str(entry.get("path")), READ_PATH_CHARS)} ({entry.get("size", 0)} bytes)'
            if len(self.skill.files) > READ_MAX_FILES_LISTED:
                out += f"\n- ({len(self.skill.files) - READ_MAX_FILES_LISTED} more)"
            out += '\nCall read_skill(name, path="<file>") to read a text file.'
        return out
