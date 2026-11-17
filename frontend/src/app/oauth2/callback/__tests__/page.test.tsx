import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { cleanup, render, screen, waitFor } from "@testing-library/react"
import { NextIntlClientProvider } from "next-intl"

import oauth from "../../../../../messages/en/oauth.json"
import errors from "../../../../../messages/en/errors.json"
import { ApiError } from "@/lib/api"
import OAuthCallbackPage from "@/app/oauth2/callback/page"

const api = vi.hoisted(() => ({ callback: vi.fn() }))
const router = vi.hoisted(() => ({ replace: vi.fn(), push: vi.fn() }))
const search = vi.hoisted(() => ({ value: "" }))

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  oauth2Api: api,
}))
vi.mock("next/navigation", () => ({
  useRouter: () => router,
  useSearchParams: () => new URLSearchParams(search.value),
}))

function show(query: string) {
  search.value = query
  return render(
    <NextIntlClientProvider locale="en" messages={{ oauth, errors }}>
      <OAuthCallbackPage />
    </NextIntlClientProvider>,
  )
}

describe("the OAuth callback page", () => {
  beforeEach(() => {
    api.callback.mockReset()
    router.replace.mockReset()
    sessionStorage.clear()
  })
  afterEach(cleanup)

  it("posts the code and state with the session, then returns where it started", async () => {
    sessionStorage.setItem("fim_oauth2_return", "/connectors?tab=mcp")
    api.callback.mockResolvedValue({
      resource_type: "mcp_server",
      resource_id: "s1",
      name: "Remote",
      authorized: true,
    })
    show("code=c-1&state=st-1&iss=https%3A%2F%2Fauth.example.com")
    await waitFor(() => expect(router.replace).toHaveBeenCalledWith("/connectors?tab=mcp"))
    expect(api.callback).toHaveBeenCalledWith({
      state: "st-1",
      code: "c-1",
      error: null,
      iss: "https://auth.example.com",
    })
    expect(await screen.findByText("Remote is authorized.")).toBeTruthy()
    // The code does not stay in the address bar.
    expect(window.location.search).toBe("")
  })

  it("shows why it failed and does not navigate away", async () => {
    api.callback.mockRejectedValue(new ApiError(400, "bad", "oauth_state_invalid"))
    show("code=c-1&state=st-1")
    expect(await screen.findByText("The authorization did not complete.")).toBeTruthy()
    expect(screen.getByText(errors.oauth_state_invalid)).toBeTruthy()
    expect(router.replace).not.toHaveBeenCalled()
  })

  it("sends nothing without a state", async () => {
    show("code=c-1")
    expect(await screen.findByText(oauth.callbackMissing)).toBeTruthy()
    expect(api.callback).not.toHaveBeenCalled()
  })
})
