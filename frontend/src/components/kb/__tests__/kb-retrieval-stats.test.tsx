import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest"
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { NextIntlClientProvider } from "next-intl"

import kb from "../../../../messages/en/kb.json"
import common from "../../../../messages/en/common.json"
import errors from "../../../../messages/en/errors.json"
import {
  KBRetrievalStatsPanel,
  statsRangeFromParam,
} from "@/components/kb/kb-retrieval-stats"
import type { KBRetrievalStats } from "@/types/kb"

const api = vi.hoisted(() => ({ retrievalStats: vi.fn() }))
const nav = vi.hoisted(() => ({ replace: vi.fn(), search: "tab=stats" }))
const toast = vi.hoisted(() => ({ error: vi.fn(), success: vi.fn() }))

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  kbApi: api,
}))
vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: nav.replace }),
  usePathname: () => "/kb/kb1",
  useSearchParams: () => new URLSearchParams(nav.search),
}))
vi.mock("sonner", () => ({ toast }))
vi.mock("@/contexts/auth-context", () => ({
  useAuth: () => ({ user: { timezone: "UTC" } }),
}))

const stats = (over: Partial<KBRetrievalStats> = {}): KBRetrievalStats => ({
  days: 30,
  total: 4,
  zero_hits: 3,
  zero_hit_rate: 0.75,
  zero_hit_min_score: 0.3,
  query_max_chars: 500,
  zero_hit_queries_limit: 20,
  retention_days: 90,
  daily: [
    { date: "2026-11-16", total: 1, zero_hits: 1 },
    { date: "2026-11-17", total: 3, zero_hits: 2 },
  ],
  by_entry: [
    { entry: "agent", total: 3, zero_hits: 2 },
    { entry: "kb_test", total: 1, zero_hits: 1 },
  ],
  by_score_source: [
    { score_source: "rerank", total: 3 },
    { score_source: "hybrid", total: 1 },
  ],
  zero_hit_queries: [
    { query: "parking permit", count: 2, last_at: "2026-11-17T12:00:00+00:00" },
    { query: "canteen hours", count: 1, last_at: "2026-11-16T08:00:00+00:00" },
  ],
  ...over,
})

function renderPanel() {
  return render(
    <NextIntlClientProvider locale="en" messages={{ kb, common, errors }} timeZone="UTC">
      <KBRetrievalStatsPanel kbId="kb1" />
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
  nav.search = "tab=stats"
  api.retrievalStats.mockResolvedValue(stats())
})

afterEach(cleanup)

describe("statsRangeFromParam", () => {
  it("accepts the offered periods and falls back to 30 days", () => {
    expect(statsRangeFromParam("7")).toBe(7)
    expect(statsRangeFromParam("90")).toBe(90)
    expect(statsRangeFromParam(null)).toBe(30)
    expect(statsRangeFromParam("12")).toBe(30)
    expect(statsRangeFromParam("abc")).toBe(30)
  })
})

describe("KBRetrievalStatsPanel", () => {
  it("shows the counts, the rate, the sources and the zero-hit searches", async () => {
    renderPanel()

    expect(await screen.findByText("75.0%")).toBeTruthy()
    expect(api.retrievalStats).toHaveBeenCalledWith("kb1", 30)
    expect(screen.getByText("Searches").nextElementSibling?.textContent).toBe("4")
    expect(screen.getAllByText("Zero-hit searches")[0].nextElementSibling?.textContent).toBe("3")
    expect(screen.getByText("Agent tools")).toBeTruthy()
    expect(screen.getByText("3 searches, 2 zero-hit")).toBeTruthy()
    expect(screen.getByText("Retrieval test")).toBeTruthy()
    expect(screen.getByText("parking permit")).toBeTruthy()
    expect(screen.getByText("canteen hours")).toBeTruthy()
    expect(screen.getByText(/a reranker scored the results and the best one is below 0.3/)).toBeTruthy()
    expect(screen.queryByTestId("kb-stats-no-reranker")).toBeNull()
    expect(screen.getByText(/cut at 500 characters/)).toBeTruthy()
    expect(screen.getByText(/Only your own searches in the retrieval test and the KB Assistant/)).toBeTruthy()
    expect(screen.getByText(/deleted after 90 days/)).toBeTruthy()
    expect(screen.getByTestId("kb-stats-trend")).toBeTruthy()
  })

  it("explains the zero-hit count when no search was scored by a reranker", async () => {
    api.retrievalStats.mockResolvedValue(
      stats({ by_score_source: [{ score_source: "hybrid", total: 3 }, { score_source: "fts", total: 1 }] }),
    )
    renderPanel()

    expect((await screen.findByTestId("kb-stats-no-reranker")).textContent).toMatch(
      /only searches that returned nothing count as zero-hits/,
    )
  })

  it("reads the period from the URL", async () => {
    nav.search = "tab=stats&days=7"
    renderPanel()
    await waitFor(() => expect(api.retrievalStats).toHaveBeenCalledWith("kb1", 7))
  })

  it("says so when nothing was searched, without a rate", async () => {
    api.retrievalStats.mockResolvedValue(
      stats({
        total: 0,
        zero_hits: 0,
        zero_hit_rate: 0,
        by_entry: [],
        by_score_source: [],
        zero_hit_queries: [],
      }),
    )
    renderPanel()

    expect(await screen.findByText("No searches in this period.")).toBeTruthy()
    expect(screen.getByText("No zero-hit searches in this period.")).toBeTruthy()
    expect(screen.getByText("Zero-hit rate").nextElementSibling?.textContent).toBe("–")
    expect(screen.queryByTestId("kb-stats-trend")).toBeNull()
    expect(screen.queryByTestId("kb-stats-no-reranker")).toBeNull()
  })

  it("reports a failed load with a toast and lets the user retry", async () => {
    api.retrievalStats.mockRejectedValueOnce(new Error("boom"))
    renderPanel()

    expect(await screen.findByText("Retrieval statistics could not be loaded.")).toBeTruthy()
    expect(toast.error).toHaveBeenCalledWith("boom")

    fireEvent.click(screen.getByRole("button", { name: "Retry" }))
    expect(await screen.findByText("75.0%")).toBeTruthy()
    expect(api.retrievalStats).toHaveBeenCalledTimes(2)
  })

  it("shows the chosen period when an earlier period's answer arrives last", async () => {
    let answer90!: (value: KBRetrievalStats) => void
    api.retrievalStats.mockImplementation((_id: string, days: number) =>
      days === 90
        ? new Promise((resolve) => { answer90 = resolve })
        : Promise.resolve(stats({ total: 7 })),
    )
    const messages = { kb, common, errors }
    const ui = () => (
      <NextIntlClientProvider locale="en" messages={messages} timeZone="UTC">
        <KBRetrievalStatsPanel kbId="kb1" />
      </NextIntlClientProvider>
    )
    const total = () => screen.getByText("Searches").nextElementSibling?.textContent
    nav.search = "tab=stats&days=90"
    const { rerender } = render(ui())
    nav.search = "tab=stats&days=7"
    rerender(ui())
    await waitFor(() => expect(total()).toBe("7"))
    await act(async () => answer90(stats({ total: 900 })))
    expect(total()).toBe("7")
  })
})
