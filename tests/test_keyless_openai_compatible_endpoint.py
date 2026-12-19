"""Keyless OpenAI-compatible endpoints (Ollama, vLLM) must still be reachable.

The admin form lets such providers be saved without an API key, but the OpenAI
SDK behind LiteLLM refuses to build a client with an empty one.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import litellm
import pytest

from fim_one.core.model.openai_compatible import OpenAICompatibleLLM
from fim_one.core.model.types import ChatMessage


async def _sent_api_key(base_url: str) -> Any:
    """Return the ``api_key`` a chat call on a keyless LLM hands to LiteLLM."""
    llm = OpenAICompatibleLLM(api_key="", base_url=base_url, model="llama3")
    response = litellm.ModelResponse(
        choices=[{"message": {"role": "assistant", "content": "hi"}}],
        usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    )
    with patch("litellm.acompletion", AsyncMock(return_value=response)) as call:
        await llm.chat([ChatMessage(role="user", content="hello")])
    return call.call_args.kwargs["api_key"]


async def test_keyless_custom_endpoint_gets_placeholder_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert await _sent_api_key("http://localhost:11434/v1")


async def test_official_endpoint_keeps_empty_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert await _sent_api_key("https://api.openai.com/v1") == ""


async def test_env_openai_key_is_not_sent_to_custom_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-from-env")
    assert await _sent_api_key("http://localhost:11434/v1") == "not-needed"
