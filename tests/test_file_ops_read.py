"""Tests for the ``file_ops`` tool's ``read`` operation UTF-8 truncation handling."""

from __future__ import annotations

from pathlib import Path

import pytest

from fim_one.core.tool.builtin.file_ops import _MAX_READ_BYTES, FileOpsTool


@pytest.fixture()
def tool(tmp_path: Path) -> FileOpsTool:
    return FileOpsTool(workspace_dir=tmp_path)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("char", "prefix_len"),
    [
        ("é", _MAX_READ_BYTES - 1),  # 2-byte UTF-8 split at byte 1
        ("中", _MAX_READ_BYTES - 1),  # 3-byte UTF-8 split at byte 1
        ("中", _MAX_READ_BYTES - 2),  # 3-byte UTF-8 split at byte 2
        ("😀", _MAX_READ_BYTES - 1),  # 4-byte UTF-8 split at byte 1
        ("😀", _MAX_READ_BYTES - 3),  # 4-byte UTF-8 split at byte 3
    ],
)
async def test_read_truncated_multibyte_utf8_succeeds(
    tool: FileOpsTool, tmp_path: Path, char: str, prefix_len: int
) -> None:
    target = tmp_path / "multibyte.txt"
    content = ("a" * prefix_len) + char + "tail"
    target.write_text(content, encoding="utf-8")

    result = await tool.run(operation="read", path="multibyte.txt")

    assert isinstance(result, str)
    assert not result.startswith("[Error]")
    assert result.startswith("a" * prefix_len)
    assert "[Truncated — showing first" in result


@pytest.mark.asyncio
async def test_read_invalid_utf8_over_limit_still_returns_error(
    tool: FileOpsTool, tmp_path: Path
) -> None:
    target = tmp_path / "binary.bin"
    target.write_bytes(b"a" * 100 + b"\xff\xfe" + b"b" * _MAX_READ_BYTES)

    result = await tool.run(operation="read", path="binary.bin")

    assert result == "[Error] File is not valid UTF-8 text."


@pytest.mark.asyncio
async def test_read_incomplete_utf8_untruncated_returns_error(
    tool: FileOpsTool, tmp_path: Path
) -> None:
    target = tmp_path / "corrupt.txt"
    target.write_bytes(b"hello" + "中".encode()[:2])

    result = await tool.run(operation="read", path="corrupt.txt")

    assert result == "[Error] File is not valid UTF-8 text."
