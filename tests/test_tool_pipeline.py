"""Tests for the tool pipeline: order, retries, time limits, failure policy, progress."""

from __future__ import annotations

import asyncio
import math
from typing import Any
from unittest.mock import patch

import pytest

from fim_one.core.agent import tool_pipeline as tp
from fim_one.core.agent.context.tool_notices import (
    MAX_NOTICE_CHARS,
    ToolCallStoppedNotice,
    ToolOutputInlineNotice,
)
from fim_one.core.agent.react import ReActAgent
from fim_one.core.agent.tuning import TuningError, check_tuning, read_tuning
from fim_one.core.agent.types import Action, StepResult
from fim_one.core.model.types import ToolCallRequest
from fim_one.core.tool import BaseTool, ToolRegistry
from fim_one.core.tool.base import report_progress

from .conftest import FakeLLM


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tp, "RETRY_BACKOFF_SECONDS", 0.0)


class Clock:
    """Records when each call started and ended, and how many overlapped."""

    def __init__(self) -> None:
        self.log: list[str] = []
        self.running = 0
        self.peak = 0


class ScriptTool(BaseTool):
    def __init__(
        self,
        name: str,
        clock: Clock,
        *,
        read_only: bool,
        delay: float = 0.0,
        fail_times: int = 0,
        fail_always: bool = False,
        retries: int | None = None,
        timeout: float | None = None,
        progress: list[tuple[str | None, float | None]] | None = None,
    ) -> None:
        self._name = name
        self._clock = clock
        self._read_only = read_only
        self._delay = delay
        self._fail_times = fail_times
        self._fail_always = fail_always
        self._retries = retries
        self._timeout = timeout
        self._progress = progress or []
        self.calls = 0
        self.cancelled = False

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return self._name

    @property
    def read_only(self) -> bool:
        return self._read_only

    @property
    def max_retries(self) -> int | None:
        return self._retries

    @property
    def timeout_seconds(self) -> float | None:
        return self._timeout

    async def run(self, **kwargs: Any) -> str:
        self.calls += 1
        self._clock.log.append(f"start:{self._name}")
        self._clock.running += 1
        self._clock.peak = max(self._clock.peak, self._clock.running)
        try:
            for message, fraction in self._progress:
                report_progress(message, fraction)
            await asyncio.sleep(self._delay)
            if self._fail_always or self.calls <= self._fail_times:
                raise RuntimeError(f"{self._name} broke")
            return f"{self._name} ok"
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        finally:
            self._clock.running -= 1
            self._clock.log.append(f"end:{self._name}")


def _agent(*tools: BaseTool, policy: str | None = None) -> ReActAgent:
    registry = ToolRegistry()
    for tool in tools:
        registry.register(tool)
    return ReActAgent(
        llm=FakeLLM(responses=[]),
        tools=registry,
        enable_plan_tool=False,
        tool_error_policy=policy,
    )


def _calls(*names: str) -> list[ToolCallRequest]:
    return [ToolCallRequest(id=f"c{i}", name=n, arguments={}) for i, n in enumerate(names, 1)]


class Events:
    def __init__(self) -> None:
        self.items: list[tuple[str, Action, str | None, str | None, Any]] = []

    def __call__(
        self, iteration: int, action: Action, obs: str | None, err: str | None, step: Any = None
    ) -> None:
        if action.type == "tool_progress":
            kind = "progress"
        else:
            kind = "start" if obs is None and err is None else "done"
        self.items.append((kind, action, obs, err, step))

    def kinds(self) -> list[tuple[str, str | None]]:
        return [(k, a.tool_call_id) for k, a, *_ in self.items]


async def _run(
    agent: ReActAgent, calls: list[ToolCallRequest], events: Events | None = None
) -> tuple[list[Any], list[StepResult]]:
    steps: list[StepResult] = []
    messages = await agent._execute_native_tool_calls(
        calls, iteration=1, steps=steps, on_iteration=events
    )
    return messages, steps


# ---------------------------------------------------------------------------
# Pure rules
# ---------------------------------------------------------------------------


