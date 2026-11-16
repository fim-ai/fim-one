"""Asset bundles: an agent and what it uses, exported as one file and imported again."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core.audit import actions
from fim_one.core.audit import writer as audit
from fim_one.db import get_session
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
    document is in the file. ``workflow_ids`` adds workflows of the owner's
    to carry along.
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
    ``created`` lists what was made with what still needs configuring.
    """
    body = await _read_body(request)
    try:
        raw = json.loads(body)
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

    result = await import_bundle(db, current_user, raw)
    return ApiResponse(
        data={
            "agent_id": result.agent_id,
            "created": [asdict(asset) for asset in result.created],
            "warnings": result.warnings,
            "omitted": result.omitted,
        }
    )
