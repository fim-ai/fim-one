"""Dependency providers for the FIM One web layer.

All configuration is read from environment variables so that callers only need
to populate the environment (or a ``.env`` file) before importing this module.

Environment variables
---------------------
LLM_API_KEY      : API key for the LLM provider (default: empty string).
LLM_BASE_URL     : Base URL of the OpenAI-compatible endpoint
                    (default: ``https://api.openai.com/v1``).
LLM_MODEL        : Model identifier for the main (smart) model used for
                    planning, analysis, and ReAct (default: ``gpt-4o``).
FAST_LLM_MODEL   : Model identifier for the fast model used for DAG step
                    execution (default: falls back to ``LLM_MODEL``).
LLM_TEMPERATURE  : Default sampling temperature (default: ``0.7``).
LLM_REASONING_EFFORT : Extended thinking level — ``low``, ``medium``, or
                    ``high`` (default: empty = disabled).  For OpenAI/Gemini
                    sends ``reasoning_effort``; for Anthropic (auto-detected)
                    sends ``thinking`` via ``extra_body``.
LLM_REASONING_BUDGET_TOKENS : Explicit token budget for Anthropic thinking
                    (minimum 1024).  Only effective when
                    ``LLM_REASONING_EFFORT`` is set.
FAST_LLM_API_KEY : API key for the fast model provider (default: falls
                    back to ``LLM_API_KEY``).
FAST_LLM_BASE_URL : Base URL for the fast model (default: falls back to
                    ``LLM_BASE_URL``).
FAST_LLM_TEMPERATURE : Temperature for the fast model (default: falls
                    back to ``LLM_TEMPERATURE``).
REASONING_LLM_MODEL : Model identifier for the reasoning model (default:
                    falls back to ``LLM_MODEL``).
REASONING_LLM_API_KEY : API key for the reasoning model provider (default:
                    falls back to ``LLM_API_KEY``).
REASONING_LLM_BASE_URL : Base URL for the reasoning model (default: falls
                    back to ``LLM_BASE_URL``).
REASONING_LLM_TEMPERATURE : Temperature for the reasoning model (default:
                    falls back to ``LLM_TEMPERATURE``).
REASONING_LLM_CONTEXT_SIZE : Context window for the reasoning model
                    (default: falls back to ``LLM_CONTEXT_SIZE``).
REASONING_LLM_MAX_OUTPUT_TOKENS : Max output tokens for the reasoning model
                    (default: falls back to ``LLM_MAX_OUTPUT_TOKENS``).
REASONING_LLM_EFFORT : Reasoning effort for the reasoning model (default:
                    falls back to ``LLM_REASONING_EFFORT``).
REASONING_LLM_BUDGET : Reasoning budget for the reasoning model (default:
                    falls back to ``LLM_REASONING_BUDGET_TOKENS``).
MAX_CONCURRENCY  : Max parallel steps in DAG executor (default: ``5``).
LLM_CONTEXT_SIZE : Effective context cap for the main LLM in tokens
                    (default: ``128000`` — sweet spot for attention quality).
LLM_MAX_OUTPUT_TOKENS : Max output tokens per call for the main LLM
                    (default: ``64000``).
FAST_LLM_CONTEXT_SIZE : Total context window of the fast LLM
                    (default: falls back to ``LLM_CONTEXT_SIZE``).
FAST_LLM_MAX_OUTPUT_TOKENS : Max output tokens for the fast LLM
                    (default: falls back to ``LLM_MAX_OUTPUT_TOKENS``).
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from fim_one.core.embedding.openai_compatible import OpenAICompatibleEmbedding
from fim_one.core.model import OpenAICompatibleLLM
from fim_one.core.model.openai_compatible import KNOWN_DOMAINS
from fim_one.core.model.registry import ModelRegistry
from fim_one.core.reranker.base import BaseReranker
from fim_one.core.tool import ToolRegistry
from fim_one.core.tool.builtin import discover_builtin_tools
from fim_one.db import get_session
from fim_one.rag.manager import KnowledgeBaseManager
from fim_one.rag.store.lancedb import LanceDBVectorStore

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from fim_one.core.model import BaseLLM

logger = logging.getLogger(__name__)


def _api_key() -> str:
    return os.environ.get("LLM_API_KEY", "")


def _base_url() -> str:
    return os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1")


# Sent to a keyless endpoint that is not the platform's own (Ollama, vLLM):
# the OpenAI SDK refuses an empty key, and an empty key would let LiteLLM
# fall back to ``OPENAI_API_KEY`` from the environment.
_KEYLESS_ENDPOINT_API_KEY = "not-needed"

_DEFAULT_PORTS = {"http": 80, "https": 443}


def _endpoint_host(url: str) -> tuple[str, str, int | None]:
    """The (scheme, host, port) an endpoint URL names, for comparing two."""
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    try:
        port = parts.port
    except ValueError:
        port = None
    return scheme, (parts.hostname or "").lower(), port or _DEFAULT_PORTS.get(scheme)


def _provider_credentials(api_key: str | None, base_url: str | None) -> tuple[str, str]:
    """The ``(api_key, base_url)`` to call an operator-configured provider with.

    ``LLM_API_KEY`` belongs to the endpoint ``LLM_BASE_URL`` names. A provider
    with an endpoint of its own and no key of its own does not get it: the key
    would be handed to whoever runs that endpoint.
    """
    key = api_key or ""
    url = (base_url or "").strip()
    if not url:
        return key or _api_key(), _base_url()
    if key:
        return key, url
    if _endpoint_host(url) == _endpoint_host(_base_url()):
        return _api_key(), url
    if any(domain in url for domain in KNOWN_DOMAINS):
        # A vendor's own API: LiteLLM reads that vendor's key from the
        # environment (``ANTHROPIC_API_KEY`` …) when none is passed.
        return "", url
    return _KEYLESS_ENDPOINT_API_KEY, url


def _main_model() -> str:
    return os.environ.get("LLM_MODEL", "gpt-4o")


def _fast_model() -> str:
    return os.environ.get("FAST_LLM_MODEL", "") or _main_model()


def _fast_api_key() -> str:
    return os.getenv("FAST_LLM_API_KEY", "") or _api_key()


def _fast_base_url() -> str:
    return os.getenv("FAST_LLM_BASE_URL", "") or _base_url()


def _fast_temperature() -> float:
    raw = os.getenv("FAST_LLM_TEMPERATURE", "")
    return float(raw) if raw else _temperature()


def _temperature() -> float:
    return float(os.environ.get("LLM_TEMPERATURE", "0.7"))


def _reasoning_effort() -> str | None:
    """Return the reasoning effort level for extended thinking, or None."""
    val = os.environ.get("LLM_REASONING_EFFORT", "").strip().lower()
    return val if val in ("low", "medium", "high") else None


def _reasoning_budget_tokens() -> int | None:
    """Return the reasoning budget token cap, or None."""
    raw = os.environ.get("LLM_REASONING_BUDGET_TOKENS", "").strip()
    return int(raw) if raw else None


# -- Reasoning-tier helpers (fall back to general config) --


def _reasoning_model() -> str:
    return os.getenv("REASONING_LLM_MODEL", "") or _main_model()


def _reasoning_api_key() -> str:
    return os.getenv("REASONING_LLM_API_KEY", "") or _api_key()


def _reasoning_base_url() -> str:
    return os.getenv("REASONING_LLM_BASE_URL", "") or _base_url()


def _reasoning_temperature() -> float:
    raw = os.getenv("REASONING_LLM_TEMPERATURE", "")
    return float(raw) if raw else _temperature()


def _reasoning_context_size() -> int:
    raw = os.getenv("REASONING_LLM_CONTEXT_SIZE", "")
    return int(raw) if raw else int(os.environ.get("LLM_CONTEXT_SIZE", "128000"))


def _reasoning_max_output() -> int:
    raw = os.getenv("REASONING_LLM_MAX_OUTPUT_TOKENS", "")
    return int(raw) if raw else _main_max_output()


def _reasoning_tier_effort() -> str | None:
    """Return the reasoning-tier effort level, falling back to general."""
    val = os.getenv("REASONING_LLM_EFFORT", "").strip().lower()
    if val in ("low", "medium", "high"):
        return val
    return _reasoning_effort()


def _reasoning_tier_budget() -> int | None:
    """Return the reasoning-tier budget, falling back to general."""
    raw = os.getenv("REASONING_LLM_BUDGET", "").strip()
    if raw:
        return int(raw)
    return _reasoning_budget_tokens()


def _json_mode_enabled() -> bool:
    """Return whether json_mode is enabled (env: LLM_JSON_MODE_ENABLED, default true)."""
    val = os.environ.get("LLM_JSON_MODE_ENABLED", "true").strip().lower()
    return val not in ("false", "0", "no")


def _tool_choice_enabled() -> bool:
    """Return whether forced tool_choice is enabled (env: LLM_TOOL_CHOICE_ENABLED, default true)."""
    val = os.environ.get("LLM_TOOL_CHOICE_ENABLED", "true").strip().lower()
    return val not in ("false", "0", "no")


def get_max_concurrency() -> int:
    """Return the max parallel steps for the DAG executor."""
    return int(os.environ.get("MAX_CONCURRENCY", "5"))


def get_dag_max_replan_rounds() -> int:
    """Planning rounds in total for DAG mode (env: DAG_MAX_REPLAN_ROUNDS).

    The first plan counts as a round, so N allows N-1 autonomous replans.
    """
    return int(os.environ.get("DAG_MAX_REPLAN_ROUNDS", "3"))


def get_dag_replan_stop_confidence() -> float:
    """Confidence threshold to stop DAG re-planning (env: DAG_REPLAN_STOP_CONFIDENCE)."""
    return float(os.environ.get("DAG_REPLAN_STOP_CONFIDENCE", "0.8"))


def get_dag_step_max_iterations() -> int:
    """Max ReAct iterations per DAG step (env: DAG_STEP_MAX_ITERATIONS)."""
    return int(os.environ.get("DAG_STEP_MAX_ITERATIONS", "15"))


def get_dag_tool_cache_enabled() -> bool:
    """Whether to cache identical tool calls within a DAG execution (env: DAG_TOOL_CACHE)."""
    return os.getenv("DAG_TOOL_CACHE", "true").lower() in ("true", "1", "yes")


def get_dag_step_verification() -> bool:
    """Whether to run LLM-based verification of DAG step results.

    Opt-in via ``DAG_STEP_VERIFICATION=true``.  Disabled by default because
    it adds latency and cost (one extra LLM call per step, plus a retry on
    failure).
    """
    return os.environ.get("DAG_STEP_VERIFICATION", "false").lower() in (
        "true", "1", "yes",
    )



def get_react_max_iterations() -> int:
    """Max iterations for ReAct agent mode (env: REACT_MAX_ITERATIONS)."""
    return int(os.environ.get("REACT_MAX_ITERATIONS", "20"))


def get_react_max_turn_tokens() -> int:
    """Max tokens per ReAct turn (env: REACT_MAX_TURN_TOKENS). 0 = unlimited."""
    return int(os.environ.get("REACT_MAX_TURN_TOKENS", "0"))


def get_react_max_turn_seconds() -> float:
    """Wall-clock limit per ReAct run (env: REACT_MAX_TURN_SECONDS). 0 = unlimited."""
    return float(os.environ.get("REACT_MAX_TURN_SECONDS", "0"))


# NOTE: No static SYSTEM_PROMPT_RESERVE is subtracted here.
# ContextGuard.check_and_compact() estimates ALL messages (including the
# system prompt) dynamically, so a fixed reserve would double-count it.
# The budget represents the total input window available to the full
# message list (system prompt + conversation history + current query).


def _compute_input_budget(context_size: int, max_output: int) -> int:
    """Compute usable input token budget from model specs.

    Delegates to :func:`fim_one.core.memory.budget.compute_input_budget`
    (the single authority for the budget formula, shared with the DAG
    executor's model-aware guard): ``(context_size - max_output) * 0.92``
    with a 4 000-token floor.
    """
    from fim_one.core.memory.budget import compute_input_budget

    return compute_input_budget(context_size, max_output)


def get_context_budget() -> int:
    """Return the input token budget for the main LLM.

    Computed from ``LLM_CONTEXT_SIZE`` and ``LLM_MAX_OUTPUT_TOKENS``.
    """
    context_size = int(os.environ.get("LLM_CONTEXT_SIZE", "128000"))
    return _compute_input_budget(context_size, _main_max_output())


def get_fast_context_budget() -> int:
    """Return the input token budget for the fast LLM.

    Computed from ``FAST_LLM_CONTEXT_SIZE`` and ``FAST_LLM_MAX_OUTPUT_TOKENS``.
    Falls back to the main LLM values when not set.
    """
    context_size = os.environ.get("FAST_LLM_CONTEXT_SIZE", "")
    if context_size:
        return _compute_input_budget(int(context_size), _fast_max_output())
    return get_context_budget()


def _main_max_output() -> int:
    return int(os.environ.get("LLM_MAX_OUTPUT_TOKENS", "64000"))


def _fast_max_output() -> int:
    raw = os.environ.get("FAST_LLM_MAX_OUTPUT_TOKENS", "")
    return int(raw) if raw else _main_max_output()


def get_llm() -> OpenAICompatibleLLM:
    """Create the main (smart) LLM for planning, analysis, and ReAct."""
    return OpenAICompatibleLLM(
        api_key=_api_key(),
        base_url=_base_url(),
        model=_main_model(),
        default_temperature=_temperature(),
        default_max_tokens=_main_max_output(),
        reasoning_effort=_reasoning_effort(),
        reasoning_budget_tokens=_reasoning_budget_tokens(),
        json_mode_enabled=_json_mode_enabled(),
        tool_choice_enabled=_tool_choice_enabled(),
        context_size=int(os.environ.get("LLM_CONTEXT_SIZE", "128000")),
    )


def get_fast_llm() -> OpenAICompatibleLLM:
    """Create the fast LLM for DAG step execution.

    Falls back to the main model config if ``FAST_LLM_*`` vars are not set.
    Fast models never have reasoning enabled.
    """
    fast_ctx = os.environ.get("FAST_LLM_CONTEXT_SIZE", "")
    ctx_size = int(fast_ctx) if fast_ctx else int(os.environ.get("LLM_CONTEXT_SIZE", "128000"))
    return OpenAICompatibleLLM(
        api_key=_fast_api_key(),
        base_url=_fast_base_url(),
        model=_fast_model(),
        default_temperature=_fast_temperature(),
        default_max_tokens=_fast_max_output(),
        reasoning_effort=None,
        reasoning_budget_tokens=None,
        json_mode_enabled=_json_mode_enabled(),
        tool_choice_enabled=_tool_choice_enabled(),
        context_size=ctx_size,
    )


def get_reasoning_llm() -> OpenAICompatibleLLM:
    """Create the reasoning LLM for steps requiring deep analysis.

    Falls back to the main model config if ``REASONING_LLM_*`` vars are not set.
    Reasoning effort and budget ARE enabled for this tier.
    """
    return OpenAICompatibleLLM(
        api_key=_reasoning_api_key(),
        base_url=_reasoning_base_url(),
        model=_reasoning_model(),
        default_temperature=_reasoning_temperature(),
        default_max_tokens=_reasoning_max_output(),
        reasoning_effort=_reasoning_tier_effort(),
        reasoning_budget_tokens=_reasoning_tier_budget(),
        json_mode_enabled=_json_mode_enabled(),
        tool_choice_enabled=_tool_choice_enabled(),
        context_size=_reasoning_context_size(),
    )


def get_reasoning_context_budget() -> int:
    """Return the input token budget for the reasoning LLM.

    Computed from ``REASONING_LLM_CONTEXT_SIZE`` and
    ``REASONING_LLM_MAX_OUTPUT_TOKENS``.  Falls back to the main LLM
    values when not set.
    """
    return _compute_input_budget(_reasoning_context_size(), _reasoning_max_output())


def get_model_registry() -> ModelRegistry:
    """Create a :class:`ModelRegistry` with main, fast, and reasoning models.

    This is the ENV-only fallback. For group-aware registry building, use
    :func:`get_model_registry_with_group`.
    """
    registry = ModelRegistry()

    registry.register(
        "main",
        get_llm(),
        roles=["general", "planning", "analysis"],
    )

    # -- Fast model --
    fast = get_fast_llm()
    # Only register as a separate entry if it's actually a different model.
    if _fast_model() != _main_model():
        registry.register("fast", fast, roles=["fast", "execution"])
    else:
        # Same model — register the "fast" role on the main entry.
        registry._roles.setdefault("fast", []).append("main")
        registry._roles.setdefault("execution", []).append("main")

    # -- Reasoning model --
    reasoning = get_reasoning_llm()
    if _reasoning_model() != _main_model():
        registry.register("reasoning", reasoning, roles=["reasoning"])
    else:
        # Same model — register the "reasoning" role on the main entry.
        registry._roles.setdefault("reasoning", []).append("main")

    return registry


# ---------------------------------------------------------------------------
# Model Group-aware registry (hot-switchable)
# ---------------------------------------------------------------------------

# Cached registry + version for hot-switching.
_cached_registry: ModelRegistry | None = None
_cached_registry_version: int = -1


def _build_llm_from_group_model(
    model: Any,
) -> OpenAICompatibleLLM | None:
    """Build an OpenAICompatibleLLM from a ModelProviderModel ORM instance.

    Returns None if the model or its provider is inactive or missing required fields.
    """
    if model is None:
        return None
    if not model.is_active:
        return None
    provider = model.provider
    if provider is None or not provider.is_active:
        return None
    if not provider.base_url and not provider.api_key:
        # No connection info at all — cannot build LLM
        return None

    api_key, base_url = _provider_credentials(provider.api_key, provider.base_url)
    return OpenAICompatibleLLM(
        api_key=api_key,
        base_url=base_url,
        model=model.model_name,
        default_temperature=(
            model.temperature if model.temperature is not None else _temperature()
        ),
        default_max_tokens=model.max_output_tokens or _main_max_output(),
        reasoning_effort=None,  # Set per-role below if needed
        reasoning_budget_tokens=None,
        json_mode_enabled=model.json_mode_enabled,
        tool_choice_enabled=model.tool_choice_enabled,
        context_size=model.context_size,
    )


async def _get_active_group_config(
    db: AsyncSession,
) -> dict[str, OpenAICompatibleLLM | None] | None:
    """Query the active model group and return resolved model configs.

    Returns a dict with keys 'general', 'fast', 'reasoning', each mapping to
    an OpenAICompatibleLLM instance (or None for that slot if not assigned).
    Returns None if no group is active.
    """
    from sqlalchemy import select

    from fim_one.db.models.model_provider import ModelGroup

    stmt = select(ModelGroup).where(
        ModelGroup.is_active == True  # noqa: E712
    ).limit(1)
    result = await db.execute(stmt)
    group = result.scalar_one_or_none()
    if group is None:
        return None

    return {
        "general": _build_llm_from_group_model(group.general_model),
        "fast": _build_llm_from_group_model(group.fast_model),
        "reasoning": _build_llm_from_group_model(group.reasoning_model),
    }


def _build_registry_from_group(group_config: dict[str, Any]) -> ModelRegistry:
    """Build a ModelRegistry using group models with ENV fallback per slot."""
    registry = ModelRegistry()

    # General / main
    general_llm = group_config.get("general") or get_llm()
    registry.register("main", general_llm, roles=["general", "planning", "analysis"])

    # Fast
    fast_llm = group_config.get("fast") or get_fast_llm()
    # Check if it's actually the same LLM instance as main
    if fast_llm is not general_llm:
        registry.register("fast", fast_llm, roles=["fast", "execution"])
    else:
        registry._roles.setdefault("fast", []).append("main")
        registry._roles.setdefault("execution", []).append("main")

    # Reasoning — inject reasoning effort from ENV if group model doesn't have it
    reasoning_llm = group_config.get("reasoning")
    if reasoning_llm is not None:
        # Apply reasoning effort/budget from ENV to the group's reasoning model
        reasoning_llm._reasoning_effort = _reasoning_tier_effort()
        reasoning_llm._reasoning_budget_tokens = _reasoning_tier_budget()
    else:
        reasoning_llm = get_reasoning_llm()

    if reasoning_llm is not general_llm:
        registry.register("reasoning", reasoning_llm, roles=["reasoning"])
    else:
        registry._roles.setdefault("reasoning", []).append("main")

    return registry


async def get_model_registry_with_group(
    db: AsyncSession,
) -> ModelRegistry:
    """Return a ModelRegistry that respects the active model group.

    If a model group is active, its model assignments override ENV defaults.
    Uses a version counter for hot-switching: when the active group changes
    (via admin API), the cached registry is invalidated and rebuilt on the
    next call.

    Falls back to the ENV-only registry when no group is active.
    """
    global _cached_registry, _cached_registry_version

    from fim_one.web.api.admin import get_model_group_version

    current_version = get_model_group_version()

    if _cached_registry is not None and _cached_registry_version == current_version:
        return _cached_registry

    # Rebuild
    group_config = await _get_active_group_config(db)
    if group_config is not None:
        registry = _build_registry_from_group(group_config)
    else:
        registry = get_model_registry()

    _cached_registry = registry
    _cached_registry_version = current_version
    return registry


def get_tools(
    *,
    sandbox_root: Path | None = None,
    sandbox_config: dict[str, Any] | None = None,
    uploads_root: Path | None = None,
) -> ToolRegistry:
    """Create a :class:`ToolRegistry` pre-loaded with all discovered built-in tools.

    Tools are auto-discovered from the ``fim_one.core.tool.builtin`` package.
    To add a new tool, simply drop a module containing a ``BaseTool`` subclass
    into that package — no manual registration needed.

    When *sandbox_root* is provided, sandboxed tools (file_ops, shell_exec,
    python_exec, node_exec) are configured with per-conversation
    subdirectories under that root. Without one the registry has none of
    them: their fallback directory is one every caller would share (on the
    local backend, a directory of the host).

    When *sandbox_config* is provided (from an agent's ``sandbox_config``
    column), per-agent resource limits are applied to exec tools.

    When *uploads_root* is provided, tools that produce files (generate_image,
    python_exec, etc.) copy artifacts to a per-conversation subdirectory so
    files are isolated and cleaned up when the conversation is deleted.
    """
    from fim_one.core.assembly.sandbox import SANDBOXED_TOOLS

    registry = ToolRegistry()
    for tool in discover_builtin_tools(
        sandbox_root=sandbox_root,
        sandbox_config=sandbox_config,
        uploads_root=uploads_root,
    ):
        if sandbox_root is None and tool.name in SANDBOXED_TOOLS:
            continue
        registry.register(tool)
    logger.info("Registered %d built-in tools: %s", len(registry), registry)
    return registry


class InlineModelConfigError(ValueError):
    """An agent's inline model settings may not be used as written."""


#: Said when an organization with model limits needs a configured model.
UNKNOWN_MODEL_MESSAGE = (
    "This model is not one the platform has configured. Your organization limits "
    "models by department, so choose a model from the model list."
)


class ModelNotAvailableError(ValueError):
    """An organization limits the selected model to departments the user is not in."""


async def refuse_limited_models(
    db: AsyncSession, agent_cfg: dict[str, Any] | None, acting_user_id: str | None
) -> Any:
    """Raise :class:`ModelNotAvailableError` when the agent's model is limited away
    from *acting_user_id*, who is running it; return the model settings to run with.

    Checked for the person running the agent only: the owner's
    organizations decide nothing for other people. For a person in an
    organization with model limits, an inline model name is replaced by the
    configuration it matched (``check_model_choice``), and *agent_cfg* is
    updated in place, so the request carries the name that was checked.
    """
    if not agent_cfg:
        return None
    settings = agent_cfg.get("model_config_json")
    if not acting_user_id:
        return settings
    from fim_one.core.assembly.org_units import UNKNOWN_MODEL, check_model_choice

    choice = await check_model_choice(db, settings, acting_user_id)
    if choice.refused == UNKNOWN_MODEL:
        raise ModelNotAvailableError(UNKNOWN_MODEL_MESSAGE)
    if choice.refused is not None:
        raise ModelNotAvailableError("The agent's model is not available to your department.")
    if choice.settings is not settings:
        agent_cfg["model_config_json"] = choice.settings
    return choice.settings


# Keys of ``model_config_json`` that choose where a request goes and what
# authenticates it.  Everything else in the dict is tuning.
_INLINE_ROUTING_KEYS = ("base_url", "api_key", "provider", "model_name", "model")


def _inline_providers() -> frozenset[str]:
    """Wire protocols an inline config may name (all take the key we pass)."""
    from fim_one.core.model.openai_compatible import KNOWN_DOMAINS, PATH_PROVIDER_HINTS

    return frozenset(KNOWN_DOMAINS.values()) | frozenset(PATH_PROVIDER_HINTS.values())


def check_inline_model_config(config: Any, *, resolve: bool = False) -> None:
    """Validate the endpoint-related keys of an agent's ``model_config_json``.

    The rule: **an endpoint the user supplies is only ever called with a key
    the user supplies.**  ``base_url`` therefore requires ``api_key``; it must
    be a plain http(s) URL without embedded credentials; and with
    ``resolve=True`` (used when the setting is saved) its host must resolve
    to public addresses only.  The same address check is repeated by the
    HTTP transport on every connection.

    Raises:
        InlineModelConfigError: with a message suitable for the API client.
    """
    if config is None:
        return
    if not isinstance(config, dict):
        raise InlineModelConfigError("model_config_json must be an object.")
    for key in _INLINE_ROUTING_KEYS:
        value = config.get(key)
        if value is not None and not isinstance(value, str):
            raise InlineModelConfigError(f"model_config_json.{key} must be a string.")

    base_url = (config.get("base_url") or "").strip()
    api_key = (config.get("api_key") or "").strip()
    provider = (config.get("provider") or "").strip()

    if provider and provider not in _inline_providers():
        raise InlineModelConfigError(
            "model_config_json.provider is not supported; use one of: "
            + ", ".join(sorted(_inline_providers()))
            + "."
        )
    if not base_url:
        return
    if not api_key:
        raise InlineModelConfigError(
            "A custom base_url requires its own api_key: the platform's model "
            "credentials are never sent to a user-supplied endpoint. Supply "
            "api_key, or pick a model an administrator configured."
        )
    from fim_one.core.model.openai_compatible import (
        UntrustedEndpointError,
        check_untrusted_endpoint_url,
    )

    try:
        check_untrusted_endpoint_url(base_url)
    except UntrustedEndpointError as exc:
        raise InlineModelConfigError(f"model_config_json.base_url: {exc}") from exc
    if resolve:
        from fim_one.core.security import validate_url

        try:
            validate_url(base_url)
        except ValueError as exc:
            raise InlineModelConfigError(
                "model_config_json.base_url is not reachable as a public "
                f"endpoint: {exc} Endpoints on internal networks have to be "
                "added by an administrator under Admin → Models."
            ) from exc


def get_llm_from_config(config: dict[str, Any]) -> OpenAICompatibleLLM | None:
    """Build an LLM from an agent's ``model_config_json`` dict.

    Two shapes are accepted:

    * ``model_name`` only (optionally with the user's own ``api_key``): the
      platform's endpoint is used.
    * ``model_name`` + ``base_url`` + ``api_key``: the user's endpoint, called
      with the user's key through the address-checking client.  The
      platform's credentials are never combined with a user-supplied URL.

    Returns ``None`` when ``config`` is empty or has no usable model info.

    Raises:
        InlineModelConfigError: when the stored settings break the rules of
            :func:`check_inline_model_config` (for example a ``base_url``
            saved without a key before that rule existed).
    """
    if not config:
        return None
    model_name = config.get("model_name") or config.get("model")
    if not model_name:
        return None
    check_inline_model_config(config)
    ctx_size = config.get("context_size")
    raw_temp = config.get("temperature")
    default_temperature = (
        float(raw_temp) if raw_temp is not None and raw_temp != "" else _temperature()
    )
    user_base_url = str(config.get("base_url") or "").strip()
    user_api_key = str(config.get("api_key") or "").strip()
    common: dict[str, Any] = dict(
        model=str(model_name),
        default_temperature=default_temperature,
        default_max_tokens=int(config.get("max_output_tokens", 0) or _main_max_output()),
        reasoning_effort=_reasoning_effort(),
        reasoning_budget_tokens=_reasoning_budget_tokens(),
        json_mode_enabled=_json_mode_enabled(),
        tool_choice_enabled=_tool_choice_enabled(),
        context_size=int(ctx_size) if ctx_size else None,
    )
    if user_base_url:
        # User endpoint + user key.  No fallback to platform credentials.
        return OpenAICompatibleLLM(
            api_key=user_api_key,
            base_url=user_base_url,
            untrusted_endpoint=True,
            **common,
        )
    return OpenAICompatibleLLM(
        api_key=user_api_key or _api_key(),
        base_url=_base_url(),
        provider=str(config.get("provider") or "").strip() or None,
        **common,
    )


async def get_llm_by_config_id(
    db: AsyncSession,
    config_id: str,
    *,
    owner_id: str | None,
) -> OpenAICompatibleLLM | None:
    """Look up a ModelConfig by id and build an LLM instance.

    Only a row an administrator created (``user_id IS NULL``) or one owned
    by *owner_id* (the agent's owner) is used; any other row is treated as
    not found.

    A row an administrator created is trusted: its endpoint may be internal
    and may use the platform key.  A row owned by a user is a user-supplied
    endpoint and follows the same rules as inline settings: its own key or
    nothing, and the address-checking client.
    """
    from sqlalchemy import select

    from fim_one.db.models.model_config import ModelConfig as ModelConfigORM

    stmt = select(ModelConfigORM).where(
        ModelConfigORM.id == config_id,
        ModelConfigORM.is_active == True,  # noqa: E712
    )
    result = await db.execute(stmt)
    cfg = result.scalar_one_or_none()
    if cfg is None:
        return None
    if cfg.user_id is not None and (owner_id is None or cfg.user_id != owner_id):
        return None
    common: dict[str, Any] = dict(
        model=cfg.model_name,
        default_temperature=cfg.temperature if cfg.temperature is not None else _temperature(),
        default_max_tokens=cfg.max_output_tokens or _main_max_output(),
        reasoning_effort=_reasoning_effort(),
        reasoning_budget_tokens=_reasoning_budget_tokens(),
        json_mode_enabled=_json_mode_enabled(),
        tool_choice_enabled=_tool_choice_enabled(),
        context_size=cfg.context_size,
    )
    if cfg.user_id is not None and (cfg.base_url or "").strip():
        if not (cfg.api_key or "").strip():
            raise InlineModelConfigError(
                "This model configuration has a custom endpoint and no API key "
                "of its own; the platform's credentials are never sent to a "
                "user-supplied endpoint."
            )
        return OpenAICompatibleLLM(
            api_key=str(cfg.api_key),
            base_url=str(cfg.base_url),
            untrusted_endpoint=True,
            **common,
        )
    api_key, base_url = _provider_credentials(cfg.api_key, cfg.base_url)
    return OpenAICompatibleLLM(
        api_key=api_key,
        base_url=base_url,
        provider=cfg.provider or None,
        **common,
    )


async def get_system_default_llm(
    db: AsyncSession,
) -> OpenAICompatibleLLM | None:
    """Query the system-level default model config (user_id=NULL, is_default=True).

    Deprecated: prefer ``get_system_llm_by_role`` for role-based lookup.
    Kept for backward compatibility.
    """
    from sqlalchemy import select

    from fim_one.db.models.model_config import ModelConfig as ModelConfigORM

    stmt = (
        select(ModelConfigORM)
        .where(
            ModelConfigORM.user_id == None,  # noqa: E711
            ModelConfigORM.category == "llm",
            ModelConfigORM.is_default == True,  # noqa: E712
            ModelConfigORM.is_active == True,  # noqa: E712
        )
        .limit(1)
    )
    result = await db.execute(stmt)
    cfg = result.scalar_one_or_none()
    if cfg is None:
        return None
    api_key, base_url = _provider_credentials(cfg.api_key, cfg.base_url)
    return OpenAICompatibleLLM(
        api_key=api_key,
        base_url=base_url,
        model=cfg.model_name,
        default_temperature=cfg.temperature if cfg.temperature is not None else _temperature(),
        default_max_tokens=cfg.max_output_tokens or _main_max_output(),
        reasoning_effort=_reasoning_effort(),
        reasoning_budget_tokens=_reasoning_budget_tokens(),
        provider=cfg.provider or None,
        json_mode_enabled=_json_mode_enabled(),
        tool_choice_enabled=_tool_choice_enabled(),
        context_size=cfg.context_size,
    )


async def get_system_llm_by_role(
    db: AsyncSession,
    role: str,
) -> OpenAICompatibleLLM | None:
    """Query a system-level model config by role (user_id=NULL).

    Returns an :class:`OpenAICompatibleLLM` built from the matching config, or
    ``None`` if no active config with that role exists.
    """
    from sqlalchemy import select

    from fim_one.db.models.model_config import ModelConfig as ModelConfigORM

    stmt = (
        select(ModelConfigORM)
        .where(
            ModelConfigORM.user_id == None,  # noqa: E711
            ModelConfigORM.role == role,
            ModelConfigORM.is_active == True,  # noqa: E712
        )
        .limit(1)
    )
    result = await db.execute(stmt)
    cfg = result.scalar_one_or_none()
    if cfg is None:
        return None
    api_key, base_url = _provider_credentials(cfg.api_key, cfg.base_url)
    return OpenAICompatibleLLM(
        api_key=api_key,
        base_url=base_url,
        model=cfg.model_name,
        default_temperature=cfg.temperature if cfg.temperature is not None else _temperature(),
        default_max_tokens=cfg.max_output_tokens or _main_max_output(),
        reasoning_effort=_reasoning_effort(),
        reasoning_budget_tokens=_reasoning_budget_tokens(),
        provider=cfg.provider or None,
        json_mode_enabled=cfg.json_mode_enabled,
        tool_choice_enabled=_tool_choice_enabled(),
        context_size=cfg.context_size,
    )


async def get_effective_llm(db: AsyncSession) -> OpenAICompatibleLLM:
    """General model: DB role='general' -> DB is_default -> ENV fallback."""
    llm = await get_system_llm_by_role(db, "general")
    if llm is not None:
        return llm
    llm = await get_system_default_llm(db)
    return llm if llm is not None else get_llm()


async def get_effective_fast_llm(db: AsyncSession) -> OpenAICompatibleLLM:
    """Fast model: DB role='fast' -> DB role='general' -> ENV fast fallback."""
    llm = await get_system_llm_by_role(db, "fast")
    if llm is not None:
        return llm
    llm = await get_system_llm_by_role(db, "general")
    return llm if llm is not None else get_fast_llm()


async def _get_context_budget_for_role(
    db: AsyncSession,
    role: str,
    env_fallback_fn: Callable[[], int],
) -> int:
    """Return input token budget for the given role from DB config or ENV."""
    from sqlalchemy import select

    from fim_one.db.models.model_config import ModelConfig as ModelConfigORM

    stmt = (
        select(ModelConfigORM)
        .where(
            ModelConfigORM.user_id == None,  # noqa: E711
            ModelConfigORM.role == role,
            ModelConfigORM.is_active == True,  # noqa: E712
        )
        .limit(1)
    )
    result = await db.execute(stmt)
    cfg = result.scalar_one_or_none()
    if cfg is None or cfg.context_size is None:
        return env_fallback_fn()
    max_out = cfg.max_output_tokens or _main_max_output()
    return _compute_input_budget(cfg.context_size, max_out)


async def get_effective_context_budget(db: AsyncSession) -> int:
    """Input token budget for the general model: DB context_size -> ENV."""
    return await _get_context_budget_for_role(db, "general", get_context_budget)


async def _fast_input_capacity(db: AsyncSession) -> int:
    """Raw input capacity of the fast tier: ``context_size - max_output``.

    Unlike the budget helpers this applies NO safety factor — it is the
    hard API limit used by :func:`warn_on_context_budget_mismatch` to
    validate configuration.  Resolution order mirrors
    :func:`get_effective_fast_context_budget`: DB role=fast → DB
    role=general → ENV.
    """
    from sqlalchemy import select

    from fim_one.db.models.model_config import ModelConfig as ModelConfigORM

    for role in ("fast", "general"):
        stmt = (
            select(ModelConfigORM)
            .where(
                ModelConfigORM.user_id == None,  # noqa: E711
                ModelConfigORM.role == role,
                ModelConfigORM.is_active == True,  # noqa: E712
            )
            .limit(1)
        )
        result = await db.execute(stmt)
        cfg = result.scalar_one_or_none()
        if cfg is not None and cfg.context_size is not None:
            max_out = cfg.max_output_tokens or _main_max_output()
            return int(cfg.context_size) - int(max_out)
    ctx_raw = (
        os.environ.get("FAST_LLM_CONTEXT_SIZE", "")
        or os.environ.get("LLM_CONTEXT_SIZE", "128000")
    )
    return int(ctx_raw) - _fast_max_output()


async def warn_on_context_budget_mismatch(db: AsyncSession) -> None:
    """Warn when the fast model cannot hold the general input budget.

    The ReAct loop sends the SAME message list to the general model and
    to the fast tool/compaction model, so chat budgets the list against
    the smaller of the two windows (:func:`resolve_chat_context_budgets`)
    and summarises compaction input in parts that fit the fast model.
    The ReAct loop therefore stays within both windows, but the part of
    the general model's window above the fast model's goes unused and
    long conversations compact earlier than the general model alone would
    need.  Called once at app startup; logging only, never raises.
    """
    general_budget = await get_effective_context_budget(db)
    fast_capacity = await _fast_input_capacity(db)
    if fast_capacity < general_budget:
        logger.warning(
            "Model window mismatch: fast model input capacity "
            "(%d tokens = context_size - max_output_tokens) is smaller "
            "than the general model's input budget (%d tokens). "
            "Chat keeps conversations within the fast model's window, so "
            "they are compacted earlier than the general model needs and "
            "the rest of its window goes unused. Raise the fast model's "
            "context_size (or lower the general model's) in "
            "Settings → Models so that fast capacity >= general budget.",
            fast_capacity,
            general_budget,
        )


async def get_effective_fast_context_budget(db: AsyncSession) -> int:
    """Input token budget for the fast model: DB role=fast -> role=general -> ENV."""
    from sqlalchemy import select

    from fim_one.db.models.model_config import ModelConfig as ModelConfigORM

    for role in ("fast", "general"):
        stmt = (
            select(ModelConfigORM)
            .where(
                ModelConfigORM.user_id == None,  # noqa: E711
                ModelConfigORM.role == role,
                ModelConfigORM.is_active == True,  # noqa: E712
            )
            .limit(1)
        )
        result = await db.execute(stmt)
        cfg = result.scalar_one_or_none()
        if cfg is not None and cfg.context_size is not None:
            max_out = cfg.max_output_tokens or _main_max_output()
            return _compute_input_budget(cfg.context_size, max_out)
    return get_fast_context_budget()


@dataclass(frozen=True)
class ChatContextBudgets:
    """Input-token budgets of the two models one chat turn runs on."""

    #: Budget of the main model (planning, final answer).
    main: int
    #: Budget of the fast model (tool decisions, DAG steps, compaction).
    fast: int

    @property
    def shared(self) -> int:
        """Budget for a message list that both models receive."""
        return min(self.main, self.fast)

    def with_main_model(self, llm: BaseLLM) -> ChatContextBudgets:
        """Budgets after the turn swaps its main model for *llm*.

        Used when a turn escalates to another model after the budgets were
        resolved.  A model with no window metadata keeps the budget of the
        model it replaces.
        """
        from fim_one.core.memory.budget import llm_input_budget

        return ChatContextBudgets(
            main=llm_input_budget(llm, default=self.main), fast=self.fast
        )


async def resolve_chat_context_budgets(
    llm: BaseLLM,
    fast_llm: BaseLLM | None,
    db: AsyncSession,
    *,
    general_default: int | None = None,
    fast_default: int | None = None,
) -> ChatContextBudgets:
    """Input budgets for the models a chat turn actually resolved.

    The main and fast models differ per agent and per model group, so
    their budgets come from the window each resolved model declares
    (``context_size`` and max output tokens), not from the system-level
    ``general`` configuration.

    A model with no window metadata — a model configuration whose context
    size was left empty — falls back to the system budget for its role:
    the system model configured for that role, then ``LLM_CONTEXT_SIZE`` /
    ``FAST_LLM_CONTEXT_SIZE`` (128 000 tokens by default) less
    ``LLM_MAX_OUTPUT_TOKENS``.  Callers that already looked that budget
    up pass it as *general_default* / *fast_default* to skip the query.
    """
    from fim_one.core.memory.budget import declared_input_budget

    main = declared_input_budget(llm)
    if main is None:
        main = (
            general_default
            if general_default is not None
            else await get_effective_context_budget(db)
        )
    if fast_llm is None:
        return ChatContextBudgets(main=main, fast=main)
    fast = declared_input_budget(fast_llm)
    if fast is None:
        fast = (
            fast_default
            if fast_default is not None
            else await get_effective_fast_context_budget(db)
        )
    return ChatContextBudgets(main=main, fast=fast)


# Alias for convenience — endpoints can use either name.
get_db = get_session


def get_embedding() -> OpenAICompatibleEmbedding:
    """Create an embedding model from environment config.

    Priority: ``JINA_API_KEY`` with Jina defaults, then ``EMBEDDING_API_KEY``
    with ``EMBEDDING_BASE_URL``.
    """
    jina_key = os.environ.get("JINA_API_KEY", "")
    emb_key = os.environ.get("EMBEDDING_API_KEY", "") or jina_key
    base_url = os.environ.get("EMBEDDING_BASE_URL", "https://api.jina.ai/v1")
    model = os.environ.get("EMBEDDING_MODEL", "jina-embeddings-v3")
    dim = int(os.environ.get("EMBEDDING_DIMENSION", "1024"))
    return OpenAICompatibleEmbedding(
        api_key=emb_key,
        base_url=base_url,
        model=model,
        dim=dim,
    )


def get_reranker() -> BaseReranker | None:
    """Create a reranker from environment config.

    Respects RERANKER_PROVIDER env var (jina / cohere / openai).
    Falls back to auto-detecting from available API keys.
    """
    provider = os.environ.get("RERANKER_PROVIDER", "").lower()

    if provider == "cohere" or (not provider and os.environ.get("COHERE_API_KEY")):
        cohere_key = os.environ.get("COHERE_API_KEY", "")
        if not cohere_key:
            return None
        model = os.environ.get("COHERE_RERANKER_MODEL", "rerank-multilingual-v3.0")
        from fim_one.core.reranker.cohere import CohereReranker
        return CohereReranker(api_key=cohere_key, model=model)

    if provider == "openai":
        model = os.environ.get("RERANKER_MODEL", "text-embedding-3-small")
        from fim_one.core.reranker.openai import OpenAIReranker
        return OpenAIReranker(model=model)

    # Default: Jina — skip silently if no key available
    jina_key = os.environ.get("JINA_API_KEY", "")
    if not jina_key:
        return None
    model = os.environ.get("RERANKER_MODEL", "jina-reranker-v2-base-multilingual")
    from fim_one.core.reranker.jina import JinaReranker
    return JinaReranker(api_key=jina_key, model=model)


def get_vector_store() -> LanceDBVectorStore:
    """Create a LanceDB vector store from environment config."""
    base_dir = os.environ.get("VECTOR_STORE_DIR", "./data/vector_store")
    dim = int(os.environ.get("EMBEDDING_DIMENSION", "1024"))
    return LanceDBVectorStore(base_dir=base_dir, embedding_dim=dim)


def get_kb_manager() -> KnowledgeBaseManager:
    """Create a KnowledgeBaseManager wired with embedding, store, and reranker."""
    return KnowledgeBaseManager(
        store=get_vector_store(),
        embedding=get_embedding(),
        reranker=get_reranker(),
    )
