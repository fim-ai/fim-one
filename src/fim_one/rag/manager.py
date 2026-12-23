"""Knowledge Base pipeline manager — orchestrates load → chunk → embed → store."""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import logging
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fim_one.core.embedding.base import BaseEmbedding
from fim_one.core.reranker.base import BaseReranker
from fim_one.core.utils import spawn_background
from fim_one.rag.base import BaseRetriever, Document
from fim_one.rag.chunking import MAX_CHUNK_SIZE, get_chunker
from fim_one.rag.loaders import loader_for_extension
from fim_one.rag.retrieval_log import record_retrieval, relevance
from fim_one.rag.retriever.dense import DenseRetriever
from fim_one.rag.retriever.hybrid import HybridRetriever
from fim_one.rag.retriever.sparse import FTSRetriever
from fim_one.rag.store.lancedb import LanceDBVectorStore

if TYPE_CHECKING:
    from fim_one.core.model.openai_compatible import OpenAICompatibleLLM

logger = logging.getLogger(__name__)

#: Retrieval records waiting to be written. One task writes them in turn, so
#: a slow database costs one pooled connection however many searches run;
#: past the limit a search goes unrecorded.
_MAX_PENDING_RECORDS = 500
_pending_records: deque[dict[str, Any]] = deque()
_record_writer: asyncio.Task[Any] | None = None
#: Records turned away since the queue was last empty.
_dropped_records = 0


async def _write_pending_records() -> None:
    global _dropped_records
    try:
        while _pending_records:
            record = _pending_records.popleft()
            try:
                await record_retrieval(**record)
            except Exception:
                # One bad record does not leave the rest waiting for the
                # next search.
                logger.warning("Retrieval record could not be written", exc_info=True)
    except asyncio.CancelledError:
        # Shutting down: what is still waiting is not written later by
        # another loop.
        _pending_records.clear()
        raise
    finally:
        if _dropped_records:
            logger.warning(
                "%d retrieval records were not kept: %d were already waiting",
                _dropped_records,
                _MAX_PENDING_RECORDS,
            )
            _dropped_records = 0


def _queue_record(**record: Any) -> None:
    global _record_writer, _dropped_records
    if len(_pending_records) >= _MAX_PENDING_RECORDS:
        _dropped_records += 1
        return
    # The search's time, not the write's; and only what the record needs
    # of the results (their count and relevance), not their text.
    record.setdefault("created_at", datetime.now(UTC))
    record["documents"] = [Document(content="", score=relevance(d)) for d in record["documents"]]
    _pending_records.append(record)
    loop = asyncio.get_running_loop()
    if _record_writer is None or _record_writer.done() or _record_writer.get_loop() is not loop:
        # A context of its own: it writes the records of every request,
        # not only of the one that started it.
        _record_writer = spawn_background(
            _write_pending_records(), name="kb-retrieval-events", context=contextvars.Context()
        )


async def _owner_for_caller(db: Any, kb_id: str, caller_user_id: str | None) -> str | None:
    """The owner of *kb_id* when *caller_user_id* may read it (see
    :meth:`KnowledgeBaseManager._resolve_owner_for_caller`)."""
    from sqlalchemy import select

    from fim_one.db.models.knowledge_base import KnowledgeBase

    owner_id: str | None = (
        await db.execute(select(KnowledgeBase.user_id).where(KnowledgeBase.id == kb_id))
    ).scalar_one_or_none()
    if owner_id is None:
        return None  # KB does not exist
    if caller_user_id is None or owner_id == caller_user_id:
        return owner_id  # system caller or owner
    return None  # KBs are not shareable — strangers get nothing


