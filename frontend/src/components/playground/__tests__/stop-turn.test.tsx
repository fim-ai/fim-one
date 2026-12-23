import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest"
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { NextIntlClientProvider } from "next-intl"

import playground from "../../../../messages/en/playground.json"
import common from "../../../../messages/en/common.json"
import errors from "../../../../messages/en/errors.json"
import { ApiError } from "@/lib/api"
import { PlaygroundPage } from "@/components/playground/playground-page"

/**
 * Stop asks the server, whose record then says the turn was stopped, and
 * closes the stream after the answer. A server that fails or is slow does
 * not keep the stream open.
 */

const sse = vi.hoisted(() => ({
  start: vi.fn(),
  reset: vi.fn(),
  abort: vi.fn(),
  follow: vi.fn(),
  running: true,
  turn: "t1" as string | null,
}))
const stopTurn = vi.hoisted(() => vi.fn())
const conv = vi.hoisted(() => ({
  create: vi.fn(),
  delete: vi.fn(),
  clearActive: vi.fn(),
  select: vi.fn(),
}))
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), info: vi.fn() }))
// What the conversation context reports as active.
const active = vi.hoisted(() => ({
  id: null as string | null,
  turn: null as { running: boolean; turn: { turn_id: string; mode: string } } | null,
}))

vi.mock("sonner", () => ({ toast }))
vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
  usePathname: () => "/new",
}))
vi.mock("@/contexts/auth-context", () => ({
  useAuth: () => ({ user: { id: "u1", username: "u" }, isLoading: false }),
}))
vi.mock("@/contexts/conversation-context", () => ({
  useConversation: () => ({
    activeConversation: active.turn ? { id: active.id, messages: [] } : null,
    activeId: active.id,
    createConversation: conv.create,
    deleteConversation: conv.delete,
    selectConversation: conv.select,
    reconcileActiveDetail: vi.fn(),
    animateTitle: vi.fn(),
    clearActive: conv.clearActive,
  }),
}))
vi.mock("@/hooks/use-sse-resume", () => ({
  useSseResume: () => ({
    messages: [],
    isRunning: sse.running,
    isError: false,
    start: sse.start,
    follow: sse.follow,
    currentTurnId: () => sse.turn,
    reset: sse.reset,
    abort: sse.abort,
    resumeState: "idle",
    resumeAttempt: 0,
  }),
}))
vi.mock("@/lib/api", async (importOriginal) => {
  const real = await importOriginal<typeof import("@/lib/api")>()
  const empty = () => Promise.resolve({ items: [], total: 0, data: [] })
  return {
    ...real,
    agentApi: { ...real.agentApi, list: empty, get: () => Promise.reject(new Error("none")) },
    modelApi: new Proxy({}, { get: () => empty }),
    chatApi: new Proxy({}, {
      get: (_, name) => name === "stopTurn" ? stopTurn
        : name === "activeTurn" ? () => Promise.resolve(active.turn ?? { running: false, turn: null })
        : () => Promise.resolve(null),
    }),
  }
})

function show() {
  const page = () => (
    <NextIntlClientProvider locale="en" messages={{ playground, common, errors }} timeZone="UTC">
      <PlaygroundPage />
    </NextIntlClientProvider>
  )
  const view = render(page())
  return () => view.rerender(page())
}

beforeAll(() => {
  class ResizeObserverStub {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub)
  Element.prototype.scrollIntoView = vi.fn()
  vi.stubGlobal(
    "matchMedia",
    (query: string) => ({
      matches: false, media: query, onchange: null,
      addListener: vi.fn(), removeListener: vi.fn(),
      addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
    }),
  )
})

beforeEach(() => {
  vi.clearAllMocks()
  active.id = "c1"
  active.turn = null
  sse.turn = "t1"
  sse.running = true
})
afterEach(() => {
  vi.useRealTimers()
  cleanup()
})

async function stop() {
  show()
  fireEvent.click(await screen.findByRole("button", { name: /stop/i }))
}

describe("Stop", () => {
  it("closes the stream once the server has answered", async () => {
    let answer = () => {}
    stopTurn.mockReturnValue(new Promise<void>((resolve) => { answer = resolve }))
    await stop()
    expect(stopTurn).toHaveBeenCalledWith("c1", "t1")
    expect(sse.abort).not.toHaveBeenCalled()
    await act(async () => answer())
    await waitFor(() => expect(sse.abort).toHaveBeenCalledTimes(1))
  })

  it("closes the stream when the request fails", async () => {
    stopTurn.mockRejectedValue(new Error("down"))
    await stop()
    await waitFor(() => expect(sse.abort).toHaveBeenCalledTimes(1))
  })

  it("leaves the next message's stream alone", async () => {
    let answer = () => {}
    stopTurn.mockReturnValue(new Promise<void>((resolve) => { answer = resolve }))
    await stop()
    sse.turn = "t2"
    await act(async () => answer())
    expect(sse.abort).not.toHaveBeenCalled()
  })

  it("asks for a turn that has no id yet by its conversation", async () => {
    sse.turn = null
    stopTurn.mockImplementation(async () => { sse.turn = "t1" })
    await stop()
    expect(stopTurn).toHaveBeenCalledWith("c1", undefined)
    await waitFor(() => expect(sse.abort).toHaveBeenCalledTimes(1))
  })

  it("asks again for a turn it followed and that has no id yet", async () => {
    sse.turn = null
    active.turn = { running: true, turn: { turn_id: "t9", mode: "react" } }
    const missing = new ApiError(404, "none", "no_active_execution")
    stopTurn
      .mockRejectedValueOnce(missing)
      .mockRejectedValueOnce(missing)
      .mockResolvedValue(undefined)
    sse.running = false
    const again = show()
    await waitFor(() => expect(sse.follow).toHaveBeenCalledWith("t9"))
    sse.running = true
    again()
    fireEvent.click(await screen.findByRole("button", { name: /stop/i }))
    await waitFor(() => expect(stopTurn).toHaveBeenCalledTimes(3), { timeout: 4000 })
    expect(toast.error).not.toHaveBeenCalled()
  })

  it("does not wait for a server that stays silent", async () => {
    stopTurn.mockReturnValue(new Promise(() => {}))
    await stop()
    await waitFor(() => expect(sse.abort).toHaveBeenCalledTimes(1), { timeout: 3000 })
  })
})
