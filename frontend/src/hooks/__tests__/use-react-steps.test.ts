import { describe, it, expect } from "vitest"
import { renderHook } from "@testing-library/react"
import { useReactSteps } from "@/hooks/use-react-steps"
import type { SSEMessage } from "@/hooks/use-sse"
import type { ReactStepEvent } from "@/types/api"

let ts = 1_000_000
function msg(event: string, data: unknown): SSEMessage {
  ts += 1000
  return { event, data, timestamp: ts } as SSEMessage
}

function stepsOf(items: { event: string; data: unknown }[]) {
  return items
    .filter(i => i.event === "step")
    .map(i => i.data as ReactStepEvent)
}

describe("useReactSteps dangling thinking rounds", () => {
  it("closes a gate round's thinking card when the next round starts", () => {
    // Gate turn: iteration 2 gets a thinking start but no done (the loop
    // continued — finish checklist / background wait), then iteration 3
    // starts. Iteration 2's card must not stay in "start" (spinner) state.
    const messages: SSEMessage[] = [
      msg("step", { type: "thinking", status: "start", iteration: 1 }),
      msg("step", { type: "thinking", status: "done", iteration: 1 }),
      msg("step", {
        type: "iteration",
        status: "start",
        iteration: 1,
        tool_name: "echo",
      }),
      msg("step", {
        type: "iteration",
        status: "done",
        iteration: 1,
        tool_name: "echo",
      }),
      msg("step", { type: "thinking", status: "start", iteration: 2 }),
      msg("step", { type: "thinking", status: "delta", content: "checking" }),
      // no thinking done for iteration 2 — gate turn
      msg("step", { type: "thinking", status: "start", iteration: 3 }),
    ]
    const { result } = renderHook(() => useReactSteps(messages, true))

    const thinking = stepsOf(result.current.items).filter(
      s => s.type === "thinking",
    )
    const iter2 = thinking.find(s => s.iteration === 2)
    const iter3 = thinking.find(s => s.iteration === 3)
    expect(iter2?.status).toBe("done")
    expect(iter2?.reasoning).toBe("checking")
    // The new round is the live one.
    expect(iter3?.status).toBe("start")
  })

  it("closes a dangling thinking card when the answer starts", () => {
    const messages: SSEMessage[] = [
      msg("step", { type: "thinking", status: "start", iteration: 1 }),
      // no done — handoff turn
      msg("step", { type: "answer", status: "start" }),
    ]
    const { result } = renderHook(() => useReactSteps(messages, true))

    const thinking = stepsOf(result.current.items).filter(
      s => s.type === "thinking",
    )
    expect(thinking[0]?.status).toBe("done")
  })

  it("leaves normally merged rounds untouched", () => {
    const messages: SSEMessage[] = [
      msg("step", { type: "thinking", status: "start", iteration: 1 }),
      msg("step", {
        type: "thinking",
        status: "done",
        iteration: 1,
        reasoning: "planned",
      }),
      msg("step", { type: "thinking", status: "start", iteration: 2 }),
    ]
    const { result } = renderHook(() => useReactSteps(messages, true))

    const thinking = stepsOf(result.current.items).filter(
      s => s.type === "thinking",
    )
    expect(thinking).toHaveLength(2)
    expect(thinking[0]?.status).toBe("done")
    expect(thinking[0]?.reasoning).toBe("planned")
    expect(thinking[1]?.status).toBe("start")
  })
})

describe("useReactSteps calls that run side by side", () => {
  it("pairs each end with its own start by call id and shows progress on the running one", () => {
    const messages: SSEMessage[] = [
      msg("step", { type: "thinking", status: "start", iteration: 1 }),
      msg("step", { type: "thinking", status: "done", iteration: 1 }),
      msg("step", { type: "iteration", status: "start", iteration: 1, tool_name: "search", tool_call_id: "a" }),
      msg("step", { type: "iteration", status: "start", iteration: 1, tool_name: "search", tool_call_id: "b" }),
      msg("step", { type: "iteration", status: "progress", iteration: 1, tool_name: "search", tool_call_id: "a", message: "page 2", fraction: 0.5 }),
      // b ends first.
      msg("step", { type: "iteration", status: "done", iteration: 1, tool_name: "search", tool_call_id: "b", observation: "B", iter_elapsed: 0.2, retries: 1 }),
    ]
    const { result } = renderHook(() => useReactSteps(messages, true))
    const calls = stepsOf(result.current.items).filter(s => s.type === "iteration")
    expect(calls).toHaveLength(2)
    const [a, b] = calls
    expect(a.tool_call_id).toBe("a")
    expect(a.status).toBe("start")
    expect(a.message).toBe("page 2")
    expect(a.fraction).toBe(0.5)
    expect(b.status).toBe("done")
    expect(b.observation).toBe("B")
    expect(b.retries).toBe(1)
  })

  it("still pairs events without a call id by tool name", () => {
    const messages: SSEMessage[] = [
      msg("step", { type: "iteration", status: "start", iteration: 1, tool_name: "echo" }),
      msg("step", { type: "iteration", status: "done", iteration: 1, tool_name: "echo", observation: "hi" }),
    ]
    const { result } = renderHook(() => useReactSteps(messages, true))
    const calls = stepsOf(result.current.items).filter(s => s.type === "iteration")
    expect(calls).toHaveLength(1)
    expect(calls[0].status).toBe("done")
  })
})
