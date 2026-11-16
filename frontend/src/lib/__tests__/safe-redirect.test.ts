import { describe, expect, it } from "vitest"

import { isSafeRedirectPath, safeRedirectPath } from "@/lib/safe-redirect"

describe("safeRedirectPath", () => {
  it.each(["/", "/chat", "/agents/42?tab=runs#top", "/a//b", "/a\\b", "/login?redirect=//x"])(
    "keeps the site path %s",
    (path) => {
      expect(safeRedirectPath(path)).toBe(path)
    },
  )

  it.each([
    "//evil.example",
    "//evil.example/path",
    "/\\evil.example",
    "/\\/evil.example",
    "///evil.example",
    "/\t/evil.example",
    "/\n/evil.example",
    "/chat\r\nSet-Cookie: x=1",
    "https://evil.example/",
    "javascript:alert(1)",
    "evil.example",
    "\\\\evil.example",
    " /chat",
    "",
  ])("sends %j home instead", (path) => {
    expect(isSafeRedirectPath(path)).toBe(false)
    expect(safeRedirectPath(path)).toBe("/")
  })

  it("treats a missing value as none", () => {
    expect(safeRedirectPath(null)).toBe("/")
    expect(safeRedirectPath(undefined, "/onboarding")).toBe("/onboarding")
  })

  it("agrees with how a browser reads the kept paths", () => {
    for (const path of ["/chat", "/a//b", "/a\\b"]) {
      expect(new URL(path, "https://app.example.test").origin).toBe("https://app.example.test")
    }
    for (const path of ["//evil.example", "/\\evil.example", "/\t/evil.example"]) {
      expect(new URL(path, "https://app.example.test").origin).not.toBe("https://app.example.test")
    }
  })
})
