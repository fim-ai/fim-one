import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest"
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { NextIntlClientProvider } from "next-intl"

import traces from "../../../../messages/en/traces.json"
import common from "../../../../messages/en/common.json"
import errors from "../../../../messages/en/errors.json"
import workflows from "../../../../messages/en/workflows.json"
import { TurnTraceView } from "@/components/traces/turn-trace-view"
import { TurnTraceLoader } from "@/components/traces/turn-trace-sheet"
import {
  DEFAULT_FILTERS,
  TurnListPanel,
  filtersFromParams,
  filtersToParams,
  filtersToQuery,
} from "@/components/traces/turn-list-panel"
import type { TraceNode, TurnTrace } from "@/types/trace"

const api = vi.hoisted(() => ({ apiFetch: vi.fn() }))
const toast = vi.hoisted(() => ({ error: vi.fn(), success: vi.fn() }))

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  apiFetch: api.apiFetch,
}))
vi.mock("sonner", () => ({ toast }))
vi.mock("@/contexts/auth-context", () => ({
  useAuth: () => ({ user: { timezone: "UTC" } }),
}))

const node = (over: Partial<TraceNode>): TraceNode => ({
  id: "n",
  kind: "model",
  name: "model",
  label: null,
  status: "ok",
  started_at: "2026-11-17T10:00:00+00:00",
  ended_at: "2026-11-17T10:00:01+00:00",
  offset_ms: 0,
  duration_ms: 1000,
  instant: false,
  attrs: {},
  input: null,
  output: null,
  error: null,
  children: [],
  ...over,
})

const trace = (over: Partial<TurnTrace> = {}): TurnTrace => ({
  conversation_id: "c1",
  turn_id: "t1",
  mode: "react",
  agent_id: null,
  started_at: "2026-11-17T10:00:00+00:00",
  ended_at: "2026-11-17T10:00:04+00:00",
  duration_ms: 4000,
  outcome: "completed",
  closed_because: null,
  event_count: 12,
  events_truncated: false,
  max_events: 2000,
  content_included: true,
  query: "what is up",
  counts: { model_steps: 2, plan_steps: 0, tool_calls: 2, tool_errors: 1, errors: 0, waits: 0 },
  breakdown: { model_ms: 2000, tool_ms: 1000, wait_ms: 0, answer_ms: 1000 },
  usage: {
    total_tokens: 1234,
    rows: [
      {
        model: "gpt-x",
        entry: "chat",
        prompt_tokens: 1000,
        completion_tokens: 234,
        cache_read_tokens: null,
        cache_creation_tokens: null,
        total_tokens: 1234,
        estimated: false,
      },
    ],
  },
  nodes: [
    node({ id: "model-3", attrs: { iteration: 1 }, output: "my reasoning" }),
    node({
      id: "tool-5",
      kind: "tool",
      name: "lookup",
      offset_ms: 1000,
      input: { q: "hello" },
      output: "found it",
    }),
    node({
      id: "tool-8",
      kind: "tool",
      name: "fetch",
      status: "error",
      offset_ms: 2000,
      error: "connection refused",
    }),
    node({ id: "answer-9", kind: "answer", name: "answer", offset_ms: 3000, output: "the answer" }),
  ],
  ...over,
})

function wrap(ui: React.ReactNode) {
  return render(
    <NextIntlClientProvider locale="en" messages={{ traces, common, errors, workflows }} timeZone="UTC">
      {ui}
    </NextIntlClientProvider>,
  )
}

beforeAll(() => {
  class ResizeObserverStub {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub)
})

beforeEach(() => {
  vi.clearAllMocks()
})

afterEach(() => cleanup())

describe("TurnTraceView", () => {
  it("shows totals, tokens, the time shares and marks the failed node", () => {
    wrap(<TurnTraceView trace={trace()} />)
    expect(screen.getByText("4.0s")).toBeTruthy()
    expect(screen.getByText("Completed")).toBeTruthy()
    expect(screen.getAllByText("1,234").length).toBeGreaterThan(0)
    expect(screen.getByText("1 failed")).toBeTruthy()
    expect(screen.getByText(/50%/)).toBeTruthy() // models: 2000 of 4000 ms
    const rows = screen.getAllByTestId("trace-row")
    expect(rows).toHaveLength(4)
    expect(rows.filter((r) => r.dataset.failed === "true")).toHaveLength(1)
    expect(rows[2].textContent).toContain("fetch")
  })

  it("opens a node to show its previews", () => {
    wrap(<TurnTraceView trace={trace()} />)
    expect(screen.queryByText("found it")).toBeNull()
    fireEvent.click(screen.getByText("lookup"))
    expect(screen.getByText("found it")).toBeTruthy()
    fireEvent.click(screen.getByRole("button", { name: "Input" }))
    expect(screen.getByText(/"q": "hello"/)).toBeTruthy()
  })

  it("says why the platform closed a turn", () => {
    wrap(<TurnTraceView trace={trace({ outcome: "interrupted", closed_because: "server_stopped" })} />)
    expect(screen.getByText(traces.closed_server_stopped)).toBeTruthy()
    expect(screen.getByText("Interrupted")).toBeTruthy()
  })

  it("says no data when the ledger has no rows for the turn", () => {
    wrap(<TurnTraceView trace={trace({ usage: null })} />)
    expect(screen.getAllByText("No data").length).toBe(2)
  })

  it("tells an administrator the content is left out, and that a long turn was cut", () => {
    wrap(
      <TurnTraceView
        trace={trace({ content_included: false, query: null, events_truncated: true })}
      />,
    )
    expect(screen.getByText(traces.contentHidden)).toBeTruthy()
    expect(screen.getByText(/more than 2000 events/)).toBeTruthy()
    expect(screen.queryByText(traces.query)).toBeNull()
  })
})

