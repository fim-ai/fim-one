import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest"
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { NextIntlClientProvider } from "next-intl"

import common from "../../../../messages/en/common.json"
import errors from "../../../../messages/en/errors.json"
import orgTokens from "../../../../messages/en/orgTokens.json"
import { OrgTokensManager, orgTokenExample } from "@/components/settings/org-tokens-manager"
import { ApiError, type OrgToken, type OrgTokenOptions } from "@/lib/api"

const api = vi.hoisted(() => ({
  list: vi.fn(),
  options: vi.fn(),
  create: vi.fn(),
  update: vi.fn(),
  rotate: vi.fn(),
  delete: vi.fn(),
}))
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }))
vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  orgTokenApi: api,
}))
vi.mock("sonner", () => ({ toast }))
vi.mock("@/hooks/use-date-formatter", () => ({
  useDateFormatter: () => ({ formatDateTime: (v: string | null) => v ?? "" }),
}))

const token = (over: Partial<OrgToken> = {}): OrgToken => ({
  id: "t1",
  org_id: "org1",
  name: "ERP",
  key_prefix: "fimorg_abcdef",
  agent_ids: ["a1"],
  unit_id: null,
  unit_name: null,
  rate_limit_per_minute: null,
  max_concurrent: null,
  effective_rate_limit_per_minute: 60,
  effective_max_concurrent: 5,
  is_active: true,
  total_requests: 7,
  tokens_this_month: 1234,
  last_used_at: null,
  rotated_at: null,
  created_at: "2026-11-17T00:00:00Z",
  ...over,
})

const options: OrgTokenOptions = {
  agents: [{ id: "a1", name: "Contract helper", description: null }],
  units: [{ id: "u1", name: "Sales", depth: 1 }],
  limits: {
    default_rate_limit_per_minute: 60,
    default_max_concurrent: 5,
    org_rate_limit_per_minute: 600,
    org_max_concurrent: 20,
  },
  routes: [{ method: "POST", path: "/api/react" }],
}

function show() {
  render(
    <NextIntlClientProvider locale="en" messages={{ common, errors, orgTokens }} timeZone="UTC">
      <OrgTokensManager orgId="org1" />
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
  api.list.mockResolvedValue([token()])
  api.options.mockResolvedValue(options)
  api.create.mockResolvedValue({ ...token({ id: "t2" }), secret: "fimorg_SECRET" })
  api.rotate.mockResolvedValue({ ...token(), secret: "fimorg_ROTATED" })
})

afterEach(cleanup)

async function openMenu(label = "ERP") {
  await screen.findByText(label)
  fireEvent.pointerDown(screen.getByRole("button", { name: common.actions }), { button: 0 })
}

