import { afterEach, describe, expect, it } from "vitest"

import { SIGN_IN_MARKER_TTL_MS, markSignInStarted, takeSignInMarker } from "@/lib/sign-in-marker"

describe("sign-in marker", () => {
  afterEach(() => sessionStorage.clear())

  it("answers once for a sign-in this tab started", () => {
    markSignInStarted(1_000)

    expect(takeSignInMarker(2_000)).toBe(true)
    expect(takeSignInMarker(2_000)).toBe(false)
  })

  it("is not there unless a sign-in was started", () => {
    expect(takeSignInMarker()).toBe(false)
  })

  it("is random each time", () => {
    markSignInStarted(1_000)
    const first = sessionStorage.getItem("fim_sign_in_pending")
    markSignInStarted(1_000)

    expect(sessionStorage.getItem("fim_sign_in_pending")).not.toBe(first)
  })

  it("does not outlive the sign-in it was written for", () => {
    markSignInStarted(1_000)

    expect(takeSignInMarker(1_000 + SIGN_IN_MARKER_TTL_MS + 1)).toBe(false)
    expect(sessionStorage.getItem("fim_sign_in_pending")).toBeNull()
  })

  it.each(["yes", "1", "deadbeef.1000", `${"a".repeat(32)}.9999999999999`])(
    "does not take a value it did not write: %s",
    (value) => {
      sessionStorage.setItem("fim_sign_in_pending", value)

      expect(takeSignInMarker(5_000)).toBe(false)
    },
  )
})
