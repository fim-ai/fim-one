import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest"
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import { NextIntlClientProvider } from "next-intl"

import common from "../../../../messages/en/common.json"
import errors from "../../../../messages/en/errors.json"
import identityProviders from "../../../../messages/en/identityProviders.json"
import {
  IdentityProvidersManager,
  plainHttpOffThisMachine,
} from "@/components/identity/identity-providers-manager"
import { ApiError, type IdentityProvider } from "@/lib/api"

const api = vi.hoisted(() => ({
  list: vi.fn(),
  create: vi.fn(),
  update: vi.fn(),
  delete: vi.fn(),
  test: vi.fn(),
  sync: vi.fn(),
}))
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), warning: vi.fn() }))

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
  source_approved: true,
  config_fingerprint: "fp-1",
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
  // What the select's popover calls and jsdom does not have.
  Element.prototype.scrollIntoView = vi.fn()
  Element.prototype.hasPointerCapture = vi.fn(() => false)
  Element.prototype.releasePointerCapture = vi.fn()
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

  const edit = async () => {
    fireEvent.pointerDown(await screen.findByRole("button", { name: "Actions" }), { button: 0 })
    fireEvent.click(await screen.findByRole("menuitem", { name: "Edit" }))
  }

  it("lets a platform administrator set the trust switches of an instance-wide provider", async () => {
    api.list.mockResolvedValue([provider({ org_id: null, org_name: null })])
    show({ orgId: null, platformAdmin: true })
    await edit()

    // Editing shows the callback address and never the stored secret.
    expect(await screen.findByText("https://api.example.test/api/auth/sso/idp1/callback")).toBeTruthy()
    expect(field("Client secret").value).toBe("")
    fireEvent.click(screen.getByLabelText("Match existing accounts by verified email"))
    save()

    await waitFor(() => expect(api.update).toHaveBeenCalledTimes(1))
    // The fingerprint of the provider as it was read goes with the switches.
    expect(api.update).toHaveBeenCalledWith("idp1", {
      name: "Acme Keycloak",
      config: { issuer: "https://idp.example.test/realms/acme", client_id: "fim-one" },
      is_active: true,
      allow_signup: false,
      email_trusted: true,
      config_fingerprint: "fp-1",
    })
  })

  it("offers no email matching for an organization's provider", async () => {
    show({ platformAdmin: true })
    await edit()

    await screen.findByLabelText("Create an account on first sign-in")
    expect(screen.queryByLabelText("Match existing accounts by verified email")).toBeNull()
    expect(screen.getByText(/never matched to an existing account by email/)).toBeTruthy()
    fireEvent.click(screen.getByLabelText("Create an account on first sign-in"))
    save()

    await waitFor(() => expect(api.update).toHaveBeenCalledTimes(1))
    expect(api.update).toHaveBeenCalledWith("idp1", {
      name: "Acme Keycloak",
      config: { issuer: "https://idp.example.test/realms/acme", client_id: "fim-one" },
      is_active: true,
      allow_signup: true,
      config_fingerprint: "fp-1",
    })
  })

  it("asks for the secret again when the address moved to another host", async () => {
    api.update.mockRejectedValue(
      new ApiError(400, "secret", "identity_provider_secret_required", { field: "secret" }),
    )
    show()
    await edit()
    await screen.findByLabelText("Client secret")
    save()

    expect(await screen.findByText(/The address changed\. Enter the secret again/)).toBeTruthy()
    expect(field("Client secret").getAttribute("aria-invalid")).toBe("true")
  })

  it("lets a platform administrator approve a changed address, naming what they read", async () => {
    api.list.mockResolvedValue([provider({ source_approved: false })])
    show({ platformAdmin: true })

    expect(await screen.findByText("Needs approval")).toBeTruthy()
    fireEvent.pointerDown(screen.getByRole("button", { name: "Actions" }), { button: 0 })
    fireEvent.click(await screen.findByRole("menuitem", { name: "Approve address" }))
    const dialog = await screen.findByRole("alertdialog")
    expect(dialog.textContent).toContain("https://idp.example.test/realms/acme")
    expect(dialog.textContent).toContain("3 accounts")
    fireEvent.click(within(dialog).getByRole("button", { name: "Approve address" }))

    await waitFor(() =>
      expect(api.update).toHaveBeenCalledWith("idp1", {
        approve_source: true,
        config_fingerprint: "fp-1",
      }),
    )
  })

  it("shows the organization that the address waits, without the approval", async () => {
    api.list.mockResolvedValue([provider({ source_approved: false })])
    show()

    expect(await screen.findByText("Needs approval")).toBeTruthy()
    fireEvent.pointerDown(screen.getByRole("button", { name: "Actions" }), { button: 0 })
    await screen.findByRole("menuitem", { name: "Edit" })
    expect(screen.queryByRole("menuitem", { name: "Approve address" })).toBeNull()
  })

  it("says so and reloads when the provider changed while it was open", async () => {
    api.update.mockRejectedValue(
      new ApiError(409, "changed", "identity_provider_config_changed", {}),
    )
    show({ platformAdmin: true })
    await edit()
    fireEvent.click(await screen.findByLabelText("Create an account on first sign-in"))
    save()

    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        expect.stringMatching(/configuration was changed while you had it open/),
      ),
    )
    await waitFor(() => expect(api.list).toHaveBeenCalledTimes(2))
    expect(screen.queryByLabelText("Create an account on first sign-in")).toBeNull()
  })

  it("puts a refused address under its field", async () => {
    api.list.mockResolvedValue([])
    api.create.mockRejectedValue(
      new ApiError(400, "blocked", "identity_provider_url_blocked", { field: "issuer" }),
    )
    show()
    fireEvent.click(await screen.findByRole("button", { name: "Add provider" }))
    fireEvent.change(field("Name"), { target: { value: "x" } })
    fireEvent.change(field("Issuer URL"), { target: { value: "https://10.0.0.5/" } })
    fireEvent.change(field("Client ID"), { target: { value: "fim-one" } })
    save()

    expect(await screen.findByText(/This address is not allowed/)).toBeTruthy()
    expect(toast.error).not.toHaveBeenCalled()
  })

  it("says https is required when a plain http address is refused", async () => {
    api.list.mockResolvedValue([])
    api.create.mockRejectedValue(
      new ApiError(400, "insecure", "identity_provider_url_blocked", { field: "issuer" }),
    )
    show()
    fireEvent.click(await screen.findByRole("button", { name: "Add provider" }))
    fireEvent.change(field("Name"), { target: { value: "x" } })
    fireEvent.change(field("Issuer URL"), { target: { value: "http://idp.example.com" } })
    fireEvent.change(field("Client ID"), { target: { value: "fim-one" } })
    save()

    expect(await screen.findByText(/must use https/)).toBeTruthy()
    expect(screen.queryByText(/This address is not allowed/)).toBeNull()
  })

  it("tells plain http off this machine from loopback and https", () => {
    expect(plainHttpOffThisMachine("http://idp.example.com")).toBe(true)
    expect(plainHttpOffThisMachine("HTTP://10.0.0.5:8080/realms/x")).toBe(true)
    expect(plainHttpOffThisMachine("http://localhost:8080")).toBe(false)
    expect(plainHttpOffThisMachine("http://127.0.0.1:8080")).toBe(false)
    expect(plainHttpOffThisMachine("http://[::1]:8080")).toBe(false)
    expect(plainHttpOffThisMachine("https://idp.example.com")).toBe(false)
    expect(plainHttpOffThisMachine("not a url")).toBe(false)
  })

  const ldap = () =>
    provider({
      id: "idp3",
      name: "Directory",
      provider_type: "ldap",
      config: {
        server_url: "ldaps://ldap.example.test",
        bind_dn: "cn=svc,dc=acme,dc=test",
        user_base_dn: "ou=people,dc=acme,dc=test",
      },
    })

  const openMenu = async () =>
    fireEvent.pointerDown(await screen.findByRole("button", { name: "Actions" }), { button: 0 })

  it("requires the service account password for a new LDAP provider", async () => {
    api.list.mockResolvedValue([])
    show()
    fireEvent.click(await screen.findByRole("button", { name: "Add provider" }))
    fireEvent.change(field("Name"), { target: { value: "Directory" } })
    fireEvent.keyDown(screen.getByRole("combobox"), { key: "ArrowDown" })
    fireEvent.click(await screen.findByRole("option", { name: "LDAP" }))

    fireEvent.change(field("Directory server"), { target: { value: "ldaps://ldap.example.test" } })
    fireEvent.change(field("Service account DN"), { target: { value: "cn=svc,dc=acme,dc=test" } })
    fireEvent.change(field("User base DN"), { target: { value: "ou=people,dc=acme,dc=test" } })
    save()

    expect(await screen.findByText("This field is required.")).toBeTruthy()
    expect(field("Service account password").getAttribute("aria-invalid")).toBe("true")
    expect(api.create).not.toHaveBeenCalled()

    fireEvent.change(field("Service account password"), { target: { value: "pw" } })
    save()
    await waitFor(() => expect(api.create).toHaveBeenCalledTimes(1))
    expect(api.create.mock.calls[0][0]).toMatchObject({
      provider_type: "ldap",
      secret: "pw",
      config: {
        server_url: "ldaps://ldap.example.test",
        bind_dn: "cn=svc,dc=acme,dc=test",
        user_base_dn: "ou=people,dc=acme,dc=test",
      },
    })
  })

  it("offers the directory sync to a platform administrator, after a confirmation", async () => {
    api.list.mockResolvedValue([ldap()])
    api.sync.mockResolvedValue({ checked: 4, missing: 1, disabled: 1 })
    show({ platformAdmin: true })
    await openMenu()

    // An LDAP provider has no callback address to copy.
    expect(screen.queryByRole("menuitem", { name: "Copy callback URL" })).toBeNull()
    fireEvent.click(await screen.findByRole("menuitem", { name: "Sync with directory" }))
    expect(api.sync).not.toHaveBeenCalled()
    fireEvent.click(await screen.findByRole("button", { name: "Sync" }))

    await waitFor(() => expect(api.sync).toHaveBeenCalledWith("idp3"))
    expect(toast.success).toHaveBeenCalledWith("Checked 4, not in the directory 1, disabled 1.")
  })

  it("does not offer the directory sync to an organization administrator", async () => {
    api.list.mockResolvedValue([ldap()])
    show({ platformAdmin: false })
    await openMenu()

    expect(await screen.findByRole("menuitem", { name: "Test connection" })).toBeTruthy()
    expect(screen.queryByRole("menuitem", { name: "Sync with directory" })).toBeNull()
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
