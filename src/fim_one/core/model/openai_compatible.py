"""OpenAI-compatible LLM implementation.

Uses LiteLLM to route requests to any provider (OpenAI, Anthropic, Gemini,
DeepSeek, Mistral, etc.) without provider-specific conditionals.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import re
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import litellm
import openai
from litellm.exceptions import BadRequestError, NotFoundError

from fim_one.core.prompt.reasoning import reasoning_replay_policy

from .base import REASONING_INHERIT, BaseLLM

# Local alias — shorter than importing from base everywhere.
_REASONING_INHERIT = REASONING_INHERIT
from .normalize import normalize_alternating_messages
from .rate_limit import RateLimitConfig, TokenBucketRateLimiter
from .responses_adapter import (
    build_responses_input,
    convert_response_format,
    convert_tool_choice,
    convert_tools,
    parse_response,
    stream_to_chunks,
)
from .retry import RetryConfig, retry_async_call, retry_async_iterator
from .types import ChatMessage, LLMResult, StreamChunk, ToolCallRequest
from .usage import (
    StreamProgress,
    TextTokenCounter,
    UsageReporter,
    estimated_usage,
    report_usage,
)

logger = logging.getLogger(__name__)

# Regex to extract <think>…</think> blocks from model content.
# Some providers (MiniMax, QwQ, etc.) wrap CoT reasoning this way
# instead of using an API-level reasoning_content field.
_THINK_RE = re.compile(r"<think>(.*?)</think>", re.DOTALL)


def _merge_cache_usage(usage: dict[str, int], raw_usage: Any) -> None:
    """Pull Anthropic-style cache token counters from a LiteLLM usage object.

    LiteLLM surfaces Anthropic prompt-caching counters in two shapes:

    * Directly on the usage object:
      ``usage.cache_read_input_tokens`` /
      ``usage.cache_creation_input_tokens`` (modern LiteLLM + Anthropic
      native routes).
    * Nested under ``usage.prompt_tokens_details`` (OpenAI-compat shim
      for some proxies):
      ``usage.prompt_tokens_details.cached_tokens``.

    Both paths are probed best-effort.  Missing / malformed fields
    default to ``0`` — this helper must never raise on an unexpected
    provider response shape because it runs on the hot path.

    The helper mutates *usage* in place, adding:

    * ``cache_read_input_tokens`` — number of input tokens served from
      the Anthropic prompt cache on this call (billed at ~10% of
      normal input rate).
    * ``cache_creation_input_tokens`` — number of input tokens written
      to the cache on this call (billed at ~125% of normal).

    Downstream consumers (``UsageTracker``, ``TurnProfiler``, the
    ``/chat/*`` SSE payload) can then surface cache efficiency without
    needing provider-specific parsing logic.
    """
    cache_read = 0
    cache_creation = 0
    # Direct attributes (Anthropic native / LiteLLM >= 1.50).
    direct_read = getattr(raw_usage, "cache_read_input_tokens", None)
    direct_creation = getattr(raw_usage, "cache_creation_input_tokens", None)
    if isinstance(direct_read, int):
        cache_read = direct_read
    if isinstance(direct_creation, int):
        cache_creation = direct_creation
    # Nested fallback under prompt_tokens_details (OpenAI-compat shim).
    if cache_read == 0:
        details = getattr(raw_usage, "prompt_tokens_details", None)
        nested_read = getattr(details, "cached_tokens", None)
        if isinstance(nested_read, int):
            cache_read = nested_read
    usage["cache_read_input_tokens"] = cache_read
    usage["cache_creation_input_tokens"] = cache_creation


# ---------------------------------------------------------------------------
# LiteLLM global configuration
# ---------------------------------------------------------------------------
litellm.num_retries = 0  # We use our own retry.py
litellm.drop_params = True  # Silently drop unsupported params per model
litellm.suppress_debug_info = True

# ---------------------------------------------------------------------------
# Connection pooling — shared httpx.AsyncClient for all LLM calls
# ---------------------------------------------------------------------------
# LiteLLM internally caches OpenAI SDK clients (AsyncOpenAI) keyed by
# (api_key, api_base, timeout, …) in ``litellm.in_memory_llm_clients_cache``
# (up to 200 entries, 600 s TTL).  Each cached client normally creates its
# own httpx.AsyncClient with *default* pool settings (unlimited connections,
# 5 s keepalive expiry).  The short keepalive means connections are dropped
# after just 5 seconds of idle time — wasteful for bursty LLM workloads.
#
# By setting ``litellm.aclient_session`` to a long-lived client with tuned
# pool limits, *all* OpenAI-compatible providers share the same connection
# pool with better keepalive behaviour.  This is transparent to callers —
# the litellm.acompletion() API is unchanged.
#
# Pool sizing rationale (all overridable via env — see below):
#   - max_connections=100: enough for concurrent agent/DAG/streaming calls
#   - max_keepalive_connections=20: keep warm connections to frequent providers
#   - keepalive_expiry=5: a connection idle longer than this is DROPPED rather
#     than silently reused.  A longer expiry (we previously used 30 s) opens a
#     window where an intermediary (relay / NAT / LB) silently reaps an idle
#     connection — no FIN/RST — and httpx, which does not probe a pooled
#     connection before reuse, hands back the half-dead socket; the next write
#     fails with ``APIConnectionError: Connection error``.  Successive LLM
#     calls within a single agent turn are milliseconds-to-seconds apart, so a
#     5 s expiry still lets them reuse a warm connection; only cross-turn /
#     low-traffic idle connections (the ones that actually go stale) get
#     discarded.  Set ``LLM_HTTP_MAX_KEEPALIVE=0`` to disable reuse entirely
#     (one TLS handshake per call; zero stale-reuse risk).
#   - connect timeout 10 s, overall timeout 300 s (LLM responses can be slow)
#
# Env overrides:
#   - LLM_HTTP_MAX_CONNECTIONS   (default 100)
#   - LLM_HTTP_MAX_KEEPALIVE     (default 20; 0 = never reuse a connection)
#   - LLM_HTTP_KEEPALIVE_EXPIRY  (default 5.0, seconds)

_SHARED_HTTP_CLIENT: httpx.AsyncClient | None = None


def _pool_int(key: str, default: int) -> int:
    raw = os.environ.get(key)
    return int(raw) if raw else default


def _pool_float(key: str, default: float) -> float:
    raw = os.environ.get(key)
    return float(raw) if raw else default


def _get_shared_http_client() -> httpx.AsyncClient:
    """Return (and lazily create) the module-level shared httpx.AsyncClient.

    The client is also installed as ``litellm.aclient_session`` so that
    LiteLLM's internal OpenAI SDK client factory uses it automatically.

    Pool limits are read from the environment (see module comment above) so
    operators can tune keep-alive behaviour — or disable connection reuse
    entirely — without a code change when running behind a flaky upstream.
    """
    global _SHARED_HTTP_CLIENT
    if _SHARED_HTTP_CLIENT is None or _SHARED_HTTP_CLIENT.is_closed:
        recreating = _SHARED_HTTP_CLIENT is not None  # closed → being replaced
        max_conn = _pool_int("LLM_HTTP_MAX_CONNECTIONS", 100)
        max_keepalive = _pool_int("LLM_HTTP_MAX_KEEPALIVE", 20)
        keepalive_expiry = _pool_float("LLM_HTTP_KEEPALIVE_EXPIRY", 5.0)
        _SHARED_HTTP_CLIENT = httpx.AsyncClient(
            timeout=httpx.Timeout(300.0, connect=10.0),
            limits=httpx.Limits(
                max_connections=max_conn,
                max_keepalive_connections=max_keepalive,
                keepalive_expiry=keepalive_expiry,
            ),
            follow_redirects=True,
        )
        # Tell LiteLLM to use this client for all OpenAI-compatible providers.
        litellm.aclient_session = _SHARED_HTTP_CLIENT
        # CRITICAL: LiteLLM caches AsyncOpenAI clients (200 entries / 600 s TTL)
        # that each wrap the shared session above.  When LiteLLM evicts one of
        # those cached clients (idle-TTL expiry — e.g. after a quiet period), the
        # OpenAI SDK closes the http_client it was handed, which is *our shared
        # session*.  That silently closes the pool for every other cached client
        # too, and since this factory is the only place that recreates it, every
        # subsequent call fails with "Cannot send a request, as the client has
        # been closed." until the process restarts.  Whenever we replace a closed
        # session we MUST also drop LiteLLM's now-stale cached clients so they are
        # rebuilt around the fresh session on the next call.
        if recreating:
            _flush_litellm_client_cache()
        logger.info(
            "Shared HTTP connection pool %s "
            "(max_conn=%d, keepalive=%d, keepalive_expiry=%ss)",
            "recreated after close" if recreating else "initialised",
            max_conn,
            max_keepalive,
            keepalive_expiry,
        )
    return _SHARED_HTTP_CLIENT


def _flush_litellm_client_cache() -> None:
    """Drop LiteLLM's in-memory cache of provider SDK clients.

    These cached ``AsyncOpenAI`` clients hold a reference to the previous (now
    closed) shared httpx session; flushing forces LiteLLM to rebuild them around
    the freshly created session.  Best-effort — guarded so a LiteLLM internal
    API change can never break LLM calls.
    """
    try:
        # ``litellm`` is treated as untyped, but the cache object carries a real
        # annotation so its ``flush_cache`` reads as an untyped call under strict
        # mypy; route the access through ``Any`` to keep the call type-clean.
        cache: Any = litellm.in_memory_llm_clients_cache
        cache.flush_cache()
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Could not flush LiteLLM client cache: %s", exc)


async def close_shared_http_client() -> None:
    """Close the shared httpx.AsyncClient and reset litellm's session reference.

    Call this during application shutdown (e.g. in the FastAPI lifespan)
    to release connections cleanly.
    """
    global _SHARED_HTTP_CLIENT
    litellm.aclient_session = None
    if _SHARED_HTTP_CLIENT is not None and not _SHARED_HTTP_CLIENT.is_closed:
        await _SHARED_HTTP_CLIENT.aclose()
        logger.info("Shared HTTP connection pool closed")
    _SHARED_HTTP_CLIENT = None


# Eagerly initialise the shared client so it is ready for the first LLM call.
_get_shared_http_client()


# ---------------------------------------------------------------------------
# User-supplied endpoints
# ---------------------------------------------------------------------------
# An endpoint that came from a user (an agent's inline model settings, a
# user-owned model config) is not trusted the way an operator-configured one
# is.  Three rules, enforced here so that every caller gets them:
#
#   1. It is only ever called with the key that was supplied with it.  An
#      empty key is refused: LiteLLM would otherwise fill it in from the
#      process environment.
#   2. It is reached through a dedicated HTTP client whose transport resolves
#      the host itself and refuses private, loopback, link-local and metadata
#      addresses at connect time, and which does not follow redirects.
#   3. It is spoken to over the OpenAI-compatible chat-completions protocol,
#      by the OpenAI SDK bound to that client and to the URL as typed.
#      LiteLLM is not involved: its routing chooses a transport from the
#      model name, and for these endpoints nothing the user writes (model
#      name, provider, URL shape) may choose a transport.
#   4. What the endpoint answers when it fails is not repeated: errors carry
#      the kind of failure and the HTTP status, never the response body.

_UNTRUSTED_HTTP_CLIENT: httpx.AsyncClient | None = None


class UntrustedEndpointError(ValueError):
    """A user-supplied model endpoint that may not be used as configured."""


def check_untrusted_endpoint_url(base_url: str) -> str:
    """Validate the *shape* of a user-supplied endpoint URL and return it.

    Address checks happen when connecting (and, for a friendlier error, when
    the setting is saved); this only rejects what can never be acceptable.
    """
    from urllib.parse import urlsplit

    url = (base_url or "").strip()
    if any(ord(ch) < 0x21 or ord(ch) == 0x7F for ch in url):
        raise UntrustedEndpointError("The endpoint URL contains invalid characters.")
    try:
        parts = urlsplit(url)
        host = parts.hostname
        _ = parts.port
    except ValueError as exc:
        raise UntrustedEndpointError("The endpoint URL is not valid.") from exc
    if parts.scheme.lower() not in ("http", "https") or not host:
        raise UntrustedEndpointError("The endpoint URL must be an http(s) URL.")
    if parts.username is not None or parts.password is not None:
        raise UntrustedEndpointError("The endpoint URL must not contain credentials.")
    return url


class UntrustedEndpointCallError(RuntimeError):
    """A call to a user-supplied endpoint failed.

    The message names the kind of failure and the HTTP status only.
    ``status_code`` carries that status for the retry and fallback layers.
    """

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class UntrustedEndpointConnectionError(UntrustedEndpointCallError, ConnectionError):
    """The user-supplied endpoint could not be reached, or the link dropped."""


def _describe_endpoint_failure(exc: BaseException) -> str:
    status = getattr(exc, "status_code", None)
    kind = type(exc).__name__
    if isinstance(status, int):
        return f"The custom model endpoint answered HTTP {status} ({kind})."
    return f"The custom model endpoint could not be used ({kind})."


def _endpoint_call_error(exc: BaseException) -> UntrustedEndpointCallError:
    """Build the error raised in place of *exc*, without its response body."""
    message = _describe_endpoint_failure(exc)
    # The SDK also reports a refused address as APIConnectionError, so look at
    # what it wraps: only a transport failure is worth another attempt.
    cause = exc.__cause__ if isinstance(exc, openai.APIConnectionError) else exc
    if isinstance(cause, httpx.TransportError):
        return UntrustedEndpointConnectionError(message)
    status = getattr(exc, "status_code", None)
    return UntrustedEndpointCallError(
        message, status_code=status if isinstance(status, int) else None
    )


# The chat-completions parameters passed on to a user-supplied endpoint.
_PINNED_PARAMS = frozenset(
    {
        "messages",
        "temperature",
        "top_p",
        "max_tokens",
        "max_completion_tokens",
        "stream",
        "stream_options",
        "tools",
        "tool_choice",
        "response_format",
        "reasoning_effort",
    }
)


def _get_untrusted_http_client() -> httpx.AsyncClient:
    """The HTTP client used for every user-supplied endpoint."""
    from fim_one.core.security import get_safe_async_client

    global _UNTRUSTED_HTTP_CLIENT
    if _UNTRUSTED_HTTP_CLIENT is None or _UNTRUSTED_HTTP_CLIENT.is_closed:
        _UNTRUSTED_HTTP_CLIENT = get_safe_async_client(
            timeout=httpx.Timeout(300.0, connect=10.0),
            limits=httpx.Limits(max_connections=50, max_keepalive_connections=0),
            follow_redirects=False,
        )
    return _UNTRUSTED_HTTP_CLIENT

# ---------------------------------------------------------------------------
# Provider resolution
# ---------------------------------------------------------------------------

# Domain → LiteLLM provider prefix for endpoints that LiteLLM can route
# natively (no api_base needed).  Only providers with built-in endpoint
# routing in LiteLLM belong here.  All other OpenAI-compatible providers
# (MiniMax, DashScope, Moonshot, etc.) are handled by the generic fallback
# which passes api_base so requests reach the correct server.
KNOWN_DOMAINS: dict[str, str] = {
    "api.openai.com": "openai",
    "anthropic.com": "anthropic",
    "generativelanguage.googleapis.com": "gemini",
    "api.deepseek.com": "deepseek",
    "api.mistral.ai": "mistral",
}

# URL path segments that hint at provider protocol on relay platforms
# (e.g. UniAPI: /claude → Anthropic native, /gemini → Google native).
PATH_PROVIDER_HINTS: dict[str, str] = {
    "/claude": "anthropic",
    "/anthropic": "anthropic",
    "/gemini": "gemini",
}


def _resolve_litellm_model(
    base_url: str,
    model: str,
    provider: str | None = None,
) -> tuple[str, str | None]:
    """Map (base_url, model, provider) to (litellm_model, optional api_base).

    Resolution order:
    1. Explicit ``provider`` (from DB ModelConfig.provider) — highest priority.
    2. Domain match against ``KNOWN_DOMAINS`` (official API endpoints).
    3. URL path hint against ``PATH_PROVIDER_HINTS`` (relay platforms).
    4. Fallback to ``openai/`` prefix (generic OpenAI-compatible).

    For official endpoints (step 2), no ``api_base`` is returned because
    LiteLLM routes natively.  For everything else, ``api_base`` is included
    so LiteLLM knows where to send the request.
    """
    # 1. Explicit provider from DB config
    if provider:
        for domain, prov in KNOWN_DOMAINS.items():
            if prov == provider and domain in base_url:
                return f"{provider}/{model}", None  # Official endpoint
        return f"{provider}/{model}", base_url  # Relay/proxy

    # 2. Domain match (official APIs — LiteLLM routes natively)
    for domain, prov in KNOWN_DOMAINS.items():
        if domain in base_url:
            return f"{prov}/{model}", None

    # 3. URL path hint (relay platforms like UniAPI)
    for path_segment, prov in PATH_PROVIDER_HINTS.items():
        if path_segment in base_url:
            return f"{prov}/{model}", base_url

    # 4. Generic OpenAI-compatible fallback
    return f"openai/{model}", base_url


# Anthropic model families that use the *adaptive* thinking protocol
# (``thinking={"type": "adaptive"}`` + ``output_config.effort``) instead of the
# legacy ``thinking={"type": "enabled", "budget_tokens": N}`` form.  The legacy
# form is deprecated on Opus 4.6 / Sonnet 4.6 and **rejected with a 400** on
# Opus 4.7, Opus 4.8, Fable 5, and Mythos 5.  LiteLLM only auto-maps
# ``reasoning_effort`` → adaptive for the 4.6 models, so for everything newer we
# must emit the adaptive protocol ourselves (see ``_build_request_kwargs``).
_ANTHROPIC_ADAPTIVE_THINKING_FRAGMENTS = (
    "opus-4-6",
    "opus-4.6",
    "opus_4_6",
    "opus-4-7",
    "opus-4.7",
    "opus_4_7",
    "opus-4-8",
    "opus-4.8",
    "opus_4_8",
    "sonnet-4-6",
    "sonnet-4.6",
    "sonnet_4_6",
    "opus-5",
    "opus_5",
    "sonnet-5",
    "sonnet_5",
    "haiku-5",
    "haiku_5",
    "fable-5",
    "fable_5",
    "mythos-5",
    "mythos_5",
)

# Anthropic models that reject sampling parameters (``temperature`` / ``top_p`` /
# ``top_k``) outright with a 400.  Opus 4.6 / Sonnet 4.6 still accept them, so
# they are deliberately absent here.
_ANTHROPIC_NO_SAMPLING_FRAGMENTS = (
    "opus-4-7",
    "opus-4.7",
    "opus_4_7",
    "opus-4-8",
    "opus-4.8",
    "opus_4_8",
    "opus-5",
    "opus_5",
    "sonnet-5",
    "sonnet_5",
    "haiku-5",
    "haiku_5",
    "fable-5",
    "fable_5",
    "mythos-5",
    "mythos_5",
)


# Endpoint capability cache for the /v1/responses bridge, keyed by
# (api_base, litellm_model).  ``True`` = the endpoint accepted a Responses
# request; ``False`` = it rejected one (404/400) and we stay on chat
# completions; absent = untried.  Module-level (not per-instance) so the
# one probe round-trip is paid once per endpoint+model per process, no
# matter how many LLM instances are constructed.
_RESPONSES_BRIDGE_SUPPORT: dict[tuple[str | None, str], bool] = {}

# Same shape, for the *native* /v1/responses path (``litellm.aresponses``).
# Kept separate from the bridge cache: an endpoint can accept LiteLLM's
# bridge translation and still choke on a request we build ourselves, and
# vice versa, so one verdict must never stand in for the other.
_RESPONSES_NATIVE_SUPPORT: dict[tuple[str | None, str], bool] = {}

# Which protocol GPT-5.x uses, via ``FIM_GPT5_RESPONSES_MODE``:
#   native — talk /v1/responses directly and replay reasoning items (default)
#   bridge — LiteLLM's chat→responses translation (pre-native behaviour)
#   off    — plain chat completions, reasoning disabled during tool use
_GPT5_MODE_NATIVE = "native"
_GPT5_MODE_BRIDGE = "bridge"
_GPT5_MODE_OFF = "off"


_OPENAI_GPT5_FAMILY_RE = re.compile(r"gpt-[5-9](?!\d)")


def _is_openai_gpt5_family(model: str) -> bool:
    """True for GPT-5 and later OpenAI models (gpt-5.x, gpt-6, gpt-6.1, ...).

    They share the GPT-5 request contract: ``max_completion_tokens`` instead
    of ``max_tokens``, only the default ``temperature`` (1), reasoning carried
    as Responses-API items.  Matched by prefix because LiteLLM only knows
    the ``gpt-5`` names; a ``gpt-6`` id reached it untranslated and 400'd.
    """
    return bool(_OPENAI_GPT5_FAMILY_RE.match(model.lower()))


# Kimi (Moonshot) models whose temperature is fixed by the provider.  The
# model overview lists the K3 series and ``kimi-k2.7-code`` as fixed, and
# ``kimi-k2.6`` as 1.0 when thinking is on, with "do not pass it explicitly";
# a request carrying the framework's 0.7 default is rejected with a 400.
# Only the documented families are matched: ``kimi-k2.5`` is no longer on the
# overview, so it keeps the caller's value until its contract is documented.
_KIMI_FIXED_TEMPERATURE_FRAGMENTS = (
    "kimi-k2.6",
    "kimi-k2-6",
    "kimi_k2_6",
    "kimi-k2.7",
    "kimi-k2-7",
    "kimi_k2_7",
    "kimi-k3",
    "kimi_k3",
)


def _is_kimi_fixed_temperature_model(model: str) -> bool:
    """True for Kimi models that reject an explicit ``temperature``."""
    lowered = model.lower()
    return any(fragment in lowered for fragment in _KIMI_FIXED_TEMPERATURE_FRAGMENTS)


_OPENAI_VERSION_RE = re.compile(r"gpt-(\d+)(?:\.(\d+))?")

# Lowest effort accepted by models that cannot switch reasoning off.
_LOWEST_REASONING_EFFORT = "low"


def _rejects_reasoning_none(model: str) -> bool:
    """True for GPT-5-family models that reject ``reasoning_effort="none"``.

    Measured 2026-10-01: gpt-5.6-*, gpt-6-luna and gpt-6-sol accept "none";
    gpt-6.1-sol and gpt-6-astra reject it and accept low/medium/high/xhigh
    only.  Their /v1/chat/completions also rejects function tools at any
    effort, so tool calls on these models work only through /v1/responses.
    Versions from 6.1 up are assumed to follow 6.1.
    """
    name = model.lower()
    if not _is_openai_gpt5_family(name):
        return False
    if "astra" in name:
        return True
    version = _OPENAI_VERSION_RE.match(name)
    if version is None:
        return False
    return (int(version[1]), int(version[2] or 0)) >= (6, 1)


def _gpt5_responses_mode() -> str:
    """Read the GPT-5.x protocol switch, defaulting to ``native``.

    Read per call rather than cached at import so an operator can flip the
    variable and restart a worker without a code change, and so tests can
    monkeypatch it.  An unrecognised value falls back to ``native`` with a
    warning instead of failing the request.
    """
    mode = (os.getenv("FIM_GPT5_RESPONSES_MODE") or _GPT5_MODE_NATIVE).strip().lower()
    if mode not in (_GPT5_MODE_NATIVE, _GPT5_MODE_BRIDGE, _GPT5_MODE_OFF):
        logger.warning(
            "Unrecognised FIM_GPT5_RESPONSES_MODE=%r; using %r",
            mode,
            _GPT5_MODE_NATIVE,
        )
        return _GPT5_MODE_NATIVE
    return mode

# Errors that mean "this endpoint has no usable /v1/responses route" and
# trigger the silent fallback to chat completions.  Bound at import time so
# tests that patch the ``litellm`` module wholesale don't turn the except
# clause into a MagicMock.
_BRIDGE_FALLBACK_ERRORS: tuple[type[Exception], ...] = (
    NotFoundError,
    BadRequestError,
)


class OpenAICompatibleLLM(BaseLLM):
    """LLM implementation backed by LiteLLM for universal provider support.

    Works with OpenAI, Anthropic, Gemini, DeepSeek, Mistral, vLLM, Ollama,
    and any other provider that LiteLLM supports or that exposes an
    OpenAI-compatible ``/v1/chat/completions`` interface.

    Args:
        api_key: API key for authentication.
        base_url: Base URL of the API (e.g. ``https://api.openai.com/v1``).
        model: Model identifier (e.g. ``gpt-4o``).
        default_temperature: Fallback temperature when none is specified per-call.
        default_max_tokens: Fallback max_tokens when none is specified per-call.
        default_top_p: Nucleus-sampling ``top_p`` sent with every request, or
            ``None`` to leave it to the provider. Dropped for models that do
            not take it (see ``_build_request_kwargs``).
        retry_config: Configuration for retry with exponential backoff.
            Pass ``None`` to disable retries entirely.
        rate_limit_config: Configuration for the token-bucket rate limiter.
            Pass ``None`` to disable rate limiting entirely.
        reasoning_effort: Optional reasoning effort level (``low``/``medium``/``high``).
        reasoning_budget_tokens: Optional explicit token budget for Anthropic thinking.
        context_size: Optional context window size in tokens.  When provided,
            downstream components (e.g. ContextGuard in DAG executor) can
            compute model-aware token budgets instead of using a global default.
    """

    def __init__(
        self,
        api_key: str,
        base_url: str,
        model: str,
        *,
        default_temperature: float = 0.7,
        default_max_tokens: int = 64000,
        default_top_p: float | None = None,
        retry_config: RetryConfig | None = RetryConfig(),
        rate_limit_config: RateLimitConfig | None = RateLimitConfig(),
        reasoning_effort: str | None = None,
        reasoning_budget_tokens: int | None = None,
        provider: str | None = None,
        json_mode_enabled: bool = True,
        tool_choice_enabled: bool = True,
        context_size: int | None = None,
        untrusted_endpoint: bool = False,
    ) -> None:
        self._untrusted_endpoint = untrusted_endpoint
        if untrusted_endpoint:
            base_url = check_untrusted_endpoint_url(base_url)
            if not (api_key or "").strip():
                raise UntrustedEndpointError(
                    "A custom model endpoint needs its own API key."
                )
        self._api_key = api_key
        self._base_url = base_url
        self._model = model
        if untrusted_endpoint:
            # A label for capability checks only: no request for this
            # endpoint is ever made through LiteLLM (see ``_call_pinned``).
            self._litellm_model: str = f"openai/{model}"
            self._api_base: str | None = base_url
        else:
            self._litellm_model, self._api_base = _resolve_litellm_model(
                base_url,
                model,
                provider,
            )
            # Ollama / vLLM need no key, but the OpenAI SDK behind LiteLLM
            # refuses an empty one before sending anything.
            if not api_key and self._api_base and self._litellm_model.startswith("openai/"):
                self._api_key = "not-needed"
        self._default_temperature = default_temperature
        self._default_max_tokens = default_max_tokens
        self._default_top_p = default_top_p
        self._retry_config = retry_config or RetryConfig(max_retries=0)
        self._rate_limiter: TokenBucketRateLimiter | None = (
            TokenBucketRateLimiter(rate_limit_config) if rate_limit_config else None
        )
        self._reasoning_effort = reasoning_effort
        self._reasoning_budget_tokens = reasoning_budget_tokens
        self._json_mode_enabled = json_mode_enabled
        self._tool_choice_enabled = tool_choice_enabled
        self._context_size = context_size

        # Guardrail: a Claude adaptive-thinking model routed through the generic
        # OpenAI-compatible path can't receive adaptive thinking.  The OpenAI
        # Chat Completions schema has no thinking/output_config concept, so the
        # reasoning parameter is silently dropped (litellm.drop_params=True)
        # before the request leaves us — thinking never turns on, with no error.
        # Only the anthropic/ native route ("/v1/messages") supports it.
        if (
            self._litellm_model.startswith("openai/")
            and (self._reasoning_effort or self._reasoning_budget_tokens)
            and any(
                f in f"{self._model} {self._litellm_model}".lower()
                for f in _ANTHROPIC_ADAPTIVE_THINKING_FRAGMENTS
            )
        ):
            logger.warning(
                "Model %r uses Anthropic adaptive thinking but is routed through "
                "the generic OpenAI-compatible path (litellm_model=%r); extended "
                "thinking will NOT take effect — the reasoning parameter is dropped "
                "before reaching the provider. Set provider='anthropic' (or use an "
                "Anthropic base_url) to route natively and enable adaptive thinking.",
                self._model,
                self._litellm_model,
            )

    @property
    def model_id(self) -> str:
        return self._model

    def with_tuning(
        self,
        *,
        temperature: float | None = None,
        top_p: float | None = None,
        max_tokens: int | None = None,
        reasoning_effort: str | object | None = REASONING_INHERIT,
    ) -> OpenAICompatibleLLM:
        """A copy of this model with an agent's parameters as its defaults.

        Each argument left at its default keeps this model's own value;
        ``reasoning_effort=None`` switches reasoning off. The copy shares
        the endpoint, credentials and rate limiter; this instance, which may
        be shared by every run, is not changed.
        """
        tuned = copy.copy(self)
        if temperature is not None:
            tuned._default_temperature = temperature
        if top_p is not None:
            tuned._default_top_p = top_p
        if max_tokens is not None:
            tuned._default_max_tokens = max_tokens
        if reasoning_effort is not REASONING_INHERIT:
            tuned._reasoning_effort = (
                reasoning_effort if isinstance(reasoning_effort, str) else None
            )
            if tuned._reasoning_effort is None:
                tuned._reasoning_budget_tokens = None
        return tuned

    @property
    def untrusted_endpoint(self) -> bool:
        """Whether the endpoint was supplied by a user rather than the operator."""
        return self._untrusted_endpoint

    @property
    def uses_pinned_client(self) -> bool:
        """Whether calls must go through the address-checking HTTP client."""
        return self._untrusted_endpoint

    def _pinned_client(self) -> Any:
        """An OpenAI SDK client bound to the address-checking HTTP client."""
        from openai import AsyncOpenAI

        return AsyncOpenAI(
            api_key=self._api_key,
            base_url=self._api_base,
            http_client=_get_untrusted_http_client(),
            max_retries=0,
        )

    @property
    def context_size(self) -> int | None:
        return self._context_size

    @property
    def max_output_tokens(self) -> int | None:
        return self._default_max_tokens

    @property
    def api_key(self) -> str:
        return self._api_key

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def chat(
        self,
        messages: list[ChatMessage],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        response_format: dict[str, Any] | None = None,
        reasoning_effort: str | object | None = _REASONING_INHERIT,
    ) -> LLMResult:
        """Send a non-streaming chat completion request.

        The call is automatically wrapped with rate limiting and retry logic
        according to the configuration supplied at construction time.
        """
        # Collapse any consecutive same-role runs — notably orphan user
        # messages left behind by stopped-then-retried turns — before the
        # message list hits the provider. Anthropic rejects such sequences
        # outright; other providers silently degrade.
        messages = normalize_alternating_messages(messages)
        return await retry_async_call(
            self._chat_impl,
            self._retry_config,
            messages,
            tools=tools,
            tool_choice=tool_choice,
            temperature=temperature,
            max_tokens=max_tokens,
            response_format=response_format,
            reasoning_effort=reasoning_effort,
        )

    async def _chat_impl(
        self,
        messages: list[ChatMessage],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        response_format: dict[str, Any] | None = None,
        reasoning_effort: str | object | None = _REASONING_INHERIT,
    ) -> LLMResult:
        """Inner implementation of ``chat()`` -- one attempt, no retry."""
        if self._rate_limiter is not None:
            await self._rate_limiter.acquire()

        if self._should_use_native_responses(reasoning_effort=reasoning_effort):
            try:
                native = await self._native_responses_chat(
                    messages,
                    tools=tools,
                    tool_choice=tool_choice,
                    max_tokens=max_tokens,
                    response_format=response_format,
                    reasoning_effort=reasoning_effort,
                )
            except asyncio.CancelledError:
                self._report_cancelled_call(report_usage, messages, tools)
                raise
            if native is not None:
                # Metered first: a cancel landing on the rate limiter's await
                # must not lose a response that has arrived.
                self._meter_result(messages, native, tools)
                if self._rate_limiter is not None and native.usage.get("total_tokens"):
                    await self._rate_limiter.report_usage(native.usage["total_tokens"])
                return native

        try:
            response = await self._dispatch_acompletion(
                messages=messages,
                tools=tools,
                tool_choice=tool_choice,
                temperature=temperature,
                max_tokens=max_tokens,
                response_format=response_format,
                stream=False,
                reasoning_effort=reasoning_effort,
            )
        except asyncio.CancelledError:
            self._report_cancelled_call(report_usage, messages, tools)
            raise

        usage: dict[str, int] = {}
        response_usage = getattr(response, "usage", None)
        if response_usage is not None:
            usage = {
                "prompt_tokens": response_usage.prompt_tokens,
                "completion_tokens": response_usage.completion_tokens,
                "total_tokens": response_usage.total_tokens,
            }
            _merge_cache_usage(usage, response_usage)

        choices = getattr(response, "choices", None)
        if not choices:
            # Nothing to return, but a count the provider sent is still billed.
            if usage.get("total_tokens"):
                report_usage(self._model, usage)
                if self._rate_limiter is not None:
                    await self._rate_limiter.report_usage(usage["total_tokens"])
            raise RuntimeError(f"Model {self._model} returned empty or missing choices")

        choice = choices[0]
        assistant_msg = self._parse_choice_message(choice)

        # Same truncation guard as the streaming and Responses paths: a
        # ``length`` stop makes the whole batch untrustworthy, so none of it
        # runs.  See :func:`_drop_truncated_tool_calls`.
        finish_reason = getattr(choice, "finish_reason", None)
        truncated_tool_call = self._drop_truncated_tool_calls(
            assistant_msg, finish_reason
        )

        result = LLMResult(
            message=assistant_msg,
            usage=usage,
            finish_reason=finish_reason,
            truncated_tool_call=truncated_tool_call,
        )
        # Metered before the rate limiter's await, which a cancel can land
        # on: the response has arrived and is billed.
        self._meter_result(messages, result, tools)

        # Report actual token usage back to the rate limiter.
        if self._rate_limiter is not None and usage.get("total_tokens"):
            await self._rate_limiter.report_usage(usage["total_tokens"])
        return result

    def _meter_result(
        self,
        messages: list[ChatMessage],
        result: LLMResult,
        tools: list[dict[str, Any]] | None,
    ) -> None:
        """Report a finished non-streaming call to the usage meter of the scope.

        The provider's own count when it sent one; an estimate from the
        text otherwise, marked as such. Never raises (outside strict
        metering, which tests switch on).
        """
        if result.usage and result.usage.get("total_tokens"):
            report_usage(self._model, result.usage)
            return
        message = result.message
        parts = [
            message.content if isinstance(message.content, str) else "",
            message.reasoning_content or "",
        ]
        parts.extend(json.dumps(call.arguments, default=str) for call in message.tool_calls or ())
        report_usage(
            self._model, estimated_usage(messages, "".join(parts), tools), estimated=True
        )

    def _report_cancelled_call(
        self,
        report: Callable[..., None],
        messages: list[ChatMessage],
        tools: list[dict[str, Any]] | None,
    ) -> None:
        """Report a call cancelled after it was sent and before anything came back.

        The provider has the request and bills at least what it was sent,
        so its prompt is reported, estimated. A call that fails instead
        (refused, unreachable) reports nothing: the provider billed nothing.
        """
        report(self._model, estimated_usage(messages, "", tools), estimated=True)

    def _metered_stream(
        self,
        chunks: AsyncIterator[StreamChunk],
        messages: list[ChatMessage],
        tools: list[dict[str, Any]] | None,
        progress: StreamProgress,
        report: UsageReporter,
    ) -> AsyncIterator[StreamChunk]:
        """*chunks*, with the call's usage reported to the meter when the stream ends.

        However it ends: read to the end, abandoned by its reader, cancelled
        or broken by an error. The provider's count is reported when one
        arrived; a stream that ended without one (cut short, or a provider
        that sends none) is estimated from what was sent and what had come
        back, and marked as an estimate. What came back includes tool-call
        arguments the inner iterator still holds (*progress*): a tool-call
        round yields nothing until the model has written them all. A stream
        cancelled or abandoned before its first chunk reports its prompt,
        estimated; one that broke on an error before its first chunk
        reports nothing.

        *report* is bound by the caller in its own context, before the call
        is sent: the stream may be closed from another one.
        """
        model = self._model

        async def _iterate() -> AsyncIterator[StreamChunk]:
            usage: dict[str, int] | None = None
            received: list[str] = []
            cancelled = False
            # What this stream has added to the meter's in-flight estimate:
            # the scope can see the answer grow before the call reports.
            counter = TextTokenCounter()
            in_flight = 0
            try:
                async for chunk in chunks:
                    progress.chunk()
                    if chunk.usage:
                        usage = chunk.usage
                    pieces = [chunk.delta_content, chunk.delta_reasoning]
                    pieces.extend(
                        json.dumps(call.arguments, default=str) for call in chunk.tool_calls or ()
                    )
                    for piece in pieces:
                        if not piece:
                            continue
                        received.append(piece)
                        counter.add(piece)
                    so_far = counter.tokens()
                    if so_far != in_flight:
                        report.progress(so_far - in_flight)
                        in_flight = so_far
                    yield chunk
            except (asyncio.CancelledError, GeneratorExit):
                cancelled = True
                raise
            finally:
                # The estimate goes; the call's own count takes its place.
                report.progress(-in_flight)
                if usage and usage.get("total_tokens"):
                    report(model, usage)
                elif progress.started:
                    output = "".join(received) + progress.held_text()
                    report(model, estimated_usage(messages, output, tools), estimated=True)
                elif cancelled:
                    self._report_cancelled_call(report, messages, tools)

        return _iterate()

    async def stream_chat(
        self,
        messages: list[ChatMessage],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> AsyncIterator[StreamChunk]:
        """Send a streaming chat completion request.

        The entire stream is retried from scratch on transient failures.
        Rate limiting is applied before each attempt.

        Yields ``StreamChunk`` instances as they arrive.  Tool-call deltas are
        accumulated and emitted as complete ``ToolCallRequest`` objects once the
        stream signals ``finish_reason`` of ``"tool_calls"`` or ``"stop"``.
        """
        # Same rationale as in ``chat()`` — normalize before retry so each
        # attempt sees a protocol-legal message sequence.
        messages = normalize_alternating_messages(messages)
        async for chunk in retry_async_iterator(
            self._stream_chat_impl,
            self._retry_config,
            messages,
            tools=tools,
            tool_choice=tool_choice,
            temperature=temperature,
            max_tokens=max_tokens,
        ):
            yield chunk

    async def _stream_chat_impl(
        self,
        messages: list[ChatMessage],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> AsyncIterator[StreamChunk]:
        """Inner implementation of ``stream_chat()`` -- one attempt, no retry."""
        if self._rate_limiter is not None:
            await self._rate_limiter.acquire()

        # Bound now, in the caller's context: the stream may be closed from
        # another one.
        report = UsageReporter()
        progress = StreamProgress()

        if self._should_use_native_responses():
            try:
                native = await self._native_responses_stream(
                    messages,
                    tools=tools,
                    tool_choice=tool_choice,
                    max_tokens=max_tokens,
                    progress=progress,
                )
            except asyncio.CancelledError:
                self._report_cancelled_call(report, messages, tools)
                raise
            if native is not None:
                return self._metered_stream(native, messages, tools, progress, report)

        try:
            stream = await self._dispatch_acompletion(
                messages=messages,
                tools=tools,
                tool_choice=tool_choice,
                temperature=temperature,
                max_tokens=max_tokens,
                stream=True,
            )
        except asyncio.CancelledError:
            self._report_cancelled_call(report, messages, tools)
            raise

        async def _iterate() -> AsyncIterator[StreamChunk]:
            # Accumulate partial tool calls keyed by their index in the array.
            pending_tool_calls: dict[int, _PartialToolCall] = {}
            # Remap table: raw provider index → reallocated slot when a
            # collision is detected (e.g. provider reuses index=0).
            index_remap: dict[int, int] = {}
            stream_usage: dict[str, int] | None = None
            usage_yielded = False
            think_parser = _ThinkTagStreamParser()

            async for chunk in stream:
                progress.chunk()
                # Extract usage from any chunk that carries it (typically the
                # final chunk, which may have empty choices).
                if hasattr(chunk, "usage") and chunk.usage is not None:
                    stream_usage = {
                        "prompt_tokens": chunk.usage.prompt_tokens,
                        "completion_tokens": chunk.usage.completion_tokens,
                        "total_tokens": chunk.usage.total_tokens,
                    }
                    _merge_cache_usage(stream_usage, chunk.usage)

                if not chunk.choices:
                    continue

                delta = chunk.choices[0].delta
                finish_reason = chunk.choices[0].finish_reason

                # --- content / reasoning fragments ---
                delta_content = getattr(delta, "content", None)
                delta_reasoning = getattr(delta, "reasoning_content", None)
                # Extract any thinking-block signature that arrived on
                # this delta (Anthropic streams it once per block).
                delta_signature = OpenAICompatibleLLM._extract_thinking_signature(
                    delta,
                )

                # Re-route <think>...</think> from content to reasoning.
                if delta_content:
                    parsed_content, parsed_reasoning = think_parser.feed(
                        delta_content,
                    )
                    delta_content = parsed_content or None
                    if parsed_reasoning:
                        delta_reasoning = ((delta_reasoning or "") + parsed_reasoning) or None

                # --- tool-call fragments ---
                if delta.tool_calls:
                    for tc_delta in delta.tool_calls:
                        raw_idx = tc_delta.index
                        # Some OpenAI-compatible endpoints (e.g. Gemini)
                        # omit the index.  Treat that like a provider that
                        # reuses index 0, so the boundary detection below
                        # splits their calls instead of failing on a None key.
                        index_missing = raw_idx is None
                        if raw_idx is None:
                            raw_idx = 0
                        # Redirect through any active remap (handles
                        # providers that reuse index=0 for every call).
                        idx = index_remap.get(raw_idx, raw_idx)

                        tc_id = getattr(tc_delta, "id", None) or ""
                        tc_name = ""
                        if tc_delta.function:
                            tc_name = tc_delta.function.name or ""

                        # Boundary detection: if the slot already exists
                        # and the incoming delta carries a *different* id
                        # or name, a new tool call has started on the
                        # same raw index.
                        if idx in pending_tool_calls:
                            existing = pending_tool_calls[idx]
                            is_boundary = False
                            if tc_id and existing.id and tc_id != existing.id:
                                is_boundary = True
                            if tc_name and existing.name and tc_name != existing.name:
                                is_boundary = True
                            # Without an index, a delta that names a function
                            # starts a new call (continuations carry no name),
                            # even when it repeats the previous tool's name.
                            if index_missing and tc_name and existing.name:
                                is_boundary = True
                            if is_boundary:
                                new_idx = max(pending_tool_calls.keys()) + 1
                                pending_tool_calls[new_idx] = _PartialToolCall()
                                index_remap[raw_idx] = new_idx
                                idx = new_idx

                        if idx not in pending_tool_calls:
                            pending_tool_calls[idx] = _PartialToolCall()
                        partial = pending_tool_calls[idx]
                        if tc_id:
                            partial.id = tc_id
                        if tc_delta.function:
                            if tc_name:
                                partial.name = tc_name
                            if tc_delta.function.arguments:
                                partial.arguments += tc_delta.function.arguments
                                progress.tool_arguments(idx, tc_delta.function.arguments)

                # Emit a chunk for every delta that carries content,
                # reasoning, or a thinking-block signature.
                if delta_content or delta_reasoning or delta_signature:
                    yield StreamChunk(
                        delta_content=delta_content,
                        delta_reasoning=delta_reasoning,
                        finish_reason=finish_reason,
                        signature=delta_signature,
                    )

                # When the stream finishes, flush any accumulated tool calls.
                # Every terminal reason must be forwarded, including "length"
                # and provider-specific ones — swallowing it here strands the
                # caller with a truncated turn it cannot detect.
                if finish_reason and pending_tool_calls:
                    if finish_reason == "length":
                        # The output limit cut the message, so the batch is
                        # untrustworthy as a whole — see
                        # ``_drop_truncated_tool_calls`` for why parsing the
                        # arguments cannot separate safe calls from unsafe
                        # ones.  Report the truncation and let the caller ask
                        # the model to retry smaller.
                        logger.warning(
                            "Response truncated by the output limit (%s), "
                            "dropping %d tool call(s) from the batch",
                            self._model,
                            len(pending_tool_calls),
                        )
                        yield StreamChunk(
                            finish_reason=finish_reason,
                            usage=stream_usage,
                            truncated_tool_call=True,
                        )
                    else:
                        completed = self._flush_tool_calls(pending_tool_calls)
                        # Counted from the chunk from here on. A batch cut
                        # by the length limit is dropped, not yielded, and
                        # stays held: the model wrote it.
                        progress.released()
                        yield StreamChunk(
                            finish_reason=finish_reason,
                            tool_calls=completed,
                            usage=stream_usage,
                        )
                    usage_yielded = stream_usage is not None
                    pending_tool_calls.clear()
                    index_remap.clear()
                elif finish_reason:
                    # Final chunk with no tool calls (normal stop).
                    yield StreamChunk(finish_reason=finish_reason, usage=stream_usage)
                    usage_yielded = stream_usage is not None

            # Flush any remaining buffered <think> content.
            flush_content, flush_reasoning = think_parser.flush()
            if flush_content or flush_reasoning:
                yield StreamChunk(
                    delta_content=flush_content or None,
                    delta_reasoning=flush_reasoning or None,
                )

            # Emit trailing usage if it arrived on a separate empty-choices
            # chunk after finish_reason was already processed.
            if stream_usage and not usage_yielded:
                yield StreamChunk(usage=stream_usage)

        return self._metered_stream(_iterate(), messages, tools, progress, report)

    @property
    def abilities(self) -> dict[str, bool]:
        """Capability flags for the LLM.

        ``tool_call`` is always True — ReAct uses ``tool_choice="auto"``
        which works fine even with Anthropic thinking enabled.
        ``structured_llm_call`` uses forced ``tool_choice`` which Anthropic
        rejects when thinking is active, but its own try/except fallback
        handles the 400 gracefully (native_fc → json_mode → plain_text).

        ``thinking`` is True only for models that emit signed
        extended-thinking blocks — currently the Claude 4.x family.  Other
        reasoning-capable models (DeepSeek R1, GPT-5.x) surface CoT via
        ``reasoning_content`` without the Anthropic signature contract,
        so they don't need the thinking-block replay logic.
        """
        return {
            "tool_call": True,
            "tool_choice": self._tool_choice_enabled,
            "json_mode": self._json_mode_enabled,
            "vision": True,
            "streaming": True,
            "thinking": self._supports_thinking_blocks(),
        }

    def _supports_thinking_blocks(self) -> bool:
        """Return True when the model emits any reasoning / CoT content.

        The ``thinking`` capability drives two orthogonal behaviours:

        1. Streaming thinking tokens to the UI in real time (the caller
           wires up ``on_thinking_delta`` only when this flag is set).
        2. Capturing the signed ``signature`` so replay on subsequent
           turns stays valid (Anthropic-specific).

        (2) only applies to Claude 4.x, but (1) applies to any model
        that emits ``reasoning_content`` / ``<think>`` deltas — DeepSeek
        R1, Anthropic extended-thinking, OpenAI o-series, GPT-5.x with
        reasoning_effort, Gemini thinking, etc.  So we return True for
        the broad family: any Anthropic model, any model with a
        configured reasoning effort, or any known reasoning-first model
        by name.  Non-reasoning models return False and skip the
        streaming subscription entirely.
        """
        model = (self._model or "").lower()
        litellm_model = (self._litellm_model or "").lower()
        # Anthropic always supports extended thinking blocks when enabled.
        if litellm_model.startswith("anthropic/"):
            return True
        # Configured reasoning effort implies the user wants CoT surfaced.
        if self._reasoning_effort or self._reasoning_budget_tokens:
            return True
        # Known reasoning-first model name patterns.
        reasoning_tags = (
            "claude-opus-4",
            "claude-sonnet-4",
            "claude-haiku-4",
            "deepseek-r1",
            "deepseek-reasoner",
            "qwq",
            "o1",
            "o3",
            "o4",
            "gpt-5",
            "gpt-6",
            "gemini-2.0-flash-thinking",
            "gemini-2.5-flash-thinking",
        )
        return any(tag in model for tag in reasoning_tags)

    def _anthropic_model_text(self) -> str | None:
        """Lower-cased model identifier, only for Anthropic-routed models.

        Returns ``None`` when the model is *not* routed natively through
        LiteLLM's Anthropic transformer (``anthropic/`` prefix).  The
        adaptive-thinking / sampling-param rules below are properties of the
        Anthropic ``/v1/messages`` API; a Claude model reached through a
        generic ``openai/`` proxy is the relay's translation problem, not
        ours, so we leave those requests untouched.
        """
        if not (self._litellm_model or "").startswith("anthropic/"):
            return None
        return f"{self._model} {self._litellm_model}".lower()

    def _uses_adaptive_thinking(self) -> bool:
        """True for Anthropic models on the adaptive-thinking protocol.

        These take ``thinking={"type": "adaptive"}`` + ``output_config.effort``;
        the legacy ``budget_tokens`` form 400s on 4.7/4.8/Fable.
        """
        text = self._anthropic_model_text()
        return bool(
            text and any(f in text for f in _ANTHROPIC_ADAPTIVE_THINKING_FRAGMENTS)
        )

    def _rejects_sampling_params(self) -> bool:
        """True for Anthropic models that 400 on temperature/top_p/top_k."""
        text = self._anthropic_model_text()
        return bool(
            text and any(f in text for f in _ANTHROPIC_NO_SAMPLING_FRAGMENTS)
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Native /v1/responses path (GPT-5.x)
    # ------------------------------------------------------------------

    def _resolve_reasoning_effort(
        self, reasoning_effort: str | object | None
    ) -> str | object | None:
        """Per-call override > instance default, adjusted for the model.

        On models that reject ``"none"`` a request to switch reasoning off
        (an explicit ``"none"``, or a per-call ``None``) becomes the lowest
        effort they accept.  An unset instance default is left alone so the
        model's own default applies.
        """
        effective = (
            self._reasoning_effort
            if reasoning_effort is _REASONING_INHERIT
            else reasoning_effort
        )
        if _rejects_reasoning_none(self._model) and (
            effective == "none" or reasoning_effort is None
        ):
            return _LOWEST_REASONING_EFFORT
        return effective

    def _should_use_native_responses(
        self,
        *,
        reasoning_effort: str | object | None = _REASONING_INHERIT,
    ) -> bool:
        """Decide whether this call talks /v1/responses directly.

        Four conditions, all narrow on purpose.  The native path exists to
        keep GPT-5.x reasoning alive across tool-call rounds, so anything
        that would not benefit stays on the protocol it already works on:

        1. An ``openai/``-routed GPT-5.x model.  Other families gain
           nothing and can be actively harmed by relay Responses shims
           (see :meth:`_dispatch_acompletion`).
        2. The endpoint has not already told us it has no /v1/responses
           route.
        3. ``FIM_GPT5_RESPONSES_MODE`` is ``native``.
        4. The caller did not explicitly suppress reasoning.  A call that
           passes ``reasoning_effort=None`` wants no thinking at all
           (``structured_llm_call`` and the finish-signal probes), so
           there is no reasoning state to preserve and the well-trodden
           completions path is the safer choice.  Models that cannot
           switch reasoning off (see :func:`_rejects_reasoning_none`) are
           exempt: their completions path rejects tools outright, so they
           stay here and run at the lowest effort instead.
        """
        if not self._litellm_model.startswith("openai/"):
            return False
        if self.uses_pinned_client:
            # The Responses route does not take an injected client.
            return False
        if not _is_openai_gpt5_family(self._model):
            return False
        if _gpt5_responses_mode() != _GPT5_MODE_NATIVE:
            return False
        if (
            reasoning_effort is not _REASONING_INHERIT
            and reasoning_effort is None
            and not _rejects_reasoning_none(self._model)
        ):
            return False
        key = (self._api_base, self._litellm_model)
        return _RESPONSES_NATIVE_SUPPORT.get(key) is not False

    def _build_responses_kwargs(
        self,
        messages: list[ChatMessage],
        *,
        tools: list[dict[str, Any]] | None,
        tool_choice: str | dict[str, Any] | None,
        max_tokens: int | None,
        response_format: dict[str, Any] | None = None,
        stream: bool = False,
        reasoning_effort: str | object | None = _REASONING_INHERIT,
    ) -> dict[str, Any]:
        """Build the keyword arguments for ``litellm.aresponses()``.

        Two settings are what make replay work at all.  ``store=False``
        keeps the conversation stateless on OpenAI's side, and
        ``include=["reasoning.encrypted_content"]`` asks for the encrypted
        payload to be handed back to us so we can replay it ourselves on
        the next request.  Without the include, reasoning items arrive
        empty and every tool round starts thinking from scratch.

        ``temperature`` is deliberately absent: GPT-5 reasoning models
        reject it outright.
        """
        effective_reasoning = self._resolve_reasoning_effort(reasoning_effort)
        kwargs: dict[str, Any] = {
            # The bare model name plus an explicit provider — the
            # ``openai/`` prefix belongs to LiteLLM's completions router
            # and is not understood here.
            "model": self._model,
            "custom_llm_provider": "openai",
            "input": build_responses_input(messages),
            "store": False,
            "include": ["reasoning.encrypted_content"],
            "stream": stream,
            "api_key": self._api_key,
        }
        if self._api_base is not None:
            kwargs["api_base"] = self._api_base
        token_limit = max_tokens if max_tokens is not None else self._default_max_tokens
        if token_limit:
            kwargs["max_output_tokens"] = token_limit
        converted_tools = convert_tools(tools)
        if converted_tools:
            kwargs["tools"] = converted_tools
            converted_choice = convert_tool_choice(tool_choice)
            if converted_choice is not None:
                kwargs["tool_choice"] = converted_choice
        text_param = convert_response_format(response_format)
        if text_param is not None:
            kwargs["text"] = text_param
        reasoning: dict[str, Any] = {"summary": "auto"}
        if isinstance(effective_reasoning, str):
            reasoning["effort"] = effective_reasoning
        kwargs["reasoning"] = reasoning
        return kwargs

    def _remember_native_failure(self, exc: Exception) -> None:
        """Record a native-path failure and decide whether to blacklist.

        A ``NotFoundError`` is structural: the endpoint has no
        /v1/responses route and never will within this process, so cache
        the verdict and stop paying the probe.

        A ``BadRequestError`` is *not* cached.  The likeliest cause is one
        malformed request, typically a stale reasoning item replayed from
        an older conversation, and caching that would blacklist the native
        path permanently over a single bad turn.  This call falls back;
        the next one tries again.
        """
        key = (self._api_base, self._litellm_model)
        if isinstance(exc, NotFoundError):
            _RESPONSES_NATIVE_SUPPORT[key] = False
            logger.info(
                "Native Responses API unavailable for %s (%s); "
                "falling back to chat completions",
                self._model,
                type(exc).__name__,
            )
        else:
            logger.warning(
                "Native Responses request rejected for %s (%s: %s); "
                "falling back to chat completions for this call only",
                self._model,
                type(exc).__name__,
                str(exc)[:300],
            )

    def _native_failure_is_final(
        self, exc: Exception, tools: list[dict[str, Any]] | None
    ) -> bool:
        """True when a rejected native request must not fall back.

        Models that cannot switch reasoning off reject tools on chat
        completions at any effort, so the fallback is certain to fail and
        would replace the original error with an unrelated one.  A missing
        route (``NotFoundError``) still falls back: no path works there, and
        the completions error names the requirement.
        """
        return (
            isinstance(exc, BadRequestError)
            and bool(tools)
            and _rejects_reasoning_none(self._model)
        )

    async def _native_responses_chat(
        self,
        messages: list[ChatMessage],
        *,
        tools: list[dict[str, Any]] | None,
        tool_choice: str | dict[str, Any] | None,
        max_tokens: int | None,
        response_format: dict[str, Any] | None,
        reasoning_effort: str | object | None,
    ) -> LLMResult | None:
        """Run one non-streaming /v1/responses call.

        Returns ``None`` when the endpoint refused in a way that means
        "use chat completions instead"; any other error propagates so the
        retry layer can treat it as the transient failure it probably is.
        """
        if self.uses_pinned_client:
            raise UntrustedEndpointError(
                "The Responses route is not available for a custom model endpoint."
            )
        kwargs = self._build_responses_kwargs(
            messages,
            tools=tools,
            tool_choice=tool_choice,
            max_tokens=max_tokens,
            response_format=response_format,
            reasoning_effort=reasoning_effort,
        )
        _get_shared_http_client()
        try:
            response = await litellm.aresponses(**kwargs)
        except (NotFoundError, BadRequestError) as exc:
            self._remember_native_failure(exc)
            if self._native_failure_is_final(exc, tools):
                raise
            return None
        _RESPONSES_NATIVE_SUPPORT[(self._api_base, self._litellm_model)] = True
        result = parse_response(response)
        if result.finish_reason == "length" and result.message.tool_calls:
            # Same guard as the completions path: arguments cut in half by
            # the output limit must never be dispatched.
            logger.warning(
                "Tool call truncated by the output limit (%s), dropping %d call(s)",
                self._model,
                len(result.message.tool_calls),
            )
            result.message.tool_calls = None
            result.truncated_tool_call = True
        return result

    async def _native_responses_stream(
        self,
        messages: list[ChatMessage],
        *,
        tools: list[dict[str, Any]] | None,
        tool_choice: str | dict[str, Any] | None,
        max_tokens: int | None,
        progress: StreamProgress | None = None,
    ) -> AsyncIterator[StreamChunk] | None:
        """Open one streaming /v1/responses call.

        Only failures raised while opening the stream can be recovered
        from here.  Once events start flowing the caller is committed, the
        same as on the completions path.
        """
        if self.uses_pinned_client:
            raise UntrustedEndpointError(
                "The Responses route is not available for a custom model endpoint."
            )
        kwargs = self._build_responses_kwargs(
            messages,
            tools=tools,
            tool_choice=tool_choice,
            max_tokens=max_tokens,
            stream=True,
        )
        _get_shared_http_client()
        try:
            stream = await litellm.aresponses(**kwargs)
        except (NotFoundError, BadRequestError) as exc:
            self._remember_native_failure(exc)
            if self._native_failure_is_final(exc, tools):
                raise
            return None
        _RESPONSES_NATIVE_SUPPORT[(self._api_base, self._litellm_model)] = True
        # LiteLLM 1.106 types ``aresponses`` as a response-or-iterator union
        # with no ``stream=True`` overload. The streaming subclasses are
        # async iterators; a bare response body is not.
        if not isinstance(stream, AsyncIterator):
            raise TypeError(
                "litellm.aresponses(stream=True) returned a non-streaming response"
            )
        return stream_to_chunks(stream, progress)

    async def _call_pinned(self, **build_args: Any) -> Any:
        """One chat-completions call to a user-supplied endpoint.

        Made with the OpenAI SDK on the address-checking client; the model
        name travels as a field of the request body and selects nothing.
        """
        kwargs = self._build_request_kwargs(via_responses=False, **build_args)
        params = {k: v for k, v in kwargs.items() if k in _PINNED_PARAMS}
        params["model"] = self._model
        # The failure is described here and raised outside the handler, so
        # the SDK's exception (which quotes the response body) is neither
        # the cause nor the context of what propagates.
        failure: UntrustedEndpointCallError | None = None
        result: Any = None
        try:
            result = await self._pinned_client().chat.completions.create(**params)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failure = _endpoint_call_error(exc)
        if failure is not None:
            raise failure
        if not params.get("stream"):
            return result

        async def _chunks() -> AsyncIterator[Any]:
            iterator = result.__aiter__()
            while True:
                broken: UntrustedEndpointCallError | None = None
                try:
                    chunk = await iterator.__anext__()
                except StopAsyncIteration:
                    return
                except (asyncio.CancelledError, GeneratorExit):
                    raise
                except Exception as exc:
                    broken = _endpoint_call_error(exc)
                if broken is not None:
                    raise broken
                yield chunk

        return _chunks()

    async def _dispatch_acompletion(self, **build_args: Any) -> Any:
        """Call ``litellm.acompletion``, optionally via the Responses bridge.

        The bridge is LiteLLM's chat-completions → /v1/responses
        translation.  It is now a rollback path only, reached when
        ``FIM_GPT5_RESPONSES_MODE=bridge``: the default ``native`` mode
        talks the Responses protocol directly (see
        :meth:`_native_responses_chat`), which the bridge cannot do because
        its translation drops the reasoning items that let GPT-5.x carry
        its chain of thought across tool rounds.

        The bridge stays **benefit-gated** to GPT-5.x for the same reason
        the native path is.  Other models on openai/-compatible routes
        (e.g. Claude behind a proxy) gain nothing, and relays advertise
        /v1/responses for them through buffering shims that accept the
        request but hold the whole answer before replaying it (observed on
        Uniapi + Claude: ~4 min to first token, and in a second
        reproduction a call that returned cleanly but produced no tool
        calls at all).  Nothing errors, so an error-triggered fallback
        never fires and the user just sees a hang.

        Endpoints without /v1/responses reject the first probe with a
        404/400; we silently fall back to chat completions and remember the
        verdict in ``_RESPONSES_BRIDGE_SUPPORT``, so the probe costs one
        round-trip per endpoint+model per process.

        Native provider routes (anthropic/ etc.) never enter the bridge —
        their protocol (adaptive thinking, ...) is handled in
        ``_build_request_kwargs``.
        """
        if self.uses_pinned_client:
            return await self._call_pinned(**build_args)
        key = (self._api_base, self._litellm_model)
        if (
            self._litellm_model.startswith("openai/")
            and _is_openai_gpt5_family(self._model)
            and _gpt5_responses_mode() == _GPT5_MODE_BRIDGE
            and _RESPONSES_BRIDGE_SUPPORT.get(key) is not False
        ):
            kwargs = self._build_request_kwargs(via_responses=True, **build_args)
            # Re-validate the shared pool before every attempt: if an
            # idle-TTL eviction closed it, recreate it (and flush LiteLLM's
            # stale clients) so this call uses a live session.
            _get_shared_http_client()
            try:
                result = await litellm.acompletion(**kwargs)
            except _BRIDGE_FALLBACK_ERRORS as exc:
                _RESPONSES_BRIDGE_SUPPORT[key] = False
                logger.info(
                    "Responses API unavailable for %s (%s); "
                    "falling back to chat completions",
                    self._model,
                    type(exc).__name__,
                )
            else:
                _RESPONSES_BRIDGE_SUPPORT[key] = True
                return result
        kwargs = self._build_request_kwargs(via_responses=False, **build_args)
        _get_shared_http_client()
        return await litellm.acompletion(**kwargs)

    def _build_request_kwargs(
        self,
        messages: list[ChatMessage],
        *,
        tools: list[dict[str, Any]] | None,
        tool_choice: str | dict[str, Any] | None = None,
        temperature: float | None,
        max_tokens: int | None,
        response_format: dict[str, Any] | None = None,
        stream: bool = False,
        reasoning_effort: str | object | None = _REASONING_INHERIT,
        via_responses: bool = False,
    ) -> dict[str, Any]:
        """Build the keyword arguments dict for ``litellm.acompletion()``.

        Args:
            reasoning_effort: Per-call override.  ``_REASONING_INHERIT``
                (default) falls back to the instance-level setting;
                ``None`` suppresses reasoning; a string overrides the level.
            via_responses: Route through LiteLLM's chat-completions →
                /v1/responses bridge (``responses/`` model prefix).  On the
                Responses API tools and reasoning may be enabled together,
                so the GPT-5.x reasoning_effort="none" patch is skipped.
        """
        effective_temperature = (
            temperature if temperature is not None else self._default_temperature
        )
        token_limit = max_tokens if max_tokens is not None else self._default_max_tokens

        # Provider-aware reasoning replay policy — ensures
        # ``reasoning_content`` + ``signature`` are dropped from history
        # messages for every provider except Anthropic.  Without this
        # gate, DeepSeek R1 / Qwen QwQ / Gemini thinking / o-series
        # receive replayed reasoning they never asked for, which
        # invalidates their prefix cache and may be rejected outright.
        # This is the single centralised enforcement point — do not
        # replicate the policy decision elsewhere.
        policy = reasoning_replay_policy(self.model_id)
        litellm_model = self._litellm_model
        if via_responses:
            # ``openai/responses/<model>`` triggers LiteLLM's bridge: the
            # request goes to /v1/responses while the response (including
            # streaming chunks and tool calls) keeps the chat-completions
            # shape, so everything downstream stays unchanged.
            litellm_model = "openai/responses/" + litellm_model.removeprefix("openai/")
        kwargs: dict[str, Any] = {
            "model": litellm_model,
            "messages": [m.to_openai_dict(replay_policy=policy) for m in messages],
            "temperature": effective_temperature,
            "max_tokens": token_limit,
            "stream": stream,
            "api_key": self._api_key,
        }
        if self._default_top_p is not None:
            kwargs["top_p"] = self._default_top_p
        if stream:
            kwargs["stream_options"] = {"include_usage": True}
        if self._api_base is not None:
            kwargs["api_base"] = self._api_base
        if tools:
            kwargs["tools"] = tools
            if tool_choice is not None:
                kwargs["tool_choice"] = tool_choice
        if response_format is not None:
            kwargs["response_format"] = response_format

        # Strict Anthropic models (Opus 4.7/4.8, Fable 5, Mythos 5) reject
        # temperature/top_p/top_k outright (400), and Kimi's fixed-temperature
        # families reject any explicit value — drop the temperature we always
        # set above, whether or not thinking is enabled.
        if self._rejects_sampling_params() or _is_kimi_fixed_temperature_model(
            self._model
        ):
            kwargs.pop("temperature", None)
            kwargs.pop("top_p", None)

        # GPT-5 and later on an OpenAI route: rename the token cap and drop a
        # non-default temperature ourselves.  LiteLLM does this only for ids
        # it recognises as gpt-5, so gpt-6 ids would otherwise 400 on
        # ``max_tokens`` / ``temperature``.
        if self._litellm_model.startswith("openai/") and _is_openai_gpt5_family(
            self._model
        ):
            kwargs["max_completion_tokens"] = kwargs.pop("max_tokens")
            if kwargs.get("temperature") != 1:
                kwargs.pop("temperature", None)
            # Reasoning models fix their sampling; ``top_p`` is rejected.
            kwargs.pop("top_p", None)

        # Resolve effective reasoning effort: per-call override > instance default.
        effective_reasoning = self._resolve_reasoning_effort(reasoning_effort)
        if tools and not via_responses and _is_openai_gpt5_family(self._model):
            # GPT-5.x /v1/chat/completions rejects function tools combined
            # with reasoning, and OpenAI requires an explicit
            # reasoning_effort="none" — merely omitting the field is not
            # equivalent (the upstream default is not "none", and LiteLLM
            # may inject one).  Tools win over reasoning on this path; the
            # Responses bridge above is what allows both at once.
            kwargs["reasoning_effort"] = "none"
            if _rejects_reasoning_none(self._model):
                # No value works here: "none" is rejected, and any other
                # effort is rejected together with tools.  The request is
                # sent unchanged so the provider error reaches the caller.
                logger.warning(
                    "%s accepts function tools only on /v1/responses; set "
                    "FIM_GPT5_RESPONSES_MODE to native or bridge and use an "
                    "endpoint that serves /v1/responses",
                    self._model,
                )
            elif effective_reasoning:
                logger.debug(
                    "Forcing reasoning_effort='none' for %s "
                    "(tools + reasoning unsupported in chat completions)",
                    self._model,
                )
        elif effective_reasoning:
            if self._uses_adaptive_thinking():
                # Opus 4.6+/Sonnet 4.6/Fable/Mythos use the adaptive-thinking
                # protocol.  The legacy thinking={type:"enabled", budget_tokens}
                # form is deprecated on 4.6 and returns a 400 on 4.7/4.8/Fable,
                # so emit adaptive directly instead of relying on LiteLLM's
                # reasoning_effort mapping (which only special-cases 4.6).
                kwargs["thinking"] = {"type": "adaptive"}
                if isinstance(effective_reasoning, str):
                    # output_config.effort: low | medium | high (LiteLLM passes
                    # it through to the Anthropic /v1/messages body verbatim).
                    kwargs["output_config"] = {"effort": effective_reasoning}
                # Adaptive-thinking models reject (4.7/4.8/Fable) or don't need
                # (4.6 defaults to 1.0) an explicit temperature — drop it,
                # and top_p with it (thinking takes only a top_p near 1).
                kwargs.pop("temperature", None)
                kwargs.pop("top_p", None)
            elif self._reasoning_budget_tokens and self._litellm_model.startswith("anthropic/"):
                # Legacy Anthropic models (Opus 4.5 / Sonnet 4.5 / Haiku 4.5):
                # explicit budget override — pass thinking directly, skip
                # reasoning_effort to avoid LiteLLM's auto-mapping conflict.
                kwargs["thinking"] = {
                    "type": "enabled",
                    "budget_tokens": self._reasoning_budget_tokens,
                }
                # Bedrock rejects temperature != 1.0 when thinking is enabled
                kwargs["temperature"] = 1.0
                kwargs.pop("top_p", None)
            else:
                # Let LiteLLM handle the translation for each provider:
                #   - Anthropic (legacy): reasoning_effort → thinking (auto budget)
                #   - OpenAI o-series: reasoning_effort passed through
                #   - Others: drop_params=True handles unsupported cases
                kwargs["reasoning_effort"] = effective_reasoning
                # LiteLLM maps reasoning_effort → thinking for Anthropic/Bedrock;
                # Bedrock rejects temperature != 1.0 when thinking is enabled
                if self._litellm_model.startswith("anthropic/"):
                    kwargs["temperature"] = 1.0
                    kwargs.pop("top_p", None)
        # Claude 4.5 and later take temperature or top_p, not both; the
        # temperature is kept. Decided by the model name as well as the
        # route, since a relay or a user's endpoint passes both through.
        if (
            "temperature" in kwargs
            and "top_p" in kwargs
            and (
                self._litellm_model.startswith("anthropic/")
                or "claude" in self._model.lower()
            )
        ):
            kwargs.pop("top_p", None)
        # drop_params=True strips reasoning_effort for ids LiteLLM does not
        # know (gpt-6 and later), including the forced "none" on the tools
        # path; whitelist it only when a value is actually being sent.
        if (
            self._litellm_model.startswith("openai/")
            and _is_openai_gpt5_family(self._model)
            and kwargs.get("reasoning_effort") is not None
        ):
            kwargs["allowed_openai_params"] = ["reasoning_effort"]
        return kwargs

    @staticmethod
    def _parse_tool_calls(
        raw_tool_calls: list[Any],
    ) -> list[ToolCallRequest]:
        """Parse tool calls from a response choice."""
        result: list[ToolCallRequest] = []
        for tc in raw_tool_calls:
            try:
                arguments = json.loads(tc.function.arguments)
            except (json.JSONDecodeError, TypeError):
                logger.warning(
                    "Failed to parse tool-call arguments for %s, using raw string",
                    tc.function.name,
                )
                arguments = {"_raw": tc.function.arguments}
            result.append(
                ToolCallRequest(
                    id=tc.id,
                    name=tc.function.name,
                    arguments=arguments,
                )
            )
        return result

    @staticmethod
    def _parse_choice_message(choice: Any) -> ChatMessage:
        """Convert a response choice object into a ``ChatMessage``."""
        msg = choice.message
        tool_calls: list[ToolCallRequest] | None = None
        if msg.tool_calls:
            tool_calls = OpenAICompatibleLLM._parse_tool_calls(msg.tool_calls)
        # Extract extended thinking / reasoning content.
        # Different providers use different field names:
        #   - DeepSeek R1: reasoning_content
        #   - Anthropic (via LiteLLM): reasoning_content
        #   - Some proxies: reasoning
        reasoning_content = getattr(msg, "reasoning_content", None) or getattr(
            msg, "reasoning", None
        )
        # Guard against the field being a non-string (e.g. dict from some proxies).
        if reasoning_content and not isinstance(reasoning_content, str):
            reasoning_content = None
        signature = OpenAICompatibleLLM._extract_thinking_signature(msg)
        # Strip <think>...</think> from content (providers like MiniMax embed
        # CoT this way instead of using an API-level reasoning field).
        content = msg.content
        if not content:
            refusal = getattr(msg, "refusal", None)
            if isinstance(refusal, str) and refusal:
                content = refusal
        if isinstance(content, str) and "<think>" in content:
            think_parts: list[str] = []

            def _collect(m: re.Match[str]) -> str:
                think_parts.append(m.group(1).strip())
                return ""

            content = _THINK_RE.sub(_collect, content).strip() or None
            if think_parts:
                extracted = "\n".join(think_parts)
                reasoning_content = (
                    reasoning_content + "\n" + extracted if reasoning_content else extracted
                )
        return ChatMessage(
            role=msg.role,
            content=content,
            tool_calls=tool_calls,
            reasoning_content=reasoning_content,
            signature=signature,
        )

    @staticmethod
    def _extract_thinking_signature(source: Any) -> str | None:
        """Best-effort extraction of the Anthropic thinking-block signature.

        LiteLLM normalises Anthropic's native ``thinking`` content block
        into a few different shapes depending on version and transport:

        * ``message.thinking_blocks = [{"type": "thinking", "thinking":
          "...", "signature": "..."}, ...]`` — typical non-streaming shape.
        * ``message.signature`` / ``message.thinking_signature`` — some
          proxies flatten the field onto the message root.
        * ``delta.thinking_blocks[*].signature`` — streaming shape.

        Returns the signature string when found, ``None`` otherwise.  The
        value is opaque and MUST be echoed unchanged on subsequent turns
        for the Anthropic API to accept the history.
        """
        # Flat attributes — check both likely names.
        for attr in ("signature", "thinking_signature"):
            val = getattr(source, attr, None)
            if isinstance(val, str) and val:
                return val
        # Dict-style access (LiteLLM sometimes wraps responses in dicts).
        if isinstance(source, dict):
            for key in ("signature", "thinking_signature"):
                val = source.get(key)
                if isinstance(val, str) and val:
                    return val
            blocks = source.get("thinking_blocks")
        else:
            blocks = getattr(source, "thinking_blocks", None)
        # thinking_blocks is typically a list[dict]; walk it and prefer the
        # last non-empty signature (most recent thinking block).
        if isinstance(blocks, list):
            for block in reversed(blocks):
                sig: Any = None
                if isinstance(block, dict):
                    sig = block.get("signature") or block.get("thinking_signature")
                else:
                    sig = getattr(block, "signature", None) or getattr(
                        block,
                        "thinking_signature",
                        None,
                    )
                if isinstance(sig, str) and sig:
                    return sig
        return None

    def _drop_truncated_tool_calls(
        self,
        message: ChatMessage,
        finish_reason: str | None,
    ) -> bool:
        """Discard every tool call when the response hit the output limit.

        ``finish_reason == "length"`` says the *message* was cut off, not
        which part of it.  Inspecting the arguments is not enough to tell a
        safe batch from an unsafe one:

        * a batch can be cut between calls, so the emitted calls all parse
          while the ones the model still intended never arrive.  Running the
          prefix leaves the model believing the whole batch executed;
        * a call cut before its first argument delta arrives looks like a
          legitimate argument-less call;
        * :meth:`_flush_tool_calls` salvages unparsable arguments into
          ``{"_raw": ...}``, so "the JSON parses" is not a truncation test.

        None of it is safe to dispatch.  Drop the batch and report the
        truncation; ``ReActAgent`` turns that into a retry prompt asking the
        model to re-issue smaller calls.

        Returns ``True`` when calls were dropped.
        """
        if finish_reason != "length" or not message.tool_calls:
            return False
        logger.warning(
            "Response truncated by the output limit (%s), "
            "dropping %d tool call(s) from the batch",
            self._model,
            len(message.tool_calls),
        )
        message.tool_calls = None
        return True

    @staticmethod
    def _flush_tool_calls(
        pending: dict[int, _PartialToolCall],
    ) -> list[ToolCallRequest]:
        """Convert accumulated partial tool calls into complete requests."""
        completed: list[ToolCallRequest] = []
        for idx in sorted(pending):
            partial = pending[idx]
            try:
                arguments = json.loads(partial.arguments)
            except (json.JSONDecodeError, TypeError):
                logger.warning(
                    "Failed to parse streamed tool-call arguments for %s, using raw string",
                    partial.name,
                )
                arguments = {"_raw": partial.arguments}
            completed.append(
                ToolCallRequest(
                    id=partial.id,
                    name=partial.name,
                    arguments=arguments,
                )
            )
        return completed


class _ThinkTagStreamParser:
    """Re-routes ``<think>...</think>`` from streamed content to reasoning.

    Some providers (MiniMax, QwQ) embed chain-of-thought inside the
    ``content`` field wrapped in ``<think>`` tags rather than using an
    API-level ``reasoning_content`` field.  This parser detects the pattern
    and transparently reroutes the thinking portion to ``delta_reasoning``
    so it renders in the Reasoning panel instead of the Answer.

    State machine:
        DETECT  -- did stream start with ``<think>``?
        THINKING -- inside the think block, emit as reasoning
        CONTENT  -- normal content passthrough
    """

    DETECT = 0
    THINKING = 1
    CONTENT = 2

    _OPEN = "<think>"
    _CLOSE = "</think>"

    def __init__(self) -> None:
        self._state = self.DETECT
        self._buf = ""

    def feed(self, text: str) -> tuple[str, str]:
        """Process a content delta.

        Returns:
            ``(content_to_emit, reasoning_to_emit)`` -- either may be empty.
        """
        self._buf += text

        # --- DETECT: decide if stream starts with <think> ---
        if self._state == self.DETECT:
            stripped = self._buf.lstrip()
            if len(stripped) < len(self._OPEN):
                # Not enough data yet -- check if it could still be a prefix
                if self._OPEN.startswith(stripped):
                    return "", ""  # keep buffering
                # Not a <think> prefix -- passthrough
                self._state = self.CONTENT
                out = self._buf
                self._buf = ""
                return out, ""

            if stripped.startswith(self._OPEN):
                self._state = self.THINKING
                # Drop everything up to and including <think>
                self._buf = stripped[len(self._OPEN) :]
                # Fall through to THINKING
            else:
                self._state = self.CONTENT
                out = self._buf
                self._buf = ""
                return out, ""

        # --- THINKING: emit as reasoning until </think> ---
        if self._state == self.THINKING:
            close_idx = self._buf.find(self._CLOSE)
            if close_idx != -1:
                reasoning = self._buf[:close_idx]
                after = self._buf[close_idx + len(self._CLOSE) :]
                self._buf = ""
                self._state = self.CONTENT
                content = after.lstrip("\n") if after.strip() else ""
                return content, reasoning
            # Keep a tail buffer in case </think> is split across chunks
            safe = len(self._buf) - (len(self._CLOSE) - 1)
            if safe > 0:
                reasoning = self._buf[:safe]
                self._buf = self._buf[safe:]
                return "", reasoning
            return "", ""

        # --- CONTENT: passthrough ---
        out = self._buf
        self._buf = ""
        return out, ""

    def flush(self) -> tuple[str, str]:
        """Flush remaining buffer at end of stream."""
        if not self._buf:
            return "", ""
        buf = self._buf
        self._buf = ""
        if self._state == self.THINKING:
            return "", buf
        return buf, ""


class _PartialToolCall:
    """Mutable accumulator for streamed tool-call fragments."""

    __slots__ = ("arguments", "id", "name")

    def __init__(self) -> None:
        self.id: str = ""
        self.name: str = ""
        self.arguments: str = ""