class TestPlanBatches:
    def test_consecutive_reads_share_a_batch_and_each_write_is_alone(self) -> None:
        assert tp.plan_batches([True, True, False, True, False, False, True]) == [
            [0, 1],
            [2],
            [3],
            [4],
            [5],
            [6],
        ]

    def test_empty_and_all_reads(self) -> None:
        assert tp.plan_batches([]) == []
        assert tp.plan_batches([True, True, True]) == [[0, 1, 2]]


class TestDeclarations:
    def test_a_tool_that_does_not_say_is_a_write(self) -> None:
        clock = Clock()
        plain = ScriptTool("w", clock, read_only=False)
        assert tp.is_read_only(plain) is False
        assert tp.retries_for(plain) == 0
        assert tp.is_read_only(None) is False
        assert tp.is_read_only(object()) is False

    def test_base_tool_reads_cacheable_as_read_only(self) -> None:
        class Cached(BaseTool):
            @property
            def name(self) -> str:
                return "c"

            @property
            def description(self) -> str:
                return "c"

            @property
            def cacheable(self) -> bool:
                return True

            async def run(self, **kwargs: Any) -> str:
                return ""

        assert tp.is_read_only(Cached()) is True

    def test_retries_come_from_the_tool_then_the_deployment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clock = Clock()
        monkeypatch.setenv("REACT_TOOL_RETRIES", "2")
        assert tp.retries_for(ScriptTool("r", clock, read_only=True)) == 2
        assert tp.retries_for(ScriptTool("r", clock, read_only=True, retries=0)) == 0
        assert tp.retries_for(ScriptTool("r", clock, read_only=True, retries=99)) == tp.MAX_TOOL_RETRIES
        assert tp.retries_for(ScriptTool("w", clock, read_only=False, retries=3)) == 0
        monkeypatch.setenv("REACT_TOOL_RETRIES", "nope")
        assert tp.retries_for(ScriptTool("r", clock, read_only=True)) == 1

    def test_error_policy_resolution(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("REACT_TOOL_ERROR_POLICY", raising=False)
        assert tp.resolve_error_policy(None) == "continue"
        assert tp.resolve_error_policy("cancel") == "cancel"
        assert tp.resolve_error_policy("bogus") == "continue"
        monkeypatch.setenv("REACT_TOOL_ERROR_POLICY", "CANCEL")
        assert tp.resolve_error_policy(None) == "cancel"
        assert tp.resolve_error_policy("continue") == "continue"


class TestRunWithRetries:
    async def test_retries_an_exception_and_counts_it(self) -> None:
        attempts = 0

        async def attempt() -> str:
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise ValueError("flaky")
            return "ok"

        stats = tp.CallStats()
        assert await tp.run_with_retries(attempt, retries=2, stats=stats) == "ok"
        assert stats.retries == 2

    async def test_gives_up_after_the_last_retry(self) -> None:
        async def attempt() -> str:
            raise ValueError("down")

        stats = tp.CallStats()
        with pytest.raises(ValueError):
            await tp.run_with_retries(attempt, retries=1, stats=stats)
        assert stats.retries == 1

    async def test_a_timeout_is_not_retried(self) -> None:
        attempts = 0

        async def attempt() -> str:
            nonlocal attempts
            attempts += 1
            raise TimeoutError

        stats = tp.CallStats()
        with pytest.raises(TimeoutError):
            await tp.run_with_retries(attempt, retries=3, stats=stats)
        assert attempts == 1 and stats.timed_out is True and stats.retries == 0


class TestProgressThrottle:
    def test_caps_thins_clips_and_closes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sent: list[tuple[str | None, float | None]] = []
        throttle = tp.ProgressThrottle(lambda m, f: sent.append((m, f)))
        now = [0.0]
        monkeypatch.setattr(tp.time, "monotonic", lambda: now[0])
        throttle("x" * 500, 2.0)
        throttle("too soon", 0.5)
        now[0] += 5
        throttle(None, math.nan)  # nothing usable
        throttle(None, 0.25)
        assert sent == [("x" * tp.PROGRESS_MAX_MESSAGE_CHARS, 1.0), (None, 0.25)]
        for _ in range(tp.PROGRESS_MAX_EVENTS * 2):
            now[0] += 5
            throttle("tick", None)
        assert len(sent) == tp.PROGRESS_MAX_EVENTS
        throttle.close()
        sent.clear()
        now[0] += 5
        throttle("late", None)
        assert sent == []


class TestNotices:
    def test_stopped_notice_is_capped(self) -> None:
        text = ToolCallStoppedNotice("a" * 1000, "b" * 1000, started=True).render()
        assert len(text) <= MAX_NOTICE_CHARS
        assert "was cancelled" in text
        assert "was not run" in ToolCallStoppedNotice("x", "y", started=False).render()

    def test_inline_notice_follows_the_excerpt(self) -> None:
        text = ToolOutputInlineNotice(shown_chars=3, total_chars=10).render("abc")
        assert text.startswith("abc\n\n[Output cut: showing the first 3 of 10 chars.")


class TestTuning:
    def test_tool_error_policy_is_read_and_checked(self) -> None:
        assert read_tuning({"tool_error_policy": "cancel"}).tool_error_policy == "cancel"
        assert read_tuning({"tool_error_policy": "nope"}).tool_error_policy is None
        assert read_tuning({}).tool_error_policy is None
        check_tuning({"tool_error_policy": "continue"})
        check_tuning({"tool_error_policy": None})
        with pytest.raises(TuningError):
            check_tuning({"tool_error_policy": "stop"})


# ---------------------------------------------------------------------------
# In the ReAct loop
# ---------------------------------------------------------------------------


class TestScheduling:
    async def test_read_only_calls_overlap(self) -> None:
        clock = Clock()
        a = ScriptTool("a", clock, read_only=True, delay=0.05)
        b = ScriptTool("b", clock, read_only=True, delay=0.05)
        messages, steps = await _run(_agent(a, b), _calls("a", "b"))
        assert clock.peak == 2
        assert [m.content for m in messages] == ["a ok", "b ok"]
        assert [s.action.tool_call_id for s in steps] == ["c1", "c2"]

    async def test_writes_run_one_at_a_time_in_order(self) -> None:
        clock = Clock()
        w1 = ScriptTool("w1", clock, read_only=False, delay=0.03)
        w2 = ScriptTool("w2", clock, read_only=False, delay=0.0)
        await _run(_agent(w1, w2), _calls("w1", "w2"))
        assert clock.peak == 1
        assert clock.log == ["start:w1", "end:w1", "start:w2", "end:w2"]

    async def test_a_write_is_a_barrier_between_reads(self) -> None:
        clock = Clock()
        r1 = ScriptTool("r1", clock, read_only=True, delay=0.02)
        w = ScriptTool("w", clock, read_only=False)
        r2 = ScriptTool("r2", clock, read_only=True)
        messages, _ = await _run(_agent(r1, w, r2), _calls("r1", "w", "r2"))
        assert clock.log == ["start:r1", "end:r1", "start:w", "end:w", "start:r2", "end:r2"]
        assert [m.tool_call_id for m in messages] == ["c1", "c2", "c3"]

    async def test_unknown_tool_counts_as_a_write(self) -> None:
        clock = Clock()
        r = ScriptTool("r", clock, read_only=True)
        messages, steps = await _run(_agent(r), _calls("r", "ghost"))
        assert "Unknown tool" in str(messages[1].content)
        assert steps[1].error is not None

    async def test_each_call_ends_when_it_finishes_not_with_its_batch(self) -> None:
        clock = Clock()
        slow = ScriptTool("slow", clock, read_only=True, delay=0.08)
        fast = ScriptTool("fast", clock, read_only=True, delay=0.0)
        events = Events()
        messages, steps = await _run(_agent(slow, fast), _calls("slow", "fast"), events)
        assert events.kinds() == [("start", "c1"), ("start", "c2"), ("done", "c2"), ("done", "c1")]
        # The model still gets results in its own order.
        assert [m.tool_call_id for m in messages] == ["c1", "c2"]
        slow_step = next(s for s in steps if s.action.tool_call_id == "c1")
        fast_step = next(s for s in steps if s.action.tool_call_id == "c2")
        assert slow_step.elapsed is not None and fast_step.elapsed is not None
        assert slow_step.elapsed > fast_step.elapsed
        assert slow_step.result_chars == len("slow ok")
        fields = slow_step.run_fields()
        assert fields["tool_call_id"] == "c1" and fields["result_chars"] == 7
        assert "retries" not in fields and "timed_out" not in fields

    async def test_reasoning_rides_on_the_first_start_only(self) -> None:
        clock = Clock()
        tools = [ScriptTool(n, clock, read_only=True) for n in ("a", "b")]
        events = Events()
        steps: list[StepResult] = []
        await _agent(*tools)._execute_native_tool_calls(
            _calls("a", "b"), iteration=1, steps=steps, on_iteration=events, reasoning="why"
        )
        starts = [a for k, a, *_ in events.items if k == "start"]
        assert [a.reasoning for a in starts] == ["why", ""]


class TestRetriesAndTimeouts:
    async def test_a_read_only_call_that_raised_is_retried(self) -> None:
        clock = Clock()
        flaky = ScriptTool("flaky", clock, read_only=True, fail_times=1, retries=2)
        messages, steps = await _run(_agent(flaky), _calls("flaky"))
        assert messages[0].content == "flaky ok"
        assert flaky.calls == 2
        assert steps[0].retries == 1 and steps[0].run_fields()["retries"] == 1

    async def test_a_write_that_raised_is_not_retried(self) -> None:
        clock = Clock()
        write = ScriptTool("w", clock, read_only=False, fail_times=1, retries=3)
        messages, steps = await _run(_agent(write), _calls("w"))
        assert write.calls == 1
        assert "RuntimeError: w broke" in str(messages[0].content)
        assert steps[0].retries == 0

    async def test_a_timeout_is_marked_and_not_retried(self) -> None:
        clock = Clock()
        hang = ScriptTool("hang", clock, read_only=True, delay=5, timeout=0.05, retries=3)
        messages, steps = await _run(_agent(hang), _calls("hang"))
        assert hang.calls == 1
        assert "time limit" in str(messages[0].content)
        assert steps[0].timed_out is True
        assert steps[0].run_fields()["timed_out"] is True


class TestFailurePolicy:
    async def test_continue_is_the_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("REACT_TOOL_ERROR_POLICY", raising=False)
        clock = Clock()
        bad = ScriptTool("bad", clock, read_only=True, fail_always=True, retries=0)
        slow = ScriptTool("slow", clock, read_only=True, delay=0.03)
        after = ScriptTool("after", clock, read_only=False)
        messages, steps = await _run(_agent(bad, slow, after), _calls("bad", "slow", "after"))
        assert [str(m.content) for m in messages][1:] == ["slow ok", "after ok"]
        assert not any(s.cancelled for s in steps)

    async def test_cancel_stops_running_calls_and_skips_the_rest(self) -> None:
        clock = Clock()
        bad = ScriptTool("bad", clock, read_only=True, fail_always=True, retries=0)
        slow = ScriptTool("slow", clock, read_only=True, delay=5)
        after = ScriptTool("after", clock, read_only=False)
        events = Events()
        messages, steps = await _run(
            _agent(bad, slow, after, policy="cancel"), _calls("bad", "slow", "after"), events
        )
        assert slow.cancelled is True
        assert after.calls == 0
        by_id = {m.tool_call_id: str(m.content) for m in messages}
        assert "RuntimeError: bad broke" in by_id["c1"]
        assert "'slow' was cancelled: 'bad' failed" in by_id["c2"]
        assert "'after' was not run: 'bad' failed" in by_id["c3"]
        assert [s.cancelled for s in steps] == [False, True, True]
        # Every call still has a start and an end.
        assert sorted(events.kinds()) == sorted(
            [("start", "c1"), ("start", "c2"), ("start", "c3"), ("done", "c1"), ("done", "c2"), ("done", "c3")]
        )
        assert steps[2].run_fields()["cancelled"] is True

    async def test_cancel_after_a_failed_write(self) -> None:
        clock = Clock()
        w = ScriptTool("w", clock, read_only=False, fail_always=True)
        r = ScriptTool("r", clock, read_only=True)
        messages, _ = await _run(_agent(w, r, policy="cancel"), _calls("w", "r"))
        assert r.calls == 0
        assert "was not run" in str(messages[1].content)

    async def test_an_outer_cancel_cancels_running_calls(self) -> None:
        clock = Clock()
        a = ScriptTool("a", clock, read_only=True, delay=5)
        b = ScriptTool("b", clock, read_only=True, delay=5)
        task = asyncio.create_task(_run(_agent(a, b), _calls("a", "b")))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0)
        assert a.cancelled and b.cancelled


