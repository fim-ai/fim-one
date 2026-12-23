"""Skill request/response schemas."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class SkillCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str | None = None
    content: str = Field(default="")
    script: str | None = None
    script_type: Literal["python", "shell"] | None = None
    is_active: bool = True
    resource_refs: list[dict[str, Any]] | None = None


class SkillUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    content: str | None = None
    script: str | None = None
    script_type: Literal["python", "shell"] | None = None
    is_active: bool | None = None
    resource_refs: list[dict[str, Any]] | None = None


class SkillForkRequest(BaseModel):
    """Optional overrides when forking (cloning) a skill."""

    name: str | None = None  # Custom name; defaults to "{original} (Copy)"


class SkillResponse(BaseModel):
    id: str
    user_id: str | None
    name: str
    description: str | None
    content: str | None
    script: str | None
    script_type: str | None
    forked_from: str | None = None
    visibility: str = "personal"
    org_id: str | None = None
    is_active: bool = True
    status: str = "draft"
    publish_status: str | None = None
    published_at: str | None = None
    reviewed_by: str | None = None
    reviewed_at: str | None = None
    review_note: str | None = None
    source: str | None = None
    resource_refs: list[dict[str, Any]] | None = None
    # Attached files of a package skill (owner only); ``None`` for a
    # single-file skill.
    files: list[dict[str, Any]] | None = None
    canary_version: int | None = None
    canary_percent: int = 0
    platform_enabled: bool = True
    created_at: str
    updated_at: str | None


class SkillRolloutRequest(BaseModel):
    """Give version ``canary_version`` to ``canary_percent`` % of users; 0 or ``None`` ends it."""

    canary_version: int | None = None
    canary_percent: int = Field(default=0, ge=0, le=100)


class SkillVersionSummary(BaseModel):
    id: str
    version_number: int
    source: str
    restored_from: int | None = None
    changed_fields: list[str] = []
    file_count: int = 0
    created_at: str


class SkillVersionDiff(BaseModel):
    field: str
    version: Any = None
    current: Any = None


class SkillVersionDetail(SkillVersionSummary):
    snapshot: dict[str, Any]
    diff: list[SkillVersionDiff] = []
