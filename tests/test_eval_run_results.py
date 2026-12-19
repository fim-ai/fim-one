"""The cases of an evaluation run write their results one at a time.

The cases of a run are graded five at a time and write to the run's one
database session, which takes one operation at a time. Two cases that
finished together wrote at once: the second was refused ("Session is
already flushing"), the refusal was swallowed with the case's other
outcomes, and its row was stored only because the run's last commit
happened to pick it up.
"""

from __future__ import annotations

import asyncio
import warnings
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.exc import SAWarning
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from fim_one.core.assembly import sandbox
from fim_one.db.base import Base
from fim_one.db.models.eval import EvalCaseResult, EvalRun
from fim_one.web.api import eval_runs

CASES = 12


@pytest.fixture()
async def factory(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    import fim_one.db.models  # noqa: F401

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'eval.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


class _Agent:
    def __init__(self, **_: Any) -> None:
        pass

    async def run(self, prompt: str) -> Any:
        await asyncio.sleep(0)
        return type("Result", (), {"answer": f"answer to {prompt}", "usage": None})()


async def _grade(*_: Any, **__: Any) -> Any:
    await asyncio.sleep(0)
    return type("Graded", (), {"value": {"verdict": "pass", "reasoning": "fine"}})()


class TestCasesThatFinishTogether:
    async def test_each_leaves_its_result(
        self,
        factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async with factory() as s:
            s.add(
                EvalRun(
                    id="eval-1",
                    user_id="u1",
                    agent_id="a1",
                    dataset_id="d1",
                    status="pending",
                    total_cases=CASES,
                )
            )
            await s.commit()
        monkeypatch.setattr(sandbox, "_BASE", tmp_path / "sandbox")
        monkeypatch.setattr(eval_runs, "create_session", factory)
        monkeypatch.setattr(eval_runs, "get_tools", lambda **_: None)
        monkeypatch.setattr(eval_runs, "ReActAgent", _Agent)
        monkeypatch.setattr(eval_runs, "structured_llm_call", _grade)
        cases = [
            {"id": f"case-{n}", "prompt": f"question {n}", "expected_behavior": "an answer"}
            for n in range(CASES)
        ]

        with warnings.catch_warnings():
            # A session used by two cases at once says so, as a warning.
            warnings.simplefilter("error", SAWarning)
            await eval_runs._run_cases("eval-1", None, cases, None, None)

        async with factory() as s:
            stored = (
                (await s.execute(select(EvalCaseResult).where(EvalCaseResult.run_id == "eval-1")))
                .scalars()
                .all()
            )
            run = await s.get(EvalRun, "eval-1")
        assert sorted(r.case_id for r in stored) == sorted(c["id"] for c in cases)
        assert run is not None
        assert (run.status, run.passed_cases, run.failed_cases) == ("completed", CASES, 0)
