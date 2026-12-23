import { beforeEach, describe, expect, it, vi } from "vitest"

import { giveLoginLanguage, keepLoginLanguage, takeLoginLanguage } from "@/lib/login-language"

const updateProfile = vi.hoisted(() => vi.fn())
vi.mock("@/lib/api", () => ({ authApi: { updateProfile } }))

beforeEach(() => sessionStorage.clear())

describe("the language picked on the sign-in page", () => {
  it("is handed over once", () => {
    keepLoginLanguage("ja")
    expect(takeLoginLanguage()).toBe("ja")
    expect(takeLoginLanguage()).toBeNull()
  })

  it("is forgotten when the choice goes back to automatic", () => {
    keepLoginLanguage("ja")
    keepLoginLanguage("auto")
    expect(takeLoginLanguage()).toBeNull()
  })

  it("is nothing where storage is refused", () => {
    const refuse = vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("denied")
    })
    expect(takeLoginLanguage()).toBeNull()
    refuse.mockRestore()
  })

  it("never replaces an account's own language, and is not kept for the next account", async () => {
    keepLoginLanguage("ja")
    expect(await giveLoginLanguage({ preferred_language: "ko" })).toBe(false)
    expect(await giveLoginLanguage({ preferred_language: "auto" })).toBe(false)
    expect(updateProfile).not.toHaveBeenCalled()
  })
})
