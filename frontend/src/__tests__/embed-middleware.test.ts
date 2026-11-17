// @vitest-environment node
import { afterEach, describe, expect, it, vi } from "vitest"
import { NextRequest } from "next/server"

import { config, middleware } from "@/middleware"

afterEach(() => {
  vi.unstubAllGlobals()
})

function stubPolicy(origins: string[] | "fail") {
  const fetchMock = vi.fn(async (_url: string) =>
    origins === "fail"
      ? Promise.reject(new Error("down"))
      : new Response(JSON.stringify({ origins }), { status: 200 }),
  )
  vi.stubGlobal("fetch", fetchMock)
  return fetchMock
}

describe("the embedded page's frame policy header", () => {
  it("allows exactly the key's origins", async () => {
    const fetchMock = stubPolicy(["https://host.example.com"])
    const res = await middleware(new NextRequest("http://fim.test/embed/chat?key=key-a"))
    expect(res.headers.get("Content-Security-Policy")).toBe("frame-ancestors https://host.example.com; img-src 'self' data: blob:")
    expect(String(fetchMock.mock.calls[0][0])).toContain("/api/embed/frame-policy?key=key-a")
  })

  it("allows nobody for a key with no origins, no key, or when the policy cannot be read", async () => {
    stubPolicy([])
    let res = await middleware(new NextRequest("http://fim.test/embed/chat?key=key-b"))
    expect(res.headers.get("Content-Security-Policy")).toBe("frame-ancestors 'none'; img-src 'self' data: blob:")
    res = await middleware(new NextRequest("http://fim.test/embed/chat"))
    expect(res.headers.get("Content-Security-Policy")).toBe("frame-ancestors 'none'; img-src 'self' data: blob:")
    stubPolicy("fail")
    res = await middleware(new NextRequest("http://fim.test/embed/chat?key=key-c"))
    expect(res.headers.get("Content-Security-Policy")).toBe("frame-ancestors 'none'; img-src 'self' data: blob:")
  })

  it("runs on the embedded pages only", () => {
    expect(config.matcher).toEqual(["/embed/:path*"])
  })
})

describe("every other page", () => {
  it("may be framed by the site itself only", async () => {
    const nextConfig = (await import("../../next.config")).default as {
      headers: () => Promise<{ source: string; headers: { key: string; value: string }[] }[]>
    }
    const rules = await nextConfig.headers()
    const rule = rules.find((r) => r.headers.some((h) => h.key === "Content-Security-Policy"))
    expect(rule).toBeTruthy()
    const source = new RegExp(`^${rule!.source}$`)
    expect(source.test("/agents")).toBe(true)
    expect(source.test("/login")).toBe(true)
    expect(source.test("/embed/chat")).toBe(false)
    expect(rule!.headers).toEqual(
      expect.arrayContaining([
        { key: "Content-Security-Policy", value: "frame-ancestors 'self'" },
        { key: "X-Frame-Options", value: "SAMEORIGIN" },
      ]),
    )
  })
})
