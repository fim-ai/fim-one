"""Tests for handling empty or missing choices in OpenAICompatibleLLM.chat()."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from fim_one.core.model.openai_compatible import OpenAICompatibleLLM
from fim_one.core.model.types import ChatMessage
from fim_one.core.model.usage import UsageMeter, current_meter


def _make_llm() -> OpenAICompatibleLLM:
    return OpenAICompatibleLLM(
        model="gpt-4o-mini",
        api_key="test-key",
        base_url="https://api.example.com/v1",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        SimpleNamespace(choices=[], usage=None),
        SimpleNamespace(choices=None, usage=None),
        SimpleNamespace(usage=None),
        SimpleNamespace(),
    ],
    ids=["empty", "none", "missing", "no-fields"],
)
async def test_chat_rejects_invalid_choices(response: SimpleNamespace) -> None:
    llm = _make_llm()
    with (
        patch.object(llm, "_dispatch_acompletion", return_value=response),
        pytest.raises(RuntimeError, match=r"gpt-4o-mini.*empty or missing choices"),
    ):
        await llm.chat([ChatMessage(role="user", content="hello")])


@pytest.mark.asyncio
async def test_chat_meters_the_usage_sent_without_choices() -> None:
    llm = _make_llm()
    limiter = AsyncMock()
    llm._rate_limiter = limiter
    usage = SimpleNamespace(prompt_tokens=10, completion_tokens=0, total_tokens=10)
    response = SimpleNamespace(choices=[], usage=usage)
    meter = UsageMeter()
    token = current_meter.set(meter)
    try:
        with (
            patch.object(llm, "_dispatch_acompletion", return_value=response),
            pytest.raises(RuntimeError, match=r"gpt-4o-mini.*empty or missing choices"),
        ):
            await llm.chat([ChatMessage(role="user", content="hello")])
    finally:
        current_meter.reset(token)

    [entry] = meter.drain()
    assert (entry.model, entry.total_tokens, entry.calls) == ("gpt-4o-mini", 10, 1)
    limiter.report_usage.assert_awaited_once_with(10)
