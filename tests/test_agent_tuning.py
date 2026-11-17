"""An agent's model parameters: bounds, what reaches the request, and per-model drops."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from fim_one.core.agent.tuning import (
    AgentTuning,
    TuningError,
    check_tuning,
    read_kb_top_k,
    read_tuning,
)
from fim_one.core.model.openai_compatible import OpenAICompatibleLLM
from fim_one.core.model.types import ChatMessage

MSGS = [ChatMessage(role="user", content="hi")]


def _kwargs(llm: OpenAICompatibleLLM, **extra: Any) -> dict[str, Any]:
    return llm._build_request_kwargs(MSGS, tools=None, temperature=None, max_tokens=None, **extra)


def _llm(base_url: str, model: str, **kw: Any) -> OpenAICompatibleLLM:
    return OpenAICompatibleLLM(api_key="sk-test", base_url=base_url, model=model, **kw)


class TestReadAndCheck:
    def test_unset_reads_as_nothing(self) -> None:
        assert read_tuning(None) == AgentTuning()
        assert read_tuning({"model_config_id": "x"}) == AgentTuning()
        assert read_kb_top_k(None) is None

    def test_values_in_bounds_are_read(self) -> None:
        cfg = {
            "temperature": 0.5,
            "top_p": 0.8,
            "max_output_tokens": 2048,
            "max_iterations": 7,
            "reasoning_effort": "off",
        }
        assert read_tuning(cfg) == AgentTuning(0.5, 0.8, 2048, 7, "off")
        assert read_kb_top_k({"top_k": 3}) == 3

    def test_values_out_of_bounds_read_as_unset(self) -> None:
        cfg = {"temperature": 9, "top_p": 0, "max_iterations": True, "reasoning_effort": "max"}
        assert read_tuning(cfg) == AgentTuning()
        assert read_kb_top_k({"top_k": "5"}) is None

    @pytest.mark.parametrize(
        "cfg",
        [{"top_p": 0}, {"top_p": "0.5"}, {"max_iterations": 0}, {"max_output_tokens": 1.5}],
    )
    def test_check_refuses(self, cfg: dict[str, Any]) -> None:
        with pytest.raises(TuningError):
            check_tuning(cfg)

    def test_check_accepts_null(self) -> None:
        check_tuning({"top_p": None, "temperature": None}, {"top_k": None})


class TestRequestParameters:
    def test_top_p_reaches_an_openai_compatible_request(self) -> None:
        llm = _llm("https://my-proxy.com/v1", "qwen-max", default_top_p=0.9)
        kwargs = _kwargs(llm)
        assert kwargs["top_p"] == 0.9
        assert kwargs["temperature"] == 0.7

    def test_no_top_p_unless_set(self) -> None:
        assert "top_p" not in _kwargs(_llm("https://my-proxy.com/v1", "qwen-max"))

    def test_gpt5_drops_top_p(self) -> None:
        llm = _llm("https://api.openai.com/v1", "gpt-5.2", default_top_p=0.9)
        assert "top_p" not in _kwargs(llm)

    def test_claude_without_sampling_drops_both(self) -> None:
        llm = _llm("https://api.anthropic.com/v1", "claude-opus-4-8", default_top_p=0.9)
        kwargs = _kwargs(llm)
        assert "top_p" not in kwargs and "temperature" not in kwargs

    def test_claude_keeps_temperature_over_top_p(self) -> None:
        llm = _llm("https://api.anthropic.com/v1", "claude-sonnet-4-5", default_top_p=0.9)
        kwargs = _kwargs(llm)
        assert kwargs["temperature"] == 0.7
        assert "top_p" not in kwargs

    def test_thinking_drops_top_p(self) -> None:
        llm = _llm(
            "https://api.anthropic.com/v1", "claude-sonnet-4-6",
            default_top_p=0.9, reasoning_effort="high",
        )
        kwargs = _kwargs(llm)
        assert kwargs["thinking"] == {"type": "adaptive"}
        assert "top_p" not in kwargs

    def test_kimi_fixed_sampling_drops_top_p(self) -> None:
        llm = _llm("https://api.moonshot.cn/v1", "kimi-k2.6", default_top_p=0.9)
        assert "top_p" not in _kwargs(llm)


class TestClaudeBehindARelay:
    def test_a_claude_model_on_a_generic_route_gets_temperature_only(self) -> None:
        llm = _llm("https://my-relay.com/v1", "claude-sonnet-4-5", default_top_p=0.9)
        kwargs = _kwargs(llm)
        assert kwargs["model"].startswith("openai/")
        assert kwargs["temperature"] == 0.7 and "top_p" not in kwargs


class TestLimits:
    def test_max_iterations_is_capped_by_the_deployment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("REACT_MAX_ITERATIONS", "8")
        assert read_tuning({"max_iterations": 30}).max_iterations == 8
        with pytest.raises(TuningError):
            check_tuning({"max_iterations": 9})
        check_tuning({"max_iterations": 8})

    async def test_the_output_cap_is_not_raised_above_the_models(self) -> None:
        from fim_one.web.api import chat

        base = _llm("https://my-proxy.com/v1", "qwen-max", default_max_tokens=4096)
        with patch.object(chat, "_resolve_untuned_llm", AsyncMock(return_value=base)):
            high = await chat._resolve_llm({"model_config_json": {"max_output_tokens": 100_000}}, MagicMock())
            low = await chat._resolve_llm({"model_config_json": {"max_output_tokens": 1000}}, MagicMock())
        assert isinstance(high, OpenAICompatibleLLM) and isinstance(low, OpenAICompatibleLLM)
        assert _kwargs(high)["max_tokens"] == 4096
        assert _kwargs(low)["max_tokens"] == 1000

    async def test_without_a_setting_a_call_gets_at_most_50(self) -> None:
        from fim_one.core.tool.builtin.kb_retrieve import KBRetrieveTool

        tool = KBRetrieveTool(user_id="u", kb_ids=["kb-1"])
        manager = MagicMock()
        manager.retrieve = AsyncMock(return_value=[])
        with patch("fim_one.web.deps.get_kb_manager", return_value=manager):
            await tool.run(query="q", top_k=500)
        assert manager.retrieve.await_args.kwargs["top_k"] == 50


class TestWithTuning:
    def test_copy_carries_the_parameters_and_leaves_the_original(self) -> None:
        base = _llm("https://my-proxy.com/v1", "qwen-max", reasoning_effort="low")
        tuned = base.with_tuning(temperature=0.1, top_p=0.5, max_tokens=100, reasoning_effort="high")
        kwargs = _kwargs(tuned)
        assert (kwargs["temperature"], kwargs["top_p"], kwargs["max_tokens"]) == (0.1, 0.5, 100)
        assert kwargs["reasoning_effort"] == "high"
        original = _kwargs(base)
        assert original["temperature"] == 0.7 and "top_p" not in original
        assert original["reasoning_effort"] == "low"

    def test_reasoning_off(self) -> None:
        base = _llm("https://my-proxy.com/v1", "qwen-max", reasoning_effort="low")
        assert "reasoning_effort" not in _kwargs(base.with_tuning(reasoning_effort=None))

    def test_unset_keeps_everything(self) -> None:
        base = _llm("https://my-proxy.com/v1", "qwen-max", reasoning_effort="low")
        assert _kwargs(base.with_tuning()) == _kwargs(base)


class TestAppliedToTheAgentsModel:
    async def test_resolve_llm_applies_the_agents_parameters(self) -> None:
        from fim_one.web.api import chat

        base = _llm("https://my-proxy.com/v1", "qwen-max")
        cfg = {"model_config_json": {"temperature": 0.2, "top_p": 0.6, "reasoning_effort": "medium"}}
        with patch.object(chat, "_resolve_untuned_llm", AsyncMock(return_value=base)):
            llm = await chat._resolve_llm(cfg, MagicMock())
        assert llm is not base
        assert isinstance(llm, OpenAICompatibleLLM)
        kwargs = _kwargs(llm)
        assert (kwargs["temperature"], kwargs["top_p"]) == (0.2, 0.6)
        assert kwargs["reasoning_effort"] == "medium"

    async def test_an_agent_without_parameters_gets_the_model_as_it_is(self) -> None:
        from fim_one.web.api import chat

        base = _llm("https://my-proxy.com/v1", "qwen-max")
        with patch.object(chat, "_resolve_untuned_llm", AsyncMock(return_value=base)):
            assert await chat._resolve_llm({"model_config_json": {}}, MagicMock()) is base
            assert await chat._resolve_llm(None, MagicMock()) is base


class TestKnowledgeBaseTopK:
    async def test_the_agents_top_k_is_the_default_and_the_cap(self) -> None:
        from fim_one.core.tool.builtin.kb_retrieve import KBRetrieveTool

        tool = KBRetrieveTool(user_id="u", kb_ids=["kb-1"], top_k=3)
        assert tool.parameters_schema["properties"]["top_k"]["default"] == 3
        manager = MagicMock()
        manager.retrieve = AsyncMock(return_value=[])
        with patch("fim_one.web.deps.get_kb_manager", return_value=manager):
            await tool.run(query="q")
            assert manager.retrieve.await_args.kwargs["top_k"] == 3
            await tool.run(query="q", top_k=20)
            assert manager.retrieve.await_args.kwargs["top_k"] == 3
            await tool.run(query="q", top_k=2)
            assert manager.retrieve.await_args.kwargs["top_k"] == 2

    async def test_without_a_setting_the_model_chooses(self) -> None:
        from fim_one.core.tool.builtin.kb_retrieve import KBRetrieveTool

        tool = KBRetrieveTool(user_id="u", kb_ids=["kb-1"])
        assert tool.parameters_schema["properties"]["top_k"]["default"] == 5
        manager = MagicMock()
        manager.retrieve = AsyncMock(return_value=[])
        with patch("fim_one.web.deps.get_kb_manager", return_value=manager):
            await tool.run(query="q", top_k=20)
            assert manager.retrieve.await_args.kwargs["top_k"] == 20

    def test_grounded_retrieve_schema(self) -> None:
        from fim_one.core.tool.builtin.grounded_retrieve import GroundedRetrieveTool

        tool = GroundedRetrieveTool(kb_ids=["kb-1"], top_k=4)
        prop = tool.parameters_schema["properties"]["top_k"]
        assert prop["default"] == 4 and "at most 4" in prop["description"]