class KnowledgeBaseManager:
    """Orchestrate the RAG pipeline for a knowledge base.

    Args:
        store: Vector store instance.
        embedding: Embedding model.
        reranker: Optional reranker for hybrid retrieval.
    """

    def __init__(
        self,
        store: LanceDBVectorStore,
        embedding: BaseEmbedding,
        reranker: BaseReranker | None = None,
    ) -> None:
        self._store = store
        self._embedding = embedding
        self._reranker = reranker

    async def ingest_file(
        self,
        file_path: Path,
        *,
        kb_id: str,
        user_id: str,
        document_id: str,
        chunk_strategy: str = "recursive",
        chunk_size: int = 1000,
        chunk_overlap: int = 200,
        vision_llm: "OpenAICompatibleLLM | None" = None,
    ) -> tuple[int, str]:
        """Load, chunk, embed, and store a file.

        Args:
            file_path: Path to the source file.
            kb_id: Knowledge base ID.
            user_id: User ID.
            document_id: Document ID for tracking.
            chunk_strategy: Chunking strategy name.
            chunk_size: Chunk size in characters.
            chunk_overlap: Overlap between chunks.
            vision_llm: Optional vision-capable LLM used by
                :class:`MarkItDownLoader` for OCR on embedded images
                and scanned PDF pages. Passed through unchanged to
                :func:`loader_for_extension`. When ``None``, loaders
                skip OCR and behave identically to the pre-kernel
                pipeline (text-only extraction).

        Returns:
            Tuple of (chunk_count, content_hash).
        """
        # 0. Clamp chunk_size to hard upper limit
        if chunk_size > MAX_CHUNK_SIZE:
            logger.warning(
                "chunk_size %d exceeds MAX_CHUNK_SIZE (%d), clamping",
                chunk_size,
                MAX_CHUNK_SIZE,
            )
            chunk_size = MAX_CHUNK_SIZE

        # 1. Load
        ext = file_path.suffix.lower()
        loader = loader_for_extension(ext, vision_llm=vision_llm)
        loaded_docs = await loader.load(file_path)
        if not loaded_docs:
            return 0, ""

        # 2. Compute content hash for dedup
        full_text = "\n\n".join(doc.content for doc in loaded_docs)
        content_hash = hashlib.sha256(full_text.encode("utf-8")).hexdigest()

        # 3. Chunk
        chunker = get_chunker(
            chunk_strategy,
            chunk_size=chunk_size,
            overlap=chunk_overlap,
        ) if chunk_strategy != "semantic" else get_chunker(
            chunk_strategy,
            embedding=self._embedding,
        )

        all_chunks: list[tuple[str, dict[str, Any]]] = []
        for doc in loaded_docs:
            chunks = await chunker.chunk(doc.content, metadata=doc.metadata)
            for chunk in chunks:
                all_chunks.append((chunk.text, {**chunk.metadata, "chunk_index": chunk.index}))

        if not all_chunks:
            return 0, content_hash

        # 4. Embed
        texts = [t for t, _ in all_chunks]
        vectors = await self._embedding.embed_texts(texts)

        # 5. Store
        metadatas = [m for _, m in all_chunks]
        added = await self._store.add_documents(
            texts, vectors, metadatas,
            kb_id=kb_id, user_id=user_id, document_id=document_id,
        )

        logger.info(
            "Ingested %s: %d chunks (%d new), hash=%s",
            file_path.name, len(all_chunks), added, content_hash[:12],
        )
        return len(all_chunks), content_hash

    @staticmethod
    async def _resolve_owner_for_caller(kb_id: str, caller_user_id: str | None) -> str | None:
        """Resolve the KB's owner for the vector-store path, gated by access.

        A KB's data lives under ``user_{owner}/kb_{id}/``, so retrieval must use
        the *owner's* id to build the path — not the caller's. Centralizing this
        here means every caller (chat, the workflow KB node, agentless KB chat)
        gets correct, access-checked retrieval without threading an owner map of
        its own; the previous behaviour silently used the caller's id and so
        returned nothing for any KB the caller didn't personally own.

        Returns the owner id when the caller may read the KB (the owner, or a
        trusted system caller with ``caller_user_id is None`` — e.g. the chat
        path delegating a shared Agent's bound KB to its owner), otherwise
        ``None`` — signalling "not visible", which the caller should treat as
        an empty result rather than a wrong-path lookup. Knowledge bases are
        not shareable, so no other caller is ever granted access.
        """
        from fim_one.db import create_session

        async with create_session() as db:
            return await _owner_for_caller(db, kb_id, caller_user_id)

    @staticmethod
    async def _resolve_access(
        kb_id: str, caller_user_id: str | None, viewer_id: str | None
    ) -> tuple[str | None, frozenset[str]]:
        """``(owner id, documents hidden from the viewer)`` in one session.

        The owner id is as :meth:`_resolve_owner_for_caller` gives it; with
        none, nothing is hidden because nothing is read.
        """
        from fim_one.db import create_session
        from fim_one.rag.document_access import hidden_document_ids

        async with create_session() as db:
            owner_id = await _owner_for_caller(db, kb_id, caller_user_id)
            if owner_id is None:
                return None, frozenset()
            hidden = await hidden_document_ids(
                db, kb_id, owner_id=owner_id, viewer_id=viewer_id
            )
        return owner_id, hidden

    @staticmethod
    async def _mode_of(kb_id: str) -> str:
        """The retrieval mode the knowledge base is set to."""
        from sqlalchemy import select

        from fim_one.db import create_session
        from fim_one.db.models.knowledge_base import KnowledgeBase

        async with create_session() as db:
            mode = await db.scalar(
                select(KnowledgeBase.retrieval_mode).where(KnowledgeBase.id == kb_id)
            )
        return mode or "hybrid"

    async def retrieve(
        self,
        query: str,
        *,
        kb_id: str,
        user_id: str,
        top_k: int = 5,
        mode: str | None = None,
        entry: str = "agent",
        viewer_id: str | None = None,
    ) -> list[Document]:
        """Retrieve documents from a knowledge base.

        Each search that reads the knowledge base leaves one retrieval
        event (:mod:`fim_one.rag.retrieval_log`), written by a background
        task after the results are returned; a search that fails, or that
        the caller may not make, leaves none.

        Args:
            query: Search query.
            kb_id: Knowledge base ID.
            user_id: The *calling* user's id. The owner whose vector store is
                read is resolved from ``kb_id`` internally and gated by this
                caller's access (owner only — KBs are not shareable).
            top_k: Number of results.
            mode: Retrieval mode ("hybrid", "dense", or "fts"); the one the
                knowledge base is set to when not given.
            entry: Where the search came from, for the retrieval event:
                ``agent`` (a retrieval tool), ``workflow``, ``kb_test`` or
                ``kb_chat``.
            viewer_id: The person the search is for: the one chatting with
                an agent, a workflow's runner, the user of an embedded chat
                or an API key. Documents limited to others are left out
                (:mod:`fim_one.rag.document_access`). ``None`` (nobody
                known) retrieves only the documents that are not limited.

        Returns:
            List of relevant Document objects (empty if the caller cannot see
            the KB or it does not exist).
        """
        owner_id, hidden = await self._resolve_access(kb_id, user_id, viewer_id)
        if owner_id is None:
            return []

        if mode is None:
            mode = await self._mode_of(kb_id)
        retriever: BaseRetriever
        if mode == "dense":
            retriever = DenseRetriever(
                self._store, self._embedding, kb_id=kb_id, user_id=owner_id,
                exclude_document_ids=hidden,
            )
        elif mode == "fts":
            retriever = FTSRetriever(
                self._store, kb_id=kb_id, user_id=owner_id,
                exclude_document_ids=hidden,
            )
        else:
            dense = DenseRetriever(
                self._store, self._embedding, kb_id=kb_id, user_id=owner_id,
                exclude_document_ids=hidden,
            )
            sparse = FTSRetriever(
                self._store, kb_id=kb_id, user_id=owner_id,
                exclude_document_ids=hidden,
            )
            retriever = HybridRetriever(
                dense, sparse, reranker=self._reranker
            )

        documents = await retriever.retrieve(query, top_k=top_k)
        if hidden:
            # The store filters before searching; this catches a chunk
            # that came back anyway (one with no document id among them).
            documents = [
                doc for doc in documents
                if doc.metadata.get("document_id") and doc.metadata["document_id"] not in hidden
            ]
        # Recorded in the background: the caller may be inside a write
        # transaction of its own (SQLite then makes any other writer wait),
        # and a search does not wait for its record.
        _queue_record(
            kb_id=kb_id,
            entry=entry,
            query=query,
            documents=documents,
            score_source=self._score_source(mode, documents),
        )
        return documents

    def _score_source(self, mode: str, documents: list[Document]) -> str:
        """What kind of score *documents* carry, for the retrieval event.

        A hybrid search is reranked when a reranker is set and did not
        fail; a reranker that failed leaves the rank-fusion scores on the
        results.
        """
        if mode in ("dense", "fts"):
            return mode
        if not documents:
            # Nothing came back, so nothing was reranked.
            return "hybrid"
        if self._reranker is None or any(doc.rank_fused for doc in documents):
            return "hybrid"
        return "rerank"

    async def delete_document(
        self, *, kb_id: str, user_id: str, document_id: str
    ) -> int:
        """Delete all chunks for a document."""
        return await self._store.delete_by_document(
            kb_id=kb_id, user_id=user_id, document_id=document_id
        )

    async def delete_kb(self, *, kb_id: str, user_id: str) -> None:
        """Delete all data for a knowledge base."""
        await self._store.delete_kb(kb_id=kb_id, user_id=user_id)

    # ------------------------------------------------------------------
    # Chunk management
    # ------------------------------------------------------------------

    async def get_chunks_by_document(
        self,
        *,
        kb_id: str,
        user_id: str,
        document_id: str,
        page: int = 1,
        size: int = 20,
        query: str = "",
    ) -> tuple[list[dict[str, Any]], int]:
        """Return paginated chunks for a document.

        Converts page/size to offset/limit and delegates to the store.

        Args:
            kb_id: Knowledge base ID.
            user_id: User ID.
            document_id: Document ID.
            page: 1-based page number.
            size: Items per page.
            query: Optional text filter (case-insensitive substring match).

        Returns:
            Tuple of (list of chunk dicts, total_count).
        """
        offset = (page - 1) * size
        return await self._store.get_chunks_by_document(
            kb_id=kb_id, user_id=user_id, document_id=document_id,
            offset=offset, limit=size, query=query,
        )

    async def get_chunk(
        self, *, kb_id: str, user_id: str, chunk_id: str
    ) -> dict[str, Any] | None:
        """Return a single chunk or None."""
        return await self._store.get_chunk(
            kb_id=kb_id, user_id=user_id, chunk_id=chunk_id,
        )

    async def update_chunk_text(
        self,
        *,
        kb_id: str,
        user_id: str,
        chunk_id: str,
        new_text: str,
    ) -> bool:
        """Update a chunk's text, re-embed, and update content hash.

        Args:
            kb_id: Knowledge base ID.
            user_id: User ID.
            chunk_id: Chunk ID to update.
            new_text: New chunk text content.

        Returns:
            True if the chunk was found and updated, False otherwise.
        """
        # Compute new content hash
        content_hash = hashlib.sha256(new_text.encode("utf-8")).hexdigest()

        # Re-embed the new text
        vectors = await self._embedding.embed_texts([new_text])
        new_vector = vectors[0]

        return await self._store.update_chunk(
            kb_id=kb_id, user_id=user_id, chunk_id=chunk_id,
            new_text=new_text, new_vector=new_vector,
            new_content_hash=content_hash,
        )

    async def delete_chunk(
        self, *, kb_id: str, user_id: str, chunk_id: str
    ) -> bool:
        """Delete a single chunk by ID.

        Returns:
            True if the chunk was found and deleted, False otherwise.
        """
        return await self._store.delete_chunk(
            kb_id=kb_id, user_id=user_id, chunk_id=chunk_id,
        )
