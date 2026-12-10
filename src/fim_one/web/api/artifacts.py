"""Artifact listing, download and preview endpoints for conversation tool outputs.

Who may read an artifact: the conversation's owner (a session, or an API
key with the ``chat`` scope), and an embedded session for a conversation
it can see (``web/embed.py``). Every read checks it:

- with the caller's credentials (``Authorization`` header), or
- with a link token from ``POST …/artifacts/{id}/link``: signed, bound to
  the one artifact and the user who asked, valid for
  :data:`LINK_TTL_SECONDS`, and checked again against the conversation's
  owner (and the embed grant, for an embedded session) when used. This is
  what an ``<iframe>`` or a plain download link uses, which cannot send a
  header.

Previews (``GET …/{id}/preview``): HTML and images are served inline with a
``Content-Security-Policy: sandbox`` header, so the page runs in an opaque
origin even when opened directly (it can reach neither the app's storage
nor its parent page); Word, Excel and PowerPoint files are converted to
Markdown on the server (MarkItDown, already a dependency) and returned as
JSON.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import zipfile
from collections import OrderedDict
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import jwt
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse, Response
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import select as sa_select
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core.tool.artifact_utils import PREVIEW_KINDS, artifact_kind, guess_mime
from fim_one.db import get_session, release_session
from fim_one.db.models import Conversation, User
from fim_one.web.auth import (
    ALGORITHM,
    SECRET_KEY,
    _bearer_scheme_optional,
    get_current_user,
)
from fim_one.web.exceptions import AppError
from fim_one.web.schemas.common import ApiResponse, PaginatedResponse

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/conversations", tags=["artifacts"])

_ID_SEGMENT = re.compile(r"[0-9A-Za-z][0-9A-Za-z_-]{0,127}")
global_artifacts_router = APIRouter(prefix="/api", tags=["artifacts"])

UPLOAD_ROOT = Path(os.environ.get("UPLOADS_DIR", "uploads"))

#: How long a link from ``POST …/link`` stays valid.
LINK_TTL_SECONDS = 300
_LINK_TYPE = "artifact_link"

#: The longest Markdown an Office preview returns.
PREVIEW_MAX_CHARS = 500_000
#: An Office file larger than this unpacked is not converted for a preview.
PREVIEW_MAX_UNPACKED_BYTES = 20 * 1024 * 1024
#: Conversions running at once in this process, and how long one may take.
PREVIEW_CONCURRENCY = 2
PREVIEW_TIMEOUT_SECONDS = 30.0
#: Converted previews kept in memory, by content hash.
PREVIEW_CACHE_ENTRIES = 32
PREVIEW_CACHE_MAX_CHARS = 8_000_000

_preview_slots = asyncio.Semaphore(PREVIEW_CONCURRENCY)
_preview_cache: OrderedDict[str, str] = OrderedDict()

# An HTML or SVG preview runs scripts (charts need them) in an opaque
# origin: no access to the app's cookies, storage or parent page, no
# requests of its own (connect-src), no forms, no pop-ups. Scripts, styles,
# images and fonts may come from the page itself or the three public CDNs
# chart libraries are loaded from. What this does not stop: the frame
# navigating itself to another address, and the Referer such a request
# sends (a page's own <meta name="referrer"> can widen it). The frame
# holds nothing but the file itself.
_CDNS = "https://cdnjs.cloudflare.com https://cdn.jsdelivr.net https://unpkg.com"
_SANDBOX_CSP = (
    "sandbox allow-scripts; default-src 'none'; "
    f"script-src 'unsafe-inline' 'unsafe-eval' data: blob: {_CDNS}; "
    f"style-src 'unsafe-inline' data: {_CDNS}; img-src data: blob: {_CDNS}; "
    f"font-src data: {_CDNS}; media-src data: blob:; connect-src 'none'; "
    "form-action 'none'; base-uri 'none'"
)


def _guess_mime(path: str) -> str:
    return guess_mime(path)


def _artifacts_dir(conversation_id: str) -> Path:
    return UPLOAD_ROOT / "conversations" / conversation_id / "artifacts"


def _artifact_entry(conversation_id: str, f: Path) -> dict[str, Any]:
    # stored_name format: {artifact_id}_{original_name}
    parts = f.name.split("_", 1)
    artifact_id = parts[0]
    original_name = parts[1] if len(parts) > 1 else f.name
    mime = _guess_mime(str(f))
    kind = artifact_kind(original_name, mime)
    return {
        "id": artifact_id,
        "name": original_name,
        "mime_type": mime,
        "kind": kind,
        "previewable": kind in PREVIEW_KINDS,
        "size": f.stat().st_size,
        "url": f"/api/conversations/{conversation_id}/artifacts/{artifact_id}",
    }


async def _validate_conversation_ownership(
    conversation_id: str, user_id: str, db: AsyncSession | None = None
) -> None:
    """Ensure the conversation belongs to *user_id*.

    Read on *db* when the caller has a session (one that has already read
    holds its connection: a second session would wait for another while
    holding it), else on a short session of its own.
    """
    query = sa_select(Conversation.id).where(
        Conversation.id == conversation_id,
        Conversation.user_id == user_id,
    )
    if db is not None:
        found = (await db.execute(query)).scalar_one_or_none()
    else:
        from fim_one.db import create_session

        async with create_session() as session:
            found = (await session.execute(query)).scalar_one_or_none()
    if found is None:
        raise AppError("conversation_not_found", status_code=404)


async def _check_embed_scope(
    db: AsyncSession, conversation_id: str, user_id: str, agent_ids: tuple[str, ...]
) -> None:
    """An embedded session reads only its own active conversations with its key's agents."""
    found = (
        await db.execute(
            sa_select(Conversation.id).where(
                Conversation.id == conversation_id,
                Conversation.user_id == user_id,
                Conversation.status == "active",
                Conversation.agent_id.in_(list(agent_ids)),
            )
        )
    ).scalar_one_or_none()
    if found is None:
        raise AppError("conversation_not_found", status_code=404)


