import { afterEach, describe, expect, it, vi } from "vitest"

vi.mock("@/lib/api", () => ({
  artifactApi: {
    link: vi.fn(async (url: string) => ({
      url: `${url}?token=signed`,
      preview_url: `${url}/preview?token=signed`,
      expires_at: "",
    })),
    officePreview: vi.fn(),
  },
}))

import { fetchArtifact, isOfficePreviewable } from "../artifact-rich-preview"

describe("isOfficePreviewable", () => {
  it("knows the three Office formats only", () => {
    expect(isOfficePreviewable("report.DOCX")).toBe(true)
    expect(isOfficePreviewable("sheet.xlsx")).toBe(true)
    expect(isOfficePreviewable("deck.pptx")).toBe(true)
    expect(isOfficePreviewable("old.doc")).toBe(false)
    expect(isOfficePreviewable("page.html")).toBe(false)
  })
})

describe("fetchArtifact", () => {
  afterEach(() => vi.unstubAllGlobals())

  it("falls back to a signed link when the session token is refused", async () => {
    const calls: string[] = []
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        calls.push(url)
        return new Response("ok", { status: url.includes("token=") ? 200 : 401 })
      }),
    )
    const res = await fetchArtifact("/api/conversations/c/artifacts/a")
    expect(await res.text()).toBe("ok")
    expect(calls).toEqual([
      "/api/conversations/c/artifacts/a",
      "/api/conversations/c/artifacts/a?token=signed",
    ])
  })
})
