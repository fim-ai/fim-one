import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest"
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { NextIntlClientProvider } from "next-intl"

import playground from "../../../../messages/en/playground.json"
import common from "../../../../messages/en/common.json"
import errors from "../../../../messages/en/errors.json"
import { ApiError } from "@/lib/api"
import { NEW_CHAT_DRAFT_KEY, readDraft } from "@/hooks/use-chat-draft"
import { PlaygroundPage } from "@/components/playground/playground-page"

/**
 * The portal opens a conversation, titled with the first message, before it
 * sends that message. A message the sensitive-word check refuses is recorded
 * nowhere, so the conversation opened for it is removed again instead of
 * staying in the list under the refused text.
 */

type StartOptions = { body: Record<string, unknown>; onError?: (err: Error) => void }

const sse = vi.hoisted(() => ({ start: vi.fn(), reset: vi.fn() }))
const conv = vi.hoisted(() => ({
  create: vi.fn(),
  delete: vi.fn(),
  clearActive: vi.fn(),
  select: vi.fn(),
}))
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), info: vi.fn() }))
// What the conversation context reports as active.
const active = vi.hoisted(() => ({ id: null as string | null }))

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
    activeConversation: null,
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
    isRunning: false,
    isError: false,
    start: sse.start,
    follow: vi.fn(),
    currentTurnId: () => null,
    reset: sse.reset,
    abort: vi.fn(),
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
    chatApi: new Proxy({}, { get: () => () => Promise.resolve(null) }),
  }
})

function show() {
  render(
    <NextIntlClientProvider locale="en" messages={{ playground, common, errors }} timeZone="UTC">
      <PlaygroundPage isNewChat />
    </NextIntlClientProvider>,
  )
}

async function send(text: string): Promise<StartOptions> {
  const box = (await screen.findAllByRole("textbox"))[0]
  fireEvent.change(box, { target: { value: text } })
  fireEvent.keyDown(box, { key: "Enter", code: "Enter" })
  await waitFor(() => expect(sse.start).toHaveBeenCalled())
  return sse.start.mock.calls[0][1] as StartOptions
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
  conv.create.mockResolvedValue({ id: "c-new", title: "x", mode: "react" })
  conv.delete.mockResolvedValue(undefined)
  active.id = null
  // Creating the conversation makes it the active one.
  conv.create.mockImplementation(async () => {
    active.id = "c-new"
    return { id: "c-new", title: "x", mode: "react" }
  })
})
afterEach(cleanup)

describe("a first message the sensitive-word check refuses", () => {
  it("removes the conversation opened for it and gives the text back", async () => {
    show()
    const options = await send("say blockedword please")
    expect(conv.create).toHaveBeenCalledWith("react", "say blockedword please", undefined)

    // The /new page clears the active conversation once on mount.
    conv.clearActive.mockClear()
    await act(async () => {
      options.onError?.(
        new ApiError(400, "Your message was blocked", "sensitive_word_blocked", {}),
      )
    })

    await waitFor(() => expect(conv.delete).toHaveBeenCalledWith("c-new"))
    await waitFor(() => expect(conv.clearActive).toHaveBeenCalled())
    // The composer that loads the new-chat draft next finds the text there.
    expect(readDraft("u1", NEW_CHAT_DRAFT_KEY).text).toBe("say blockedword please")
    expect(toast.error).toHaveBeenCalled()
    await waitFor(() =>
      expect((screen.getAllByRole("textbox")[0] as HTMLTextAreaElement).value).toBe(
        "say blockedword please",
      ),
    )
  })

  it("leaves another conversation alone when the user switched before the delete finished", async () => {
    let finish: () => void = () => {}
    conv.delete.mockReturnValue(new Promise<void>((resolve) => { finish = resolve }))
    const { rerender } = render(
      <NextIntlClientProvider locale="en" messages={{ playground, common, errors }} timeZone="UTC">
        <PlaygroundPage isNewChat />
      </NextIntlClientProvider>,
    )
    const options = await send("say blockedword please")
    // The /new page clears the active conversation once on mount.
    conv.clearActive.mockClear()
    await act(async () => {
      options.onError?.(
        new ApiError(400, "Your message was blocked", "sensitive_word_blocked", {}),
      )
    })
    // The user opens another conversation; then the delete returns.
    active.id = "c-other"
    rerender(
      <NextIntlClientProvider locale="en" messages={{ playground, common, errors }} timeZone="UTC">
        <PlaygroundPage isNewChat />
      </NextIntlClientProvider>,
    )
    await act(async () => {
      finish()
    })

    expect(conv.delete).toHaveBeenCalledWith("c-new")
    expect(conv.clearActive).not.toHaveBeenCalled()
  })

  it("keeps the conversation when the refusal is for another reason", async () => {
    show()
    const options = await send("hello")

    await act(async () => {
      options.onError?.(new ApiError(429, "Slow down", "rate_limited", {}))
    })

    expect(toast.error).toHaveBeenCalled()
    expect(conv.delete).not.toHaveBeenCalled()
  })
})
