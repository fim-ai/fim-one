/**
 * The messages the embedded chat and its host page exchange (`postMessage`).
 *
 * Both directions are checked: the embedded page accepts a message only from
 * its parent window and from an origin its embed key allows, and once the
 * host's first message is accepted, only from that origin. The host's
 * bootstrap script (`public/embed/fim-embed-v1.js`) accepts a message only
 * from its own iframe and from the FIM One origin. Neither side posts to `*`.
 */

export const PROTOCOL_VERSION = 1
/** Marks a message sent by the host page (bootstrap script). */
export const HOST_SOURCE = "fim-embed-host"
/** Marks a message sent by the embedded page. */
export const FRAME_SOURCE = "fim-embed"

const MAX_TOKEN_CHARS = 4096
const MAX_REF_CHARS = 200
const MAX_CONTEXT_FIELDS = 200
const MAX_CONTEXT_TEXT = 20000

export type PageFieldValue = string | number | boolean

export interface PageContext {
  fields?: Record<string, PageFieldValue>
  text?: string
}

export type HostMessage =
  | { type: "init"; token: string; businessRef: string | null; pageContext: PageContext | null }
  | { type: "token"; token: string }
  | { type: "context"; pageContext: PageContext | null }
  | { type: "business_ref"; businessRef: string | null }

export type FrameMessage =
  | { type: "ready" }
  | { type: "token_request" }
  | { type: "close" }

/** Whether *origin* is exactly one of *allowed* (no patterns, no `*`). */
export function isAllowedOrigin(origin: string, allowed: readonly string[]): boolean {
  return origin !== "null" && origin !== "*" && allowed.includes(origin)
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

function readRef(value: unknown): string | null | undefined {
  if (value === null || value === undefined || value === "") return null
  if (typeof value !== "string" || value.length > MAX_REF_CHARS) return undefined
  return value.trim() || null
}

function readToken(value: unknown): string | undefined {
  return typeof value === "string" && value.length > 0 && value.length <= MAX_TOKEN_CHARS
    ? value
    : undefined
}

/** A page context in the shape the server accepts, or `undefined` when malformed. */
export function readPageContext(value: unknown): PageContext | null | undefined {
  if (value === null || value === undefined) return null
  if (!isRecord(value)) return undefined
  const out: PageContext = {}
  if (value.fields !== undefined) {
    if (!isRecord(value.fields)) return undefined
    const entries = Object.entries(value.fields).slice(0, MAX_CONTEXT_FIELDS)
    const fields: Record<string, PageFieldValue> = {}
    for (const [k, v] of entries) {
      if (typeof v === "string" || typeof v === "boolean" || (typeof v === "number" && Number.isFinite(v))) {
        fields[k] = v
      }
    }
    out.fields = fields
  }
  if (value.text !== undefined) {
    if (typeof value.text !== "string") return undefined
    out.text = value.text.slice(0, MAX_CONTEXT_TEXT)
  }
  return out
}

/** The host message carried by *data*, or `null` when it is not a valid one. */
export function parseHostMessage(data: unknown): HostMessage | null {
  if (!isRecord(data) || data.source !== HOST_SOURCE || data.v !== PROTOCOL_VERSION) return null
  switch (data.type) {
    case "init": {
      const token = readToken(data.token)
      const businessRef = readRef(data.businessRef)
      const pageContext = readPageContext(data.pageContext)
      if (token === undefined || businessRef === undefined || pageContext === undefined) return null
      return { type: "init", token, businessRef, pageContext }
    }
    case "token": {
      const token = readToken(data.token)
      return token === undefined ? null : { type: "token", token }
    }
    case "context": {
      const pageContext = readPageContext(data.pageContext)
      return pageContext === undefined ? null : { type: "context", pageContext }
    }
    case "business_ref": {
      const businessRef = readRef(data.businessRef)
      return businessRef === undefined ? null : { type: "business_ref", businessRef }
    }
    default:
      return null
  }
}

/**
 * The host message of *event*, when it comes from *parent* and from an
 * allowed origin. *expectedOrigin*, once the host is known, must match too.
 */
export function acceptHostEvent(
  event: Pick<MessageEvent, "data" | "origin" | "source">,
  options: { parent: unknown; allowedOrigins: readonly string[]; expectedOrigin: string | null },
): HostMessage | null {
  if (event.source !== options.parent || options.parent === null) return null
  if (!isAllowedOrigin(event.origin, options.allowedOrigins)) return null
  if (options.expectedOrigin !== null && event.origin !== options.expectedOrigin) return null
  return parseHostMessage(event.data)
}

export function frameMessage(message: FrameMessage): Record<string, unknown> {
  return { source: FRAME_SOURCE, v: PROTOCOL_VERSION, ...message }
}

/** The embed key id an embed token names (`ek`), read without verifying it. */
export function tokenEmbedKeyId(token: string): string | null {
  const part = token.split(".")[1]
  if (!part) return null
  try {
    const json = atob(part.replace(/-/g, "+").replace(/_/g, "/").padEnd(Math.ceil(part.length / 4) * 4, "="))
    const claims: unknown = JSON.parse(json)
    return isRecord(claims) && typeof claims.ek === "string" ? claims.ek : null
  } catch {
    return null
  }
}
