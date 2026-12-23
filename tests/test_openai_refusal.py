"""Tests for OpenAI Chat Completions and Responses API refusal handling."""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

from fim_one.core.model.openai_compatible import OpenAICompatibleLLM
from fim_one.core.model.responses_adapter import parse_response, stream_to_chunks


async def _aiter(items: list[Any]) -> AsyncIterator[Any]:
    for item in items:
        yield item


class TestChatCompletionsRefusal:
    def test_parse_choice_message_preserves_refusal_when_content_is_none(self) -> None:
        choice = SimpleNamespace(
            message=SimpleNamespace(
                role="assistant",
                content=None,
                refusal="I'm sorry, I can't assist with that.",
                tool_calls=None,
            )
        )
        msg = OpenAICompatibleLLM._parse_choice_message(choice)
        assert msg.content == "I'm sorry, I can't assist with that."

    def test_parse_choice_message_ignores_non_string_refusal(self) -> None:
        choice = SimpleNamespace(
            message=SimpleNamespace(
                role="assistant",
                content=None,
                refusal=MagicMock(),
                tool_calls=None,
            )
        )
        msg = OpenAICompatibleLLM._parse_choice_message(choice)
        assert msg.content is None


class TestResponsesRefusal:
    def test_parse_response_extracts_refusal_part(self) -> None:
        response = {
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "content": [
                        {
                            "type": "refusal",
                            "refusal": "I'm sorry, I can't assist with that.",
                        }
                    ],
                }
            ],
        }
        result = parse_response(response)
        assert result.message.content == "I'm sorry, I can't assist with that."
        assert result.finish_reason == "stop"

    async def test_stream_to_chunks_yields_refusal_deltas(self) -> None:
        events = [
            {"type": "response.refusal.delta", "delta": "I'm sorry, "},
            {"type": "response.refusal.delta", "delta": "I can't help with that."},
            {
                "type": "response.refusal.done",
                "refusal": "I'm sorry, I can't help with that.",
            },
            {
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "content": [
                                {
                                    "type": "refusal",
                                    "refusal": "I'm sorry, I can't help with that.",
                                }
                            ],
                        }
                    ],
                },
            },
        ]
        chunks = [c async for c in stream_to_chunks(_aiter(events))]
        text = "".join(c.delta_content for c in chunks if c.delta_content)
        assert text == "I'm sorry, I can't help with that."
        assert chunks[-1].finish_reason == "stop"
