"""URL → Markdown importer using Jina Reader API."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fim_one.core.security import fetch_capped, get_safe_async_client, validate_url

logger = logging.getLogger(__name__)

_JINA_READER_BASE = "https://r.jina.ai/"
_MAX_CONCURRENT = 3
# Callers pass their own limit (the knowledge-base upload limit); this is the
# fallback for one that does not.
DEFAULT_MAX_BYTES = 50 * 1024 * 1024
# One deadline per URL, redirects and body included. A file download gets
# at least 120 s, and longer for a larger limit: enough for the whole limit
# at 256 KB/s (about 2 Mbit/s), so 200 s for the default 50 MB.
_MIN_FILE_DEADLINE_SECONDS = 120.0
_SLOWEST_DOWNLOAD_BYTES_PER_SECOND = 256 * 1024
_PAGE_DEADLINE_SECONDS = 60.0

_FILE_EXTENSIONS = {".pdf", ".docx", ".xlsx", ".xls", ".pptx", ".csv", ".txt", ".md", ".markdown"}


def file_deadline_seconds(max_bytes: int) -> float:
    """How long a file download with this size limit may take in all."""
    return max(_MIN_FILE_DEADLINE_SECONDS, max_bytes / _SLOWEST_DOWNLOAD_BYTES_PER_SECOND)


async def fetch_url_as_markdown(
    url: str, jina_api_key: str, *, max_bytes: int = DEFAULT_MAX_BYTES
) -> dict[str, Any]:
    """Fetch a URL via Jina Reader and return title + markdown content.

    Returns a dict with keys: ``url``, ``title``, ``content``.
    Raises ``httpx.HTTPStatusError`` on non-2xx responses and
    :class:`~fim_one.core.security.ResponseTooLarge` when Jina's answer is
    longer than *max_bytes*.
    """
    headers = {
        "Authorization": f"Bearer {jina_api_key}",
        "Accept": "application/json",
        "X-Return-Format": "markdown",
    }
    async with get_safe_async_client(timeout=30) as client:
        resp = await fetch_capped(
            client,
            "GET",
            f"{_JINA_READER_BASE}{url}",
            max_bytes=max_bytes,
            deadline=_PAGE_DEADLINE_SECONDS,
            headers=headers,
        )
    resp.raise_for_status()
    data = resp.json()
    payload = data.get("data", {})
    return {
        "url": url,
        "title": payload.get("title") or url,
        "content": payload.get("content", ""),
    }


async def resolve_url(
    url: str, jina_api_key: str, *, max_bytes: int = DEFAULT_MAX_BYTES
) -> dict[str, Any]:
    """Unified URL resolution entry point.

    Detects whether the URL points to a direct file download or a web page:

    - If the URL path ends with a known file extension (see ``_FILE_EXTENSIONS``),
      the file bytes are downloaded directly and the result includes
      ``{"mode": "file", "url": ..., "filename": ..., "ext": ..., "file_bytes": ...}``.
    - Otherwise Jina Reader is used to convert the page to Markdown and the
      result mirrors ``fetch_url_as_markdown`` with an added ``"mode": "markdown"``
      key: ``{"mode": "markdown", "url": ..., "title": ..., "content": ...}``.

    A download or a Jina answer longer than *max_bytes* (counted after
    decompression) raises :class:`~fim_one.core.security.ResponseTooLarge`
    without being read further.
    """
    parsed = urlparse(url)
    suffix = Path(parsed.path).suffix.lower()

    if suffix in _FILE_EXTENSIONS:
        await asyncio.to_thread(validate_url, url)
        filename = Path(parsed.path).name or "download"
        async with get_safe_async_client(timeout=60) as client:
            resp = await fetch_capped(
                client, "GET", url, max_bytes=max_bytes, deadline=file_deadline_seconds(max_bytes)
            )
        resp.raise_for_status()
        return {
            "mode": "file",
            "url": url,
            "filename": filename,
            "ext": suffix,
            "file_bytes": resp.content,
        }
    else:
        fetched = await fetch_url_as_markdown(url, jina_api_key, max_bytes=max_bytes)
        return {
            "mode": "markdown",
            "url": fetched["url"],
            "title": fetched["title"],
            "content": fetched["content"],
        }


def get_jina_api_key() -> str:
    key = os.environ.get("JINA_API_KEY", "")
    if not key:
        raise ValueError("JINA_API_KEY is not set")
    return key
