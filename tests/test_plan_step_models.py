"""Which models the steps of a plan run on when the agent names its own."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from fim_one.core.model import BaseLLM
from fim_one.core.model.registry import ModelRegistry
from fim_one.web.api.chat import _step_models


def _llm(name: str) -> BaseLLM:
    llm = MagicMock(spec=BaseLLM)
    llm.name = name
    return llm


MAIN, FAST = _llm("main"), _llm("fast")
GENERAL, QUICK, THINKER = _llm("platform-general"), _llm("platform-fast"), _llm("platform-reasoning")


@pytest.fixture()
def platform() -> ModelRegistry:
    registry = ModelRegistry()
    registry.register("general", GENERAL, ["general"])
    registry.register("fast", QUICK, ["fast"])
    registry.register("reasoning", THINKER, ["reasoning"])
    return registry


def _roles(models: ModelRegistry) -> tuple[BaseLLM, BaseLLM, BaseLLM, BaseLLM]:
    return (
        models.get_default(),
        models.get_by_role("general"),
        models.get_by_role("fast"),
        models.get_by_role("reasoning"),
    )


@pytest.mark.parametrize("cfg", [None, {}, {"model_config_json": None}, {"model_config_json": {}}])
def test_an_agent_without_models_uses_the_platforms(
    platform: ModelRegistry, cfg: dict[str, Any] | None
) -> None:
    assert _step_models(platform, cfg, MAIN, FAST) is platform


def test_an_agents_own_models(platform: ModelRegistry) -> None:
    cfg = {"model_config_json": {"model_config_id": "m", "fast_model_config_id": "f"}}
    assert _roles(_step_models(platform, cfg, MAIN, FAST)) == (FAST, FAST, FAST, MAIN)


def test_only_a_fast_model_keeps_the_platforms_reasoning_model(platform: ModelRegistry) -> None:
    cfg = {"model_config_json": {"fast_model_config_id": "f"}}
    assert _roles(_step_models(platform, cfg, MAIN, FAST)) == (FAST, FAST, FAST, THINKER)


def test_only_a_main_model_runs_the_steps(platform: ModelRegistry) -> None:
    cfg = {"model_config_json": {"model_config_id": "m"}}
    assert _roles(_step_models(platform, cfg, MAIN, FAST)) == (MAIN, MAIN, FAST, MAIN)


def test_without_a_reasoning_model_anywhere_the_main_model_reasons() -> None:
    cfg = {"model_config_json": {"fast_model_config_id": "f"}}
    assert _roles(_step_models(ModelRegistry(), cfg, MAIN, FAST))[3] is MAIN