async def _embed_grant_agents(db: AsyncSession, grant_id: str, user_id: str) -> tuple[str, ...]:
    """The agents of a still-valid embed grant of *user_id*; refuses an expired or revoked one."""
    from fim_one.db.models import Organization
    from fim_one.db.models.embed import EmbedGrant, EmbedKey

    row = (
        await db.execute(
            sa_select(EmbedGrant, EmbedKey, Organization.is_active)
            .join(EmbedKey, EmbedKey.id == EmbedGrant.embed_key_id)
            .join(Organization, Organization.id == EmbedKey.org_id)
            .where(EmbedGrant.id == grant_id)
        )
    ).one_or_none()
    if row is None:
        raise AppError("artifact_link_invalid", status_code=401)
    grant, key, org_active = row
    expires = grant.expires_at
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    if grant.user_id != user_id or not key.is_active or not org_active or expires <= datetime.now(UTC):
        raise AppError("artifact_link_invalid", status_code=401)
    return tuple(str(a) for a in (key.agent_ids or []))


def _create_link_token(
    user_id: str,
    conversation_id: str,
    artifact_id: str,
    embed_grant_id: str | None,
    api_key_id: str | None = None,
) -> tuple[str, datetime]:
    now = datetime.now(UTC)
    expires = now + timedelta(seconds=LINK_TTL_SECONDS)
    payload: dict[str, Any] = {
        "type": _LINK_TYPE,
        "sub": user_id,
        "cid": conversation_id,
        "aid": artifact_id,
        "iat": now,
        "exp": expires,
    }
    if embed_grant_id:
        payload["eg"] = embed_grant_id
    if api_key_id:
        # Asked for with an API key: the link stops working when the key does.
        payload["ak"] = api_key_id
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM), expires


