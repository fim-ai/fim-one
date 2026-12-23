"""Several first documents of a knowledge base stored at the same time."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

pytest.importorskip("lancedb")

from fim_one.rag.store.lancedb import LanceDBVectorStore

_DIM = 4


class TestFirstDocumentsTogether:
    async def test_all_of_them_are_stored(self, tmp_path: Path) -> None:
        store = LanceDBVectorStore(base_dir=str(tmp_path / "vs"), embedding_dim=_DIM)
        for round_ in range(5):  # a new knowledge base each time
            kb = f"kb{round_}"
            await asyncio.gather(
                *(
                    store.add_documents(
                        [f"text {i}"],
                        [[1.0, 0.0, 0.0, float(i)]],
                        [{"chunk_index": 0}],
                        kb_id=kb,
                        user_id="u1",
                        document_id=f"d{i}",
                    )
                    for i in range(8)
                )
            )
            for i in range(8):
                _, total = await store.get_chunks_by_document(
                    kb_id=kb, user_id="u1", document_id=f"d{i}"
                )
                assert total == 1, (kb, i)
