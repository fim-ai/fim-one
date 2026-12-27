"""HTML document loader with simple tag stripping."""

from __future__ import annotations

import asyncio
import re
from html import unescape
from pathlib import Path

from .base import BaseLoader, LoadedDocument


class HTMLLoader(BaseLoader):
    """Load HTML files by stripping tags."""

    _TAG_RE = re.compile(r"<[^>]+>")
    # Every tag but the ones that tell the cells and rows of a table apart.
    _NON_TABLE_TAG_RE = re.compile(r"<(?!/?t(?:able|r|h|d)\b)[^>]+>", re.IGNORECASE)
    # From the text of one cell to the text of the next cell in its row.
    _CELL_BREAK_RE = re.compile(r"(?:(?<!\s)\s+)?</t[dh]\s*>\s*<t[dh]\b[^>]*>\s*", re.IGNORECASE)
    _MULTI_NEWLINE_RE = re.compile(r"\n{3,}")

    async def load(self, path: Path) -> list[LoadedDocument]:
        raw = await asyncio.to_thread(path.read_text, encoding="utf-8", errors="replace")
        text = self._strip_tags(raw)
        if not text.strip():
            return []
        return [
            LoadedDocument(
                content=text.strip(),
                metadata={"source": str(path)},
            )
        ]

    def _strip_tags(self, html: str) -> str:
        # Remove script and style blocks
        text = re.sub(
            r"<(script|style)[^>]*>.*?</\1>",
            "",
            html,
            flags=re.DOTALL | re.IGNORECASE,
        )
        # Start a new line where a block, a list or a table row does
        text = re.sub(
            r"<(br|hr|ul|ol|dl|table|/p|/div|/li|/dt|/dd|/tr|/caption|/title|/h[1-6]"
            r"|/address|/article|/aside|/blockquote|/figcaption|/footer|/header|/main"
            r"|/nav|/section|/summary)[^>]*>",
            "\n",
            text,
            flags=re.IGNORECASE,
        )
        # Keep the cells of a row apart, on one line
        text = self._NON_TABLE_TAG_RE.sub("", text)
        text = self._CELL_BREAK_RE.sub(" | ", text)
        # Strip remaining tags
        text = self._TAG_RE.sub("", text)
        # Decode entities only now: "&lt;b&gt;" is text, not a tag
        text = unescape(text).replace("\xa0", " ")
        # Collapse multiple newlines
        text = self._MULTI_NEWLINE_RE.sub("\n\n", text)
        return text
