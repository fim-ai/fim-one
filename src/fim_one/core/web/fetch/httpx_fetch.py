"""Plain httpx web fetch backend with stdlib HTML text extraction."""

from __future__ import annotations

from html.parser import HTMLParser

from fim_one.core.security import fetch_capped, get_safe_async_client

from .base import BaseWebFetch

_DEFAULT_TIMEOUT = 30
# The most of a page that is read: the web_fetch tool returns 20,000
# characters of its text.
MAX_PAGE_BYTES = 5 * 1024 * 1024
_DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; FIM-One/1.0; +https://fim.ai)",
    "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.8",
}
_SKIP_TAGS = frozenset({"script", "style", "head", "noscript", "svg", "iframe", "nav", "footer"})


class _TextExtractor(HTMLParser):
    """Extracts visible text from HTML, skipping non-content tags."""

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIP_TAGS:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            text = data.strip()
            if text:
                self.parts.append(text)


def _strip_html(raw_html: str) -> str:
    parser = _TextExtractor()
    parser.feed(raw_html)
    return "\n".join(parser.parts)


class HttpxFetch(BaseWebFetch):
    """Fetches pages directly with httpx and extracts plain text from HTML."""

    def __init__(self, *, timeout: int = _DEFAULT_TIMEOUT) -> None:
        self._timeout = timeout

    async def fetch(self, url: str) -> str:
        # The timeout also bounds the whole exchange; a page longer than
        # the limit is read up to it (the tool shows far less of it).
        async with get_safe_async_client(timeout=self._timeout, headers=_DEFAULT_HEADERS) as client:
            resp = await fetch_capped(
                client,
                "GET",
                url,
                max_bytes=MAX_PAGE_BYTES,
                deadline=self._timeout,
                truncate=True,
                follow_redirects=True,
            )
        resp.raise_for_status()
        content_type = resp.headers.get("content-type", "")
        if "html" in content_type:
            return _strip_html(resp.text)
        return resp.text
