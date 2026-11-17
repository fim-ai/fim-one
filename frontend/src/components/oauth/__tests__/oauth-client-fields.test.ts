import { describe, expect, it } from "vitest"

import {
  EMPTY_OAUTH_FORM,
  oauthFieldErrors,
  oauthFormFrom,
  oauthInputFrom,
} from "@/components/oauth/oauth-client-fields"
import { resourcePath, takeOAuthReturnPath } from "@/lib/oauth-authorize"

describe("the OAuth client form", () => {
  it("never holds the stored secret and keeps it unless asked to clear it", () => {
    const form = oauthFormFrom({ client_id: "cid", token_endpoint: "https://a/token", has_client_secret: true })
    expect(form.client_secret).toBe("")
    expect(oauthInputFrom(form)).not.toHaveProperty("client_secret")
    expect(oauthInputFrom({ ...form, clear_secret: true }).client_secret).toBe("")
    expect(oauthInputFrom({ ...form, client_secret: " new " }).client_secret).toBe("new")
  })

  it("leaves a registered client's id out, so the registration is kept", () => {
    const form = oauthFormFrom({ client_id: "dyn-1", registered: true })
    expect(form.client_id).toBe("")
    expect(oauthInputFrom(form).client_id).toBeNull()
  })

  it("asks a connector for its client id and two endpoints", () => {
    const t = (key: string) => key
    expect(Object.keys(oauthFieldErrors(EMPTY_OAUTH_FORM, t)).sort()).toEqual([
      "oauth_authorization_endpoint",
      "oauth_client_id",
      "oauth_token_endpoint",
    ])
  })
})

describe("returning from the provider", () => {
  it("returns to a path on this site only, once", () => {
    sessionStorage.setItem("fim_oauth2_return", "/connectors/abc")
    expect(takeOAuthReturnPath()).toBe("/connectors/abc")
    expect(takeOAuthReturnPath()).toBeNull()
    sessionStorage.setItem("fim_oauth2_return", "//evil.example")
    expect(takeOAuthReturnPath()).toBeNull()
  })

  it("falls back to the resource's own page", () => {
    expect(resourcePath("connector", "a b")).toBe("/connectors/a%20b")
    expect(resourcePath("mcp_server", "x")).toBe("/connectors?tab=mcp")
  })
})
