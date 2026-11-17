/**
 * The embedded chat's calls. Every request carries the embed token as a
 * bearer header; nothing here reads or writes the site's sign-in storage or
 * cookies, so an embedded page never acts as whoever is signed in on the site.
 */

import { ApiError } from "@/lib/api"
import { getApiBaseUrl, getApiDirectUrl } from "@/lib/constants"
import type { PageContext } from "@/lib/embed/protocol"
import { createSseParser, unwrapPayload } from "@/lib/sse-parser"

export interface EmbedAgent {
  id: string
  name: string
  description: string | null
  icon: string | null
}

export interface EmbedSessionInfo {
  embed_key_id: string
  display_name: string | null
  expires_at: string
  permissions_declared: boolean
  agents: EmbedAgent[]
}

export interface EmbedConversation {
  id: string
  title: string
  agent_id: string | null
  business_ref: string | null
  created_at: string
  updated_at: string | null
}

export interface EmbedMessage {
  id: string
  role: "user" | "assistant"
  content: string
  created_at: string
}

async function call<T>(token: string, path: string, init: RequestInit = {}): Promise<T> {
  const res = await fetch(`${getApiBaseUrl()}${path}`, {
    ...init,
    credentials: "omit",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${token}`,
      ...((init.headers as Record<string, string>) || {}),
    },
  })
  if (!res.ok) {
    const body = await res.json().catch(() => ({}))
    throw new ApiError(
      res.status,
      typeof body?.detail === "string" ? body.detail : `HTTP ${res.status}`,
      body?.error_code ?? null,
      body?.error_args ?? {},
    )
  }
  return (await res.json()) as T
}

export async function fetchFramePolicy(key: string): Promise<string[]> {
  const res = await fetch(
    `${getApiBaseUrl()}/api/embed/frame-policy?key=${encodeURIComponent(key)}`,
    { credentials: "omit" },
  )
  if (!res.ok) return []
  const body = (await res.json()) as { origins?: unknown }
  return Array.isArray(body.origins) ? body.origins.filter((o): o is string => typeof o === "string") : []
}

export const embedApi = {
  session: (token: string) =>
    call<{ data: EmbedSessionInfo }>(token, "/api/embed/session").then((r) => r.data),

  list: (token: string, businessRef: string | null) =>
    call<{ items: EmbedConversation[] }>(
      token,
      `/api/embed/conversations?size=50${businessRef ? `&business_ref=${encodeURIComponent(businessRef)}` : ""}`,
    ).then((r) => r.items),

  latest: (token: string, businessRef: string) =>
    call<{ data: EmbedConversation | null }>(
      token,
      `/api/embed/conversations/latest?business_ref=${encodeURIComponent(businessRef)}`,
    ).then((r) => r.data),

  create: (token: string, agentId: string, businessRef: string | null) =>
    call<{ data: EmbedConversation }>(token, "/api/embed/conversations", {
      method: "POST",
      body: JSON.stringify({ agent_id: agentId, business_ref: businessRef }),
    }).then((r) => r.data),

  messages: (token: string, conversationId: string) =>
    call<{ data: EmbedConversation & { messages: EmbedMessage[] } }>(
      token,
      `/api/embed/conversations/${encodeURIComponent(conversationId)}`,
    ).then((r) => r.data.messages),
}

export interface StreamHandlers {
  onDelta: (text: string) => void
  /** The turn waits for an approval or an answer the embedded chat cannot give. */
  onWaiting?: () => void
  onDone: (answer: string | null) => void
  onError: (err: ApiError) => void
}

/** One ReAct turn, streamed. Resolves when the stream ends. */
export async function streamTurn(
  token: string,
  body: {
    q: string
    conversation_id: string
    agent_id: string
    page_context: PageContext | null
  },
  handlers: StreamHandlers,
  signal?: AbortSignal,
): Promise<void> {
  const res = await fetch(`${getApiDirectUrl()}/api/react`, {
    method: "POST",
    credentials: "omit",
    signal,
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${token}`,
      "X-Timezone": Intl.DateTimeFormat().resolvedOptions().timeZone,
    },
    body: JSON.stringify(body),
  })
  if (!res.ok || !res.body) {
    const err = await res.json().catch(() => ({}))
    handlers.onError(
      new ApiError(
        res.status,
        typeof err?.detail === "string" ? err.detail : `HTTP ${res.status}`,
        err?.error_code ?? null,
        err?.error_args ?? {},
      ),
    )
    return
  }
  const reader = res.body.getReader()
  const decoder = new TextDecoder()
  const parser = createSseParser()
  let finished = false
  const handle = (event: string, raw: string) => {
    let data: unknown
    try {
      data = unwrapPayload(raw).data
    } catch {
      return
    }
    const payload = (data ?? {}) as Record<string, unknown>
    if (event === "answer" && payload.status === "delta" && typeof payload.content === "string") {
      handlers.onDelta(payload.content)
    } else if (event === "awaiting_confirmation" || event === "awaiting_user_question") {
      handlers.onWaiting?.()
    } else if (event === "done") {
      finished = true
      handlers.onDone(typeof payload.answer === "string" ? payload.answer : null)
    } else if (event === "error") {
      finished = true
      handlers.onError(
        new ApiError(
          500,
          typeof payload.message === "string" ? payload.message : "error",
          typeof payload.code === "string" ? payload.code.toLowerCase() : null,
        ),
      )
    }
  }
  for (;;) {
    const { value, done } = await reader.read()
    if (done) break
    for (const frame of parser.push(decoder.decode(value, { stream: true }))) {
      handle(frame.event, frame.data)
    }
  }
  for (const frame of parser.flush()) handle(frame.event, frame.data)
  if (!finished) handlers.onDone(null)
}
