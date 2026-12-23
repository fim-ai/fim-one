import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { NextIntlClientProvider } from "next-intl"

import common from "../../../../messages/en/common.json"
import connectors from "../../../../messages/en/connectors.json"
import errors from "../../../../messages/en/errors.json"
import oauth from "../../../../messages/en/oauth.json"
import organizations from "../../../../messages/en/organizations.json"
import assetUsage from "../../../../messages/en/assetUsage.json"
import { ConnectorCard } from "@/components/connectors/connector-card"
import { OAuthAuthorizationPanel } from "@/components/oauth/oauth-authorization-panel"
import type { ConnectorResponse } from "@/types/connector"

const { oauth2Api, connectorApi } = vi.hoisted(() => ({
  oauth2Api: { status: vi.fn(), authorize: vi.fn() },
  connectorApi: { getMyCredentials: vi.fn(), upsertMyCredentials: vi.fn() },
}))
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }))
vi.mock("sonner", () => ({ toast }))
vi.mock("@/lib/api", () => ({ oauth2Api, connectorApi, ApiError: class extends Error {} }))

const shared = (auth_type: string, over: object = {}) =>
  ({
    id: "c1", name: "CRM", user_id: "owner", type: "api", auth_type, base_url: "https://crm.example",
    visibility: "org", source: "org", actions: [], ...over,
  }) as unknown as ConnectorResponse

function wrap(node: React.ReactNode) {
  return (
    <NextIntlClientProvider
      locale="en"
      messages={{ common, connectors, errors, oauth, organizations, assetUsage }}
      onError={() => {}}
    >
      {node}
    </NextIntlClientProvider>
  )
}

async function openMenu(connector: ConnectorResponse) {
  render(wrap(<ConnectorCard connector={connector} currentUserId="me" onDelete={vi.fn()} onUninstall={vi.fn()} />))
  fireEvent.pointerDown(screen.getAllByRole("button")[0], { button: 0 })
  await screen.findByRole("menuitem", { name: common.uninstall })
}

beforeEach(() => {
  vi.clearAllMocks()
  oauth2Api.status.mockResolvedValue({ authorized: false })
  connectorApi.getMyCredentials.mockResolvedValue({ has_credentials: false, allow_fallback: false })
})
afterEach(cleanup)

describe("a subscriber's own credentials for a connector", () => {
  it("offers the OAuth authorization from the card", async () => {
    await openMenu(shared("oauth2"))
    fireEvent.click(screen.getByRole("menuitem", { name: connectors.myCredentials }))
    expect(await screen.findByRole("button", { name: oauth.authorize })).toBeTruthy()
    expect(oauth2Api.status).toHaveBeenCalledWith("connector", "c1")
  })

  it("asks before closing a form with a token typed in", async () => {
    await openMenu(shared("bearer"))
    fireEvent.click(screen.getByRole("menuitem", { name: connectors.myCredentials }))
    fireEvent.change(await screen.findByLabelText("Token"), { target: { value: "x" } })
    fireEvent.keyDown(screen.getByLabelText("Token"), { key: "Escape" })
    expect(await screen.findByText(common.unsavedChangesTitle)).toBeTruthy()
  })

  it("can be saved once something is typed, and shows the server's reason", async () => {
    connectorApi.upsertMyCredentials.mockRejectedValue(new Error("The reason"))
    await openMenu(shared("basic"))
    fireEvent.click(screen.getByRole("menuitem", { name: connectors.myCredentials }))
    const save = await screen.findByRole("button", { name: common.save })
    expect((save as HTMLButtonElement).disabled).toBe(true)
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "p" } })
    fireEvent.click(save)
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith("The reason"))
  })

  it("offers nothing where no credential is used", async () => {
    await openMenu(shared("none"))
    expect(screen.queryByRole("menuitem", { name: connectors.myCredentials })).toBeNull()
  })
})

describe("the authorization panel", () => {
  it("reads the state again when the resource was saved", async () => {
    const panel = (revision: string) =>
      wrap(<OAuthAuthorizationPanel resourceType="connector" resourceId="c1" name="CRM" revision={revision} />)
    const { rerender } = render(panel("1"))
    await waitFor(() => expect(oauth2Api.status).toHaveBeenCalledTimes(1))
    rerender(panel("2"))
    await waitFor(() => expect(oauth2Api.status).toHaveBeenCalledTimes(2))
  })
})
