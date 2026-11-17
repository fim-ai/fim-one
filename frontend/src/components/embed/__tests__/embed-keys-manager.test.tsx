import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest"
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { NextIntlClientProvider } from "next-intl"

import common from "../../../../messages/en/common.json"
import embedKeys from "../../../../messages/en/embedKeys.json"
import errors from "../../../../messages/en/errors.json"
import { EmbedKeysManager, embedSnippets } from "@/components/embed/embed-keys-manager"
import { ApiError, type EmbedKey } from "@/lib/api"

const api = vi.hoisted(() => ({
  list: vi.fn(),
  agents: vi.fn(),
  create: vi.fn(),
  update: vi.fn(),
  delete: vi.fn(),
}))
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }))
vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  embedKeyApi: api,
}))
vi.mock("sonner", () => ({ toast }))
vi.mock("@/hooks/use-date-formatter", () => ({
  useDateFormatter: () => ({ formatDateTime: (v: string | null) => v ?? "" }),
}))

const key = (over: Partial<EmbedKey> = {}): EmbedKey => ({
  id: "k1",
  org_id: "org1",
  org_name: "Acme",
  name: "Contracts",
  key_prefix: "femb_abcdef",
  agent_ids: ["a1"],
  allowed_origins: ["https://host.example.com"],
  is_active: true,
  allow_signup: false,
  config_fingerprint: "fp-1",
  linked_users: 2,
  last_used_at: null,
  created_at: "2026-11-17T00:00:00Z",
  ...over,
})

function show(platformAdmin = false, orgId: string | null = "org1") {
  render(
    <NextIntlClientProvider locale="en" messages={{ common, embedKeys, errors }} timeZone="UTC">
      <EmbedKeysManager orgId={orgId} platformAdmin={platformAdmin} />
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
  Element.prototype.scrollIntoView = vi.fn()
  Element.prototype.hasPointerCapture = vi.fn(() => false)
  Element.prototype.releasePointerCapture = vi.fn()
})

beforeEach(() => {
  vi.clearAllMocks()
  api.list.mockResolvedValue([key()])
  api.agents.mockResolvedValue([{ id: "a1", name: "Contract helper", description: null }])
  api.create.mockResolvedValue({ ...key({ id: "k2" }), secret: "femb_SECRET" })
})

afterEach(cleanup)

describe("embed keys", () => {
  it("lists keys with the row actions in a menu, never the secret", async () => {
    show()
    expect(await screen.findByText("Contracts")).toBeTruthy()
    expect(screen.getByText("femb_abcdef…")).toBeTruthy()
    expect(screen.getByRole("button", { name: common.actions })).toBeTruthy()
  })

  it("creates a key, shows its secret once with the embed code", async () => {
    show()
    await screen.findByText("Contracts")
    fireEvent.click(screen.getByRole("button", { name: embedKeys.add }))
    fireEvent.change(await screen.findByLabelText(embedKeys.fieldName), { target: { value: "Desk" } })
    fireEvent.click(await screen.findByRole("checkbox", { name: "Contract helper" }))
    fireEvent.change(screen.getByLabelText(embedKeys.fieldOrigins), {
      target: { value: "https://desk.example.com\nhttp://localhost:5173" },
    })
    // An organization administrator cannot switch on account creation.
    expect((screen.getByRole("switch", { name: embedKeys.fieldAllowSignup }) as HTMLButtonElement).disabled).toBe(true)
    fireEvent.click(screen.getByRole("button", { name: common.save }))
    await waitFor(() =>
      expect(api.create).toHaveBeenCalledWith({
        name: "Desk",
        agent_ids: ["a1"],
        allowed_origins: ["https://desk.example.com", "http://localhost:5173"],
        is_active: true,
        org_id: "org1",
      }),
    )
    expect(await screen.findByText("femb_SECRET")).toBeTruthy()
    expect(screen.getByText(embedKeys.secretTitle)).toBeTruthy()
  })

  it("shows a refused origin under its field", async () => {
    api.create.mockRejectedValue(
      new ApiError(422, "bad", "embed_key_origin_invalid", { origin: "x" }),
    )
    show()
    await screen.findByText("Contracts")
    fireEvent.click(screen.getByRole("button", { name: embedKeys.add }))
    fireEvent.change(await screen.findByLabelText(embedKeys.fieldName), { target: { value: "Desk" } })
    fireEvent.click(await screen.findByRole("checkbox", { name: "Contract helper" }))
    fireEvent.change(screen.getByLabelText(embedKeys.fieldOrigins), { target: { value: "https://x/path" } })
    fireEvent.click(screen.getByRole("button", { name: common.save }))
    expect(await screen.findByText(errors.embed_key_origin_invalid)).toBeTruthy()
    expect(toast.error).not.toHaveBeenCalled()
  })

  it("a platform admin allows accounts for the configuration it read", async () => {
    api.update.mockResolvedValue(key({ allow_signup: true }))
    show(true)
    await screen.findByText("Contracts")
    fireEvent.pointerDown(screen.getByRole("button", { name: common.actions }), { button: 0 })
    fireEvent.click(await screen.findByRole("menuitem", { name: common.edit }))
    fireEvent.click(await screen.findByRole("switch", { name: embedKeys.fieldAllowSignup }))
    fireEvent.click(screen.getByRole("button", { name: common.save }))
    await waitFor(() =>
      expect(api.update).toHaveBeenCalledWith(
        "k1",
        expect.objectContaining({ allow_signup: true, config_fingerprint: "fp-1" }),
      ),
    )
  })

  it("tells an org admin that changing origins revokes the approval", async () => {
    api.list.mockResolvedValue([key({ allow_signup: true })])
    show(false)
    await screen.findByText("Contracts")
    fireEvent.pointerDown(screen.getByRole("button", { name: common.actions }), { button: 0 })
    fireEvent.click(await screen.findByRole("menuitem", { name: common.edit }))
    const origins = await screen.findByLabelText(embedKeys.fieldOrigins)
    expect(screen.queryByText(embedKeys.approvalRevoked)).toBeNull()
    fireEvent.change(origins, { target: { value: "https://other.example.com" } })
    expect(screen.getByText(embedKeys.approvalRevoked)).toBeTruthy()
  })

  it("without an organization lists every key and offers no creation", async () => {
    show(true, null)
    expect(await screen.findByText("Acme")).toBeTruthy()
    expect(screen.queryByRole("button", { name: embedKeys.add })).toBeNull()
  })

  it("writes snippets that keep the secret on the server", () => {
    const { html, curl } = embedSnippets("k1", null, "https://fim.example.com")
    expect(html).toContain('src="https://fim.example.com/embed/fim-embed-v1.js"')
    expect(html).toContain('key: "k1"')
    expect(html).not.toContain("femb_")
    expect(curl).toContain("/api/embed/token")
  })
})
