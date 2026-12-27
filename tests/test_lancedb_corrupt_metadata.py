"""Resilience of LanceDBVectorStore when stored metadata_json is corrupt or non-object."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("lancedb")

from fim_one.rag.store.lancedb import _TABLE_NAME, LanceDBVectorStore

_KB = {"kb_id": "kb1", "user_id": "u1"}


async def _seed_with_bad_metadata(
    tmp_path: Path, bad_metadata: str | None
) -> tuple[LanceDBVectorStore, str]:
    store = LanceDBVectorStore(base_dir=tmp_path, embedding_dim=4)
    await store.add_documents(
        ["alpha beta gamma"],
        [[1.0, 0.0, 0.0, 0.0]],
        [{"chunk_index": 0, "source": "ok.txt"}],
        document_id="doc1",
        **_KB,
    )
    db = store._get_db(_KB["user_id"], _KB["kb_id"])
    table = db.open_table(_TABLE_NAME)
    chunk_id = table.search().limit(1).to_list()[0]["id"]
    table.update(where=f"id = '{chunk_id}'", values={"metadata_json": bad_metadata})
    return store, chunk_id


@pytest.mark.parametrize("bad_metadata", ["{not-valid-json", "[]", "null", ""])
async def test_vector_search_survives_corrupt_metadata(tmp_path: Path, bad_metadata: str) -> None:
    store, chunk_id = await _seed_with_bad_metadata(tmp_path, bad_metadata)
    docs = await store.vector_search([1.0, 0.0, 0.0, 0.0], **_KB)
    assert len(docs) == 1
    assert docs[0].content == "alpha beta gamma"
    assert docs[0].metadata["document_id"] == "doc1"
    assert docs[0].metadata["chunk_id"] == chunk_id


@pytest.mark.parametrize("bad_metadata", ["{not-valid-json", "[]", "null", ""])
async def test_fts_search_survives_corrupt_metadata(tmp_path: Path, bad_metadata: str) -> None:
    store, chunk_id = await _seed_with_bad_metadata(tmp_path, bad_metadata)
    docs = await store.fts_search("alpha", **_KB)
    assert len(docs) == 1
    assert docs[0].content == "alpha beta gamma"
    assert docs[0].metadata["document_id"] == "doc1"
    assert docs[0].metadata["chunk_id"] == chunk_id


@pytest.mark.parametrize("bad_metadata", ["{not-valid-json", "[]", "null", ""])
async def test_get_chunks_by_document_survives_corrupt_metadata(
    tmp_path: Path, bad_metadata: str
) -> None:
    store, chunk_id = await _seed_with_bad_metadata(tmp_path, bad_metadata)
    chunks, total = await store.get_chunks_by_document(document_id="doc1", **_KB)
    assert total == 1
    assert len(chunks) == 1
    assert chunks[0]["id"] == chunk_id
    assert chunks[0]["chunk_index"] == 0
    assert chunks[0]["metadata"] == {}


@pytest.mark.parametrize("bad_metadata", ["{not-valid-json", "[]", "null", ""])
async def test_get_chunk_survives_corrupt_metadata(tmp_path: Path, bad_metadata: str) -> None:
    store, chunk_id = await _seed_with_bad_metadata(tmp_path, bad_metadata)
    chunk = await store.get_chunk(chunk_id=chunk_id, **_KB)
    assert chunk is not None
    assert chunk["id"] == chunk_id
    assert chunk["chunk_index"] == 0
    assert chunk["metadata"] == {}
    assert chunk["document_id"] == "doc1"