class TestProgress:
    async def test_progress_reaches_on_iteration_for_its_call(self) -> None:
        clock = Clock()
        tool = ScriptTool("p", clock, read_only=True, progress=[("half", 0.5)])
        events = Events()
        await _run(_agent(tool), _calls("p"), events)
        assert [k for k, *_ in events.items] == ["start", "progress", "done"]
        progress = events.items[1][1]
        assert progress.tool_call_id == "c1" and progress.tool_name == "p"
        assert progress.progress == {"message": "half", "fraction": 0.5}

    async def test_progress_outside_a_call_does_nothing(self) -> None:
        report_progress("nobody listens", 0.1)

    async def test_a_report_after_the_call_ended_is_dropped(self) -> None:
        clock = Clock()
        saved: list[Any] = []

        class Leaky(ScriptTool):
            async def run(self, **kwargs: Any) -> str:
                from fim_one.core.tool.base import progress_reporter

                saved.append(progress_reporter())
                return "done"

        events = Events()
        await _run(_agent(Leaky("leak", clock, read_only=True)), _calls("leak"), events)
        saved[0]("too late", None)
        assert [k for k, *_ in events.items] == ["start", "done"]


class TestMCPDeclarations:
    def test_read_only_hint_marks_an_mcp_tool_read_only(self) -> None:
        from types import SimpleNamespace

        from fim_one.core.mcp.adapter import MCPToolAdapter
        from fim_one.core.mcp.client import _tool_def_from_mcp

        async def _call(name: str, args: dict[str, Any]) -> Any:
            return None

        hinted = SimpleNamespace(
            name="search",
            description="",
            input_schema={"type": "object"},
            annotations=SimpleNamespace(read_only_hint=True),
        )
        plain = SimpleNamespace(name="write", description="", input_schema={"type": "object"})
        assert MCPToolAdapter("srv", _tool_def_from_mcp(hinted), _call).read_only is True
        assert MCPToolAdapter("srv", _tool_def_from_mcp(plain), _call).read_only is False

    async def test_mcp_progress_is_passed_on_only_inside_a_watched_call(self) -> None:
        from types import SimpleNamespace

        from fim_one.core.mcp.adapter import MCPToolAdapter
        from fim_one.core.tool.base import reset_progress_reporter, set_progress_reporter

        seen: list[dict[str, Any]] = []

        async def _call(name: str, args: dict[str, Any], **kw: Any) -> Any:
            seen.append(kw)
            if "progress_callback" in kw:
                await kw["progress_callback"](2, 4, "halfway")
            return SimpleNamespace(content=[SimpleNamespace(text="ok")], is_error=False)

        adapter = MCPToolAdapter("srv", {"name": "t"}, _call)
        assert await adapter.run() == "ok"
        assert seen[-1] == {}

        reports: list[tuple[str | None, float | None]] = []
        token = set_progress_reporter(lambda m, f: reports.append((m, f)))
        try:
            assert await adapter.run() == "ok"
        finally:
            reset_progress_reporter(token)
        assert reports == [("halfway", 0.5)]


