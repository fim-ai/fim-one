"""Tests for handling empty or missing choices in OpenAICompatibleLLM.chat()."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from fim_one.core.model.base import ChatMessage
from fim_one.core.model.openai_compatible import OpenAICompatibleLLM


def _make_llm() -> OpenAICompatibleLLM:
    return OpenAICompatibleLLM(
        model="gpt-4o-mini",
        api_key="test-key",
        base_url="https://api.example.com/v1",
    )


class TestOpenAICompatibleEmptyChoices:
    @pytest.mark.asyncio
    async def test_chat_handles_empty_choices_list(self) -> None:
        llm = _make_llm()
        response = SimpleNamespace(
            choices=[],
            usage=SimpleNamespace(
                prompt_tokens=10,
                completion_tokens=0,
                total_tokens=10,
            ),
        )
        llm._dispatch_acompletion = AsyncMock(return_value=response)  # type: ignore[method-assign]

        result = await llm.chat([ChatMessage(role="user", content="hello")])

        assert result.message.role == "assistant"
        assert result.message.content is None
        assert result.finish_reason is None
        assert result.truncated_tool_call is False
        assert result.usage["total_tokens"] == 10

    @pytest.mark.asyncio
    async def test_chat_handles_none_choices(self) -> None:
        llm = _make_llm()
        response = SimpleNamespace(choices=None, usage=None)
        llm._dispatch_acompletion = AsyncMock(return_value=response)  # type: ignore[method-assign]

        result = await llm.chat([ChatMessage(role="user", content="hello")])

        assert result.message.role == "assistant"
        assert result.message.content is None
        assert result.finish_reason is None
        assert result.truncated_tool_call is False
        assert result.usage == {}
