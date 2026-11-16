import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import { NextIntlClientProvider } from "next-intl"

import kb from "../../../../messages/en/kb.json"
import common from "../../../../messages/en/common.json"
import errors from "../../../../messages/en/errors.json"
import { KBOverviewPanel, ringLayout } from "@/components/kb/kb-overview"
import type { KBOverviewState } from "@/types/kb"

const api = vi.hoisted(() => ({ getOverview: vi.fn(), generateOverview: vi.fn() }))
const toast = vi.hoisted(() => ({ error: vi.fn(), success: vi.fn() }))

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  kbApi: api,
}))
vi.mock("sonner", () => ({ toast }))
vi.mock("@/contexts/auth-context", () => ({
  useAuth: () => ({ user: { timezone: "UTC" } }),
}))

const limits = {
  max_documents: 50,
  chars_per_document: 1500,
  keywords_per_document: 8,
  links_per_document: 5,
}

const empty = (ready = 3): KBOverviewState => ({
  overview: null,
  ready_documents: ready,
  generating: false,
  limits,
})

const generated = (over: Partial<NonNullable<KBOverviewState["overview"]>> = {}): KBOverviewState => ({
  ready_documents: 3,
  generating: false,
  limits,
  overview: {
    summary: "Covers leave and pay.\nSecond paragraph.",
    documents: [
      { id: "d1", filename: "leave.md", summary: "Leave rules.", keywords: ["HR", "Leave"] },
      { id: "d2", filename: "pay.md", summary: "Pay dates.", keywords: ["HR", "Payroll"] },
      { id: "d3", filename: "parking.md", summary: "", keywords: [] },
    ],
    links: [{ source: "d1", target: "d2", shared: ["HR"] }],
    documents_used: 3,
    documents_total: 3,
    model: "fast-model",
    generated_at: "2026-11-17T08:00:00+00:00",
    ...over,
  },
})

async function apiError(status: number, code: string) {
  const { ApiError } = await vi.importActual<typeof import("@/lib/api")>("@/lib/api")
  return new ApiError(status, code, code)
}

function renderPanel() {
  return render(
    <NextIntlClientProvider locale="en" messages={{ kb, common, errors }} timeZone="UTC">
      <KBOverviewPanel kbId="kb1" />
    </NextIntlClientProvider>,
  )
}

beforeEach(() => {
  vi.clearAllMocks()
  api.getOverview.mockResolvedValue(empty())
  api.generateOverview.mockResolvedValue(generated())
})

afterEach(cleanup)

describe("ringLayout", () => {
  it("keeps the nodes inside the drawing and apart from each other", () => {
    for (const count of [1, 2, 10, 50]) {
      const { size, points } = ringLayout(count)
      expect(points).toHaveLength(count)
      for (const p of points) {
        expect(p.x).toBeGreaterThan(13)
        expect(p.y).toBeGreaterThan(13)
        expect(p.x).toBeLessThan(size - 13)
        expect(p.y).toBeLessThan(size - 13)
      }
      if (count > 1) {
        const gap = Math.hypot(points[0].x - points[1].x, points[0].y - points[1].y)
        expect(gap).toBeGreaterThan(26)
      }
    }
  })
})

