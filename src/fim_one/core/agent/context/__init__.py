"""Typed fragments injected into the model's messages.

Each fragment is a class with hard caps that renders its own text; call
sites never assemble injected text themselves (``CLAUDE.md``,
"Model-Visible Context Rules").
"""

from __future__ import annotations

from .host_page import HostPageContext
from .skills import SkillCatalog, SkillDocument, SkillInline
from .tool_notices import ToolCallStoppedNotice, ToolOutputInlineNotice, ToolOutputSavedNotice

__all__ = [
    "HostPageContext",
    "SkillCatalog",
    "SkillDocument",
    "SkillInline",
    "ToolCallStoppedNotice",
    "ToolOutputInlineNotice",
    "ToolOutputSavedNotice",
]
