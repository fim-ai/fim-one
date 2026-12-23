import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest"
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { NextIntlClientProvider } from "next-intl"

import common from "../../../../messages/en/common.json"
import embed from "../../../../messages/en/embed.json"
import errors from "../../../../messages/en/errors.json"
import { EmbedChat } from "@/components/embed/embed-chat"
import { ApiError } from "@/lib/api"

const HOST = "https://host.example.com"
const KEY = "key-1"

const api = vi.hoisted(() => ({
  fetchFramePolicy: vi.fn(),
  streamTurn: vi.fn(),
  embedApi: {
    session: vi.fn(),
    list: vi.fn(),
    latest: vi.fn(),
    create: vi.fn(),
    messages: vi.fn(),
  },
}))
vi.mock("@/lib/embed/api", () => api)
vi.mock("@/lib/markdown", () => ({ MarkdownContent: ({ content }: { content: string }) => <span>{content}</span> }))

function tokenFor(ek: string): string {
  const b64 = (o: unknown) => btoa(JSON.stringify(o)).replace(/=+$/, "")
  return `${b64({ alg: "HS256" })}.${b64({ type: "embed", ek })}.sig`
}

const parent = { postMessage: vi.fn() }

function frame() {
  Object.defineProperty(window, "parent", { value: parent, configurable: true })
}

function show() {
  render(
    <NextIntlClientProvider locale="en" messages={{ common, embed, errors }} timeZone="UTC">
      <EmbedChat embedKey={KEY} />
    </NextIntlClientProvider>,
  )
}

function fromHost(data: Record<string, unknown>, origin = HOST, source: unknown = parent) {
  act(() => {
    window.dispatchEvent(
      new MessageEvent("message", {
        data: { source: "fim-embed-host", v: 1, ...data },
        origin,
        source: source as Window,
      }),
    )
  })
}

const conversation = (over: Record<string, unknown> = {}) => ({
  id: "c1",
  title: "Earlier",
  agent_id: "a1",
  business_ref: "HT-1",
  created_at: "2026-11-17T00:00:00Z",
  updated_at: null,
  ...over,
})

beforeAll(() => {
  Element.prototype.scrollIntoView = vi.fn()
})

beforeEach(() => {
  vi.clearAllMocks()
  api.fetchFramePolicy.mockResolvedValue([HOST])
  api.embedApi.session.mockResolvedValue({
    embed_key_id: KEY,
    display_name: "Alice",
    expires_at: new Date(Date.now() + 900_000).toISOString(),
    permissions_declared: false,
    agents: [{ id: "a1", name: "Contract helper", description: null, icon: null }],
  })
  api.embedApi.list.mockResolvedValue([conversation()])
  api.embedApi.latest.mockResolvedValue(conversation())
  api.embedApi.messages.mockResolvedValue([
    { id: "m1", role: "user", content: "earlier question", created_at: "" },
    { id: "m2", role: "assistant", content: "earlier answer", created_at: "" },
  ])
  api.embedApi.create.mockResolvedValue(conversation({ id: "c2" }))
  api.streamTurn.mockImplementation(async (_t, _b, h) => {
    h.onDelta("an answer")
    h.onDone("an answer")
  })
})

afterEach(() => {
  cleanup()
  Object.defineProperty(window, "parent", { value: window, configurable: true })
})