async def _authorize(
    request: Request,
    conversation_id: str,
    artifact_id: str,
    token: str | None,
    credentials: HTTPAuthorizationCredentials | None,
    db: AsyncSession,
) -> tuple[str, str | None]:
    """The reading user's id and embed grant id, or a refusal (see the module docstring).

    The session's connection is given back before returning: the file is
    sent at the pace its reader takes it, and no connection is held meanwhile.
    """
    reader = await _reader(request, conversation_id, artifact_id, token, credentials, db)
    await release_session(db)
    return reader


async def _reader(
    request: Request,
    conversation_id: str,
    artifact_id: str,
    token: str | None,
    credentials: HTTPAuthorizationCredentials | None,
    db: AsyncSession,
) -> tuple[str, str | None]:
    if token:
        try:
            payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        except jwt.InvalidTokenError as exc:
            raise AppError("artifact_link_invalid", status_code=401) from exc
        if (
            payload.get("type") != _LINK_TYPE
            or payload.get("cid") != conversation_id
            or payload.get("aid") != artifact_id
            or not isinstance(payload.get("sub"), str)
        ):
            raise AppError("artifact_link_invalid", status_code=401)
        user_id: str = payload["sub"]
        user = (await db.execute(sa_select(User).where(User.id == user_id))).scalar_one_or_none()
        if user is None or not user.is_active:
            raise AppError("artifact_link_invalid", status_code=401)
        if user.tokens_invalidated_at is not None:
            issued = payload.get("iat")
            cutoff = user.tokens_invalidated_at
            if cutoff.tzinfo is None:
                cutoff = cutoff.replace(tzinfo=UTC)
            if not isinstance(issued, (int, float)) or datetime.fromtimestamp(issued, tz=UTC) <= cutoff:
                raise AppError("artifact_link_invalid", status_code=401)
        grant_id = payload.get("eg")
        if isinstance(grant_id, str):
            agents = await _embed_grant_agents(db, grant_id, user_id)
            await _check_embed_scope(db, conversation_id, user_id, agents)
            return user_id, grant_id
        if "ak" in payload:
            await _check_link_api_key(request, db, payload["ak"], user_id)
        await _validate_conversation_ownership(conversation_id, user_id, db)
        return user_id, None

    if credentials is None:
        raise AppError("not_authenticated", status_code=401)
    current = await get_current_user(request, credentials, db)
    embed = getattr(request.state, "embed_session", None)
    if embed is not None:
        await _check_embed_scope(db, conversation_id, current.id, tuple(embed.agent_ids))
        return current.id, str(embed.grant_id)
    await _validate_conversation_ownership(conversation_id, current.id, db)
    return current.id, None


async def _check_link_api_key(
    request: Request, db: AsyncSession, key_id: Any, user_id: str
) -> None:
    """A link asked for with an API key reaches what the key reaches now."""
    from fim_one.web.api_key_scopes import enforce_api_key_scopes
    from fim_one.web.derived_credentials import resolve_minting_api_key

    if not isinstance(key_id, str) or not key_id:
        raise AppError("artifact_link_invalid", status_code=401)
    try:
        _, scopes = await resolve_minting_api_key(db, key_id, user_id)
    except AppError as exc:
        raise AppError("artifact_link_invalid", status_code=401) from exc
    enforce_api_key_scopes(request, scopes)


def _find_artifact(conversation_id: str, artifact_id: str) -> tuple[Path, str]:
    """The stored file of an artifact and its original name, or 404."""
    # Both ids are single path segments made of id characters; anything
    # else (".." included) cannot name a conversation's artifact directory.
    if not _ID_SEGMENT.fullmatch(conversation_id) or not _ID_SEGMENT.fullmatch(artifact_id):
        raise AppError("artifact_not_found", status_code=404)
    d = _artifacts_dir(conversation_id)
    if not d.is_dir():
        raise AppError("artifact_not_found", status_code=404)
    for f in d.iterdir():
        if f.name.startswith(f"{artifact_id}_") and f.is_file() and not f.is_symlink():
            parts = f.name.split("_", 1)
            return f, (parts[1] if len(parts) > 1 else f.name)
    raise AppError("artifact_not_found", status_code=404)


