"""LanceDB vector store with native FTS support."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import sys
import threading
import uuid
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from itertools import pairwise
from pathlib import Path
from typing import Any

import lancedb  # type: ignore[import-untyped]
import pyarrow as pa  # type: ignore[import-untyped]

from fim_one.rag.base import Document

if sys.platform != "win32":
    import fcntl

logger = logging.getLogger(__name__)

_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9_\-]+$")


def _validate_id(value: str, name: str = "id") -> str:
    """Validate that an ID contains only safe characters to prevent filter injection."""
    if not _SAFE_ID_RE.match(value):
        raise ValueError(f"Invalid {name}: contains unsafe characters")
    return value


def _parse_metadata(raw: Any, chunk_id: str = "") -> dict[str, Any]:
    """Parse a row's ``metadata_json`` string into a dict, falling back to ``{}``."""
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        logger.warning("Corrupt metadata_json for chunk %s; using empty metadata", chunk_id)
        return {}
    if not isinstance(parsed, dict):
        logger.warning("Non-dict metadata_json for chunk %s; using empty metadata", chunk_id)
        return {}
    return parsed

_TABLE_NAME = "chunks"
# Knowledge bases share these by path; opening a table is short.
_TABLE_LOCKS = tuple(threading.Lock() for _ in range(32))


