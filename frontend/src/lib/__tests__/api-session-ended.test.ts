import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import { apiFetch, setAuthFailureCallback } from "@/lib/api"
import { ACCESS_TOKEN_KEY, REFRESH_TOKEN_KEY, USER_KEY } from "@/lib/constants"

const answer = (status: number, body: object) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } })

describe("a session the server no longer renews", () => {
  beforeEach(() => {
    localStorage.setItem(ACCESS_TOKEN_KEY, "expired-access")
    localStorage.setItem(REFRESH_TOKEN_KEY, "provider-refresh")
    localStorage.setItem(USER_KEY, "{}")
  })

  afterEach(() => {
    setAuthFailureCallback(null)
    vi.unstubAllGlobals()
    localStorage.clear()
  })

  it("sends the user to the sign-in page: no error reaches the caller", async () => {
    const calls: string[] = []
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        calls.push(url)
        return url.endsWith("/api/auth/refresh")
          ? answer(401, { error_code: "sso_session_ended", detail: "sso_session_ended" })
          : answer(401, { detail: "Token has expired" })
      }),
    )
    const toSignIn = vi.fn()
    setAuthFailureCallback(toSignIn)
    const settled = vi.fn()

    void apiFetch("/api/agents").then(settled, settled)
    await vi.waitFor(() => expect(toSignIn).toHaveBeenCalledTimes(1))

    // One request, one refused renewal, and nothing retried after it.
    expect(calls.map((url) => new URL(url, "http://x").pathname)).toEqual(["/api/agents", "/api/auth/refresh"])
    expect(localStorage.getItem(ACCESS_TOKEN_KEY)).toBeNull()
    expect(localStorage.getItem(REFRESH_TOKEN_KEY)).toBeNull()
    expect(localStorage.getItem(USER_KEY)).toBeNull()
    // The caller gets neither a result nor an error to show as a toast.
    await new Promise((resolve) => setTimeout(resolve, 20))
    expect(settled).not.toHaveBeenCalled()
  })
})
