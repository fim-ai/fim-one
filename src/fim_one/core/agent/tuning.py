"""An agent's model parameters: what its owner set, checked and read back.

The values live in the agent's ``model_config_json`` (sampling, output
cap, iterations, reasoning) and ``grounding_config`` (how many knowledge
base passages a search returns). Every one is optional: unset means the
model's, or the deployment's, default.

Which of them reach a provider is decided per model when the request is
built (``OpenAICompatibleLLM._build_request_kwargs``); a parameter a model
does not take is left out of its request, not sent and rejected.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

# Bounds of what an owner may set.
TEMPERATURE_RANGE = (0.0, 2.0)
TOP_P_RANGE = (0.0, 1.0)  # exclusive of 0
MAX_OUTPUT_TOKENS_RANGE = (1, 1_000_000)
# The most tool rounds an agent may set is the deployment's own limit
# (``REACT_MAX_ITERATIONS``): an agent can only lower it.
MAX_ITERATIONS_MIN = 1
KB_TOP_K_RANGE = (1, 50)
# "off" switches reasoning off for the agent; unset keeps the model's setting.
REASONING_EFFORTS = ("off", "low", "medium", "high")
# What a failed tool call does to the other calls of its step
# (``core/agent/tool_pipeline.py``); unset keeps the deployment's
# ``REACT_TOOL_ERROR_POLICY``.
TOOL_ERROR_POLICIES = ("continue", "cancel")

# The keys of ``model_config_json`` this module reads.
MODEL_KEYS = (
    "temperature",
    "top_p",
    "max_output_tokens",
    "max_iterations",
    "reasoning_effort",
    "tool_error_policy",
)


def max_iterations_limit() -> int:
    """The deployment's tool-round limit (``REACT_MAX_ITERATIONS``, default 20)."""
    try:
        return max(MAX_ITERATIONS_MIN, int(os.environ.get("REACT_MAX_ITERATIONS", "20")))
    except ValueError:
        return 20


class TuningError(ValueError):
    """A model parameter is outside what may be set."""


@dataclass(frozen=True)
class AgentTuning:
    """The model parameters an agent sets; ``None`` for each one it does not."""

    temperature: float | None = None
    top_p: float | None = None
    max_output_tokens: int | None = None
    max_iterations: int | None = None
    reasoning_effort: str | None = None
    tool_error_policy: str | None = None


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _integer(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return int(value)


def read_tuning(model_config_json: Any) -> AgentTuning:
    """The parameters stored in *model_config_json*; a value out of bounds is read as unset."""
    if not isinstance(model_config_json, dict):
        return AgentTuning()
    temperature = _number(model_config_json.get("temperature"))
    if temperature is not None and not TEMPERATURE_RANGE[0] <= temperature <= TEMPERATURE_RANGE[1]:
        temperature = None
    top_p = _number(model_config_json.get("top_p"))
    if top_p is not None and not TOP_P_RANGE[0] < top_p <= TOP_P_RANGE[1]:
        top_p = None
    max_output = _integer(model_config_json.get("max_output_tokens"))
    if max_output is not None and not (
        MAX_OUTPUT_TOKENS_RANGE[0] <= max_output <= MAX_OUTPUT_TOKENS_RANGE[1]
    ):
        max_output = None
    iterations = _integer(model_config_json.get("max_iterations"))
    if iterations is not None:
        # Above the deployment's limit (lowered since it was saved): the limit.
        iterations = None if iterations < MAX_ITERATIONS_MIN else min(iterations, max_iterations_limit())
    effort = model_config_json.get("reasoning_effort")
    if effort not in REASONING_EFFORTS:
        effort = None
    policy = model_config_json.get("tool_error_policy")
    if policy not in TOOL_ERROR_POLICIES:
        policy = None
    return AgentTuning(
        temperature=temperature,
        top_p=top_p,
        max_output_tokens=max_output,
        max_iterations=iterations,
        reasoning_effort=effort,
        tool_error_policy=policy,
    )


def read_kb_top_k(grounding_config: Any) -> int | None:
    """How many passages a knowledge base search returns at most, or ``None``."""
    if not isinstance(grounding_config, dict):
        return None
    value = _integer(grounding_config.get("top_k"))
    if value is None or not KB_TOP_K_RANGE[0] <= value <= KB_TOP_K_RANGE[1]:
        return None
    return value


def _check_number(
    config: dict[str, Any], key: str, low: float, high: float, *, low_open: bool = False
) -> None:
    if key not in config or config[key] is None:
        return
    value = _number(config[key])
    within = value is not None and (low < value if low_open else low <= value) and value <= high
    if not within:
        bound = f"greater than {low:g}" if low_open else f"at least {low:g}"
        raise TuningError(f"{key} must be a number {bound} and at most {high:g}.")


def _check_integer(config: dict[str, Any], key: str, low: int, high: int) -> None:
    if key not in config or config[key] is None:
        return
    value = _integer(config[key])
    if value is None or not low <= value <= high:
        raise TuningError(f"{key} must be a whole number from {low} to {high}.")


def check_tuning(model_config_json: Any, grounding_config: Any = None) -> None:
    """Refuse a parameter outside its bounds.

    Raises:
        TuningError: naming the parameter and its bounds.
    """
    if isinstance(model_config_json, dict):
        _check_number(model_config_json, "temperature", *TEMPERATURE_RANGE)
        _check_number(model_config_json, "top_p", *TOP_P_RANGE, low_open=True)
        _check_integer(model_config_json, "max_output_tokens", *MAX_OUTPUT_TOKENS_RANGE)
        _check_integer(model_config_json, "max_iterations", MAX_ITERATIONS_MIN, max_iterations_limit())
        effort = model_config_json.get("reasoning_effort")
        if effort is not None and effort not in REASONING_EFFORTS:
            raise TuningError("reasoning_effort must be one of: " + ", ".join(REASONING_EFFORTS) + ".")
        policy = model_config_json.get("tool_error_policy")
        if policy is not None and policy not in TOOL_ERROR_POLICIES:
            raise TuningError(
                "tool_error_policy must be one of: " + ", ".join(TOOL_ERROR_POLICIES) + "."
            )
    if isinstance(grounding_config, dict):
        _check_integer(grounding_config, "top_k", *KB_TOP_K_RANGE)


def tuning_values(model_config_json: Any, grounding_config: Any = None) -> dict[str, Any]:
    """The raw parameter values, for telling whether a save changes them."""
    model = model_config_json if isinstance(model_config_json, dict) else {}
    grounding = grounding_config if isinstance(grounding_config, dict) else {}
    values = {key: model.get(key) for key in MODEL_KEYS}
    values["kb_top_k"] = grounding.get("top_k")
    return values
