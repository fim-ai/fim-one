import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest"
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import { NextIntlClientProvider } from "next-intl"

import common from "../../../../messages/en/common.json"
import errors from "../../../../messages/en/errors.json"
import identityProviders from "../../../../messages/en/identityProviders.json"
import { IdentityProvidersManager } from "@/components/identity/identity-providers-manager"
import { ApiError, type IdentityProvider } from "@/lib/api"

const api = vi.hoisted(() => ({
  list: vi.fn(),
  create: vi.fn(),
  update: vi.fn(),
  delete: vi.fn(),
  test: vi.fn(),
}))
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }))

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  identityProviderApi: api,
}))
vi.mock("sonner", () => ({ toast }))

const provider = (over: Partial<IdentityProvider> = {}): IdentityProvider => ({
  id: "idp1",
  org_id: "org1",
  org_name: "Acme",
  name: "Acme Keycloak",
  provider_type: "oidc",
  config: { issuer: "https://idp.example.test/realms/acme", client_id: "fim-one" },
  has_secret: true,
  is_active: true,
  allow_signup: false,
  email_trusted: false,
  callback_url: "https://api.example.test/api/auth/sso/idp1/callback",
  linked_users: 3,
  created_at: "2026-01-01T00:00:00Z",
  ...over,
})

function show(props: { orgId?: string | null; platformAdmin?: boolean } = {}) {
  render(
    <NextIntlClientProvider
      locale="en"
      messages={{ common, errors, identityProviders }}
      timeZone="UTC"
    >
      <IdentityProvidersManager
        orgId={"orgId" in props ? props.orgId : "org1"}
        platformAdmin={props.platformAdmin ?? false}
      />
    </NextIntlClientProvider>,
  )
}

const field = (label: string) => screen.getByLabelText(label) as HTMLInputElement
const save = () => fireEvent.click(screen.getByRole("button", { name: "Save" }))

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
  api.list.mockResolvedValue([provider()])
  api.create.mockResolvedValue(provider())
  api.update.mockResolvedValue(provider())
})

afterEach(cleanup)

describe("IdentityProvidersManager", () => {
  it("lists an organization's providers without the organization column", async () => {
    show()

    const row = (await screen.findByText("Acme Keycloak")).closest("tr") as HTMLElement
    expect(api.list).toHaveBeenCalledWith("org1")
    expect(within(row).getByText("OpenID Connect")).toBeTruthy()
    expect(within(row).getByText("Active")).toBeTruthy()
    expect(within(row).getByText("3")).toBeTruthy()
    expect(screen.queryByText("Organization")).toBeNull()
  })

  it("shows which organization each provider belongs to in the instance-wide list", async () => {
    api.list.mockResolvedValue([provider(), provider({ id: "idp2", org_id: null, org_name: null, name: "Corp" })])
    show({ orgId: null, platformAdmin: true })

    await screen.findByText("Corp")
    expect(api.list).toHaveBeenCalledWith(null)
    expect(screen.getByText("Organization")).toBeTruthy()
    expect(screen.getByText("Acme")).toBeTruthy()
    expect(screen.getByText("Whole instance")).toBeTruthy()
  })

  it("says so when there is none", async () => {
    api.list.mockResolvedValue([])
    show()
    expect(await screen.findByText("No identity provider is configured.")).toBeTruthy()
  })

  it("marks missing required fields inline and sends nothing", async () => {
    api.list.mockResolvedValue([])
    show()
    fireEvent.click(await screen.findByRole("button", { name: "Add provider" }))

    save()

    expect(await screen.findAllByText("This field is required.")).toHaveLength(3)
    expect(field("Issuer URL").getAttribute("aria-invalid")).toBe("true")
    expect(api.create).not.toHaveBeenCalled()
  })

  it("creates a provider for the organization, without the trust switches", async () => {
    api.list.mockResolvedValue([])
    show()
    fireEvent.click(await screen.findByRole("button", { name: "Add provider" }))

    fireEvent.change(field("Name"), { target: { value: " Acme SSO " } })
    fireEvent.change(field("Issuer URL"), { target: { value: "https://idp.example.test/realms/acme" } })
    fireEvent.change(field("Client ID"), { target: { value: "fim-one" } })
    fireEvent.change(field("Client secret"), { target: { value: "s3cret" } })
    expect((screen.getByLabelText("Create an account on first sign-in") as HTMLButtonElement).disabled).toBe(true)
    save()

    await waitFor(() => expect(api.create).toHaveBeenCalledTimes(1))
    expect(api.create).toHaveBeenCalledWith({
      org_id: "org1",
      name: "Acme SSO",
      provider_type: "oidc",
      config: { issuer: "https://idp.example.test/realms/acme", client_id: "fim-one" },
      secret: "s3cret",
      is_active: true,
    })
    expect(toast.success).toHaveBeenCalledWith("Identity provider added.")
  })

  it("lets a platform administrator set the trust switches", async () => {
    show({ platformAdmin: true })
    fireEvent.pointerDown(await screen.findByRole("button", { name: "Actions" }), { button: 0 })
    fireEvent.click(await screen.findByRole("menuitem", { name: "Edit" }))

    // Editing shows the callback address and never the stored secret.
    expect(await screen.findByText("https://api.example.test/api/auth/sso/idp1/callback")).toBeTruthy()
    expect(field("Client secret").value).toBe("")
    fireEvent.click(screen.getByLabelText("Match existing accounts by verified email"))
    save()

    await waitFor(() => expect(api.update).toHaveBeenCalledTimes(1))
    expect(api.update).toHaveBeenCalledWith("idp1", {
      name: "Acme Keycloak",
      config: { issuer: "https://idp.example.test/realms/acme", client_id: "fim-one" },
      is_active: true,
      allow_signup: false,
      email_trusted: true,
    })
  })

  it("puts a refused address under its field", async () => {
    api.list.mockResolvedValue([])
    api.create.mockRejectedValue(
      new ApiError(400, "blocked", "identity_provider_url_blocked", { field: "issuer" }),
    )
    show()
    fireEvent.click(await screen.findByRole("button", { name: "Add provider" }))
    fireEvent.change(field("Name"), { target: { value: "x" } })
    fireEvent.change(field("Issuer URL"), { target: { value: "http://10.0.0.5/" } })
    fireEvent.change(field("Client ID"), { target: { value: "fim-one" } })
    save()

    expect(await screen.findByText(/This address is not allowed/)).toBeTruthy()
    expect(toast.error).not.toHaveBeenCalled()
  })

  it("asks before throwing away an edited form", async () => {
    api.list.mockResolvedValue([])
    show()
    fireEvent.click(await screen.findByRole("button", { name: "Add provider" }))
    fireEvent.change(field("Name"), { target: { value: "x" } })

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }))

    expect(await screen.findByText("Unsaved Changes")).toBeTruthy()
    expect(field("Name").value).toBe("x")
  })
})
