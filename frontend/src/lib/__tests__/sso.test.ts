import { afterEach, describe, expect, it, vi } from "vitest"

import {
  heldByIdentityProvider,
  providerLogoutUrl,
  sessionIsNotRenewed,
  startSsoSignIn,
  usesIdentityProvider,
} from "@/lib/sso"

const binding = (provider: string) => ({ provider, bound_at: "2026-01-01T00:00:00Z" })

describe("usesIdentityProvider", () => {
  it("is false without bindings or with built-in providers only", () => {
    expect(usesIdentityProvider(null)).toBe(false)
    expect(usesIdentityProvider({})).toBe(false)
    expect(usesIdentityProvider({ oauth_bindings: [binding("github"), binding("feishu")] })).toBe(false)
  })

  it("is true when a configured provider is linked", () => {
    expect(
      usesIdentityProvider({ oauth_bindings: [binding("github"), binding("0b5e6c1e-7f8e-4b62-9f0e-2f2f2f2f2f2f")] }),
    ).toBe(true)
  })
})

describe("heldByIdentityProvider", () => {
  const configured = binding("0b5e6c1e-7f8e-4b62-9f0e-2f2f2f2f2f2f")

  it("is true without a password when every link is a configured provider", () => {
    expect(heldByIdentityProvider({ has_password: false, oauth_bindings: [configured] })).toBe(true)
    expect(heldByIdentityProvider({ oauth_bindings: [configured, binding("another-configured-id")] })).toBe(true)
  })

  it("is false with a password, with a social sign-in or without any link", () => {
    expect(heldByIdentityProvider(null)).toBe(false)
    expect(heldByIdentityProvider({ has_password: false })).toBe(false)
    expect(heldByIdentityProvider({ has_password: false, oauth_bindings: [] })).toBe(false)
    expect(heldByIdentityProvider({ has_password: true, oauth_bindings: [configured] })).toBe(false)
    expect(heldByIdentityProvider({ has_password: false, oauth_bindings: [configured, binding("github")] })).toBe(false)
    expect(heldByIdentityProvider({ has_password: false, oauth_bindings: [binding("github")] })).toBe(false)
  })
})

const refreshToken = (payload: object) =>
  `h.${btoa(JSON.stringify(payload)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "")}.s`

describe("sessionIsNotRenewed", () => {
  it("is true for a session started through a configured provider", () => {
    expect(sessionIsNotRenewed(refreshToken({ type: "refresh", method: "sso:oidc" }))).toBe(true)
    expect(sessionIsNotRenewed(refreshToken({ type: "refresh", method: "sso:ldap" }))).toBe(true)
  })

  it("is false for every other session and for anything unreadable", () => {
    for (const method of ["password", "email_code", "oauth:github", undefined]) {
      expect(sessionIsNotRenewed(refreshToken({ type: "refresh", method }))).toBe(false)
    }
    expect(sessionIsNotRenewed(null)).toBe(false)
    expect(sessionIsNotRenewed("not-a-token")).toBe(false)
    expect(sessionIsNotRenewed("a.%%%.c")).toBe(false)
  })
})

describe("providerLogoutUrl", () => {
  it("returns an http(s) address", () => {
    expect(providerLogoutUrl({ logout_url: "https://idp.example.test/logout?x=1" })).toBe(
      "https://idp.example.test/logout?x=1",
    )
  })

  it("returns nothing for anything else", () => {
    expect(providerLogoutUrl(null)).toBeNull()
    expect(providerLogoutUrl({ logout_url: null })).toBeNull()
    expect(providerLogoutUrl({ logout_url: "javascript:alert(1)" })).toBeNull()
    expect(providerLogoutUrl({ logout_url: "/relative" })).toBeNull()
  })
})

describe("startSsoSignIn", () => {
  afterEach(() => {
    vi.restoreAllMocks()
    document.body.innerHTML = ""
  })

  it("posts a form to the provider's authorize address", () => {
    const submit = vi.spyOn(HTMLFormElement.prototype, "submit").mockImplementation(() => {})

    startSsoSignIn("https://api.example.test", "0b5e6c1e-7f8e-4b62-9f0e-2f2f2f2f2f2f")

    const form = document.querySelector("form")
    expect(form?.method).toBe("post")
    expect(form?.action).toBe(
      "https://api.example.test/api/auth/sso/0b5e6c1e-7f8e-4b62-9f0e-2f2f2f2f2f2f/authorize",
    )
    expect(submit).toHaveBeenCalledTimes(1)
    // The callback page takes the tokens of this sign-in only.
    expect(sessionStorage.getItem("fim_sign_in_pending")).toMatch(/^[0-9a-f]{32}\.\d+$/)
  })

  it("keeps a provider id inside its path segment", () => {
    vi.spyOn(HTMLFormElement.prototype, "submit").mockImplementation(() => {})

    startSsoSignIn("https://api.example.test", "../../evil?x=1")

    expect(document.querySelector("form")?.action).toBe(
      "https://api.example.test/api/auth/sso/..%2F..%2Fevil%3Fx%3D1/authorize",
    )
  })
})