class TestDeclaredReadOnlyTools:
    def test_builtins_and_workspace_tools(self, tmp_path: Any) -> None:
        from fim_one.core.agent.workspace import AgentWorkspace
        from fim_one.core.agent.workspace_tools import (
            ListWorkspaceFilesTool,
            ReadWorkspaceFileTool,
            WriteHandoffTool,
        )
        from fim_one.core.tool.builtin.calculator import CalculatorTool
        from fim_one.core.tool.builtin.datetime_tool import DateTimeTool
        from fim_one.core.tool.builtin.shell_exec import ShellExecTool

        ws = AgentWorkspace("conv", base_dir=str(tmp_path))
        assert ReadWorkspaceFileTool(ws).read_only is True
        assert ListWorkspaceFilesTool(ws).read_only is True
        assert WriteHandoffTool(ws).read_only is False
        assert CalculatorTool().read_only is True
        assert DateTimeTool().read_only is True
        assert tp.is_read_only(ShellExecTool.__new__(ShellExecTool)) is False


class TestEventMapping:
    def test_progress_maps_to_tool_progress(self) -> None:
        from fim_one.core import conversation_events as ce

        react = ce.event_from_sse(
            "step",
            {"type": "iteration", "status": "progress", "tool_name": "t", "tool_call_id": "c1", "fraction": 0.5},
        )
        assert react is not None and react.type == ce.TOOL_PROGRESS
        assert react.payload == {"tool_name": "t", "tool_call_id": "c1", "fraction": 0.5}
        dag = ce.event_from_sse(
            "step_progress",
            {"event": "iteration", "type": "tool_call", "status": "progress", "step_id": "s", "tool_name": "t"},
        )
        assert dag is not None and dag.type == ce.TOOL_PROGRESS

    def test_recorder_names_the_source_of_a_progress_event(self) -> None:
        from fim_one.core import conversation_events as ce

        recorder = ce.TurnEventRecorder("conv")
        recorder.tool_source = lambda name: ce.TOOL_BUILTIN
        recorded: list[tuple[str, Any]] = []
        with patch.object(recorder, "record", lambda t, p=None: recorded.append((t, p))):
            recorder.observe_sse("step", {"type": "iteration", "status": "progress", "tool_name": "t"})
        assert recorded == [(ce.TOOL_PROGRESS, {"tool_name": "t", "tool_source": ce.TOOL_BUILTIN})]


