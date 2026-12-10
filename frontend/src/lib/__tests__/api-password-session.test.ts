import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import { authApi } from "@/lib/api"
import { ACCESS_TOKEN_KEY, REFRESH_TOKEN_KEY } from "@/lib/constants"

const answer = (data: object) =>
  new Response(JSON.stringify({ success: true, data }), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  })

const session = { access_token: "new-access", refresh_token: "new-refresh", token_type: "bearer", expires_in: 7200 }

describe("the session a password change answers with", () => {
  beforeEach(() => {
    localStorage.setItem(ACCESS_TOKEN_KEY, "old-access")
    localStorage.setItem(REFRESH_TOKEN_KEY, "old-refresh")
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    localStorage.clear()
  })

  const stored = () => [localStorage.getItem(ACCESS_TOKEN_KEY), localStorage.getItem(REFRESH_TOKEN_KEY)]

  it("is stored after changing the password", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => answer({ message: "Password changed successfully", ...session })))

    await authApi.changePassword({ current_password: "a", new_password: "b" })

    expect(stored()).toEqual(["new-access", "new-refresh"])
  })

  it("is stored after setting a password, and the account is still returned", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => answer({ id: "u1", has_password: true, ...session })))

    const user = await authApi.setPassword({ new_password: "b" })

    expect(user.has_password).toBe(true)
    expect(stored()).toEqual(["new-access", "new-refresh"])
  })

  it("is stored after resetting the password by emailed code", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => answer({ message: "Password reset successfully", ...session })))

    await authApi.resetPassword({ code: "424242", new_password: "b" })

    expect(stored()).toEqual(["new-access", "new-refresh"])
  })

  it("leaves the stored session alone when the answer carries none", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => answer({ message: "Password changed successfully" })))

    await authApi.changePassword({ current_password: "a", new_password: "b" })

    expect(stored()).toEqual(["old-access", "old-refresh"])
  })
})