describe("the embedded chat", () => {
  it("opened outside a frame, says so and asks nobody", async () => {
    show()
    expect(await screen.findByText(embed.notEmbeddable)).toBeTruthy()
    expect(api.fetchFramePolicy).not.toHaveBeenCalled()
  })

  it("tells only the allowed origins it is ready", async () => {
    api.fetchFramePolicy.mockResolvedValue([HOST, "https://second.example.com"])
    frame()
    show()
    await waitFor(() => expect(parent.postMessage).toHaveBeenCalledTimes(2))
    expect(parent.postMessage.mock.calls.map((c) => c[1])).toEqual([HOST, "https://second.example.com"])
    for (const [, target] of parent.postMessage.mock.calls) expect(target).not.toBe("*")
  })

  it("ignores an init from another origin, another window, or with another key's token", async () => {
    frame()
    show()
    await waitFor(() => expect(parent.postMessage).toHaveBeenCalled())
    fromHost({ type: "init", token: tokenFor(KEY), businessRef: null, pageContext: null }, "https://evil.example.com")
    fromHost({ type: "init", token: tokenFor(KEY), businessRef: null, pageContext: null }, HOST, { postMessage: vi.fn() })
    fromHost({ type: "init", token: tokenFor("other-key"), businessRef: null, pageContext: null })
    await new Promise((r) => setTimeout(r, 20))
    expect(api.embedApi.session).not.toHaveBeenCalled()
    expect(screen.getByText(embed.connecting)).toBeTruthy()
  })

  it("resumes the record's latest conversation, keeps the record for a new one, and clears it", async () => {
    frame()
    show()
    await waitFor(() => expect(parent.postMessage).toHaveBeenCalled())
    fromHost({
      type: "init",
      token: tokenFor(KEY),
      businessRef: "HT-1",
      pageContext: { fields: { status: "draft" } },
    })
    expect(await screen.findByText("earlier answer")).toBeTruthy()
    expect(api.embedApi.latest).toHaveBeenCalledWith(tokenFor(KEY), "HT-1")
    expect(api.embedApi.list).toHaveBeenCalledWith(tokenFor(KEY), "HT-1")
    expect(screen.getByText("Record: HT-1")).toBeTruthy()
    expect(screen.getByText(embed.contextAttached)).toBeTruthy()

    // A new conversation is started under the same record.
    fireEvent.click(screen.getByRole("button", { name: embed.newChat }))
    await waitFor(() => expect(screen.queryByText("earlier answer")).toBeNull())
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "what changed?" } })
    fireEvent.click(screen.getByRole("button", { name: embed.send }))
    await screen.findByText("an answer")
    expect(api.embedApi.create).toHaveBeenCalledWith(tokenFor(KEY), "a1", "HT-1")
    expect(api.streamTurn.mock.calls[0][1]).toEqual({
      q: "what changed?",
      conversation_id: "c2",
      agent_id: "a1",
      page_context: { fields: { status: "draft" } },
    })

    // Cleared: every conversation of this entry, and no record shown.
    fireEvent.click(screen.getByRole("button", { name: embed.clearRef }))
    await waitFor(() => expect(api.embedApi.list).toHaveBeenLastCalledWith(tokenFor(KEY), null))
    expect(screen.queryByText("Record: HT-1")).toBeNull()
  })

  it("follows the host when it moves to another record", async () => {
    frame()
    show()
    await waitFor(() => expect(parent.postMessage).toHaveBeenCalled())
    fromHost({ type: "init", token: tokenFor(KEY), businessRef: "HT-1", pageContext: null })
    await screen.findByText("Record: HT-1")
    api.embedApi.latest.mockResolvedValue(null)
    fromHost({ type: "business_ref", businessRef: "HT-9" })
    await screen.findByText("Record: HT-9")
    expect(api.embedApi.latest).toHaveBeenLastCalledWith(tokenFor(KEY), "HT-9")
    // Only from the host that opened it.
    fromHost({ type: "business_ref", businessRef: "HT-EVIL" }, "https://evil.example.com")
    await new Promise((r) => setTimeout(r, 20))
    expect(screen.queryByText("Record: HT-EVIL")).toBeNull()
  })
})

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (err: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

interface Handlers {
  onDelta: (text: string) => void
  onWaiting: () => void
  onDone: (answer: string | null) => void
}

/** Turns that run until the test ends them, or their signal is aborted. */
function heldTurns() {
  const turns: { h: Handlers; end: () => void; drop: () => void; signal: AbortSignal }[] = []
  api.streamTurn.mockImplementation((_t: string, _b: unknown, h: Handlers, signal: AbortSignal) => {
    const d = deferred<void>()
    signal.addEventListener("abort", () => d.reject(new DOMException("aborted", "AbortError")))
    turns.push({ h, end: () => d.resolve(), drop: () => d.reject(new Error("network lost")), signal })
    return d.promise
  })
  return turns
}

async function open(businessRef: string | null) {
  frame()
  show()
  await waitFor(() => expect(parent.postMessage).toHaveBeenCalled())
  fromHost({ type: "init", token: tokenFor(KEY), businessRef, pageContext: null })
  await screen.findByRole("textbox")
}

function ask(text: string) {
  fireEvent.change(screen.getByRole("textbox"), { target: { value: text } })
  fireEvent.click(screen.getByRole("button", { name: embed.send }))
}

const click = (name: string) => fireEvent.click(screen.getByRole("button", { name }))
const spinners = () => document.querySelectorAll(".animate-spin").length

describe("a slow answer for a conversation left meanwhile", () => {
  const history = [{ id: "m1", role: "assistant", content: "history of A", created_at: "" }]

  it("does not replace the new conversation and its running reply", async () => {
    const slow = deferred<typeof history>()
    api.embedApi.messages.mockReturnValue(slow.promise)
    const turns = heldTurns()
    await open(null)
    click(embed.history)
    fireEvent.click(await screen.findByText("Earlier"))
    click(embed.newChat)
    ask("a new question")
    await waitFor(() => expect(turns).toHaveLength(1))
    await act(async () => slow.resolve(history))
    act(() => turns[0].h.onDelta("a new answer"))

    expect(screen.queryByText("history of A")).toBeNull()
    expect(screen.getByText("a new question")).toBeTruthy()
    expect(screen.getByText("a new answer")).toBeTruthy()
  })

  it("sends nothing while a conversation is being opened", async () => {
    const slow = deferred<typeof history>()
    api.embedApi.messages.mockReturnValue(slow.promise)
    await open("HT-1")
    await waitFor(() => expect(api.embedApi.messages).toHaveBeenCalled())
    ask("too early")
    expect(api.streamTurn).not.toHaveBeenCalled()
    await act(async () => slow.resolve(history))
    click(embed.send)
    await screen.findByText("an answer")
    expect(screen.getByText("history of A")).toBeTruthy()
  })

  it("leaves a conversation still being created without writing into the one opened", async () => {
    const created = deferred<ReturnType<typeof conversation>>()
    api.embedApi.create.mockReturnValue(created.promise)
    await open(null)
    ask("a question")
    click(embed.history)
    fireEvent.click(await screen.findByText("Earlier"))
    await screen.findByText("earlier answer")
    await act(async () => created.resolve(conversation({ id: "c2" })))
    expect(api.streamTurn).not.toHaveBeenCalled()
    click(embed.send)
    await waitFor(() => expect(api.streamTurn).toHaveBeenCalled())
    expect(api.streamTurn.mock.calls[0][1].conversation_id).toBe("c1")
  })

  it("keeps the list of the record the host moved to while a reply streamed", async () => {
    const turns = heldTurns()
    api.embedApi.latest.mockResolvedValue(null)
    api.embedApi.list.mockImplementation(async (_t: string, ref: string) => [
      conversation({ id: ref, title: `list of ${ref}`, business_ref: ref }),
    ])
    await open("HT-1")
    ask("a question")
    await waitFor(() => expect(turns).toHaveLength(1))
    click(embed.history)
    await screen.findByText("list of HT-1")
    fromHost({ type: "business_ref", businessRef: "HT-2" })
    expect(turns[0].signal.aborted).toBe(true)
    await screen.findByText("list of HT-2")
    await act(async () => {})
    expect(screen.queryByText("list of HT-1")).toBeNull()
    expect(api.embedApi.list).toHaveBeenLastCalledWith(tokenFor(KEY), "HT-2")
  })
})

describe("the first session request", () => {
  it("shows why it failed and can be tried again", async () => {
    api.embedApi.session.mockRejectedValueOnce(new ApiError(503, "Service restarting"))
    frame()
    show()
    await waitFor(() => expect(parent.postMessage).toHaveBeenCalled())
    fromHost({ type: "init", token: tokenFor(KEY), businessRef: null, pageContext: null })
    expect(await screen.findByText("Service restarting")).toBeTruthy()
    expect(screen.queryByText(embed.connecting)).toBeNull()
    click(common.retry)
    expect(await screen.findByRole("textbox")).toBeTruthy()
    expect(screen.queryByText("Service restarting")).toBeNull()
    expect(api.embedApi.session).toHaveBeenCalledTimes(2)
  })
})

describe("a reply that ends without text", () => {
  it("says it was stopped, and the next question works", async () => {
    const turns = heldTurns()
    await open(null)
    ask("first")
    await waitFor(() => expect(turns).toHaveLength(1))
    expect(spinners()).toBe(1)
    click(embed.stop)
    expect(await screen.findByText(embed.stopped)).toBeTruthy()
    expect(spinners()).toBe(0)
    expect(screen.queryByRole("alert")).toBeNull()

    ask("second")
    await waitFor(() => expect(turns).toHaveLength(2))
    expect(spinners()).toBe(1)
    act(() => turns[1].h.onDelta("second answer"))
    expect(screen.getByText("second answer")).toBeTruthy()
    expect(screen.getByText(embed.stopped)).toBeTruthy()
  })

  it("says it could not be completed when the connection drops", async () => {
    const turns = heldTurns()
    await open(null)
    ask("first")
    await waitFor(() => expect(turns).toHaveLength(1))
    await act(async () => turns[0].drop())
    expect(screen.getByText(embed.failed)).toBeTruthy()
    expect(screen.getByRole("alert").textContent).toBe("network lost")
    expect(spinners()).toBe(0)
  })

  it("says so when the stream ends early, with or without text", async () => {
    const turns = heldTurns()
    await open(null)
    ask("first")
    await waitFor(() => expect(turns).toHaveLength(1))
    await act(async () => {
      turns[0].h.onDone(null)
      turns[0].end()
    })
    expect(screen.getByText(embed.failed)).toBeTruthy()
    expect(spinners()).toBe(0)

    ask("second")
    await waitFor(() => expect(turns).toHaveLength(2))
    await act(async () => {
      turns[1].h.onDelta("half an ans")
      turns[1].h.onDone(null)
      turns[1].end()
    })
    expect(screen.getByText("half an ans")).toBeTruthy()
    expect(screen.getByRole("alert").textContent).toBe(embed.failed)
  })
})

describe("a step waiting for an approval", () => {
  async function waiting() {
    const turns = heldTurns()
    await open(null)
    ask("pay it")
    await waitFor(() => expect(turns).toHaveLength(1))
    act(() => turns[0].h.onWaiting())
    expect(screen.getByText(embed.waitingApproval)).toBeTruthy()
    return turns
  }

  it("is no longer announced once the reply continues", async () => {
    const turns = await waiting()
    act(() => turns[0].h.onDelta("paid"))
    expect(screen.queryByText(embed.waitingApproval)).toBeNull()
  })

  it("is no longer announced after Stop", async () => {
    await waiting()
    click(embed.stop)
    expect(await screen.findByText(embed.stopped)).toBeTruthy()
    expect(screen.queryByText(embed.waitingApproval)).toBeNull()
  })

  it("is no longer announced after a dropped connection, which is", async () => {
    const turns = await waiting()
    await act(async () => turns[0].drop())
    expect(screen.queryByText(embed.waitingApproval)).toBeNull()
    expect(screen.getByRole("alert").textContent).toBe("network lost")
  })

  it("is not carried into another conversation, nor is the reply that was left", async () => {
    const turns = await waiting()
    click(embed.newChat)
    expect(screen.queryByText(embed.waitingApproval)).toBeNull()
    act(() => {
      turns[0].h.onWaiting()
      turns[0].h.onDelta("late")
    })
    expect(screen.queryByText(embed.waitingApproval)).toBeNull()
    ask("another")
    await waitFor(() => expect(turns).toHaveLength(2))
    // The turn that was left ends without releasing the one that runs.
    expect(screen.getByRole("button", { name: embed.stop })).toBeTruthy()
    act(() => turns[1].h.onDelta("another answer"))
    expect(screen.getByText("another answer")).toBeTruthy()
    expect(screen.queryByText("late")).toBeNull()
  })
})