class TestTraceProjection:
    def _ev(self, seq: int, type_: str, ms: int, payload: dict[str, Any]) -> Any:
        from datetime import UTC, datetime, timedelta
        from types import SimpleNamespace

        return SimpleNamespace(
            seq=seq,
            type=type_,
            turn_id="t",
            payload=payload,
            truncated=False,
            created_at=datetime(2026, 11, 17, tzinfo=UTC) + timedelta(milliseconds=ms),
        )

    def test_parallel_calls_of_one_tool_pair_by_id(self) -> None:
        from fim_one.core import conversation_events as ce
        from fim_one.web.services.turn_traces import project_turn

        base = {"iteration": 1, "tool_name": "search", "tool_source": ce.TOOL_BUILTIN}
        events = [
            self._ev(1, ce.TURN_STARTED, 0, {"mode": "react"}),
            self._ev(2, ce.TOOL_STARTED, 10, {**base, "tool_call_id": "a"}),
            self._ev(3, ce.TOOL_STARTED, 11, {**base, "tool_call_id": "b"}),
            self._ev(4, ce.TOOL_PROGRESS, 50, {**base, "tool_call_id": "a", "fraction": 0.5, "message": "half"}),
            # b finishes first, with a retry; a is cancelled later.
            self._ev(5, ce.TOOL_FINISHED, 100, {**base, "tool_call_id": "b", "observation": "B", "retries": 1, "result_chars": 1}),
            self._ev(
                6,
                ce.TOOL_FINISHED,
                900,
                {**base, "tool_call_id": "a", "error": "stopped", "cancelled": True, "timed_out": True},
            ),
            self._ev(7, ce.TURN_ENDED, 1000, {"reason": "completed"}),
        ]
        trace = project_turn(events, [], with_content=False)
        tools = [n for n in trace["nodes"] if n["kind"] == "tool"]
        a, b = tools
        assert a["duration_ms"] == 890 and b["duration_ms"] == 89
        assert b["status"] == "ok" and b["attrs"]["retries"] == 1 and b["attrs"]["result_chars"] == 1
        assert a["status"] == "cancelled" and a["attrs"]["cancelled"] is True
        assert a["attrs"]["timed_out"] is True
        assert a["attrs"]["progress"] == 0.5 and a["attrs"]["progress_events"] == 1
        # No text the call produced reaches someone other than the owner.
        assert "half" not in str(trace)