describe("KBOverviewPanel", () => {
  it("explains the limits and offers to generate when there is none", async () => {
    renderPanel()

    expect(await screen.findByText("No overview yet")).toBeTruthy()
    expect(screen.getByText(/up to 50 documents/)).toBeTruthy()
    expect(screen.getByText(/first 1500 characters/)).toBeTruthy()
    expect(screen.getByRole("button", { name: "Generate overview" })).toBeTruthy()
    expect(api.generateOverview).not.toHaveBeenCalled()
  })

  it("generates on request and shows the summary, the index and the link map", async () => {
    renderPanel()
    fireEvent.click(await screen.findByRole("button", { name: "Generate overview" }))

    expect(await screen.findByText(/Covers leave and pay\./)).toBeTruthy()
    expect(api.generateOverview).toHaveBeenCalledWith("kb1")
    expect(toast.success).toHaveBeenCalledWith("Overview generated")
    expect(screen.getByText(/from 3 of 3 documents/)).toBeTruthy()
    expect(screen.getByText(/Model: fast-model/)).toBeTruthy()
    expect(screen.getByText("leave.md", { selector: "span" })).toBeTruthy()
    expect(screen.getByText("Leave rules.")).toBeTruthy()
    expect(screen.getByText("Payroll")).toBeTruthy()
    expect(screen.getByText("No description was produced for this document.")).toBeTruthy()
    expect(screen.getByText("#2 pay.md: HR")).toBeTruthy()
    expect(screen.getByText("#1 leave.md: HR")).toBeTruthy()

    const graph = screen.getByTestId("kb-overview-graph")
    expect(graph.querySelectorAll("line")).toHaveLength(1)
    expect(within(graph).getAllByRole("button")).toHaveLength(3)
    expect(screen.getByRole("button", { name: "Regenerate" })).toBeTruthy()
  })

  it("highlights a document selected on the map", async () => {
    api.getOverview.mockResolvedValue(generated())
    renderPanel()

    const node = await screen.findByRole("button", { name: "Document 1: leave.md" })
    expect(node.getAttribute("aria-pressed")).toBe("false")
    fireEvent.click(node)
    expect(node.getAttribute("aria-pressed")).toBe("true")
    fireEvent.keyDown(node, { key: "Enter" })
    expect(node.getAttribute("aria-pressed")).toBe("false")
  })

  it("says so when no two documents are linked", async () => {
    api.getOverview.mockResolvedValue(generated({ links: [] }))
    renderPanel()

    expect(await screen.findByText(/No links/)).toBeTruthy()
    expect(screen.queryByTestId("kb-overview-graph")).toBeNull()
  })

  it("tells the user the quota is used up and keeps the overview", async () => {
    api.getOverview.mockResolvedValue(generated())
    api.generateOverview.mockRejectedValue(await apiError(429, "token_quota_exceeded"))
    renderPanel()

    fireEvent.click(await screen.findByRole("button", { name: "Regenerate" }))

    expect((await screen.findByRole("alert")).textContent).toMatch(/token quota is used up/)
    expect(toast.error).toHaveBeenCalledWith("Token quota exceeded.")
    expect(screen.getByText(/Covers leave and pay\./)).toBeTruthy()
  })

  it("reports another failure with a toast only", async () => {
    api.generateOverview.mockRejectedValue(await apiError(502, "kb_overview_failed"))
    renderPanel()

    fireEvent.click(await screen.findByRole("button", { name: "Generate overview" }))

    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith("The overview could not be generated. Try again."),
    )
    expect(screen.queryByRole("alert")).toBeNull()
    expect(screen.getByText("No overview yet")).toBeTruthy()
  })

  it("shows a generation started elsewhere as under way and picks up its result", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    try {
      api.getOverview
        .mockResolvedValueOnce({ ...empty(), generating: true })
        .mockResolvedValue(generated())
      renderPanel()

      expect((await screen.findByRole("status")).textContent).toMatch(/is being generated/)
      const button = screen.getByRole("button", { name: "Generating…" }) as HTMLButtonElement
      expect(button.disabled).toBe(true)
      expect(api.generateOverview).not.toHaveBeenCalled()

      await vi.advanceTimersByTimeAsync(5000)

      expect(await screen.findByText(/Covers leave and pay\./)).toBeTruthy()
      expect(screen.queryByRole("status")).toBeNull()
      expect((screen.getByRole("button", { name: "Regenerate" }) as HTMLButtonElement).disabled).toBe(
        false,
      )
    } finally {
      vi.useRealTimers()
    }
  })

  it("shows it as under way when another generation got there first", async () => {
    api.generateOverview.mockRejectedValue(await apiError(409, "kb_overview_in_progress"))
    renderPanel()

    fireEvent.click(await screen.findByRole("button", { name: "Generate overview" }))

    expect((await screen.findByRole("status")).textContent).toMatch(/is being generated/)
    expect(toast.error).toHaveBeenCalledWith(
      "An overview of this knowledge base is already being generated.",
    )
    expect((screen.getByRole("button", { name: "Generating…" }) as HTMLButtonElement).disabled).toBe(
      true,
    )
  })

  it("cannot generate without processed documents", async () => {
    api.getOverview.mockResolvedValue(empty(0))
    renderPanel()

    const button = await screen.findByRole("button", { name: "Generate overview" })
    expect((button as HTMLButtonElement).disabled).toBe(true)
    expect(screen.getByText(/Add documents and wait/)).toBeTruthy()
  })

  it("points out that the knowledge base changed since the overview was made", async () => {
    api.getOverview.mockResolvedValue({ ...generated(), ready_documents: 5 })
    renderPanel()

    expect(await screen.findByText(/now has 5 processed documents/)).toBeTruthy()
  })

  it("offers a retry when the overview cannot be loaded", async () => {
    api.getOverview.mockRejectedValueOnce(new Error("boom"))
    renderPanel()

    expect(await screen.findByText("The overview could not be loaded.")).toBeTruthy()
    fireEvent.click(screen.getByRole("button", { name: "Retry" }))
    expect(await screen.findByText("No overview yet")).toBeTruthy()
  })
})
