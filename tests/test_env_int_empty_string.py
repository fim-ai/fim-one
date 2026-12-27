"""Tests for empty-string environment variables parsed as ints.

Setting an env var to an empty string (e.g. ``VAR=`` in ``.env`` or container
config) should fall back to the default value instead of raising
``ValueError: invalid literal for int() with base 10: ''``.
"""

from __future__ import annotations

import importlib
import inspect
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def _reload_with_empty_env(
    monkeypatch: pytest.MonkeyPatch,
    module_name: str,
    env_vars: list[str],
):
    mod = importlib.import_module(module_name)
    for var in env_vars:
        monkeypatch.setenv(var, "")
    return importlib.reload(mod)


def test_context_guard_empty_env_vars_use_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _reload_with_empty_env(
        monkeypatch,
        "fim_one.core.memory.context_guard",
        [
            "CONTEXT_GUARD_DEFAULT_BUDGET",
            "CONTEXT_GUARD_MAX_MSG_CHARS",
            "CONTEXT_GUARD_KEEP_RECENT",
        ],
    )
    assert mod.ContextGuard._DEFAULT_BUDGET == 32000
    assert mod.ContextGuard._MAX_MSG_CHARS == 50000
    assert mod.ContextGuard._KEEP_RECENT == 4


def test_planner_analyzer_empty_env_var_uses_default(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _reload_with_empty_env(
        monkeypatch,
        "fim_one.core.planner.analyzer",
        ["DAG_ANALYZER_TRUNCATION"],
    )
    assert mod._ANALYZER_TRUNCATION == 10000


def test_planner_checkpoint_empty_env_vars_use_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _reload_with_empty_env(
        monkeypatch,
        "fim_one.core.planner.checkpoint",
        ["DAG_CHECKPOINT_EVIDENCE_CHARS", "DAG_CHECKPOINT_MAX_AGE_HOURS"],
    )
    assert mod._CHECKPOINT_EVIDENCE_CHARS == 4000
    assert mod._CHECKPOINT_MAX_AGE_SECONDS == 24 * 3600


def test_planner_executor_empty_env_vars_use_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _reload_with_empty_env(
        monkeypatch,
        "fim_one.core.planner.executor",
        ["DAG_STEP_EVIDENCE_CHARS", "DAG_MAX_CONCURRENCY", "DAG_STEP_TIMEOUT"],
    )
    assert mod._STEP_EVIDENCE_CHARS == 16000
    sig = inspect.signature(mod.DAGExecutor.__init__)
    assert sig.parameters["max_concurrency"].default == 8
    assert sig.parameters["step_timeout"].default == 600


def test_planner_desc_len_empty_env_var_uses_default(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _reload_with_empty_env(
        monkeypatch,
        "fim_one.core.planner.planner",
        ["DAG_PLANNER_DESC_LENGTH"],
    )
    assert mod._PLANNER_DESC_LEN == 120


def test_planner_step_verifier_empty_env_var_uses_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _reload_with_empty_env(
        monkeypatch,
        "fim_one.core.planner.step_verifier",
        ["DAG_VERIFY_TRUNCATION"],
    )
    assert mod._VERIFY_TRUNCATION == 2000


@pytest.mark.asyncio
async def test_planner_router_empty_env_var_uses_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fim_one.core.planner import router

    monkeypatch.setenv("DAG_ROUTER_QUERY_TRUNCATION", "")
    fake_result = MagicMock(value={"mode": "react", "reasoning": "simple"})
    with patch.object(
        router, "structured_llm_call", new=AsyncMock(return_value=fake_result)
    ) as mock_call:
        decision = await router.classify_execution_mode("a" * 3000, MagicMock())
    assert decision.mode == "react"
    sent_prompt = mock_call.call_args.kwargs["messages"][0].content
    assert "a" * 2000 in sent_prompt
    assert "a" * 2001 not in sent_prompt


@pytest.mark.asyncio
async def test_db_engine_sqlite_empty_env_vars_use_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fim_one.db import engine as db_engine

    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    monkeypatch.setenv("SQLITE_POOL_SIZE", "")
    monkeypatch.setenv("SQLITE_MAX_OVERFLOW", "")

    fake_engine = MagicMock()
    fake_engine.sync_engine = MagicMock()
    orig_engine = db_engine._engine
    orig_factory = db_engine._session_factory
    try:
        with (
            patch.object(db_engine, "create_async_engine", return_value=fake_engine) as mock_create,
            patch.object(db_engine.event, "listens_for", return_value=lambda fn: fn),
        ):
            await db_engine.init_db()
        assert mock_create.call_args.kwargs["pool_size"] == 10
        assert mock_create.call_args.kwargs["max_overflow"] == 5
    finally:
        db_engine._engine = orig_engine
        db_engine._session_factory = orig_factory
