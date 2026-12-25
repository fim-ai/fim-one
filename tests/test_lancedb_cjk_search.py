"""Full-text search over text written without spaces between words."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("lancedb")

from fim_one.rag.store.lancedb import LanceDBVectorStore

_KB = {"kb_id": "kb1", "user_id": "u1"}
_TERMS = "合同付款期限为三十天。逾期需支付违约金。"


async def _add(store: LanceDBVectorStore, name: str, text: str) -> None:
    await store.add_documents(
        [text], [[1.0, 0.0, 0.0, 0.0]], [{"chunk_index": 0}], document_id=name, **_KB
    )


async def _found(store: LanceDBVectorStore, query: str) -> list[str]:
    return [d.metadata["document_id"] for d in await store.fts_search(query, **_KB)]


async def test_a_word_inside_a_clause_is_found(tmp_path: Path) -> None:
    store = LanceDBVectorStore(base_dir=tmp_path, embedding_dim=4)
    await _add(store, "terms", _TERMS)
    await _add(store, "leave", "员工年假为十五天。病假需提供证明。")
    assert await _found(store, "违约金") == ["terms"]
    assert await _found(store, "年假") == ["leave"]
    # Added once the index exists
    await _add(store, "ja", "お支払い期限は翌月末日です。")
    assert await _found(store, "支払い") == ["ja"]


async def test_a_single_character_is_found(tmp_path: Path) -> None:
    store = LanceDBVectorStore(base_dir=tmp_path, embedding_dim=4)
    await _add(store, "terms", _TERMS)
    await _add(store, "tax", "价格不含增值税。")
    assert await _found(store, "税") == ["tax"]


async def test_a_korean_word_with_a_particle_is_found(tmp_path: Path) -> None:
    store = LanceDBVectorStore(base_dir=tmp_path, embedding_dim=4)
    await _add(store, "terms", "계약서의 위약금은 지급기한 이후 부과됩니다.")
    assert await _found(store, "위약금") == ["terms"]


async def test_the_chunk_with_the_whole_word_comes_first(tmp_path: Path) -> None:
    store = LanceDBVectorStore(base_dir=tmp_path, embedding_dim=4)
    await _add(store, "breach", "违约方应在三十天内书面通知对方。")
    await _add(store, "terms", _TERMS)
    results = await store.fts_search("违约金", **_KB)
    assert [d.metadata["document_id"] for d in results] == ["terms", "breach"]
    assert 1 > results[0].score > results[1].score > 0
    (first,) = await store.fts_search("违约金", top_k=1, **_KB)
    assert first.metadata["document_id"] == "terms"


async def test_a_number_written_against_the_word_counts_whole(tmp_path: Path) -> None:
    store = LanceDBVectorStore(base_dir=tmp_path, embedding_dim=4)
    await _add(store, "2014", "公司2014年度报告显示营收下降。")
    await _add(store, "2024", "公司2024年度报告显示营收增长。")
    await _add(store, "leave", "员工年假为十五天。")
    results = await store.fts_search("2024年", **_KB)
    assert [d.metadata["document_id"] for d in results] == ["2024", "2014"]
    assert results[0].score > results[1].score


async def test_letters_written_against_the_word_do_not_match_inside_another(tmp_path: Path) -> None:
    store = LanceDBVectorStore(base_dir=tmp_path, embedding_dim=4)
    await _add(store, "mail", "Please wait for the email.")
    await _add(store, "it", "请联系IT部门重置密码。")
    assert await _found(store, "IT部门") == ["it"]
    assert await _found(store, "AI技术") == []


async def test_a_query_that_mixes_languages_finds_both(tmp_path: Path) -> None:
    store = LanceDBVectorStore(base_dir=tmp_path, embedding_dim=4)
    await _add(store, "terms", _TERMS)
    await _add(store, "refund", "The refund window is thirty days from delivery.")
    await _add(store, "api", "请在第3条说明的页面使用API接口。")
    assert sorted(await _found(store, "违约金 refund")) == ["refund", "terms"]
    assert sorted(await _found(store, "第3条 refunds")) == ["api", "refund"]
    assert await _found(store, "what is 违约金") == ["terms"]


async def test_the_chunk_with_both_words_of_a_mixed_query_comes_first(tmp_path: Path) -> None:
    store = LanceDBVectorStore(base_dir=tmp_path, embedding_dim=4)
    await _add(store, "api", "API")
    await _add(store, "limits", "限制如下。")
    await _add(store, "both", "API 的限制见下一页的表格。")
    (first,) = await store.fts_search("API 限制", top_k=1, **_KB)
    assert first.metadata["document_id"] == "both"


async def test_english_searches_stay_the_same(tmp_path: Path) -> None:
    store = LanceDBVectorStore(base_dir=tmp_path, embedding_dim=4)
    await _add(store, "terms", _TERMS)
    await _add(store, "setup", "Run install first.")
    assert await _found(store, "installation") == ["setup"]
    assert await _found(store, "违约金") == ["terms"]
    assert await _found(store, "installation") == ["setup"]


async def test_an_excluded_document_is_left_out(tmp_path: Path) -> None:
    store = LanceDBVectorStore(base_dir=tmp_path, embedding_dim=4)
    await _add(store, "terms", _TERMS)
    await _add(store, "old", "旧合同的违约金条款。")
    results = await store.fts_search("违约金", exclude_document_ids=["old"], **_KB)
    assert [d.metadata["document_id"] for d in results] == ["terms"]


async def test_an_edited_chunk_is_still_found(tmp_path: Path) -> None:
    store = LanceDBVectorStore(base_dir=tmp_path, embedding_dim=4)
    await _add(store, "terms", _TERMS)
    assert await _found(store, "违约金") == ["terms"]
    (chunk,), _ = await store.get_chunks_by_document(document_id="terms", **_KB)
    assert await store.update_chunk(
        chunk_id=chunk["id"], new_text="逾期需支付滞纳金。", new_vector=[1.0, 0.0, 0.0, 0.0],
        new_content_hash="x", **_KB,
    )
    assert await _found(store, "滞纳金") == ["terms"]
    assert await _found(store, "违约金") == []
