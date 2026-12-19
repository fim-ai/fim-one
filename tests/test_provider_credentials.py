"""The platform's ``LLM_API_KEY`` stays with the platform's own endpoint.

A provider an administrator saved with an endpoint of its own and no API key
used to be called with ``LLM_API_KEY``: the key went to whoever ran that
endpoint (an Ollama or vLLM host, a relay).
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from fim_one.web import deps

PLATFORM_KEY = "sk-platform-key"


@pytest.fixture(autouse=True)
def _platform_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", PLATFORM_KEY)
    monkeypatch.setenv("LLM_BASE_URL", "https://api.openai.com/v1")


class TestProviderCredentials:
    def test_no_endpoint_of_its_own_uses_the_platform_endpoint_and_key(self) -> None:
        assert deps._provider_credentials(None, None) == (
            PLATFORM_KEY,
            "https://api.openai.com/v1",
        )

    def test_its_own_key_goes_to_the_platform_endpoint(self) -> None:
        assert deps._provider_credentials("sk-own", "") == ("sk-own", "https://api.openai.com/v1")

    def test_its_own_key_and_endpoint_are_kept(self) -> None:
        assert deps._provider_credentials("sk-own", "http://ollama:11434/v1") == (
            "sk-own",
            "http://ollama:11434/v1",
        )

    @pytest.mark.parametrize(
        "base_url",
        [
            "http://ollama:11434/v1",
            "https://relay.example.com/v1",
        ],
    )
    def test_a_keyless_custom_endpoint_gets_a_placeholder_key(self, base_url: str) -> None:
        assert deps._provider_credentials("", base_url) == (
            deps._KEYLESS_ENDPOINT_API_KEY,
            base_url,
        )

    @pytest.mark.parametrize(
        "base_url",
        [
            # The platform host is only a prefix of this one.
            "https://api.openai.com.example.net/v1",
            # Same host, another port or scheme: another service.
            "https://api.openai.com:8443/v1",
            "http://api.openai.com/v1",
        ],
    )
    def test_a_lookalike_of_the_platform_endpoint_gets_no_platform_key(self, base_url: str) -> None:
        api_key, url = deps._provider_credentials("", base_url)

        assert url == base_url
        assert api_key != PLATFORM_KEY

    @pytest.mark.parametrize(
        "base_url",
        ["https://api.openai.com/v1", "https://API.OpenAI.com:443/v1/", " https://api.openai.com "],
    )
    def test_the_platform_endpoint_spelled_out_keeps_the_platform_key(self, base_url: str) -> None:
        api_key, url = deps._provider_credentials(None, base_url)

        assert api_key == PLATFORM_KEY
        assert url == base_url.strip()

    def test_another_vendors_api_gets_no_key_from_us(self) -> None:
        # LiteLLM reads ANTHROPIC_API_KEY itself; the OpenAI key is not sent there.
        assert deps._provider_credentials(None, "https://api.anthropic.com/v1") == (
            "",
            "https://api.anthropic.com/v1",
        )

    def test_a_platform_relay_keeps_the_platform_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LLM_BASE_URL", "https://relay.example.com/v1")

        assert deps._provider_credentials("", "https://relay.example.com/openai/v1") == (
            PLATFORM_KEY,
            "https://relay.example.com/openai/v1",
        )
        assert deps._provider_credentials("", "https://api.openai.com/v1") == (
            "",
            "https://api.openai.com/v1",
        )


def _config(**overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = dict(
        user_id=None,
        model_name="llama3",
        api_key=None,
        base_url="http://ollama:11434/v1",
        provider=None,
        temperature=None,
        max_output_tokens=None,
        context_size=None,
        json_mode_enabled=True,
        tool_choice_enabled=True,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _db_returning(cfg: SimpleNamespace) -> AsyncMock:
    result = MagicMock()
    result.scalar_one_or_none.return_value = cfg
    db = AsyncMock()
    db.execute.return_value = result
    return db


class TestSystemProvidersBuiltWithoutThePlatformKey:
    def test_group_model(self) -> None:
        model = SimpleNamespace(
            is_active=True,
            model_name="llama3",
            temperature=None,
            max_output_tokens=None,
            context_size=None,
            json_mode_enabled=True,
            tool_choice_enabled=True,
            provider=SimpleNamespace(
                is_active=True, api_key=None, base_url="http://ollama:11434/v1", name="ollama"
            ),
        )

        llm = deps._build_llm_from_group_model(model)

        assert llm is not None
        assert llm.api_key == deps._KEYLESS_ENDPOINT_API_KEY

    async def test_default_model(self) -> None:
        llm = await deps.get_system_default_llm(_db_returning(_config()))

        assert llm is not None
        assert llm.api_key == deps._KEYLESS_ENDPOINT_API_KEY

    async def test_model_by_role(self) -> None:
        llm = await deps.get_system_llm_by_role(_db_returning(_config()), "fast")

        assert llm is not None
        assert llm.api_key == deps._KEYLESS_ENDPOINT_API_KEY

    async def test_model_by_role_without_an_endpoint_keeps_the_platform_key(self) -> None:
        llm = await deps.get_system_llm_by_role(_db_returning(_config(base_url=None)), "fast")

        assert llm is not None
        assert llm.api_key == PLATFORM_KEY
