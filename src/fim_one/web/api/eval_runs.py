"""Eval run execution + results API."""

from __future__ import annotations

import asyncio
import logging
import math
import os
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from fim_one.core.agent import ReActAgent
from fim_one.core.assembly.errors import TOKEN_QUOTA_EXCEEDED
from fim_one.core.assembly.quota import QuotaStatus, quota_status
from fim_one.core.model.structured import structured_llm_call
from fim_one.core.usage.meter import UsageScope, metered
from fim_one.core.utils import spawn_background
from fim_one.core.model.types import ChatMessage
from fim_one.db import create_session, get_session
from fim_one.web.auth import get_current_user
from fim_one.web.services.quota_enforcer import get_quota_checked_user
from fim_one.core.assembly.sandbox import eval_run_sandbox_id, release_sandbox, sandbox_root
from fim_one.web.deps import (
    InlineModelConfigError,
    get_effective_fast_llm,
    get_effective_llm,
    get_llm_from_config,
    get_tools,
)
from fim_one.web.exceptions import AppError
from fim_one.db.models.agent import Agent
from fim_one.db.models.eval import EvalCase, EvalCaseResult, EvalDataset, EvalRun
from fim_one.db.models.user import User
from fim_one.web.schemas.common import ApiResponse, PaginatedResponse
from fim_one.web.schemas.eval import (
    EvalCaseResultResponse,
    EvalRunCreate,
    EvalRunDetailResponse,
    EvalRunResponse,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/eval/runs", tags=["eval"])


def _max_runs_per_user() -> int:
    """Evaluation runs one user may have running at once
    (``EVAL_MAX_CONCURRENT_RUNS_PER_USER``; 0 = no limit).

    A run works on five cases at a time and may consume what was left of
    the user's quota when it started; this bounds how far runs started
    side by side can take the user past their cap.
    """
    try:
        return max(int(os.environ.get("EVAL_MAX_CONCURRENT_RUNS_PER_USER", "2")), 0)
    except ValueError:
        return 2


# How often the process that runs an evaluation stamps its record, and how
# long a record may go without a stamp before that process is taken to be
# gone (a restart): the run is closed then, and no longer counts against the
# limit.
_STAMP_SECONDS = 30.0
_RUN_DEAD_AFTER = timedelta(minutes=3)
_RUN_INTERRUPTED = "Interrupted: the server restarted while this evaluation was running."
# The count and the insert of a new run are one step in this process.
_run_admission = asyncio.Lock()

_GRADER_SYSTEM = """\
You are an impartial AI evaluator. Your job is to judge whether an AI agent's answer meets the expected behavior for a given prompt.

Be strict but fair. A "pass" requires the answer to genuinely address the prompt according to the expected behavior. A "fail" means the answer is wrong, incomplete, off-topic, or misses key requirements.\
"""

_GRADER_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["pass", "fail"]},
        "reasoning": {"type": "string"},
    },
    "required": ["verdict", "reasoning"],
}


def _run_to_response(
    run: EvalRun,
    agent_name: str | None = None,
    dataset_name: str | None = None,
) -> EvalRunResponse:
    return EvalRunResponse(
        id=run.id,
        agent_id=run.agent_id,
        agent_name=agent_name,
        dataset_id=run.dataset_id,
        dataset_name=dataset_name,
        status=run.status,
        total_cases=run.total_cases,
        passed_cases=run.passed_cases,
        failed_cases=run.failed_cases,
        avg_latency_ms=run.avg_latency_ms,
        total_tokens=run.total_tokens,
        error_message=run.error_message,
        completed_at=run.completed_at.isoformat() if run.completed_at else None,
        created_at=run.created_at.isoformat() if run.created_at else "",
        updated_at=run.updated_at.isoformat() if run.updated_at else None,
    )


class _QuotaReached(Exception):  # noqa: N818 - an outcome, not a fault
    """The user's token quota ran out before this case could start."""


