"""Tests for temperature=0 handling in get_llm_from_config."""

from __future__ import annotations

import pytest

from fim_one.web.deps import get_llm_from_config


@pytest.mark.parametrize("raw_temp", [0, 0.0, "0", "0.0"])
def test_get_llm_from_config_preserves_zero_temperature(
    monkeypatch: pytest.MonkeyPatch,
    raw_temp: int | float | str,
) -> None:
    """Explicit zero temperature must not fall back to the default LLM_TEMPERATURE."""
    monkeypatch.setenv("LLM_TEMPERATURE", "0.7")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    llm = get_llm_from_config({"model_name": "gpt-4o", "temperature": raw_temp})

    assert llm is not None
    assert llm._default_temperature == 0.0


@pytest.mark.parametrize("raw_temp", [None, ""])
def test_get_llm_from_config_falls_back_when_temperature_unset_or_empty(
    monkeypatch: pytest.MonkeyPatch,
    raw_temp: None | str,
) -> None:
    """None or empty string temperature falls back to LLM_TEMPERATURE."""
    monkeypatch.setenv("LLM_TEMPERATURE", "0.65")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    llm = get_llm_from_config({"model_name": "gpt-4o", "temperature": raw_temp})

    assert llm is not None
    assert llm._default_temperature == 0.65


def test_get_llm_from_config_falls_back_when_temperature_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing temperature key falls back to LLM_TEMPERATURE."""
    monkeypatch.setenv("LLM_TEMPERATURE", "0.55")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    llm = get_llm_from_config({"model_name": "gpt-4o"})

    assert llm is not None
    assert llm._default_temperature == 0.55


def test_get_llm_from_config_preserves_nonzero_temperature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-zero temperature is converted to float and preserved."""
    monkeypatch.setenv("LLM_TEMPERATURE", "0.7")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    llm = get_llm_from_config({"model_name": "gpt-4o", "temperature": 0.25})

    assert llm is not None
    assert llm._default_temperature == 0.25