def _check_ids(conversation_id: str, artifact_id: str) -> None:
    if not _ID_SEGMENT.fullmatch(conversation_id) or not _ID_SEGMENT.fullmatch(artifact_id):
        raise AppError("artifact_not_found", status_code=404)


@router.get("/{conversation_id}/artifacts", response_model=ApiResponse)
async def list_artifacts(
    conversation_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
) -> ApiResponse:
    """List all artifacts for a conversation."""
    await _validate_conversation_ownership(conversation_id, current_user.id)
    d = _artifacts_dir(conversation_id)
    if not d.exists():
        return ApiResponse(data=[])
    artifacts = [
        _artifact_entry(conversation_id, f)
        for f in sorted(d.iterdir())
        if f.is_file() and not f.is_symlink()
    ]
    return ApiResponse(data=artifacts)


@router.post("/{conversation_id}/artifacts/{artifact_id}/link", response_model=ApiResponse)
async def create_artifact_link(
    conversation_id: str,
    artifact_id: str,
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme_optional),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """A short-lived link to download or preview one artifact (for frames and plain links)."""
    _check_ids(conversation_id, artifact_id)
    user_id, grant_id = await _authorize(request, conversation_id, artifact_id, None, credentials, db)
    _find_artifact(conversation_id, artifact_id)
    api_key_id: str | None = None
    if grant_id is None:
        from fim_one.web.derived_credentials import minting_credential

        _, api_key_id = minting_credential()
    token, expires = _create_link_token(
        user_id, conversation_id, artifact_id, grant_id, api_key_id
    )
    base = f"/api/conversations/{conversation_id}/artifacts/{artifact_id}"
    return ApiResponse(
        data={
            "url": f"{base}?token={token}",
            "preview_url": f"{base}/preview?token={token}",
            "expires_at": expires.isoformat(),
        }
    )


@router.get("/{conversation_id}/artifacts/{artifact_id}")
async def download_artifact(
    conversation_id: str,
    artifact_id: str,
    request: Request,
    token: str | None = Query(None),
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme_optional),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> FileResponse:
    """Download a specific artifact (as an attachment), with credentials or a link token."""
    _check_ids(conversation_id, artifact_id)
    await _authorize(request, conversation_id, artifact_id, token, credentials, db)
    path, original_name = _find_artifact(conversation_id, artifact_id)
    return FileResponse(
        path=str(path),
        filename=original_name,
        media_type=_guess_mime(str(path)),
        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"},
    )


def _office_markdown(path: Path) -> str:
    from fim_one.core.document.markitdown_core import (
        check_archive_limits,
        convert_with_markitdown,
    )

    check_archive_limits(path, max_unpacked_bytes=PREVIEW_MAX_UNPACKED_BYTES)
    return convert_with_markitdown(path)


def _cache_preview(digest: str, markdown: str) -> None:
    _preview_cache[digest] = markdown[: PREVIEW_MAX_CHARS + 1]
    _preview_cache.move_to_end(digest)
    while len(_preview_cache) > PREVIEW_CACHE_ENTRIES or (
        sum(len(v) for v in _preview_cache.values()) > PREVIEW_CACHE_MAX_CHARS
        and len(_preview_cache) > 1
    ):
        _preview_cache.popitem(last=False)


