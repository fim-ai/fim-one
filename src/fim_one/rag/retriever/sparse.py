"""Full-text search (sparse) retriever using LanceDB native FTS."""

from __future__ import annotations

from collections.abc import Collection

from fim_one.rag.base import BaseRetriever, Document
from fim_one.rag.store.lancedb import LanceDBVectorStore


class FTSRetriever(BaseRetriever):
    """Retrieve documents via full-text search.

    Args:
        store: The vector store with FTS capability.
        kb_id: Knowledge base identifier.
        user_id: User identifier for data isolation.
        exclude_document_ids: Documents left out of the search (the ones
            the person searching may not retrieve).
    """

    def __init__(
        self,
        store: LanceDBVectorStore,
        *,
        kb_id: str,
        user_id: str,
        exclude_document_ids: Collection[str] = (),
    ) -> None:
        self._store = store
        self._kb_id = kb_id
        self._user_id = user_id
        self._exclude_document_ids = frozenset(exclude_document_ids)

    async def retrieve(self, query: str, *, top_k: int = 5) -> list[Document]:
        return await self._store.fts_search(
            query,
            kb_id=self._kb_id,
            user_id=self._user_id,
            top_k=top_k,
            exclude_document_ids=self._exclude_document_ids,
        )