@contextmanager
def _process_lock(directory: Path) -> Iterator[None]:
    """Hold a lock on *directory* against the other processes of this host."""
    if sys.platform == "win32":
        yield
        return
    with open(directory / ".table.lock", "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield  # closing the file releases it


def _search_filter(user_id: str, kb_id: str, exclude_document_ids: Collection[str]) -> str:
    """The WHERE clause of a search: the knowledge base, less the excluded documents."""
    clause = (
        f"user_id = '{_validate_id(user_id, 'user_id')}'"
        f" AND kb_id = '{_validate_id(kb_id, 'kb_id')}'"
    )
    if exclude_document_ids:
        ids = ", ".join(
            f"'{_validate_id(doc_id, 'document_id')}'" for doc_id in sorted(exclude_document_ids)
        )
        clause += f" AND document_id NOT IN ({ids})"
    return clause


def _list_table_names(db: lancedb.DBConnection) -> list[str]:
    """Return table name strings, compatible with newer LanceDB API."""
    resp = db.list_tables()
    # Newer LanceDB returns ListTablesResponse with .tables attribute
    if hasattr(resp, "tables"):
        return list(resp.tables)
    return list(resp)


# Chinese and Japanese put no spaces between words and Korean attaches particles
# to them, so the full-text index holds a whole clause or a longer word and does
# not find the word itself.
_CJK_RE = re.compile("[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7a3]")


def _cjk_terms(query_text: str) -> list[str]:
    """Patterns for the character pairs of the query that have CJK text, or a single character.

    A number or a Latin word written against CJK text is kept whole: in ``2024年`` the
    pair ``4年`` alone does not tell one year from another. It has to be a word of its
    own in the text too, so the ``IT`` of ``IT部门`` does not match ``wait``.
    """
    terms: dict[str, None] = {}
    for run in re.findall(r"[^\W_]+", query_text.lower()):
        pairs = [a + b for a, b in pairwise(run)] or [run]
        terms.update(dict.fromkeys(pair for pair in pairs if _CJK_RE.search(pair)))
        if _CJK_RE.search(run):
            words = [word for word in _CJK_RE.split(run) if len(word) > 1]
            terms.update(dict.fromkeys(f"(?:^|[^a-z0-9]){w}(?:$|[^a-z0-9])" for w in words))
    return list(terms)


def _add_cjk_matches(
    table: lancedb.table.Table, where: str, terms: list[str], found: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Add the chunks that have any of *terms* to those *found* in the index, best first.

    They are scored with BM25 like the index does, so the two scores of a chunk add up.
    """
    total = table.count_rows()
    rows = (
        table.search()
        .where(f"{where} AND regexp_like(text, '(?i){'|'.join(terms)}')")
        .select(["id", "document_id", "text", "metadata_json"])
        .limit(max(total, 1))
        .to_list()
    )
    texts = [row["text"].lower() for row in rows]
    average_length = sum(map(len, texts)) / max(len(texts), 1)
    scores = [0.0] * len(rows)
    for term in terms:
        counts = [len(re.findall(term, text)) for text in texts]
        having = sum(1 for count in counts if count)
        rarity = math.log(1 + (total - having + 0.5) / (having + 0.5))
        for i, count in enumerate(counts):
            if count:
                length = 0.25 + 0.75 * len(texts[i]) / average_length
                scores[i] += rarity * count * 2.2 / (count + 1.2 * length)

    merged = {row["id"]: row for row in found}
    for row, score in zip(rows, scores, strict=True):
        known = merged.setdefault(row["id"], row)
        known["_score"] = known.get("_score", 0.0) + score
    return sorted(merged.values(), key=lambda row: row["_score"], reverse=True)


def _content_hash(text: str) -> str:
    """Compute SHA256 hash for content dedup."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class LanceDBVectorStore:
    """Vector store backed by LanceDB with native FTS.

    Data isolation: ``{base_dir}/user_{uid}/kb_{kid}/`` paths.
    Content dedup via SHA-256 hash check before insert.

    Three-tier index strategy:
      - ``< 50,000 rows``  -- no index (brute force is fast enough).
      - ``50,000 - 10,000,000 rows`` -- default vector index (HNSW or
        IVF_PQ depending on LanceDB version).
      - ``>= 10,000,000 rows`` -- explicit IVF_PQ with tuned partitions
        and sub-vectors for memory efficiency at large scale.

    Smart reindex trigger: tracks cumulative inserts per table and
    rebuilds the index when the unindexed ratio exceeds a threshold
    (default: every 10,000 cumulative inserts).

    Args:
        base_dir: Root directory for vector data.
        embedding_dim: Dimension of embedding vectors.
    """

    _REINDEX_BATCH_THRESHOLD = 10_000  # Reindex after this many cumulative inserts

    def __init__(self, base_dir: str | Path, embedding_dim: int = 1024) -> None:
        self._base_dir = Path(base_dir)
        self._embedding_dim = embedding_dim
        self._base_dir.mkdir(parents=True, exist_ok=True)
        self._insert_counts: dict[str, int] = {}

    def _db_path(self, user_id: str, kb_id: str) -> Path:
        """Get the database path for a specific user + KB."""
        return self._base_dir / f"user_{user_id}" / f"kb_{kb_id}"

    def _get_db(self, user_id: str, kb_id: str) -> lancedb.DBConnection:
        """Open or create a LanceDB database."""
        db_path = self._db_path(user_id, kb_id)
        db_path.mkdir(parents=True, exist_ok=True)
        return lancedb.connect(str(db_path))

    def _expected_schema(self) -> pa.Schema:
        """Return the canonical table schema."""
        return pa.schema([
            pa.field("id", pa.string()),
            pa.field("text", pa.string()),
            pa.field("content_hash", pa.string()),
            pa.field("document_id", pa.string()),
            pa.field("kb_id", pa.string()),
            pa.field("user_id", pa.string()),
            pa.field("chunk_index", pa.int32()),
            pa.field("metadata_json", pa.string()),
            pa.field("vector", pa.list_(pa.float32(), self._embedding_dim)),
        ])

    def _get_or_create_table(
        self, db: lancedb.DBConnection
    ) -> lancedb.table.Table:
        """Get existing table or create a new one.

        If an existing table is missing columns that were added in newer
        schema versions (e.g. ``chunk_index``), they are automatically
        back-filled with null values so that subsequent inserts succeed.
        """
        schema = self._expected_schema()
        # Several first documents of one knowledge base arrive in threads of
        # their own: without the lock two of them create the table, or one
        # opens it while another is still writing it. The file does the same
        # between worker processes.
        with _TABLE_LOCKS[hash(db.uri) % len(_TABLE_LOCKS)], _process_lock(Path(db.uri)):
            if _TABLE_NAME in _list_table_names(db):
                table = db.open_table(_TABLE_NAME)
                self._migrate_schema(table, schema)
                return table
            return db.create_table(_TABLE_NAME, schema=schema)

    def _migrate_schema(
        self, table: lancedb.table.Table, expected: pa.Schema
    ) -> None:
        """Add any columns present in *expected* but missing from *table*."""
        existing_names = {f.name for f in table.schema}
        missing_fields = [
            f for f in expected
            if f.name not in existing_names and f.name != "vector"
        ]
        if not missing_fields:
            return
        try:
            table.add_columns(missing_fields)
            names = [f.name for f in missing_fields]
            logger.info("Migrated table schema: added columns %s", names)
        except Exception:
            logger.warning(
                "Schema migration failed for missing columns",
                exc_info=True,
            )

    # ------------------------------------------------------------------
    # Add
    # ------------------------------------------------------------------

    async def add_documents(
        self,
        texts: list[str],
        vectors: list[list[float]],
        metadatas: list[dict[str, Any]],
        *,
        kb_id: str,
        user_id: str,
        document_id: str,
    ) -> int:
        """Add document chunks to the store.

        Args:
            texts: List of chunk texts.
            vectors: List of embedding vectors.
            metadatas: List of metadata dicts.
            kb_id: Knowledge base ID.
            user_id: User ID for data isolation.
            document_id: Source document ID.

        Returns:
            Number of new chunks added (deduped).
        """
        return await asyncio.to_thread(
            self._add_documents_sync,
            texts, vectors, metadatas,
            kb_id=kb_id, user_id=user_id, document_id=document_id,
        )

    def _add_documents_sync(
        self,
        texts: list[str],
        vectors: list[list[float]],
        metadatas: list[dict[str, Any]],
        *,
        kb_id: str,
        user_id: str,
        document_id: str,
    ) -> int:
        import json

        db = self._get_db(user_id, kb_id)
        table = self._get_or_create_table(db)

        # Get existing hashes for dedup
        existing_hashes: set[str] = set()
        try:
            existing = (
                table.search()
                .where(f"document_id = '{_validate_id(document_id, 'document_id')}'")
                .select(["content_hash"])
                .limit(100_000)
                .to_list()
            )
            existing_hashes = {row["content_hash"] for row in existing}
        except Exception:
            pass  # Table might be empty

        # Build records, skipping duplicates
        records: list[dict[str, Any]] = []
        for text, vector, meta in zip(texts, vectors, metadatas):
            ch = _content_hash(text)
            if ch in existing_hashes:
                continue
            existing_hashes.add(ch)
            records.append({
                "id": str(uuid.uuid4()),
                "text": text,
                "content_hash": ch,
                "document_id": document_id,
                "kb_id": kb_id,
                "user_id": user_id,
                "chunk_index": meta.get("chunk_index", 0),
                "metadata_json": json.dumps(meta, ensure_ascii=False),
                "vector": vector,
            })

        if records:
            table.add(records)
            self._maybe_reindex(table, len(records), user_id, kb_id)

        return len(records)

    def _maybe_reindex(
        self,
        table: lancedb.table.Table,
        num_added: int,
        user_id: str,
        kb_id: str,
    ) -> None:
        """Create or rebuild vector index using tiered strategy + smart triggers.

        Tier decision:
          - ``< 50,000 rows`` -- skip (brute force).
          - ``50,000 - 10,000,000 rows`` -- default vector index.
          - ``>= 10,000,000 rows`` -- IVF_PQ with tuned parameters.

        Reindex is triggered when cumulative inserts since the last index
        build reach ``_REINDEX_BATCH_THRESHOLD``, or on the very first
        qualifying insert batch (i.e. the table just crossed 50k rows).
        """
        try:
            count = table.count_rows()
            if count < 50_000:
                return  # Brute force is fine

            # Track cumulative inserts per table
            table_key = f"{user_id}/{kb_id}"
            self._insert_counts[table_key] = (
                self._insert_counts.get(table_key, 0) + num_added
            )

            # Decide whether we should (re)index now
            cumulative = self._insert_counts[table_key]
            # First time the table qualifies OR threshold reached
            needs_index = (
                cumulative >= self._REINDEX_BATCH_THRESHOLD
                or cumulative == num_added
            )

            if not needs_index:
                return

            # Tier decision
            if count >= 10_000_000:
                # Large scale: explicit IVF_PQ with tuned partitions
                table.create_index(
                    metric="cosine",
                    num_partitions=min(count // 5000, 256),
                    num_sub_vectors=min(self._embedding_dim // 16, 96),
                    replace=True,
                )
                logger.info("Created IVF_PQ index for %d rows", count)
            else:
                # Medium scale: default index (HNSW or IVF_PQ per LanceDB version)
                table.create_index(metric="cosine", replace=True)
                logger.info("Created vector index for %d rows", count)

            # Reset counter after successful index build
            self._insert_counts[table_key] = 0
        except Exception:
            logger.debug("Index creation skipped or failed", exc_info=True)

    # ------------------------------------------------------------------
    # Vector search
    # ------------------------------------------------------------------

    async def vector_search(
        self,
        query_vector: list[float],
        *,
        kb_id: str,
        user_id: str,
        top_k: int = 20,
        exclude_document_ids: Collection[str] = (),
    ) -> list[Document]:
        """Search by vector similarity.

        Args:
            query_vector: The query embedding vector.
            kb_id: Knowledge base ID.
            user_id: User ID.
            top_k: Number of results.
            exclude_document_ids: Documents whose chunks are left out. The
                filter is applied before the search, so up to *top_k*
                results still come back from the other documents.

        Returns:
            List of Document objects with scores.
        """
        return await asyncio.to_thread(
            self._vector_search_sync,
            query_vector, kb_id=kb_id, user_id=user_id, top_k=top_k,
            exclude_document_ids=exclude_document_ids,
        )

    def _vector_search_sync(
        self,
        query_vector: list[float],
        *,
        kb_id: str,
        user_id: str,
        top_k: int = 20,
        exclude_document_ids: Collection[str] = (),
    ) -> list[Document]:
        db = self._get_db(user_id, kb_id)
        if _TABLE_NAME not in _list_table_names(db):
            return []

        table = db.open_table(_TABLE_NAME)
        try:
            results = (
                table.search(query_vector)
                .where(_search_filter(user_id, kb_id, exclude_document_ids), prefilter=True)
                .limit(top_k)
                .to_list()
            )
        except Exception:
            logger.warning("Vector search failed, returning empty", exc_info=True)
            return []

        docs: list[Document] = []
        for row in results:
            chunk_id = row.get("id", "")
            meta = _parse_metadata(row.get("metadata_json"), chunk_id)
            meta["document_id"] = row.get("document_id", "")
            meta["chunk_id"] = chunk_id
            # LanceDB returns _distance (lower is better), convert to similarity
            distance = row.get("_distance", 0.0)
            score = 1.0 / (1.0 + distance)
            docs.append(Document(content=row["text"], metadata=meta, score=score))
        return docs

    # ------------------------------------------------------------------
    # Full-text search
    # ------------------------------------------------------------------

    async def fts_search(
        self,
        query_text: str,
        *,
        kb_id: str,
        user_id: str,
        top_k: int = 20,
        exclude_document_ids: Collection[str] = (),
    ) -> list[Document]:
        """Full-text search using LanceDB native FTS.

        Args:
            query_text: The search query text.
            kb_id: Knowledge base ID.
            user_id: User ID.
            top_k: Number of results.
            exclude_document_ids: Documents whose chunks are left out,
                before the search (see :meth:`vector_search`).

        Returns:
            List of Document objects with normalized scores.
        """
        return await asyncio.to_thread(
            self._fts_search_sync,
            query_text, kb_id=kb_id, user_id=user_id, top_k=top_k,
            exclude_document_ids=exclude_document_ids,
        )

    def _fts_search_sync(
        self,
        query_text: str,
        *,
        kb_id: str,
        user_id: str,
        top_k: int = 20,
        exclude_document_ids: Collection[str] = (),
    ) -> list[Document]:
        db = self._get_db(user_id, kb_id)
        if _TABLE_NAME not in _list_table_names(db):
            return []

        table = db.open_table(_TABLE_NAME)

        # Ensure FTS index exists
        try:
            table.create_fts_index("text", replace=False)
        except Exception:
            pass  # Index may already exist

        where = _search_filter(user_id, kb_id, exclude_document_ids)
        terms = _cjk_terms(query_text)
        try:
            results = (
                table.search(query_text, query_type="fts")
                .where(where, prefilter=True)
                # A chunk further down can come first once its CJK matches are added
                .limit(max(top_k, 100) if terms else top_k)
                .to_list()
            )
            if terms:
                results = _add_cjk_matches(table, where, terms, results)[:top_k]
        except Exception:
            logger.warning("FTS search failed, returning empty", exc_info=True)
            return []

        docs: list[Document] = []
        for row in results:
            chunk_id = row.get("id", "")
            meta = _parse_metadata(row.get("metadata_json"), chunk_id)
            meta["document_id"] = row.get("document_id", "")
            meta["chunk_id"] = chunk_id
            # Normalize FTS score to [0, 1)
            raw_score = row.get("_score", 0.0)
            score = raw_score / (1.0 + raw_score) if raw_score > 0 else 0.0
            docs.append(Document(content=row["text"], metadata=meta, score=score))
        return docs

    # ------------------------------------------------------------------
    # Delete
    # ------------------------------------------------------------------

    async def delete_by_document(
        self,
        *,
        kb_id: str,
        user_id: str,
        document_id: str,
    ) -> int:
        """Delete all chunks for a specific document.

        Returns:
            Number of chunks deleted.
        """
        return await asyncio.to_thread(
            self._delete_by_document_sync,
            kb_id=kb_id, user_id=user_id, document_id=document_id,
        )

    def _delete_by_document_sync(
        self, *, kb_id: str, user_id: str, document_id: str
    ) -> int:
        db = self._get_db(user_id, kb_id)
        if _TABLE_NAME not in _list_table_names(db):
            return 0

        table = db.open_table(_TABLE_NAME)
        try:
            before = table.count_rows()
            table.delete(f"document_id = '{document_id}'")
            after = table.count_rows()
            return int(before - after)
        except Exception:
            logger.warning("Delete by document failed", exc_info=True)
            return 0

    async def delete_kb(self, *, kb_id: str, user_id: str) -> None:
        """Delete all data for a knowledge base."""
        await asyncio.to_thread(
            self._delete_kb_sync, kb_id=kb_id, user_id=user_id
        )

    def _delete_kb_sync(self, *, kb_id: str, user_id: str) -> None:
        import shutil

        db_path = self._db_path(user_id, kb_id)
        if db_path.exists():
            shutil.rmtree(db_path, ignore_errors=True)

    # ------------------------------------------------------------------
    # Count
    # ------------------------------------------------------------------

    async def count(self, *, kb_id: str, user_id: str) -> int:
        """Count total chunks in a knowledge base."""
        return await asyncio.to_thread(
            self._count_sync, kb_id=kb_id, user_id=user_id
        )

    def _count_sync(self, *, kb_id: str, user_id: str) -> int:
        db = self._get_db(user_id, kb_id)
        if _TABLE_NAME not in _list_table_names(db):
            return 0
        table = db.open_table(_TABLE_NAME)
        return int(table.count_rows())

    # ------------------------------------------------------------------
    # Chunk CRUD
    # ------------------------------------------------------------------

    async def get_chunks_by_document(
        self,
        *,
        kb_id: str,
        user_id: str,
        document_id: str,
        offset: int = 0,
        limit: int = 20,
        query: str = "",
    ) -> tuple[list[dict[str, Any]], int]:
        """Return paginated chunks for a document, sorted by chunk_index.

        Args:
            kb_id: Knowledge base ID.
            user_id: User ID for data isolation.
            document_id: Document ID to filter by.
            offset: Number of chunks to skip.
            limit: Max number of chunks to return.
            query: Optional text filter (case-insensitive substring match).

        Returns:
            Tuple of (list of chunk dicts, total_count).
        """
        return await asyncio.to_thread(
            self._get_chunks_by_document_sync,
            kb_id=kb_id, user_id=user_id, document_id=document_id,
            offset=offset, limit=limit, query=query,
        )

    def _get_chunks_by_document_sync(
        self,
        *,
        kb_id: str,
        user_id: str,
        document_id: str,
        offset: int = 0,
        limit: int = 20,
        query: str = "",
    ) -> tuple[list[dict[str, Any]], int]:
        db = self._get_db(user_id, kb_id)
        if _TABLE_NAME not in _list_table_names(db):
            return [], 0

        table = db.open_table(_TABLE_NAME)
        where_clause = f"document_id = '{document_id}'"

        # When query is non-empty we must filter in Python, so skip count_rows shortcut
        if not query:
            # Optimised path: count without loading data
            try:
                total_count = table.count_rows(where_clause)
            except Exception:
                logger.warning("count_rows failed for document chunks", exc_info=True)
                return [], 0

            if total_count == 0:
                return [], 0

            fetch_limit = total_count
        else:
            # Need all rows for text filtering; use a generous upper bound
            fetch_limit = 1_000_000

        # Fetch rows. chunk_index lives inside metadata_json,
        # so we must load all matching rows, parse index, sort, then slice.
        try:
            all_rows = (
                table.search()
                .where(where_clause)
                .select(["id", "text", "content_hash", "metadata_json"])
                .limit(fetch_limit)
                .to_list()
            )
        except Exception:
            logger.warning("get_chunks_by_document failed", exc_info=True)
            return [], 0

        # Parse chunk_index for sorting, optionally filter by query text
        query_lower = query.lower() if query else ""
        indexed: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
        for row in all_rows:
            # Filter by text content when query is provided
            if query_lower and query_lower not in row.get("text", "").lower():
                continue

            meta = _parse_metadata(row.get("metadata_json"), row.get("id", ""))
            idx = meta.get("chunk_index", 0)
            indexed.append((idx, row, meta))

        # When filtering, total_count comes from filtered list
        if query:
            total_count = len(indexed)

        indexed.sort(key=lambda t: t[0])
        page_slice = indexed[offset : offset + limit]

        parsed: list[dict[str, Any]] = []
        for idx, row, meta in page_slice:
            parsed.append({
                "id": row["id"],
                "text": row["text"],
                "chunk_index": idx,
                "metadata": meta,
                "content_hash": row.get("content_hash", ""),
            })

        return parsed, total_count

    async def get_chunk(
        self, *, kb_id: str, user_id: str, chunk_id: str
    ) -> dict[str, Any] | None:
        """Return a single chunk dict or None.

        Args:
            kb_id: Knowledge base ID.
            user_id: User ID for data isolation.
            chunk_id: Chunk ID.

        Returns:
            Chunk dict with id, text, chunk_index, metadata, content_hash, or None.
        """
        return await asyncio.to_thread(
            self._get_chunk_sync,
            kb_id=kb_id, user_id=user_id, chunk_id=chunk_id,
        )

    def _get_chunk_sync(
        self, *, kb_id: str, user_id: str, chunk_id: str
    ) -> dict[str, Any] | None:
        db = self._get_db(user_id, kb_id)
        if _TABLE_NAME not in _list_table_names(db):
            return None

        table = db.open_table(_TABLE_NAME)
        try:
            rows = (
                table.search()
                .where(f"id = '{_validate_id(chunk_id, 'chunk_id')}'")
                .select(["id", "text", "content_hash", "metadata_json", "document_id"])
                .limit(1)
                .to_list()
            )
        except Exception:
            logger.warning("get_chunk failed for %s", chunk_id, exc_info=True)
            return None

        if not rows:
            return None

        row = rows[0]
        meta = _parse_metadata(row.get("metadata_json"), row.get("id", ""))
        return {
            "id": row["id"],
            "text": row["text"],
            "chunk_index": meta.get("chunk_index", 0),
            "metadata": meta,
            "content_hash": row.get("content_hash", ""),
            "document_id": row.get("document_id", ""),
        }

    async def update_chunk(
        self,
        *,
        kb_id: str,
        user_id: str,
        chunk_id: str,
        new_text: str,
        new_vector: list[float],
        new_content_hash: str,
    ) -> bool:
        """In-place update a chunk's text, vector, and content hash.

        Args:
            kb_id: Knowledge base ID.
            user_id: User ID for data isolation.
            chunk_id: Chunk ID to update.
            new_text: New chunk text.
            new_vector: New embedding vector.
            new_content_hash: New SHA256 content hash.

        Returns:
            True if the chunk was found and updated, False otherwise.
        """
        return await asyncio.to_thread(
            self._update_chunk_sync,
            kb_id=kb_id, user_id=user_id, chunk_id=chunk_id,
            new_text=new_text, new_vector=new_vector,
            new_content_hash=new_content_hash,
        )

    def _update_chunk_sync(
        self,
        *,
        kb_id: str,
        user_id: str,
        chunk_id: str,
        new_text: str,
        new_vector: list[float],
        new_content_hash: str,
    ) -> bool:
        db = self._get_db(user_id, kb_id)
        if _TABLE_NAME not in _list_table_names(db):
            return False

        table = db.open_table(_TABLE_NAME)
        try:
            # Verify chunk exists first
            rows = (
                table.search()
                .where(f"id = '{_validate_id(chunk_id, 'chunk_id')}'")
                .select(["id"])
                .limit(1)
                .to_list()
            )
            if not rows:
                return False

            table.update(
                where=f"id = '{chunk_id}'",
                values={
                    "text": new_text,
                    "vector": new_vector,
                    "content_hash": new_content_hash,
                },
            )

            # Rebuild FTS index after text update
            try:
                table.create_fts_index("text", replace=True)
            except Exception:
                logger.debug("FTS index rebuild skipped after chunk update", exc_info=True)

            return True
        except Exception:
            logger.warning("update_chunk failed for %s", chunk_id, exc_info=True)
            return False

    async def delete_chunk(
        self, *, kb_id: str, user_id: str, chunk_id: str
    ) -> bool:
        """Delete a single chunk by ID.

        Args:
            kb_id: Knowledge base ID.
            user_id: User ID for data isolation.
            chunk_id: Chunk ID to delete.

        Returns:
            True if the chunk was found and deleted, False otherwise.
        """
        return await asyncio.to_thread(
            self._delete_chunk_sync,
            kb_id=kb_id, user_id=user_id, chunk_id=chunk_id,
        )

    def _delete_chunk_sync(
        self, *, kb_id: str, user_id: str, chunk_id: str
    ) -> bool:
        db = self._get_db(user_id, kb_id)
        if _TABLE_NAME not in _list_table_names(db):
            return False

        table = db.open_table(_TABLE_NAME)
        try:
            before = table.count_rows()
            table.delete(f"id = '{chunk_id}'")
            after = table.count_rows()
            return bool(before > after)
        except Exception:
            logger.warning("delete_chunk failed for %s", chunk_id, exc_info=True)
            return False