async def _cached_office_markdown(path: Path) -> str:
    """The Markdown of an Office file: from the cache by content hash, or converted.

    At most :data:`PREVIEW_CONCURRENCY` conversions run at once. Waiting for
    a slot and converting share one :data:`PREVIEW_TIMEOUT_SECONDS` budget;
    past it the request gets a timeout, the conversion (if it started)
    finishes in the background holding its slot, and its result goes into
    the cache, so asking again finds it.
    """
    from fim_one.core.tool.artifact_utils import file_sha256

    digest = await asyncio.to_thread(file_sha256, path)
    cached = _preview_cache.get(digest)
    if cached is not None:
        _preview_cache.move_to_end(digest)
        return cached
    loop = asyncio.get_running_loop()
    deadline = loop.time() + PREVIEW_TIMEOUT_SECONDS
    await asyncio.wait_for(_preview_slots.acquire(), timeout=PREVIEW_TIMEOUT_SECONDS)
    task = asyncio.ensure_future(asyncio.to_thread(_office_markdown, path))

    def _done(t: asyncio.Future[str]) -> None:
        _preview_slots.release()
        if not t.cancelled() and t.exception() is None:
            _cache_preview(digest, t.result())

    task.add_done_callback(_done)
    markdown = await asyncio.wait_for(
        asyncio.shield(task), timeout=max(0.0, deadline - loop.time())
    )
    return markdown[: PREVIEW_MAX_CHARS + 1]


@router.get("/{conversation_id}/artifacts/{artifact_id}/preview", response_model=None)
async def preview_artifact(
    conversation_id: str,
    artifact_id: str,
    request: Request,
    token: str | None = Query(None),
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme_optional),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> Response | ApiResponse:
    """Show an artifact in the browser: see the module docstring."""
    _check_ids(conversation_id, artifact_id)
    await _authorize(request, conversation_id, artifact_id, token, credentials, db)
    path, original_name = _find_artifact(conversation_id, artifact_id)
    mime = _guess_mime(str(path))
    kind = artifact_kind(original_name, mime)
    if kind in ("html", "image"):
        headers = {
            "Content-Security-Policy": _SANDBOX_CSP,
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Cache-Control": "private, no-store",
        }
        media_type = "text/html; charset=utf-8" if kind == "html" else mime
        return FileResponse(
            path=str(path),
            media_type=media_type,
            headers=headers,
            content_disposition_type="inline",
            filename=original_name,
        )
    if kind in ("document", "spreadsheet", "presentation"):
        # Office Open XML files are zip packages; anything else under such a
        # name is not converted (MarkItDown would fall back to plain text).
        if not await asyncio.to_thread(zipfile.is_zipfile, path):
            raise AppError("artifact_preview_failed", status_code=422)
        try:
            markdown = await _cached_office_markdown(path)
        except TimeoutError as exc:
            raise AppError("artifact_preview_timeout", status_code=503) from exc
        except Exception as exc:  # a damaged or hostile file must not 500
            logger.info("artifact preview conversion failed: %s", exc)
            raise AppError("artifact_preview_failed", status_code=422) from exc
        truncated = len(markdown) > PREVIEW_MAX_CHARS
        return ApiResponse(
            data={
                "kind": kind,
                "format": "markdown",
                "content": markdown[:PREVIEW_MAX_CHARS],
                "truncated": truncated,
            }
        )
    raise AppError("artifact_preview_unsupported", status_code=415)


def _scan_conv_artifacts(conv_id: str, conv_title: str) -> list[dict[str, object]]:
    """Sync helper: scan one conversation's artifacts dir. Called via to_thread."""
    artifacts_dir = _artifacts_dir(conv_id)
    if not artifacts_dir.exists():
        return []
    results: list[dict[str, object]] = []
    for f in artifacts_dir.iterdir():
        if not f.is_file() or f.is_symlink():
            continue
        file_ts = datetime.fromtimestamp(f.stat().st_mtime, tz=timezone.utc).isoformat()
        results.append({
            **_artifact_entry(conv_id, f),
            "conversation_id": conv_id,
            "conversation_title": conv_title or "Untitled",
            "created_at": file_ts,
        })
    return results


def _matches_type(mime: str, artifact_type: str) -> bool:
    """Mirror the frontend getFilter() categorisation for server-side filtering."""
    if artifact_type == "images":
        return mime.startswith("image/")
    if artifact_type == "html":
        return mime == "text/html"
    if artifact_type == "code":
        return (mime.startswith("text/") or mime == "application/json") and mime != "text/html"
    if artifact_type == "files":
        return not (mime.startswith("image/") or mime.startswith("text/") or mime == "application/json")
    return True


