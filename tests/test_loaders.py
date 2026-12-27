"""Tests for document loaders."""

import pytest
from pathlib import Path

from fim_one.rag.loaders import loader_for_extension, LoadedDocument
from fim_one.rag.loaders.markdown import MarkdownLoader
from fim_one.rag.loaders.html import HTMLLoader
from fim_one.rag.loaders.csv import CSVLoader
from fim_one.rag.loaders.text import TextLoader


async def test_markdown_loader(tmp_path: Path):
    f = tmp_path / "test.md"
    f.write_text("# Hello\n\nWorld", encoding="utf-8")
    docs = await MarkdownLoader().load(f)
    assert len(docs) == 1
    assert "Hello" in docs[0].content
    assert docs[0].metadata["source"] == str(f)


async def test_html_loader(tmp_path: Path):
    f = tmp_path / "test.html"
    f.write_text(
        "<html><body><h1>Title</h1><p>Content here</p></body></html>",
        encoding="utf-8",
    )
    docs = await HTMLLoader().load(f)
    assert len(docs) == 1
    assert "Title" in docs[0].content
    assert "Content here" in docs[0].content
    assert "<" not in docs[0].content  # no HTML tags


async def test_html_loader_strips_script(tmp_path: Path):
    f = tmp_path / "test.html"
    f.write_text(
        "<html><script>alert('xss')</script><body><p>Safe</p></body></html>",
        encoding="utf-8",
    )
    docs = await HTMLLoader().load(f)
    assert len(docs) == 1
    assert "alert" not in docs[0].content
    assert "Safe" in docs[0].content


async def _html_lines(tmp_path: Path, html: str) -> list[str]:
    f = tmp_path / "test.html"
    f.write_text(html, encoding="utf-8")
    docs = await HTMLLoader().load(f)
    assert len(docs) == 1
    return [line.strip() for line in docs[0].content.splitlines() if line.strip()]


@pytest.mark.parametrize(
    "html",
    [
        "<table><tr><th>Plan</th><th>Price</th></tr><tr><td>Basic</td><td>10</td></tr></table>",
        # Each cell on its own line of the source
        "<table>\n  <tr>\n    <th>Plan</th>\n    <th>Price</th>\n  </tr>\n"
        "  <tr>\n    <td>Basic</td>\n    <td>10</td>\n  </tr>\n</table>",
        # The text of each cell on its own line too, as formatters write it
        "<table>\n<tr>\n  <th>\n    Plan\n  </th>\n  <th>\n    Price\n  </th>\n</tr>\n"
        "<tr>\n  <td>\n    Basic\n  </td>\n  <td>\n    10\n  </td>\n</tr>\n</table>",
        "<table><tr><th>\n<b>\nPlan\n</b>\n</th>\n<th>\n<b>\nPrice\n</b>\n</th></tr>"
        "<tr><td>\n<div>\nBasic\n</div>\n</td>\n<td>\n<div>\n10\n</div>\n</td></tr></table>",
        # Cells that hold blocks, as wikis export them
        "<table><thead><tr><th><p>Plan</p></th><th><p>Price</p></th></tr></thead>"
        "<tbody><tr><td><div><p>Basic</p></div></td><td><p>10</p></td></tr></tbody></table>",
    ],
    ids=["compact", "indented", "text_on_own_line", "tags_on_own_line", "blocks_in_cells"],
)
async def test_html_loader_keeps_table_rows_and_cells_apart(tmp_path: Path, html: str):
    assert await _html_lines(tmp_path, html) == ["Plan | Price", "Basic | 10"]


@pytest.mark.parametrize(
    "row",
    [
        "<tr><td>Basic</td><td></td><td>10</td></tr>",
        "<tr>\n<td>\nBasic\n</td>\n<td>\n</td>\n<td>\n10\n</td>\n</tr>",
    ],
    ids=["compact", "own_line"],
)
async def test_html_loader_keeps_the_place_of_an_empty_cell(tmp_path: Path, row: str):
    (line,) = await _html_lines(tmp_path, f"<table>{row}</table>")
    assert [cell.strip() for cell in line.split("|")] == ["Basic", "", "10"]


@pytest.mark.parametrize(
    "tag",
    [
        "address",
        "article",
        "aside",
        "blockquote",
        "figcaption",
        "footer",
        "header",
        "main",
        "nav",
        "section",
        "summary",
    ],
)
async def test_html_loader_ends_the_line_after_a_block(tmp_path: Path, tag: str):
    assert await _html_lines(tmp_path, f"<{tag}>Quote</{tag}>Text") == ["Quote", "Text"]


