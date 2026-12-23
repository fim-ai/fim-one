"""The pieces an answer is streamed in add up to the answer."""

from __future__ import annotations

import pytest

from fim_one.web.api.chat import _chunk_answer


class TestChunkAnswer:
    @pytest.mark.parametrize(
        "text",
        [
            "",
            "word",
            "The token quota for this account is used up. Stopped after 0 iterations.",
            "  - indented\n\n    code  block\n",
            "a  b   c " * 20,
            "\u4e2d\u6587\u6ca1\u6709\u7a7a\u683c" * 20,
        ],
    )
    def test_joined_chunks_are_the_text(self, text: str) -> None:
        assert "".join(_chunk_answer(text)) == text

    def test_breaks_at_words_near_the_target_size(self) -> None:
        chunks = _chunk_answer("lorem ipsum dolor sit amet " * 10)
        assert len(chunks) > 5
        assert all(len(chunk) <= 31 for chunk in chunks)
