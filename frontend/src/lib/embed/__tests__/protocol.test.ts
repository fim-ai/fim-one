import { describe, expect, it } from "vitest"

import { embedKeyParam, frameAncestors } from "@/lib/embed/frame-policy"
import {
  acceptHostEvent,
  frameMessage,
  isAllowedOrigin,
  parseHostMessage,
  readPageContext,
  tokenEmbedKeyId,
} from "@/lib/embed/protocol"

const HOST = "https://host.example.com"
const parent = { name: "parent-window" }

function host(data: Record<string, unknown>) {
  return { source: "fim-embed-host", v: 1, ...data }
}

function tokenFor(ek: string): string {
  const b64 = (o: unknown) => btoa(JSON.stringify(o)).replace(/=+$/, "").replace(/\+/g, "-").replace(/\//g, "_")
  return `${b64({ alg: "HS256" })}.${b64({ type: "embed", ek, sub: "u" })}.sig`
}

describe("origins", () => {
  it("accepts exactly a listed origin and never a wildcard or opaque origin", () => {
    expect(isAllowedOrigin(HOST, [HOST])).toBe(true)
    expect(isAllowedOrigin("https://evil.example.com", [HOST])).toBe(false)
    expect(isAllowedOrigin(`${HOST}.evil.com`, [HOST])).toBe(false)
    expect(isAllowedOrigin("null", ["null"])).toBe(false)
    expect(isAllowedOrigin("*", ["*"])).toBe(false)
  })
})

describe("host messages", () => {
  const init = host({ type: "init", token: tokenFor("k1"), businessRef: "HT-1", pageContext: { fields: { a: 1 } } })

  it("parses each message type and refuses unknown or malformed ones", () => {
    expect(parseHostMessage(init)).toEqual({
      type: "init",
      token: tokenFor("k1"),
      businessRef: "HT-1",
      pageContext: { fields: { a: 1 } },
    })
    expect(parseHostMessage(host({ type: "token", token: "t" }))).toEqual({ type: "token", token: "t" })
    expect(parseHostMessage(host({ type: "business_ref", businessRef: "" }))).toEqual({
      type: "business_ref",
      businessRef: null,
    })
    expect(parseHostMessage(host({ type: "context", pageContext: null }))).toEqual({
      type: "context",
      pageContext: null,
    })
    expect(parseHostMessage({ ...init, source: "other" })).toBeNull()
    expect(parseHostMessage({ ...init, v: 2 })).toBeNull()
    expect(parseHostMessage(host({ type: "init", token: "" }))).toBeNull()
    expect(parseHostMessage(host({ type: "init", token: "x".repeat(5000) }))).toBeNull()
    expect(parseHostMessage(host({ type: "business_ref", businessRef: "x".repeat(201) }))).toBeNull()
    expect(parseHostMessage(host({ type: "grant_admin" }))).toBeNull()
    expect(parseHostMessage("init")).toBeNull()
  })

  it("keeps only plain scalar fields of a page context", () => {
    expect(readPageContext({ fields: { a: "x", b: 2, c: true, d: { nested: 1 }, e: Infinity }, text: "t" })).toEqual({
      fields: { a: "x", b: 2, c: true },
      text: "t",
    })
    expect(readPageContext({ fields: [] })).toBeUndefined()
    expect(readPageContext({ text: 5 })).toBeUndefined()
  })

  it("accepts an event only from the parent window and an allowed origin", () => {
    const base = { allowedOrigins: [HOST], expectedOrigin: null, parent }
    expect(acceptHostEvent({ data: init, origin: HOST, source: parent as never }, base)).not.toBeNull()
    expect(acceptHostEvent({ data: init, origin: "https://evil.example.com", source: parent as never }, base)).toBeNull()
    expect(acceptHostEvent({ data: init, origin: HOST, source: { other: true } as never }, base)).toBeNull()
    expect(acceptHostEvent({ data: init, origin: HOST, source: null }, { ...base, parent: null })).toBeNull()
    // Once the host is known, another allowed origin is not it.
    expect(
      acceptHostEvent(
        { data: init, origin: "https://second.example.com", source: parent as never },
        { allowedOrigins: [HOST, "https://second.example.com"], expectedOrigin: HOST, parent },
      ),
    ).toBeNull()
  })

  it("wraps what the frame sends and reads the key a token names", () => {
    expect(frameMessage({ type: "ready" })).toEqual({ source: "fim-embed", v: 1, type: "ready" })
    expect(tokenEmbedKeyId(tokenFor("key-1"))).toBe("key-1")
    expect(tokenEmbedKeyId("garbage")).toBeNull()
  })
})

describe("frame policy", () => {
  it("lists the key's origins or nobody", () => {
    expect(frameAncestors([HOST, "http://localhost:5173"])).toBe(
      "frame-ancestors https://host.example.com http://localhost:5173; img-src 'self' data: blob:",
    )
    expect(frameAncestors([])).toBe("frame-ancestors 'none'; img-src 'self' data: blob:")
    // Nothing that would widen the directive gets through.
    expect(frameAncestors(["*", "https:", "https://a.com https://b.com", "'self'"])).toBe("frame-ancestors 'none'; img-src 'self' data: blob:")
  })

  it("reads a well-formed key from the URL", () => {
    expect(embedKeyParam(new URLSearchParams("key=abc-123"))).toBe("abc-123")
    expect(embedKeyParam(new URLSearchParams("key=a b"))).toBeNull()
    expect(embedKeyParam(new URLSearchParams(""))).toBeNull()
  })
})
