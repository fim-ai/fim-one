import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest"
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { NextIntlClientProvider } from "next-intl"

import embed from "../../../../messages/en/embed.json"
import errors from "../../../../messages/en/errors.json"
import { EmbedChat } from "@/components/embed/embed-chat"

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
    <NextIntlClientProvider locale="en" messages={{ embed, errors }} timeZone="UTC">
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
