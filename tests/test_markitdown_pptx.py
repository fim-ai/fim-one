"""Line breaks in converted PowerPoint files, through the real converter."""

from __future__ import annotations

import io

import pytest

pptx = pytest.importorskip("pptx")
pytest.importorskip("markitdown_ocr")

from fim_one.core.document.markitdown_core import convert_bytes_with_markitdown


class TestPowerPointLineBreaks:
    def test_breaks_are_breaks_and_a_backslash_in_the_text_stays(self) -> None:
        deck = pptx.Presentation()
        slide = deck.slides.add_slide(deck.slide_layouts[1])
        slide.shapes.title.text = "Title"
        slide.placeholders[1].text = "First\nC:\\new folder"
        slide.notes_slide.notes_text_frame.text = "a note"
        buffer = io.BytesIO()
        deck.save(buffer)

        lines = convert_bytes_with_markitdown(buffer.getvalue(), filename="deck.pptx").splitlines()

        assert "# Title" in lines
        assert "First" in lines
        assert "C:\\new folder" in lines
        assert "### Notes:" in lines
