import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { cleanup, render, waitFor } from "@testing-library/react"

import { ACCESS_TOKEN_KEY, OAUTH_2FA_TOKEN_KEY, REFRESH_TOKEN_KEY } from "@/lib/constants"
import { keepLoginLanguage, takeLoginLanguage } from "@/lib/login-language"
import { markSignInStarted } from "@/lib/sign-in-marker"
import AuthCallbackPage from "@/app/auth/callback/page"

const search = vi.hoisted(() => ({ value: "" }))
const updateProfile = vi.hoisted(() => vi.fn())
vi.mock("@/lib/api", () => ({ authApi: { updateProfile } }))
vi.mock("next/navigation", () => ({
  useSearchParams: () => new URLSearchParams(search.value),
}))

const realLocation = window.location
let sentTo: string | null

function arrive(hash: string, query = ""): void {
  search.value = query
  sentTo = null
  Object.defineProperty(window, "location", {
    configurable: true,
    value: {
      hash,
      pathname: "/auth/callback",
      get href() {
        return `http://localhost:3000/auth/callback${hash}`
      },
      set href(url: string) {
        sentTo = url
      },
    },
  })
}

const tokens = `#access_token=at&refresh_token=rt&user=${encodeURIComponent(
  JSON.stringify({ id: "u1", preferred_language: "auto" }),
)}`

describe("auth callback", () => {
  beforeEach(() => {
    localStorage.clear()
    sessionStorage.clear()
  })
  afterEach(() => {
    cleanup()
    Object.defineProperty(window, "location", { configurable: true, value: realLocation })
    vi.restoreAllMocks()
  })

  it("stores the tokens of a sign-in this tab started", async () => {
    markSignInStarted()
    sessionStorage.setItem("fim_oauth_redirect", "/agents")
    arrive(tokens)

    render(<AuthCallbackPage />)

    await waitFor(() => expect(sentTo).toBe("/agents"))
    expect(localStorage.getItem(ACCESS_TOKEN_KEY)).toBe("at")
    expect(localStorage.getItem(REFRESH_TOKEN_KEY)).toBe("rt")
    expect(sessionStorage.getItem("fim_sign_in_pending")).toBeNull()
  })

  it("gives the account the language picked on the sign-in page", async () => {
    updateProfile.mockResolvedValue({ id: "u1", preferred_language: "ja" })
    markSignInStarted()
    keepLoginLanguage("ja")
    arrive(tokens)

    render(<AuthCallbackPage />)

    await waitFor(() => expect(sentTo).toBe("/"))
    expect(updateProfile).toHaveBeenCalledWith({ preferred_language: "ja" })
    expect(document.cookie).toContain("NEXT_LOCALE=ja")
    expect(takeLoginLanguage()).toBeNull()
  })

  it("does not store tokens that arrive by a link from elsewhere", async () => {
    const replace = vi.spyOn(window.history, "replaceState").mockImplementation(() => {})
    arrive(tokens)

    render(<AuthCallbackPage />)

    await waitFor(() => expect(sentTo).toBe("/login?error=sign_in_not_started"))
    expect(localStorage.getItem(ACCESS_TOKEN_KEY)).toBeNull()
    expect(localStorage.getItem(REFRESH_TOKEN_KEY)).toBeNull()
    expect(replace).toHaveBeenCalledWith(null, "", "/auth/callback")
  })

  it("keeps the reason when dropping the fragment runs the page again", async () => {
    vi.spyOn(window.history, "replaceState").mockImplementation(() => {
      window.location.hash = ""
    })
    arrive(tokens)
    const { rerender } = render(<AuthCallbackPage />)
    await waitFor(() => expect(sentTo).toBe("/login?error=sign_in_not_started"))

    // Next.js hands out new search params after replaceState.
    rerender(<AuthCallbackPage />)

    expect(sentTo).toBe("/login?error=sign_in_not_started")
  })

  it("takes the marker once: the same link again is refused", async () => {
    vi.spyOn(window.history, "replaceState").mockImplementation(() => {})
    markSignInStarted()
    arrive(tokens)
    render(<AuthCallbackPage />)
    await waitFor(() => expect(sentTo).toBe("/"))
    cleanup()
    localStorage.clear()

    arrive(tokens)
    render(<AuthCallbackPage />)

    await waitFor(() => expect(sentTo).toBe("/login?error=sign_in_not_started"))
    expect(localStorage.getItem(ACCESS_TOKEN_KEY)).toBeNull()
  })

  it("hands a second-factor step on only for a sign-in this tab started", async () => {
    vi.spyOn(window.history, "replaceState").mockImplementation(() => {})
    arrive("#requires_2fa=1&temp_token=tt")
    render(<AuthCallbackPage />)
    await waitFor(() => expect(sentTo).toBe("/login?error=sign_in_not_started"))
    expect(sessionStorage.getItem(OAUTH_2FA_TOKEN_KEY)).toBeNull()
    cleanup()

    markSignInStarted()
    arrive("#requires_2fa=1&temp_token=tt")
    render(<AuthCallbackPage />)

    await waitFor(() => expect(sentTo).toBe("/login"))
    expect(sessionStorage.getItem(OAUTH_2FA_TOKEN_KEY)).toBe("tt")
  })

  it("passes an error on to the sign-in page and drops the marker", async () => {
    markSignInStarted()
    arrive("", "error=sso_email_taken")

    render(<AuthCallbackPage />)

    await waitFor(() => expect(sentTo).toBe("/login?error=sso_email_taken"))
    expect(sessionStorage.getItem("fim_sign_in_pending")).toBeNull()
  })
})
