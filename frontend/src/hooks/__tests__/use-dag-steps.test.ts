import { describe, it, expect } from "vitest"
import { renderHook } from "@testing-library/react"
import { useDagSteps } from "@/hooks/use-dag-steps"
import type { SSEMessage } from "@/hooks/use-sse"

let ts = 1_000_000
function msg(event: string, data: unknown): SSEMessage {
  ts += 1000
  return { event, data, timestamp: ts } as SSEMessage
}

function confirmation(id: string) {
  return {
    type: "awaiting_confirmation",
    confirmation_id: id,
    tool_name: "oa__pay",
    arguments: { amount: 5 },
    timeout_at: "2030-01-01T00:00:00+00:00",
    agent_id: "",
    mode: "inline",
    channel_label: "",
    approver_scope: "initiator",
  }
}

describe("useDagSteps approval requests", () => {
  it("collects awaiting_confirmation events so the DAG view can render their cards", () => {
    const messages: SSEMessage[] = [
      msg("phase", { name: "planning", status: "start" }),
      msg("awaiting_confirmation", confirmation("c-1")),
      msg("awaiting_confirmation", confirmation("c-2")),
    ]
    const { result } = renderHook(() => useDagSteps(messages, true))

    expect(result.current.confirmationEvents.map((c) => c.confirmation_id)).toEqual(["c-1", "c-2"])
    // The payload is passed through as the backend sent it.
    expect(result.current.confirmationEvents[0]).toEqual(confirmation("c-1"))
  })

  it("keeps one entry per request when a resumed stream replays the event", () => {
    const messages: SSEMessage[] = [
      msg("awaiting_confirmation", confirmation("c-1")),
      msg("resume_done", {}),
      msg("awaiting_confirmation", confirmation("c-1")),
    ]
    const { result } = renderHook(() => useDagSteps(messages, true))

    expect(result.current.confirmationEvents).toHaveLength(1)
  })

  it("has none in a turn that asked for nothing", () => {
    const { result } = renderHook(() =>
      useDagSteps([msg("phase", { name: "planning", status: "start" })], true),
    )
    expect(result.current.confirmationEvents).toEqual([])
  })
})

describe("useDagSteps calls that run side by side", () => {
  it("pairs each end with its own start by call id and keeps the latest progress", () => {
    const messages: SSEMessage[] = [
      msg("phase", { name: "planning", status: "done", steps: [{ id: "s1", task: "t", dependencies: [] }] }),
      msg("step_progress", { step_id: "s1", event: "started" }),
      msg("step_progress", { step_id: "s1", event: "iteration", type: "tool_call", status: "start", iteration: 1, tool_name: "search", tool_call_id: "a" }),
      msg("step_progress", { step_id: "s1", event: "iteration", type: "tool_call", status: "start", iteration: 1, tool_name: "search", tool_call_id: "b" }),
      msg("step_progress", { step_id: "s1", event: "iteration", type: "tool_call", status: "progress", iteration: 1, tool_name: "search", tool_call_id: "a", fraction: 0.25 }),
      msg("step_progress", { step_id: "s1", event: "iteration", type: "tool_call", status: "done", iteration: 1, tool_name: "search", tool_call_id: "b", observation: "B", timed_out: true }),
    ]
    const { result } = renderHook(() => useDagSteps(messages, true))
    const step = result.current.stepStates.find((s) => s.step_id === "s1")
    expect(step?.iterations).toHaveLength(2)
    const [a, b] = step!.iterations
    expect(a.loading).toBe(true)
    expect(a.progressFraction).toBe(0.25)
    expect(b.loading).toBe(false)
    expect(b.observation).toBe("B")
    expect(b.timedOut).toBe(true)
  })
})