@global_artifacts_router.get("/artifacts", response_model=PaginatedResponse)
async def list_all_artifacts(
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    artifact_type: str | None = Query(None, alias="type"),
    current_user: User = Depends(get_current_user),
) -> PaginatedResponse:
    """List all artifacts across all conversations for the current user.

    Only deliverables (final outputs classified by the fast LLM) are returned.
    Conversations without deliverable metadata are excluded entirely to avoid
    exposing intermediate artifacts.
    """
    from fim_one.db import create_session
    from fim_one.db.models import Message

    async with create_session() as session:
        result = await session.execute(
            sa_select(Conversation.id, Conversation.title).where(
                Conversation.user_id == current_user.id,
            )
        )
        conversations = result.all()

    conv_ids = [conv_id for conv_id, _ in conversations]

    # ── Collect deliverable URLs from assistant messages ──────────────
    # Maps conversation_id → set of deliverable artifact URLs.
    # A conversation present in this dict (even with an empty set) means
    # it has deliverable metadata and should be filtered; absence means
    # the conversation pre-dates the feature and all artifacts are kept.
    conv_deliverable_urls: dict[str, set[str]] = {}

    if conv_ids:
        async with create_session() as session:
            msg_result = await session.execute(
                sa_select(Message.conversation_id, Message.metadata_).where(
                    Message.conversation_id.in_(conv_ids),
                    Message.role == "assistant",
                    Message.metadata_.isnot(None),
                )
            )
            for row_conv_id, raw_meta in msg_result.all():
                # metadata_ may already be a dict (JSON driver) or a string (SQLite).
                meta: dict[str, object] | None = None
                if isinstance(raw_meta, str):
                    try:
                        meta = json.loads(raw_meta)
                    except (json.JSONDecodeError, TypeError):
                        continue
                elif isinstance(raw_meta, dict):
                    meta = raw_meta
                if not meta:
                    continue

                deliverables = meta.get("deliverables")
                if deliverables is None:
                    # This assistant message has metadata but no deliverables
                    # key — skip it (doesn't count as "has deliverable info").
                    continue

                # Mark this conversation as having deliverable info.
                if row_conv_id not in conv_deliverable_urls:
                    conv_deliverable_urls[row_conv_id] = set()
                for d in deliverables if isinstance(deliverables, list) else []:
                    url = d.get("url")
                    if url:
                        conv_deliverable_urls[row_conv_id].add(url)

    # ── Filesystem scan (unchanged) ──────────────────────────────────
    # Offload all filesystem scans to the thread pool concurrently so the
    # event loop is never blocked by Path.iterdir() / f.stat() calls.
    nested = await asyncio.gather(*[
        asyncio.to_thread(_scan_conv_artifacts, conv_id, conv_title)
        for conv_id, conv_title in conversations
    ])
    artifacts: list[dict[str, object]] = [item for sublist in nested for item in sublist]

    # ── Filter to deliverables only ──────────────────────────────────
    # Only keep artifacts explicitly marked as deliverables.
    # Conversations without deliverable metadata are excluded entirely
    # to avoid exposing intermediate/dirty artifacts.
    all_deliverable_urls: set[str] = set()
    for urls in conv_deliverable_urls.values():
        all_deliverable_urls |= urls

    artifacts = [a for a in artifacts if a["url"] in all_deliverable_urls]

    artifacts.sort(key=lambda a: str(a["created_at"]), reverse=True)
    if artifact_type:
        artifacts = [a for a in artifacts if _matches_type(str(a["mime_type"]), artifact_type)]
    total = len(artifacts)
    start = (page - 1) * size
    items = artifacts[start : start + size]
    return PaginatedResponse(
        items=items,
        total=total,
        page=page,
        size=size,
        pages=math.ceil(total / size) if total else 0,
    )
