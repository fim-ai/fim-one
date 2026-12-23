"""Evaluation runs one user may have running at once."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import update

from fim_one.db import create_session
from fim_one.db.models import User
from fim_one.db.models.eval import EvalCase, EvalDataset, EvalRun

from .usage.harness import Usage, usage  # noqa: F401
from .usage.provider import Provider, provider  # noqa: F401


async def _dataset(usage: Usage, owner: User) -> str:  # noqa: F811
    dataset_id = f"ds-{owner.username}"
    await usage.add(
        EvalDataset(id=dataset_id, user_id=owner.id, name="pongs"),
        EvalCase(
            id=f"case-{owner.username}",
            dataset_id=dataset_id,
            user_id=owner.id,
            prompt="say pong",
            expected_behavior="says pong",
        ),
    )
    return dataset_id


async def _unfinished(usage: Usage, owner: User, agent_id: str, dataset_id: str, n: int) -> None:  # noqa: F811
    await usage.add(
        *(
            EvalRun(
                id=f"run-{owner.username}-{i}",
                user_id=owner.id,
                agent_id=agent_id,
                dataset_id=dataset_id,
                status="running" if i % 2 else "pending",
                total_cases=1,
            )
            for i in range(n)
        )
    )


class TestEvalRunsAtOnce:
    async def test_a_third_run_is_refused_while_two_are_unfinished(
        self, usage: Usage, provider: Provider  # noqa: F811
    ) -> None:
        owner = await usage.user("owner")
        other = await usage.user("other")
        agent = await usage.agent(owner)
        theirs = await usage.agent(other)
        dataset_id = await _dataset(usage, owner)
        their_dataset = await _dataset(usage, other)
        await _unfinished(usage, owner, agent.id, dataset_id, 2)
        body = {"agent_id": agent.id, "dataset_id": dataset_id}

        refused = await usage.call("POST", "/api/eval/runs", by=owner, json=body, expect=429)

        assert refused.json()["error_code"] == "too_many_concurrent_eval_runs"
        assert provider.calls == 0
        # Someone else's runs are their own.
        await usage.call(
            "POST",
            "/api/eval/runs",
            by=other,
            json={"agent_id": theirs.id, "dataset_id": their_dataset},
        )
        # One finishes: the next is admitted.
        async with create_session() as db:
            await db.execute(
                update(EvalRun).where(EvalRun.id == "run-owner-0").values(status="completed")
            )
            await db.commit()
        await usage.call("POST", "/api/eval/runs", by=owner, json=body)
        await usage.settle()

    async def test_a_run_left_unfinished_by_a_dead_process_stops_counting(
        self, usage: Usage, provider: Provider  # noqa: F811
    ) -> None:
        owner = await usage.user("owner")
        agent = await usage.agent(owner)
        dataset_id = await _dataset(usage, owner)
        await _unfinished(usage, owner, agent.id, dataset_id, 2)
        async with create_session() as db:
            await db.execute(
                update(EvalRun)
                .where(EvalRun.user_id == owner.id)
                .values(created_at=datetime.now(UTC) - timedelta(hours=3))
            )
            await db.commit()

        await usage.call(
            "POST", "/api/eval/runs", by=owner, json={"agent_id": agent.id, "dataset_id": dataset_id}
        )
        await usage.settle()

    async def test_the_limit_can_be_lifted(
        self, usage: Usage, provider: Provider, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        monkeypatch.setenv("EVAL_MAX_CONCURRENT_RUNS_PER_USER", "0")
        owner = await usage.user("owner")
        agent = await usage.agent(owner)
        dataset_id = await _dataset(usage, owner)
        await _unfinished(usage, owner, agent.id, dataset_id, 4)

        await usage.call(
            "POST", "/api/eval/runs", by=owner, json={"agent_id": agent.id, "dataset_id": dataset_id}
        )
        await usage.settle()