@pytest.mark.parametrize(
    ("html", "lines"),
    [
        ("<title>Prices</title><h1>Plans</h1>", ["Prices", "Plans"]),
        ("<ul><li>Fruit<ul><li>Apple</li></ul></li></ul>", ["Fruit", "Apple"]),
        ("<dl><dt>Plan</dt><dd>Basic</dd><dt>Price</dt></dl>", ["Plan", "Basic", "Price"]),
        ("Basic<hr>Pro", ["Basic", "Pro"]),
        (
            "<div>Prices<table><caption>2026</caption><tr><td>10</td></tr></table></div>",
            ["Prices", "2026", "10"],
        ),
    ],
    ids=["title", "nested_list", "description_list", "rule", "table_after_text"],
)
async def test_html_loader_does_not_join_blocks(tmp_path: Path, html: str, lines: list[str]):
    assert await _html_lines(tmp_path, html) == lines


async def test_html_loader_decodes_entities(tmp_path: Path):
    html = "<p>AT&amp;T&nbsp;caf&eacute; &#8212; use &lt;b&gt;</p>"
    assert await _html_lines(tmp_path, html) == ["AT&T café — use <b>"]


async def test_html_loader_blank_page(tmp_path: Path):
    f = tmp_path / "test.html"
    f.write_text("<html><body><p>&nbsp;</p></body></html>", encoding="utf-8")
    assert await HTMLLoader().load(f) == []


async def test_csv_loader(tmp_path: Path):
    f = tmp_path / "test.csv"
    f.write_text("name,age\nAlice,30\nBob,25", encoding="utf-8")
    docs = await CSVLoader().load(f)
    assert len(docs) == 1
    assert "Alice" in docs[0].content
    assert "Bob" in docs[0].content
    assert docs[0].metadata["row_count"] == 2


async def test_text_loader(tmp_path: Path):
    f = tmp_path / "test.txt"
    f.write_text("Hello world!", encoding="utf-8")
    docs = await TextLoader().load(f)
    assert len(docs) == 1
    assert docs[0].content == "Hello world!"


async def test_empty_file(tmp_path: Path):
    f = tmp_path / "empty.md"
    f.write_text("", encoding="utf-8")
    docs = await MarkdownLoader().load(f)
    assert docs == []


async def test_loader_for_extension():
    loader = loader_for_extension(".md")
    assert isinstance(loader, MarkdownLoader)

    loader = loader_for_extension(".csv")
    assert isinstance(loader, CSVLoader)

    loader = loader_for_extension(".txt")
    assert isinstance(loader, TextLoader)


async def test_loader_for_extension_case_insensitive():
    loader = loader_for_extension(".MD")
    assert isinstance(loader, MarkdownLoader)


async def test_loader_for_extension_unsupported():
    with pytest.raises(ValueError, match="Unsupported"):
        loader_for_extension(".xyz")


async def test_text_loader_non_utf8(tmp_path: Path):
    f = tmp_path / "latin1.txt"
    f.write_bytes(b"Hello caf\xe9 world")
    docs = await TextLoader().load(f)
    assert len(docs) == 1
    assert "Hello" in docs[0].content
    assert "world" in docs[0].content


async def test_markdown_loader_non_utf8(tmp_path: Path):
    f = tmp_path / "latin1.md"
    f.write_bytes(b"# Caf\xe9\n\nMenu")
    docs = await MarkdownLoader().load(f)
    assert len(docs) == 1
    assert "Menu" in docs[0].content


async def test_csv_loader_non_utf8(tmp_path: Path):
    f = tmp_path / "latin1.csv"
    f.write_bytes(b"name,city\nAlice,M\xfcnchen\n")
    docs = await CSVLoader().load(f)
    assert len(docs) == 1
    assert "Alice" in docs[0].content
    assert docs[0].metadata["row_count"] == 1


async def test_html_loader_non_utf8(tmp_path: Path):
    f = tmp_path / "latin1.html"
    f.write_bytes(b"<html><body><p>Caf\xe9 menu</p></body></html>")
    docs = await HTMLLoader().load(f)
    assert len(docs) == 1
    assert "menu" in docs[0].content
