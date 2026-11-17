"""Dense (vector) retriever."""

from __future__ import annotations

from collections.abc import Collection

from fim_one.core.embedding.base import BaseEmbedding
from fim_one.rag.base import BaseRetriever, Document
from fim_one.rag.store.lancedb import LanceDBVectorStore


class DenseRetriever(BaseRetriever):
    """Retrieve documents via vector similarity search.

    Args:
        store: The vector store to search.
        embedding: Embedding model for query vectorisation.
        kb_id: Knowledge base identifier.
        user_id: User identifier for data isolation.
        exclude_document_ids: Documents left out of the search (the ones
            the person searching may not retrieve).
    """

    def __init__(
        self,
        store: LanceDBVectorStore,
        embedding: BaseEmbedding,
        *,
        kb_id: str,
        user_id: str,
        exclude_document_ids: Collection[str] = (),
    ) -> None:
        self._store = store
        self._embedding = embedding
        self._kb_id = kb_id
        self._user_id = user_id
        self._exclude_document_ids = frozenset(exclude_document_ids)

    async def retrieve(self, query: str, *, top_k: int = 5) -> list[Document]:
        query_vector = await self._embedding.embed_query(query)
        return await self._store.vector_search(
            query_vector,
            kb_id=self._kb_id,
            user_id=self._user_id,
            top_k=top_k,
            exclude_document_ids=self._exclude_document_ids,
        )
