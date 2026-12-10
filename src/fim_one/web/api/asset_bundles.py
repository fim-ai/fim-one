"""Asset bundles: an agent and what it uses, exported as one file and imported again."""

from __future__ import annotations

import json
import time
from collections import deque
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core.audit import actions
from fim_one.core.audit import writer as audit
from fim_one.db import get_session, release_session
from fim_one.db.models import User
from fim_one.web.auth import get_current_user
from fim_one.web.exceptions import AppError
from fim_one.web.schemas.common import ApiResponse
from fim_one.web.services.asset_bundle import (
    MAX_BUNDLE_BYTES,
    MAX_ITEMS,
    export_agent_bundle,
    import_bundle,
)

router = APIRouter(tags=["asset-bundles"])

# How deep the JSON of a bundle may nest. A workflow blueprint is a few
# levels; a file nested by the thousand is not a bundle.
_MAX_DEPTH = 64

# How many imports one user may start in a minute. One import writes up to
# ``MAX_ASSETS`` assets and ``MAX_ACTIONS`` connector actions; this bounds
# what a loop of them writes. Counted in this process: with several server
# processes the bound is this many per process.
IMPORTS_PER_MINUTE = 10
_WINDOW_SECONDS = 60.0
_recent_imports: dict[str, deque[float]] = {}


def _now() -> float:
    return time.monotonic()


def _check_import_rate(user_id: str) -> None:
    """Count one import for *user_id*, or refuse it (429) when the minute is used up."""
    now = _now()
    recent = _recent_imports.setdefault(user_id, deque())
    while recent and now - recent[0] >= _WINDOW_SECONDS:
        recent.popleft()
    if len(recent) >= IMPORTS_PER_MINUTE:
        wait = max(1, int(_WINDOW_SECONDS - (now - recent[0])) + 1)
        raise AppError(
            "bundle_import_rate_limited",
            status_code=429,
            detail=(
                f"At most {IMPORTS_PER_MINUTE} bundles can be imported per minute. "
                f"Try again in {wait} seconds."
            ),
            detail_args={"limit": str(IMPORTS_PER_MINUTE), "seconds": str(wait)},
        )
    recent.append(now)
    # Users who have not imported for a minute are dropped, so the table
    # holds only those importing now.
    if len(_recent_imports) > 1024:
        idle = [k for k, v in _recent_imports.items() if not v or now - v[-1] >= _WINDOW_SECONDS]
        for key in idle:
            del _recent_imports[key]


def _not_json_constant(name: str) -> Any:
    """``NaN`` and ``Infinity`` are not JSON, and PostgreSQL does not store them."""
    raise ValueError(f"{name} is not a JSON value")


def _holds_nul(value: Any) -> bool:
    """Whether a string or a key anywhere in *value* holds a NUL, which no text column stores."""
    stack: list[Any] = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            if "\x00" in node:
                return True
        elif isinstance(node, dict):
            stack.extend(node.keys())
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return False


def _too_large() -> AppError:
    limit_mb = MAX_BUNDLE_BYTES // (1024 * 1024)
    return AppError(
        "bundle_too_large",
        status_code=413,
        detail=f"The bundle is larger than {limit_mb} MB.",
        detail_args={"limit_mb": str(limit_mb)},
    )


