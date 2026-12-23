"""Several first documents of a knowledge base stored at the same time."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

pytest.importorskip("lancedb")

from fim_one.rag.store.lancedb import LanceDBVectorStore

_DIM = 4
_WORKER = """
import asyncio, os, sys, time
from fim_one.rag.store.lancedb import LanceDBVectorStore
base, gate, n = sys.argv[1:]
store = LanceDBVectorStore(base_dir=base, embedding_dim=4)
print("ready", flush=True)
while not os.path.exists(gate):
    time.sleep(0.005)
async def main():
    for kb in range(6):
        await store.add_documents(
            ["text " + n], [[1.0, 0.0, 0.0, float(n)]], [{"chunk_index": 0}],
            kb_id=f"kb{kb}", user_id="u1", document_id="d" + n,
        )
asyncio.run(main())
"""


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

    async def test_uploads_handled_by_different_workers_are_all_stored(
        self, tmp_path: Path
    ) -> None:
        base = str(tmp_path / "vs")
        gate = tmp_path / "go"
        workers = [
            await asyncio.create_subprocess_exec(
                sys.executable, "-c", _WORKER, base, str(gate), str(n),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            for n in range(4)
        ]
        for worker in workers:  # all have loaded the library
            assert worker.stdout is not None
            await worker.stdout.readline()
        gate.touch()
        for worker in workers:
            _, err = await worker.communicate()
            assert worker.returncode == 0, err.decode()[-800:]
        store = LanceDBVectorStore(base_dir=base, embedding_dim=_DIM)
        for kb in range(6):
            for n in range(4):
                _, total = await store.get_chunks_by_document(
                    kb_id=f"kb{kb}", user_id="u1", document_id=f"d{n}"
                )
                assert total == 1, (kb, n)
