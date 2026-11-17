"""Read Skill tool — loads full skill content on demand."""

from __future__ import annotations

from typing import Any

from fim_one.core.tool.base import BaseTool

# Attached files larger than this are not decoded for the model.
MAX_FILE_READ_BYTES = 512 * 1024


class ReadSkillTool(BaseTool):
    """Load the full content of a named skill, or one of its attached files.

    The skill is the version the user gets (current or canary, see
    :mod:`fim_one.core.skills.runtime`), and only while every switch is on.
    Output is paged: every result is at most
    :data:`fim_one.core.agent.context.skills.READ_PAGE_CHARS` characters,
    file list included (:class:`fim_one.core.agent.context.SkillDocument`).
    """

    def __init__(
        self,
        skill_ids: list[str],
        user_id: str | None = None,
    ) -> None:
        self._skill_ids = skill_ids
        self._user_id = user_id

    @property
    def name(self) -> str:
        return "read_skill"

    @property
    def cacheable(self) -> bool:
        # Not cached: a switch turned off or a rollout changed mid-conversation
        # must take effect on the next call.
        return False

    @property
    def read_only(self) -> bool:
        return True

    @property
    def display_name(self) -> str:
        return "Read Skill"

    @property
    def description(self) -> str:
        return (
            "Load the full content of a named skill. "
            "Call this before executing any procedure described as a skill. "
            "Returns the complete SOP and optional executable script, and lists "
            "the skill's attached files; pass path to read one of them."
        )

    @property
    def category(self) -> str:
        return "skills"

    @property
    def parameters_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "The name of the skill to load.",
                },
                "path": {
                    "type": "string",
                    "description": "Optional: an attached file of the skill to read instead.",
                },
                "offset": {
                    "type": "integer",
                    "description": "Optional: character offset to continue a long text from.",
                },
            },
            "required": ["name"],
        }

    async def run(self, **kwargs: Any) -> str:
        name = str(kwargs.get("name") or "").strip()
        if not name:
            return "[Error] name is required"
        raw_path = kwargs.get("path")
        path = str(raw_path).strip() if raw_path else None
        try:
            offset = max(0, int(kwargs.get("offset") or 0))
        except (TypeError, ValueError):
            offset = 0

        from fim_one.core.agent.context import SkillDocument
        from fim_one.core.skills.package import is_text_path
        from fim_one.core.skills.runtime import load_skill_file, skill_views
        from fim_one.db import create_session

        try:
            async with create_session() as session:
                views = await skill_views(session, self._skill_ids, self._user_id or "")
                view = next((v for v in views if v.name == name), None)
                if view is None:
                    return f"[Error] skill not found: {name}"
                if path is None:
                    return SkillDocument(view, offset=offset).render()
                data = await load_skill_file(session, view, path)
            if data is None:
                return f"[Error] skill {name} has no file {path}"
            if not is_text_path(path) or len(data) > MAX_FILE_READ_BYTES:
                return (
                    f"[Error] {path} is a binary or large file ({len(data)} bytes) "
                    "and cannot be shown as text"
                )
            text = data.decode("utf-8", errors="replace")
            return SkillDocument(view, offset=offset, path=path, file_text=text).render()
        except Exception as e:
            return f"[Error] failed to load skill: {e}"
