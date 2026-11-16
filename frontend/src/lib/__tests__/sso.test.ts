import { describe, expect, it } from "vitest"

import { providerLogoutUrl, usesIdentityProvider } from "@/lib/sso"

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
