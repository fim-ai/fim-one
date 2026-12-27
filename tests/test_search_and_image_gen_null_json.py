"""Tests for null JSON field handling in BraveSearch, TavilySearch, and GoogleImageGen."""

from __future__ import annotations

import base64
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from fim_one.core.image_gen.google import GoogleImageGen
from fim_one.core.web.search.brave import BraveSearch
from fim_one.core.web.search.tavily import TavilySearch


def _mock_client(payload: Any) -> MagicMock:
    resp = MagicMock()
    resp.json.return_value = payload
    resp.raise_for_status.return_value = None
    client = MagicMock()
    client.get = AsyncMock(return_value=resp)
    client.post = AsyncMock(return_value=resp)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    return client


class TestBraveSearchNullJson:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("payload", [None, {"web": None}, {"web": {"results": None}}])
    async def test_null_containers_return_empty_list(self, payload: Any) -> None:
        searcher = BraveSearch(api_key="test-key")
        with patch(
            "fim_one.core.web.search.brave.httpx.AsyncClient", return_value=_mock_client(payload)
        ):
            results = await searcher.search("python")
        assert results == []

    @pytest.mark.asyncio
    async def test_null_item_fields_default_to_empty_strings(self) -> None:
        payload = {"web": {"results": [{"title": None, "url": None, "description": None}]}}
        searcher = BraveSearch(api_key="test-key")
        with patch(
            "fim_one.core.web.search.brave.httpx.AsyncClient", return_value=_mock_client(payload)
        ):
            results = await searcher.search("python")
        assert len(results) == 1
        assert results[0].title == ""
        assert results[0].url == ""
        assert results[0].snippet == ""


class TestTavilySearchNullJson:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("payload", [None, {"results": None}])
    async def test_null_results_returns_empty_list(self, payload: Any) -> None:
        searcher = TavilySearch(api_key="test-key")
        with patch(
            "fim_one.core.web.search.tavily.httpx.AsyncClient", return_value=_mock_client(payload)
        ):
            results = await searcher.search("python")
        assert results == []

    @pytest.mark.asyncio
    async def test_null_item_fields_default_safely(self) -> None:
        payload = {"results": [{"title": None, "url": None, "content": None, "score": None}]}
        searcher = TavilySearch(api_key="test-key")
        with patch(
            "fim_one.core.web.search.tavily.httpx.AsyncClient", return_value=_mock_client(payload)
        ):
            results = await searcher.search("python")
        assert len(results) == 1
        assert results[0].title == ""
        assert results[0].url == ""
        assert results[0].snippet == ""
        assert results[0].score == 0.0


class TestGoogleImageGenNullJson:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("payload", [None, {"candidates": None}])
    async def test_null_candidates_raises_value_error(self, payload: Any, tmp_path: Any) -> None:
        gen = GoogleImageGen(api_key="test-key")
        with (
            patch(
                "fim_one.core.image_gen.google.httpx.AsyncClient",
                return_value=_mock_client(payload),
            ),
            pytest.raises(ValueError, match="no candidates"),
        ):
            await gen.generate("a cat", output_dir=str(tmp_path))

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "payload",
        [
            {"candidates": [{"content": None}]},
            {"candidates": [{"content": {"parts": None}}]},
        ],
    )
    async def test_null_content_or_parts_raises_value_error(
        self, payload: Any, tmp_path: Any
    ) -> None:
        gen = GoogleImageGen(api_key="test-key")
        with (
            patch(
                "fim_one.core.image_gen.google.httpx.AsyncClient",
                return_value=_mock_client(payload),
            ),
            pytest.raises(ValueError, match="no image data"),
        ):
            await gen.generate("a cat", output_dir=str(tmp_path))

    @pytest.mark.asyncio
    async def test_null_mime_type_defaults_to_png(self, tmp_path: Any) -> None:
        payload = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "inlineData": {
                                    "data": base64.b64encode(b"fake-png").decode(),
                                    "mimeType": None,
                                }
                            }
                        ]
                    }
                }
            ]
        }
        gen = GoogleImageGen(api_key="test-key")
        with patch(
            "fim_one.core.image_gen.google.httpx.AsyncClient", return_value=_mock_client(payload)
        ):
            result = await gen.generate("a cat", output_dir=str(tmp_path))
        assert result.file_path.endswith(".png")