async def _run_one_case(
    case: dict[str, Any],
    agent_instructions: str | None,
    tools: Any,
    llm: Any,
    grader_llm: Any,
    run_id: str,
    db: AsyncSession,
    sem: asyncio.Semaphore,
    writing: asyncio.Lock,
    over_quota: Callable[[], bool] = lambda: False,
) -> None:
    """Run a single eval case, grade it, and write the EvalCaseResult row.

    Raises :class:`_QuotaReached`, writing nothing, when *over_quota* says
    the user's quota is used up by the time the case would start.

    *db* is the run's one session, shared by the cases under way: a session
    takes one operation at a time, so the row is written under *writing*.
    """
    async with sem:
        if over_quota():
            raise _QuotaReached
        t0 = time.monotonic()
        status = "error"
        answer = None
        reasoning = None
        latency_ms = 0
        prompt_tokens = None
        completion_tokens = None

        try:
            react_agent = ReActAgent(
                llm=llm,
                tools=tools,
                extra_instructions=agent_instructions,
            )
            result = await react_agent.run(case["prompt"])
            latency_ms = int((time.monotonic() - t0) * 1000)
            answer = result.answer
            if result.usage:
                prompt_tokens = result.usage.prompt_tokens
                completion_tokens = result.usage.completion_tokens

            # Build grader user message
            assertions_list = case.get("assertions") or []
            if assertions_list:
                assertions_text = "\n".join(f"- {a}" for a in assertions_list)
            else:
                assertions_text = "None specified"

            grader_user = (
                f"## Prompt given to the agent\n{case['prompt']}\n\n"
                f"## Expected behavior\n{case['expected_behavior']}\n\n"
                f"## Specific assertions to verify\n{assertions_text}\n\n"
                f"## Agent's actual answer\n{answer}\n\n"
                "Evaluate whether the agent's answer passes or fails."
            )
            grader_messages = [
                ChatMessage(role="system", content=_GRADER_SYSTEM),
                ChatMessage(role="user", content=grader_user),
            ]
            sc: Any = await structured_llm_call(
                grader_llm,
                grader_messages,
                schema=_GRADER_SCHEMA,
                function_name="grade_answer",
                default_value={
                    "verdict": "fail",
                    "reasoning": "Grader failed to produce a verdict.",
                },
            )
            verdict = sc.value.get("verdict", "fail")
            reasoning = sc.value.get("reasoning", "")
            status = "pass" if verdict == "pass" else "fail"
        except Exception as exc:
            logger.exception("Error running eval case %s", case["id"])
            status = "error"
            answer = None
            reasoning = str(exc)
            latency_ms = int((time.monotonic() - t0) * 1000)

        result_row = EvalCaseResult(
            run_id=run_id,
            case_id=case["id"],
            status=status,
            agent_answer=answer,
            grader_reasoning=reasoning,
            latency_ms=latency_ms,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
        async with writing:
            db.add(result_row)
            await db.flush()


async def _execute_eval_run(
    run_id: str,
    agent_instructions: str | None,
    cases: list[dict[str, Any]],
    llm: Any,
    grader_llm: Any,
    usage_scope: UsageScope,
) -> None:
    """Background task: run all cases, grade them, and update the EvalRun row.

    The agent's and the grader's model calls are recorded in the usage
    ledger against whoever started the run, however the run ends.
    """
    async with metered(usage_scope) as opened:
        quota = await _quota_at_start(usage_scope.user_id)
        # A case's agent stops calling the model once the run has consumed
        # what was left; the check between cases then starts no further one.
        opened.limit(quota.remaining if quota is not None else None)

        def _over_quota() -> bool:
            # The chat turn's arithmetic: what the user had used when the run
            # started, plus what the run has consumed since by its meter.
            return quota is not None and quota.exhausted_after(opened.used_so_far())

        stamping = asyncio.create_task(_stamp_run(run_id))
        try:
            await _run_cases(run_id, agent_instructions, cases, llm, grader_llm, _over_quota)
        finally:
            stamping.cancel()


async def _stamp_run(run_id: str) -> None:
    """Say that the run is alive, until cancelled."""
    while True:
        await asyncio.sleep(_STAMP_SECONDS)
        try:
            async with create_session() as db:
                await db.execute(
                    update(EvalRun)
                    .where(EvalRun.id == run_id)
                    .values(updated_at=datetime.now(UTC))
                )
                await db.commit()
        except Exception:
            logger.warning("Eval run %s could not be stamped", run_id, exc_info=True)


async def _close_dead_runs(db: AsyncSession, user_id: str) -> None:
    """Close the user's runs whose process is gone. Commits when there were any."""
    now = datetime.now(UTC)
    dead = (
        await db.scalars(
            select(EvalRun.id).where(
                EvalRun.user_id == user_id,
                EvalRun.status.in_(("pending", "running")),
                func.coalesce(EvalRun.updated_at, EvalRun.created_at) < now - _RUN_DEAD_AFTER,
            )
        )
    ).all()
    if not dead:
        return
    await db.execute(
        update(EvalRun)
        .where(EvalRun.id.in_(dead), EvalRun.status.in_(("pending", "running")))
        .values(status="failed", error_message=_RUN_INTERRUPTED, completed_at=now)
        .execution_options(synchronize_session=False)
    )
    await db.commit()


async def _quota_at_start(user_id: str | None) -> QuotaStatus | None:
    """The user's usage and cap as the run starts, read once.

    ``None`` when there is no user or they cannot be read; the run was
    admitted, so it then runs without the check between cases.
    """
    if not user_id:
        return None
    try:
        return await quota_status(user_id)
    except Exception:
        logger.warning(
            "Quota of user %s could not be read; the eval run is not checked between cases",
            user_id,
            exc_info=True,
        )
        return None


async def _run_cases(
    run_id: str,
    agent_instructions: str | None,
    cases: list[dict[str, Any]],
    llm: Any,
    grader_llm: Any,
    over_quota: Callable[[], bool] = lambda: False,
) -> None:
    async with create_session() as db:
        # Mark as running
        run_result = await db.execute(select(EvalRun).where(EvalRun.id == run_id))
        run = run_result.scalar_one_or_none()
        if run is None:
            return
        run.status = "running"
        await db.commit()

        # The run's own directory for the shell, code and file tools: cases
        # of one run share it, no other run or user does, and it goes when
        # the run ends.
        sandbox_id = eval_run_sandbox_id(run_id)
        run_root = sandbox_root(sandbox_id)
        tools = get_tools(sandbox_root=run_root, uploads_root=run_root / "uploads")
        sem = asyncio.Semaphore(5)
        writing = asyncio.Lock()

        try:
            outcomes = await asyncio.gather(
                *[
                    _run_one_case(
                        case,
                        agent_instructions,
                        tools,
                        llm,
                        grader_llm,
                        run_id,
                        db,
                        sem,
                        writing,
                        over_quota,
                    )
                    for case in cases
                ],
                return_exceptions=True,
            )
            await db.commit()
            not_run = sum(1 for outcome in outcomes if isinstance(outcome, _QuotaReached))

            # Aggregate results
            results_result = await db.execute(
                select(EvalCaseResult).where(EvalCaseResult.run_id == run_id)
            )
            results = results_result.scalars().all()

            passed = sum(1 for r in results if r.status == "pass")
            failed = sum(1 for r in results if r.status in ("fail", "error"))
            latencies = [r.latency_ms for r in results if r.latency_ms is not None]
            avg_latency = sum(latencies) / len(latencies) if latencies else None
            total_tok = sum(
                (r.prompt_tokens or 0) + (r.completion_tokens or 0)
                for r in results
            )

            run_result2 = await db.execute(select(EvalRun).where(EvalRun.id == run_id))
            run = run_result2.scalar_one_or_none()
            if run:
                run.status = "completed"
                if not_run:
                    # Stopped like a chat turn that reaches the cap: the
                    # cases under way finished, the rest did not start.
                    run.status = "failed"
                    run.error_message = (
                        f"Token quota exceeded ({TOKEN_QUOTA_EXCEEDED}): {not_run} of"
                        f" {len(cases)} cases were not run."
                    )
                run.passed_cases = passed
                run.failed_cases = failed
                run.avg_latency_ms = avg_latency
                run.total_tokens = total_tok if total_tok > 0 else None
                run.completed_at = datetime.now(UTC)
                await db.commit()

        except Exception as exc:
            logger.exception("Fatal error in eval run %s", run_id)
            run_result3 = await db.execute(select(EvalRun).where(EvalRun.id == run_id))
            run = run_result3.scalar_one_or_none()
            if run:
                run.status = "failed"
                run.error_message = str(exc)
                run.completed_at = datetime.now(UTC)
                await db.commit()
        finally:
            await release_sandbox(sandbox_id)


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.post("", response_model=ApiResponse)
async def create_run(
    body: EvalRunCreate,
    current_user: User = Depends(get_quota_checked_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    # Verify agent ownership
    agent_result = await db.execute(
        select(Agent).where(
            Agent.id == body.agent_id,
            Agent.user_id == current_user.id,
        )
    )
    agent = agent_result.scalar_one_or_none()
    if agent is None:
        raise AppError("agent_not_found", status_code=404)

    # Verify dataset ownership
    ds_result = await db.execute(
        select(EvalDataset).where(
            EvalDataset.id == body.dataset_id,
            EvalDataset.user_id == current_user.id,
        )
    )
    dataset = ds_result.scalar_one_or_none()
    if dataset is None:
        raise AppError("dataset_not_found", status_code=404)

    # Require at least one test case
    count_result = await db.execute(
        select(func.count(EvalCase.id)).where(EvalCase.dataset_id == body.dataset_id)
    )
    case_count = count_result.scalar_one()
    if case_count == 0:
        raise AppError("dataset_empty", status_code=400)

    # Load all cases as plain dicts before the session closes
    cases_result = await db.execute(
        select(EvalCase).where(EvalCase.dataset_id == body.dataset_id)
    )
    cases = [
        {
            "id": c.id,
            "prompt": c.prompt,
            "expected_behavior": c.expected_behavior,
            "assertions": c.assertions,
        }
        for c in cases_result.scalars().all()
    ]

    # A model an organization of the user limits away is refused here as in chat.
    from fim_one.web.deps import ModelNotAvailableError, refuse_limited_models

    try:
        run_settings = await refuse_limited_models(
            db,
            {"owner_user_id": agent.user_id, "model_config_json": agent.model_config_json},
            current_user.id,
        )
    except ModelNotAvailableError as exc:
        raise AppError("model_not_available", status_code=403, detail=str(exc)) from exc

    # Build LLMs while we still have a DB session for system model config lookup
    try:
        llm = get_llm_from_config(run_settings or {})
    except InlineModelConfigError as exc:
        raise AppError(
            "agent_config_error",
            status_code=400,
            detail=str(exc),
            detail_args={"reason": str(exc).rstrip(".")},
        ) from exc
    if llm is None:
        llm = await get_effective_llm(db)
    grader_llm = await get_effective_fast_llm(db)

    # Create the EvalRun record, unless the user already runs as many as
    # they may at once.
    limit = _max_runs_per_user()
    async with _run_admission:
        await _close_dead_runs(db, current_user.id)
        if limit > 0:
            running = (
                await db.execute(
                    select(func.count(EvalRun.id)).where(
                        EvalRun.user_id == current_user.id,
                        EvalRun.status.in_(("pending", "running")),
                    )
                )
            ).scalar_one()
            if running >= limit:
                raise AppError(
                    "too_many_concurrent_eval_runs",
                    status_code=429,
                    detail=(
                        f"{running} of your evaluation runs are still running. "
                        "Wait for one to finish."
                    ),
                    detail_args={"limit": limit},
                    headers={"Retry-After": "30"},
                )
        run = EvalRun(
            user_id=current_user.id,
            agent_id=body.agent_id,
            dataset_id=body.dataset_id,
            status="pending",
            total_cases=case_count,
        )
        db.add(run)
        await db.commit()
    await db.refresh(run)

    run_response = _run_to_response(run, agent_name=agent.name, dataset_name=dataset.name)

    # Fire background task — capture agent instructions and LLM instances by value
    agent_instructions = agent.instructions
    spawn_background(
        _execute_eval_run(
            run.id,
            agent_instructions,
            cases,
            llm,
            grader_llm,
            UsageScope(
                user_id=current_user.id,
                org_id=agent.org_id,
                source_type="eval_run",
                source_id=run.id,
                entry="eval",
                agent_id=agent.id,
            ),
        )
    )

    return ApiResponse(data=run_response)


@router.get("", response_model=PaginatedResponse)
async def list_runs(
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse:
    await _close_dead_runs(db, current_user.id)
    offset = (page - 1) * size

    total_result = await db.execute(
        select(func.count())
        .select_from(EvalRun)
        .where(EvalRun.user_id == current_user.id)
    )
    total = total_result.scalar_one()

    runs_result = await db.execute(
        select(EvalRun)
        .where(EvalRun.user_id == current_user.id)
        .order_by(EvalRun.created_at.desc())
        .offset(offset)
        .limit(size)
    )
    runs = runs_result.scalars().all()

    # Batch load agent and dataset names
    agent_ids = list({r.agent_id for r in runs})
    dataset_ids = list({r.dataset_id for r in runs})

    agent_names: dict[str, str] = {}
    dataset_names: dict[str, str] = {}

    if agent_ids:
        a_result = await db.execute(
            select(Agent.id, Agent.name).where(Agent.id.in_(agent_ids))
        )
        agent_names = {row[0]: row[1] for row in a_result.all()}
    if dataset_ids:
        d_result = await db.execute(
            select(EvalDataset.id, EvalDataset.name).where(EvalDataset.id.in_(dataset_ids))
        )
        dataset_names = {row[0]: row[1] for row in d_result.all()}

    items = [
        _run_to_response(
            r,
            agent_name=agent_names.get(r.agent_id),
            dataset_name=dataset_names.get(r.dataset_id),
        )
        for r in runs
    ]
    return PaginatedResponse(
        items=items,
        total=total,
        page=page,
        size=size,
        pages=math.ceil(total / size) if size else 1,
    )


@router.get("/{run_id}", response_model=ApiResponse)
async def get_run(
    run_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    run_result = await db.execute(
        select(EvalRun).where(
            EvalRun.id == run_id,
            EvalRun.user_id == current_user.id,
        )
    )
    run = run_result.scalar_one_or_none()
    if run is None:
        raise AppError("run_not_found", status_code=404)

    # Load agent and dataset names
    a_result = await db.execute(
        select(Agent.id, Agent.name).where(Agent.id == run.agent_id)
    )
    agent_row = a_result.first()
    d_result = await db.execute(
        select(EvalDataset.id, EvalDataset.name).where(EvalDataset.id == run.dataset_id)
    )
    dataset_row = d_result.first()

    # Load case results ordered by creation time
    results_result = await db.execute(
        select(EvalCaseResult)
        .where(EvalCaseResult.run_id == run_id)
        .order_by(EvalCaseResult.created_at.asc())
    )
    results = results_result.scalars().all()

    # Batch load case prompts and expected behaviors
    case_ids = [r.case_id for r in results]
    case_map: dict[str, EvalCase] = {}
    if case_ids:
        cases_result = await db.execute(
            select(EvalCase).where(EvalCase.id.in_(case_ids))
        )
        for c in cases_result.scalars().all():
            case_map[c.id] = c

    result_responses = [
        EvalCaseResultResponse(
            id=r.id,
            run_id=r.run_id,
            case_id=r.case_id,
            case_prompt=case_map[r.case_id].prompt if r.case_id in case_map else None,
            case_expected_behavior=(
                case_map[r.case_id].expected_behavior if r.case_id in case_map else None
            ),
            status=r.status,
            agent_answer=r.agent_answer,
            grader_reasoning=r.grader_reasoning,
            latency_ms=r.latency_ms,
            prompt_tokens=r.prompt_tokens,
            completion_tokens=r.completion_tokens,
            created_at=r.created_at.isoformat() if r.created_at else "",
        )
        for r in results
    ]

    run_resp = _run_to_response(
        run,
        agent_name=agent_row[1] if agent_row else None,
        dataset_name=dataset_row[1] if dataset_row else None,
    )
    return ApiResponse(
        data=EvalRunDetailResponse(**run_resp.model_dump(), results=result_responses)
    )


@router.delete("/{run_id}", response_model=ApiResponse)
async def delete_run(
    run_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    run_result = await db.execute(
        select(EvalRun).where(
            EvalRun.id == run_id,
            EvalRun.user_id == current_user.id,
        )
    )
    run = run_result.scalar_one_or_none()
    if run is None:
        raise AppError("run_not_found", status_code=404)
    await db.delete(run)
    await db.commit()
    return ApiResponse(data={"deleted": run_id})