describe("TurnTraceLoader", () => {
  it("finds the owner's turn by its assistant message", async () => {
    api.apiFetch.mockImplementation(async (url: string) => {
      if (url === "/api/conversations/c1/turns?message_id=m1") {
        return { data: { items: [{ turn_id: "t9", message_ids: ["m1"] }] } }
      }
      if (url === "/api/conversations/c1/turns/t9") return { data: trace() }
      throw new Error(url)
    })
    wrap(<TurnTraceLoader source={{ kind: "message", conversationId: "c1", messageId: "m1" }} />)
    await waitFor(() => expect(screen.getAllByTestId("trace-row")).toHaveLength(4))
  })

  it("reports a failed load with a toast as well as in place", async () => {
    const { ApiError } = await import("@/lib/api")
    api.apiFetch.mockRejectedValue(new ApiError(500, "boom"))
    wrap(<TurnTraceLoader source={{ kind: "url", url: "/api/admin/traces/c/t" }} />)
    await waitFor(() => expect(screen.getByRole("alert")).toBeTruthy())
    expect(toast.error).toHaveBeenCalledTimes(1)
  })

  it("says the turn has no trace when no turn wrote the message", async () => {
    api.apiFetch.mockResolvedValue({ data: { items: [] } })
    wrap(<TurnTraceLoader source={{ kind: "message", conversationId: "c1", messageId: "old" }} />)
    await waitFor(() => expect(screen.getByText(traces.noTrace)).toBeTruthy())
  })
})

describe("turn list filters", () => {
  it("round-trip through the address and become the endpoint's query", () => {
    const filters = { ...DEFAULT_FILTERS, days: "30" as const, user: " ann ", errors: "only" as const, minDuration: "5000" as const, page: 2 }
    const params = filtersToParams(filters, new URLSearchParams("tab=traces"))
    expect(params.toString()).toBe("tab=traces&days=30&user=ann&errors=only&min=5000&page=2")
    expect(filtersFromParams(params)).toEqual({ ...filters, user: "ann" })
    expect(filtersToQuery(filters)).toBe("days=30&page=2&size=50&user=ann&errored=true&min_duration_ms=5000")
    expect(filtersToParams(DEFAULT_FILTERS, new URLSearchParams("tab=traces")).toString()).toBe("tab=traces")
    expect(filtersFromParams(new URLSearchParams("days=999&errors=x&page=-1"))).toEqual(DEFAULT_FILTERS)
  })

  it("lists turns with a row menu that opens the trace", async () => {
    api.apiFetch.mockResolvedValue({
      items: [
        {
          conversation_id: null,
          turn_id: "t1",
          started_at: "2026-11-17T10:00:00+00:00",
          ended_at: "2026-11-17T10:00:04+00:00",
          duration_ms: 4000,
          mode: "react",
          outcome: "failed",
          user_id: null,
          agent_id: "a1",
          model_steps: 2,
          plan_steps: 0,
          tool_calls: 3,
          tool_errors: 1,
          errored: true,
          total_tokens: null,
          user_label: null,
          agent_name: "Helper",
        },
      ],
      total: 10000,
      total_capped: true,
      pages: 200,
    })
    const onSelect = vi.fn()
    wrap(
      <TurnListPanel
        listUrl="/api/orgs/o1/traces"
        traceUrl={() => "/x"}
        filters={DEFAULT_FILTERS}
        onFiltersChange={() => {}}
        selected={null}
        onSelect={onSelect}
        description="d"
      />,
    )
    await waitFor(() => expect(screen.getAllByTestId("turn-row")).toHaveLength(1))
    expect(api.apiFetch).toHaveBeenCalledWith("/api/orgs/o1/traces?days=7&page=1&size=50")
    expect(screen.getByText("Not a member")).toBeTruthy()
    expect(screen.getByText("More than 10,000 turns")).toBeTruthy()
    expect(screen.getByText("No data")).toBeTruthy()
    expect(screen.getByText("Failed")).toBeTruthy()
  })
})