async def _read_body(request: Request) -> bytes:
    """The request body, refused as soon as it is known to be over the limit."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BUNDLE_BYTES:
        raise _too_large()
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BUNDLE_BYTES:
            raise _too_large()
        chunks.append(chunk)
    return b"".join(chunks)


def _depth_within(value: Any, limit: int) -> bool:
    """Whether *value* nests no deeper than *limit*, without recursing."""
    level: list[Any] = [value]
    depth = 0
    while level:
        depth += 1
        if depth > limit:
            return False
        below: list[Any] = []
        for node in level:
            if isinstance(node, dict):
                below.extend(v for v in node.values() if isinstance(v, (dict, list)))
            elif isinstance(node, list):
                below.extend(v for v in node if isinstance(v, (dict, list)))
        level = below
    return True


@router.get("/api/agents/{agent_id}/export-bundle")
async def export_bundle(
    agent_id: str,
    workflow_ids: list[str] | None = Query(None, max_length=MAX_ITEMS["workflows"]),  # noqa: B008
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> Response:
    """Download an agent with the skills, workflows, connectors, MCP servers and
    knowledge-base definitions it references, as one JSON file.

    Only the agent's owner may export it, and only what the owner owns is
    written: a referenced asset of somebody else's is listed under
    ``omitted``. No credential, env or header value, database connection or
    document is in the file. The agent's instructions and each skill's
    content and script are written as they are; ``review`` lists those of
    them that hold something shaped like a secret, and the long opaque
    values left in other fields by their path, for the owner to look at
    before sharing the file. Each asset's ``cut`` lists the paths of the
    values removed. ``workflow_ids`` adds workflows of the owner's to
    carry along. An agent with more than a file holds is refused with
    ``bundle_export_too_large``, naming the part that does not fit.
    """
    bundle = await export_agent_bundle(db, current_user, agent_id, workflow_ids=workflow_ids)

    content = json.dumps(bundle, ensure_ascii=False, indent=2)
    if len(content.encode("utf-8")) > MAX_BUNDLE_BYTES:
        # A file an import would refuse is not handed out.
        raise _too_large()

    counts = {
        key: len(bundle[key])
        for key in ("skills", "workflows", "connectors", "mcp_servers", "knowledge_bases")
    }
    # The record is written on a session of its own: this one gives its
    # connection back first, so the request never waits for a second
    # connection while holding one.
    await release_session(db)
    await audit.record(
        actions.EXPORT_ASSET_BUNDLE,
        actor=audit.actor_of(current_user),
        target_type="agent",
        target_id=agent_id,
        target_label=bundle["agent"]["name"],
        detail="; ".join(f"{key}={count}" for key, count in counts.items())
        + f"; omitted={len(bundle['omitted'])}",
    )

    name = str(bundle["agent"]["name"])
    safe_name = "".join(c if c.isascii() and (c.isalnum() or c in "-_") else "-" for c in name)
    stamp = datetime.now(UTC).strftime("%Y%m%d")
    return Response(
        content=content,
        media_type="application/json",
        headers={
            "Content-Disposition": f'attachment; filename="agent-bundle-{safe_name}-{stamp}.json"'
        },
    )


@router.post("/api/asset-bundles/import", response_model=ApiResponse)
async def import_asset_bundle(
    request: Request,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Create the agent and the assets of an exported bundle as the caller's own.

    The body is the bundle file. Everything is created private and
    unpublished, with no credential; a name the caller already uses gets
    ``(imported)`` appended and nothing existing is replaced. Each asset is
    checked as its own create endpoint checks it (a stdio MCP server needs
    a platform administrator), and a bundle that fails creates nothing.
    ``created`` lists what was made with what still needs configuring,
    ``warnings`` what the importer should know, each as a code with its
    arguments. One user can start ``IMPORTS_PER_MINUTE`` imports a minute.
    """
    _check_import_rate(current_user.id)
    body = await _read_body(request)
    try:
        raw = json.loads(body, parse_constant=_not_json_constant)
    except (ValueError, RecursionError):
        raise AppError(
            "bundle_invalid_format",
            status_code=400,
            detail="This file is not a FIM One asset bundle.",
        ) from None
    if not _depth_within(raw, _MAX_DEPTH):
        raise AppError(
            "bundle_invalid",
            status_code=422,
            detail="The bundle is nested too deeply.",
            detail_args={"reason": "The bundle is nested too deeply."},
        )

    if _holds_nul(raw):
        raise AppError(
            "bundle_invalid",
            status_code=422,
            detail="The bundle holds a NUL character.",
            detail_args={"reason": "The bundle holds a NUL character."},
        )

    result = await import_bundle(db, current_user, raw)
    return ApiResponse(
        data={
            "agent_id": result.agent_id,
            "created": [asdict(asset) for asset in result.created],
            "warnings": [asdict(warning) for warning in result.warnings],
            "omitted": result.omitted,
        }
    )
