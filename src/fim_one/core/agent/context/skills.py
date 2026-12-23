"""Skills as the model sees them.

Three fragments, each with hard caps:

- :class:`SkillCatalog`: the names and short descriptions of the skills a
  turn may use, appended to the system instructions (progressive mode).
- :class:`SkillInline`: the skills' instructions themselves (inline mode),
  each cut to :data:`INLINE_SKILL_CHARS` and all of them to
  :data:`INLINE_TOTAL_CHARS`; what was cut is said, and ``read_skill``
  pages through the rest.
- :class:`SkillDocument`: one skill as ``read_skill`` returns it: at most
  :data:`READ_PAGE_CHARS` characters in all, the page of instructions, the
  continuation note and (on the first page) the list of the package's
  files, which takes at most :data:`READ_FILES_LIST_CHARS` of them; or one
  attached text file, paged within the same total.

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
# Below the size at which a tool result is moved to a workspace file
# (``WORKSPACE_OFFLOAD_THRESHOLD``, 8000): the model would see the start of the
# page and not the line that says how to read on.
READ_PAGE_CHARS = 7500
READ_MAX_FILES_LISTED = 60
READ_PATH_CHARS = 120
READ_FILES_LIST_CHARS = 2000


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

    def _files_listing(self) -> str:
        if self.path is not None or self.offset != 0 or not self.skill.files:
            return ""
        head = "\n\n--- Files ---"
        tail = '\nCall read_skill(name, path="<file>") to read a text file.'
        out = head
        shown = 0
        for entry in self.skill.files[:READ_MAX_FILES_LISTED]:
            line = f'\n- {_cut(str(entry.get("path")), READ_PATH_CHARS)} ({entry.get("size", 0)} bytes)'
            if len(out) + len(line) + len(tail) + 40 > READ_FILES_LIST_CHARS:
                break
            out += line
            shown += 1
        rest = len(self.skill.files) - shown
        if rest > 0:
            out += f"\n- ({rest} more)"
        return out + tail

    def _note(self, remaining: int, offset: int) -> str:
        args = f'name="{self.skill.name}"'
        if self.path is not None:
            args += f', path="{self.path}"'
        return (
            f"\n\n[{remaining} more characters; "
            f"call read_skill({args}, offset={offset}) for the next part]"
        )

    def render(self) -> str:
        text = self._full_text()
        listing = self._files_listing()
        # The note names the skill and file in full (a cut name could not be
        # read on); its room is reserved at its longest for this text.
        widest = 10 ** len(str(len(text))) - 1
        page_chars = max(1, READ_PAGE_CHARS - len(listing) - len(self._note(widest, widest)))
        start = max(0, min(self.offset, len(text)))
        page = text[start : start + page_chars]
        end = start + len(page)
        out = page
        if end < len(text):
            out += self._note(len(text) - end, end)
        return out + listing
