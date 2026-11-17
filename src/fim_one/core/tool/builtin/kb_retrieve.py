"""Knowledge Base retrieval tool for agent use."""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from fim_one.core.tool.base import BaseTool

# The most passages a call may ask for when the agent sets no limit.
_MAX_TOP_K = 50


def _source_name(doc: Any) -> str:
    """Human-readable origin of a retrieved chunk.

    Loaders record the ingest path under ``metadata["source"]``; the grounding
    pipeline already surfaces it, so emitting it here keeps ``simple`` retrieval
    mode at parity and lets the UI name each citation instead of labelling every
    one of them "Knowledge Base".
    """
    metadata = getattr(doc, "metadata", None) or {}
    raw = metadata.get("source") or metadata.get("filename") or ""
    return os.path.basename(str(raw)) or "unknown"


class KBRetrieveTool(BaseTool):
    """Retrieve relevant documents from a knowledge base.

    This tool allows agents to search a user's knowledge base for information
    relevant to a query.  Results include the text content and a relevance score.
    """

    def __init__(
        self,
        user_id: str | None = None,
        kb_ids: list[str] | None = None,
        kb_owner_map: dict[str, str] | None = None,
        kb_resolver: Callable[[Sequence[str]], Awaitable[dict[str, str]]] | None = None,
        top_k: int | None = None,
    ) -> None:
        self._user_id = user_id
        # The agent's setting: the default number of passages and the most
        # a call may ask for. ``None`` leaves both to the model (default 5).
        self._top_k = top_k
        self._bound_kb_ids = kb_ids or []
        self._kb_owner_map = kb_owner_map or {}
        # With no bound knowledge bases the model names one per call. The
        # resolver answers, at that moment, which of the named ones the
        # caller may read (``kb_id → owner_id``); the rest are refused.
        self._kb_resolver = kb_resolver

    @property
    def name(self) -> str:
        return "kb_retrieve"

    @property
    def cacheable(self) -> bool:
        return True

    @property
    def display_name(self) -> str:
        return "KB Retrieve"

    @property
    def description(self) -> str:
        return (
            "Search a knowledge base for documents relevant to a query. "
            "Returns the most relevant text chunks with relevance scores. "
            "Use this when you need to look up information from uploaded documents."
        )

    @property
    def category(self) -> str:
        return "knowledge"

    @property
    def parameters_schema(self) -> dict[str, Any]:
        props: dict[str, Any] = {
            "query": {
                "type": "string",
                "description": "The search query to find relevant documents.",
            },
        }
        required = ["query"]

        if not self._bound_kb_ids:
            props["kb_id"] = {
                "type": "string",
                "description": "The knowledge base ID to search in.",
            }
            required.append("kb_id")

        default_top_k = self._top_k or 5
        props["top_k"] = {
            "type": "integer",
            "description": (
                f"Number of results to return (default: {default_top_k}"
                + (f", at most {self._top_k}" if self._top_k else "")
                + ")."
            ),
            "default": default_top_k,
        }

        return {
            "type": "object",
            "properties": props,
            "required": required,
        }

    async def run(self, **kwargs: Any) -> str:
        query: str = kwargs.get("query", "")
        if not query:
            return "[Error] query is required"

        kb_ids: list[str] = self._bound_kb_ids or (
            [kwargs["kb_id"]] if kwargs.get("kb_id") else []
        )
        if not kb_ids:
            return "[Error] kb_id is required (no bound knowledge bases)"

        top_k: int = int(kwargs.get("top_k", self._top_k or 5))
        # The agent's setting caps it; without one, at most _MAX_TOP_K.
        top_k = max(1, min(top_k, self._top_k or _MAX_TOP_K))
        user_id = self._user_id or os.environ.get("_TOOL_USER_ID", "default")
        # Whose search this is: the person the tool was built for (not the
        # owner whose namespace is read). Documents limited to others are
        # left out; with nobody known, only unlimited ones are returned. The
        # process-wide fallback above is never a viewer.
        viewer_id = self._user_id or None

        if not self._bound_kb_ids and self._kb_resolver is not None:
            try:
                readable = await self._kb_resolver(kb_ids)
            except Exception as exc:
                return f"[Error] {type(exc).__name__}: {exc}"
            if not readable:
                return (
                    f"[Error] Knowledge base '{kb_ids[0]}' is not available: it does not "
                    "exist, is not yours, or has been switched off."
                )
            kb_ids = [kb_id for kb_id in kb_ids if kb_id in readable]

        try:
            from fim_one.web.deps import get_kb_manager

            manager = get_kb_manager()

            # Search all bound KBs and merge results
            all_docs: list[Any] = []
            for kb_id in kb_ids:
                # Use the KB's actual owner for vector store path,
                # falling back to current user for self-owned KBs.
                _kb_user = self._kb_owner_map.get(kb_id, user_id)
                documents = await manager.retrieve(
                    query, kb_id=kb_id, user_id=_kb_user, top_k=top_k, viewer_id=viewer_id
                )
                all_docs.extend(documents)

            # Sort by score descending, take top_k
            all_docs.sort(
                key=lambda d: d.score if d.score is not None else 0, reverse=True
            )
            all_docs = all_docs[:top_k]

            if not all_docs:
                return "No relevant documents found."

            parts: list[str] = []
            for i, doc in enumerate(all_docs, start=1):
                score = f"{doc.score:.3f}" if doc.score is not None else "N/A"
                source = _source_name(doc)
                parts.append(f"[{i}] Source: {source} (score: {score})\n{doc.content}")

            return "\n\n---\n\n".join(parts)

        except Exception as exc:
            return f"[Error] {type(exc).__name__}: {exc}"
