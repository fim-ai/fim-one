import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest"
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import { NextIntlClientProvider } from "next-intl"

import common from "../../../../messages/en/common.json"
import errors from "../../../../messages/en/errors.json"
import settings from "../../../../messages/en/settings.json"
import { CredentialsSettings } from "@/components/settings/credentials-settings"

const apiFetch = vi.hoisted(() => vi.fn())
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }))
vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  apiFetch,
}))
vi.mock("sonner", () => ({ toast }))
vi.mock("@/hooks/use-date-formatter", () => ({
  useDateFormatter: () => ({ formatDate: (v: string | null, f: string) => v ?? f }),
}))

const t = settings.credentials

const listing = {
  connector_credentials: [
    {
      id: "cc1", name: "CRM", resource_type: "connector", resource_id: "conn-1",
      status: "configured", available: true, created_at: null, updated_at: null,
    },
  ],
  mcp_credentials: [
    {
      id: "mc1", name: "Unknown MCP Server", resource_type: "mcp", resource_id: "srv-1",
      status: "configured", available: false, oauth: true, created_at: null, updated_at: null,
    },
  ],
}

function show() {
  render(
    <NextIntlClientProvider locale="en" messages={{ common, errors, settings }} timeZone="UTC">
      <CredentialsSettings />
    </NextIntlClientProvider>,
  )
}

function openMenu(row: HTMLElement) {
  fireEvent.pointerDown(within(row).getByRole("button", { name: common.actions }), { button: 0 })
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
  apiFetch.mockReset()
  toast.success.mockReset()
  toast.error.mockReset()
})
afterEach(cleanup)

describe("CredentialsSettings", () => {
  it("lists a credential for an unreachable MCP server unnamed and deletes it after confirmation", async () => {
    apiFetch.mockImplementation((path: string, init?: RequestInit) => {
      if (init?.method === "DELETE") return Promise.resolve({ deleted: true })
      return Promise.resolve(listing)
    })
    show()

    const row = (await screen.findByText(t.unknownMcpServer)).closest("tr") as HTMLElement
    expect(within(row).getByText(t.unavailableHint)).toBeTruthy()
    expect(within(row).getByText(t.oauthBadge)).toBeTruthy()
    openMenu(row)
    // No link to a server the user cannot open; only Delete.
    expect(screen.queryByRole("menuitem", { name: t.manage })).toBeNull()
    fireEvent.click(await screen.findByRole("menuitem", { name: common.delete }))

    const dialog = await screen.findByRole("alertdialog")
    expect(within(dialog).getByText(t.deleteConfirmTitle)).toBeTruthy()
    expect(apiFetch).toHaveBeenCalledTimes(1)
    fireEvent.click(within(dialog).getByRole("button", { name: common.delete }))

    await waitFor(() =>
      expect(apiFetch).toHaveBeenCalledWith("/api/me/credentials/mcp/mc1", { method: "DELETE" }),
    )
    await waitFor(() => expect(toast.success).toHaveBeenCalledWith(t.deleteSuccess))
  })

  it("keeps Manage for a connector the user can still open", async () => {
    apiFetch.mockResolvedValue(listing)
    show()

    const row = (await screen.findByText("CRM")).closest("tr") as HTMLElement
    expect(within(row).queryByText(t.oauthBadge)).toBeNull()
    openMenu(row)
    const manage = await screen.findByRole("menuitem", { name: t.manage })
    expect(manage.getAttribute("href")).toBe("/connectors/conn-1")
  })
})