describe("organization tokens", () => {
  it("lists tokens with their limits and usage, actions in a menu, never a secret", async () => {
    show()
    expect(await screen.findByText("ERP")).toBeTruthy()
    expect(screen.getByText("fimorg_abcdef…")).toBeTruthy()
    expect(screen.getByText("60/min · 5 at once")).toBeTruthy()
    expect(screen.getByText("1234")).toBeTruthy()
    expect(screen.getByText(orgTokens.wholeOrganization)).toBeTruthy()
    await openMenu()
    for (const name of [common.edit, orgTokens.howToCall, common.disable, orgTokens.rotate, common.delete]) {
      expect(await screen.findByRole("menuitem", { name })).toBeTruthy()
    }
  })

  it("creates a token and shows its secret once", async () => {
    show()
    await screen.findByText("ERP")
    fireEvent.click(screen.getByRole("button", { name: orgTokens.add }))
    fireEvent.change(await screen.findByLabelText(orgTokens.fieldName), { target: { value: "CRM" } })
    fireEvent.click(await screen.findByRole("checkbox", { name: "Contract helper" }))
    fireEvent.change(screen.getByLabelText(orgTokens.fieldRpm), { target: { value: "30" } })
    fireEvent.click(screen.getByRole("button", { name: common.save }))
    await waitFor(() =>
      expect(api.create).toHaveBeenCalledWith({
        name: "CRM",
        agent_ids: ["a1"],
        unit_id: null,
        rate_limit_per_minute: 30,
        max_concurrent: null,
        is_active: true,
        org_id: "org1",
      }),
    )
    expect(await screen.findByText("fimorg_SECRET")).toBeTruthy()
    expect(screen.getByText(orgTokens.secretTitle)).toBeTruthy()
  })

  it("checks fields inline before sending", async () => {
    show()
    await screen.findByText("ERP")
    fireEvent.click(screen.getByRole("button", { name: orgTokens.add }))
    fireEvent.change(await screen.findByLabelText(orgTokens.fieldConcurrent), { target: { value: "99" } })
    fireEvent.click(screen.getByRole("button", { name: common.save }))
    expect(await screen.findByText(orgTokens.required)).toBeTruthy()
    expect(screen.getByText(orgTokens.agentsRequired)).toBeTruthy()
    expect(screen.getByText("Enter a whole number from 1 to 20.")).toBeTruthy()
    expect(api.create).not.toHaveBeenCalled()
  })

  it("shows a refused agent under its field, not as a toast", async () => {
    api.create.mockRejectedValue(new ApiError(422, "bad", "org_token_agents_invalid", { agent_ids: "a1" }))
    show()
    await screen.findByText("ERP")
    fireEvent.click(screen.getByRole("button", { name: orgTokens.add }))
    fireEvent.change(await screen.findByLabelText(orgTokens.fieldName), { target: { value: "CRM" } })
    fireEvent.click(await screen.findByRole("checkbox", { name: "Contract helper" }))
    fireEvent.click(screen.getByRole("button", { name: common.save }))
    expect(await screen.findByText(/open to the token's department/)).toBeTruthy()
    expect(toast.error).not.toHaveBeenCalled()
  })

  it("asks before closing a changed form", async () => {
    show()
    await screen.findByText("ERP")
    fireEvent.click(screen.getByRole("button", { name: orgTokens.add }))
    fireEvent.change(await screen.findByLabelText(orgTokens.fieldName), { target: { value: "CRM" } })
    fireEvent.click(screen.getByRole("button", { name: common.cancel }))
    expect(await screen.findByText(common.unsavedChangesTitle)).toBeTruthy()
  })

  it("rotates after confirmation and shows the new secret", async () => {
    show()
    await openMenu()
    fireEvent.click(await screen.findByRole("menuitem", { name: orgTokens.rotate }))
    expect(await screen.findByText(orgTokens.rotateTitle)).toBeTruthy()
    fireEvent.click(screen.getByRole("button", { name: orgTokens.rotate }))
    await waitFor(() => expect(api.rotate).toHaveBeenCalledWith("t1"))
    expect(await screen.findByText("fimorg_ROTATED")).toBeTruthy()
  })

  it("names a token whose name is hidden by its prefix", async () => {
    api.list.mockResolvedValue([token({ name: null, out_of_reach: true })])
    show()
    await openMenu(orgTokens.nameHidden)
    fireEvent.click(await screen.findByRole("menuitem", { name: orgTokens.rotate }))
    expect(
      await screen.findByText(orgTokens.rotateDescription.replace("{name}", "fimorg_abcdef")),
    ).toBeTruthy()
  })

  it("switches a token off from the menu", async () => {
    api.update.mockResolvedValue(token({ is_active: false }))
    show()
    await openMenu()
    fireEvent.click(await screen.findByRole("menuitem", { name: common.disable }))
    await waitFor(() => expect(api.update).toHaveBeenCalledWith("t1", { is_active: false }))
    expect(toast.success).toHaveBeenCalledWith(orgTokens.disabled)
  })

  it("writes an example that keeps the secret out unless given", () => {
    const text = orgTokenExample(null, "a1", "https://fim.example.com")
    expect(text).toContain("https://fim.example.com/api/conversations")
    expect(text).toContain("https://fim.example.com/api/react")
    expect(text).not.toContain("fimorg_")
  })
})
