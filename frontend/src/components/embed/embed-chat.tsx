"use client"

import { useCallback, useEffect, useRef, useState } from "react"
import { useTranslations } from "next-intl"
import { History, Loader2, MessageSquarePlus, Send, Square, Tag, X } from "lucide-react"

import { Button } from "@/components/ui/button"
import { Textarea } from "@/components/ui/textarea"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { ApiError } from "@/lib/api"
import {
  embedApi,
  fetchFramePolicy,
  streamTurn,
  type EmbedAgent,
  type EmbedConversation,
} from "@/lib/embed/api"
import {
  acceptHostEvent,
  frameMessage,
  tokenEmbedKeyId,
  type FrameMessage,
  type PageContext,
} from "@/lib/embed/protocol"
import { getErrorMessage } from "@/lib/error-utils"
import { MarkdownContent } from "@/lib/markdown"
import { cn } from "@/lib/utils"

interface ChatLine {
  id: string
  role: "user" | "assistant"
  content: string
  failed?: boolean
  /** The answer of the running turn. */
  pending?: boolean
}

type Phase = "starting" | "not_embeddable" | "waiting" | "failed" | "ready" | "expired"

// Ask the host for a new token this long before the current one runs out.
const RENEW_BEFORE_MS = 60_000

function hasPageContext(ctx: PageContext | null): boolean {
  return !!ctx && (Object.keys(ctx.fields ?? {}).length > 0 || !!ctx.text?.trim())
}

/**
 * The embedded chat: one host user, the embed key's agents, and the
 * conversations of the host's current business object.
 *
 * It holds the embed token in memory only. The token, the business
 * reference and the page context arrive from the parent window, accepted
 * only from the origins the key allows (`lib/embed/protocol.ts`).
 */
export function EmbedChat({ embedKey }: { embedKey: string | null }) {
  const t = useTranslations("embed")
  const tc = useTranslations("common")
  const tError = useTranslations("errors")

  const [phase, setPhase] = useState<Phase>("starting")
  const [token, setToken] = useState<string | null>(null)
  const [expiresAt, setExpiresAt] = useState<number | null>(null)
  const [agents, setAgents] = useState<EmbedAgent[]>([])
  const [agentId, setAgentId] = useState<string | null>(null)
  const [businessRef, setBusinessRef] = useState<string | null>(null)
  const [pageContext, setPageContext] = useState<PageContext | null>(null)
  const [conversations, setConversations] = useState<EmbedConversation[]>([])
  const [conversationId, setConversationId] = useState<string | null>(null)
  const [lines, setLines] = useState<ChatLine[]>([])
  const [input, setInput] = useState("")
  const [busy, setBusy] = useState(false)
  const [historyOpen, setHistoryOpen] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)
  const [waitingApproval, setWaitingApproval] = useState(false)
  // A conversation is being fetched; a message sent now could go to the wrong one.
  const [opening, setOpening] = useState(false)
  const [sessionAttempt, setSessionAttempt] = useState(0)
  // Set once the first session is read; a renewed token does not start over.
  const [started, setStarted] = useState(false)

  const allowedRef = useRef<string[]>([])
  const hostOriginRef = useRef<string | null>(null)
  const tokenRef = useRef<string | null>(null)
  const abortRef = useRef<AbortController | null>(null)
  const bottomRef = useRef<HTMLDivElement | null>(null)
  const startedRef = useRef(false)
  // Only the latest request of each kind may set the state; an older answer is dropped.
  const openSeq = useRef(0)
  const listSeq = useRef(0)
  // Read by a turn that ends after the business object changed.
  const businessRefRef = useRef(businessRef)
  useEffect(() => {
    businessRefRef.current = businessRef
  }, [businessRef])

  const post = useCallback((message: FrameMessage) => {
    const target = hostOriginRef.current
    if (!target || window.parent === window) return
    window.parent.postMessage(frameMessage(message), target)
  }, [])

  // -- Who may talk to this page -------------------------------------------
  useEffect(() => {
    let cancelled = false
    if (!embedKey || window.parent === window) {
      setPhase("not_embeddable")
      return
    }
    fetchFramePolicy(embedKey)
      .then((origins) => {
        if (cancelled) return
        allowedRef.current = origins
        if (origins.length === 0) {
          setPhase("not_embeddable")
          return
        }
        setPhase("waiting")
        // Only an allowed origin can receive it; the others drop it unseen.
        for (const origin of origins) {
          window.parent.postMessage(frameMessage({ type: "ready" }), origin)
        }
      })
      .catch(() => !cancelled && setPhase("not_embeddable"))
    return () => {
      cancelled = true
    }
  }, [embedKey])

  const adoptToken = useCallback(
    (next: string): boolean => {
      // A token of another key is not this page's to use.
      if (tokenEmbedKeyId(next) !== embedKey) return false
      tokenRef.current = next
      setToken(next)
      return true
    },
    [embedKey],
  )

  useEffect(() => {
    const onMessage = (event: MessageEvent) => {
      const message = acceptHostEvent(event, {
        parent: window.parent,
        allowedOrigins: allowedRef.current,
        expectedOrigin: hostOriginRef.current,
      })
      if (!message) return
      if (message.type === "init") {
        if (!adoptToken(message.token)) return
        hostOriginRef.current = event.origin
        setBusinessRef(message.businessRef)
        setPageContext(message.pageContext)
      } else if (message.type === "token") {
        if (adoptToken(message.token)) {
          setPhase((p) => (p !== "expired" ? p : startedRef.current ? "ready" : "waiting"))
        }
      } else if (message.type === "context") {
        setPageContext(message.pageContext)
      } else if (message.type === "business_ref") {
        setBusinessRef(message.businessRef)
      }
    }
    window.addEventListener("message", onMessage)
    return () => window.removeEventListener("message", onMessage)
  }, [adoptToken])

  // -- The session ----------------------------------------------------------
  const failed = useCallback(
    (err: unknown) => {
      if (err instanceof ApiError && err.status === 401) {
        setPhase("expired")
        post({ type: "token_request" })
        return
      }
      setNotice(getErrorMessage(err, tError))
    },
    [post, tError],
  )

  useEffect(() => {
    if (!token) return
    let cancelled = false
    embedApi
      .session(token)
      .then((info) => {
        if (cancelled) return
        setAgents(info.agents)
        setExpiresAt(Date.parse(info.expires_at))
        setAgentId((current) =>
          current && info.agents.some((a) => a.id === current) ? current : (info.agents[0]?.id ?? null),
        )
        setPhase("ready")
        startedRef.current = true
        setStarted(true)
      })
      .catch((err) => {
        if (cancelled) return
        // Without a first session there is no chat to show the notice in.
        if (!startedRef.current) setPhase("failed")
        failed(err)
      })
    return () => {
      cancelled = true
    }
  }, [token, failed, sessionAttempt])

  const retrySession = () => {
    setNotice(null)
    setPhase("waiting")
    setSessionAttempt((n) => n + 1)
  }

  useEffect(() => {
    if (!expiresAt) return
    const wait = Math.max(expiresAt - Date.now() - RENEW_BEFORE_MS, 1_000)
    const timer = setTimeout(() => post({ type: "token_request" }), wait)
    return () => clearTimeout(timer)
  }, [expiresAt, post])

  const loadConversations = useCallback(async () => {
    const current = tokenRef.current
    if (!current) return
    const seq = ++listSeq.current
    try {
      const items = await embedApi.list(current, businessRefRef.current)
      if (seq === listSeq.current) setConversations(items)
    } catch (err) {
      if (seq === listSeq.current) failed(err)
    }
  }, [failed])

  /** Leaves the open conversation: its turn stops and its late answers are dropped. */
  const clearView = useCallback((): number => {
    abortRef.current?.abort()
    abortRef.current = null
    setBusy(false)
    setNotice(null)
    setWaitingApproval(false)
    setOpening(false)
    setConversationId(null)
    setLines([])
    return ++openSeq.current
  }, [])

  const openConversation = useCallback(
    async (conv: EmbedConversation | null) => {
      const seq = clearView()
      setConversationId(conv?.id ?? null)
      if (conv?.agent_id) setAgentId(conv.agent_id)
      const current = tokenRef.current
      if (!conv || !current) return
      setOpening(true)
      try {
        const messages = await embedApi.messages(current, conv.id)
        if (seq !== openSeq.current) return
        setLines(messages.map((m) => ({ id: m.id, role: m.role, content: m.content })))
      } catch (err) {
        if (seq === openSeq.current) failed(err)
      } finally {
        if (seq === openSeq.current) setOpening(false)
      }
    },
    [clearView, failed],
  )

  // The business object changed (or was cleared): its conversations, and
  // the most recent one of the object resumed.
  useEffect(() => {
    if (!started) return
    const current = tokenRef.current
    if (!current) return
    const seq = clearView()
    setConversations([])
    void loadConversations()
    if (!businessRef) return
    setOpening(true)
    embedApi
      .latest(current, businessRef)
      .then((conv) => {
        // The user may have opened another conversation meanwhile.
        if (seq === openSeq.current) void openConversation(conv)
      })
      .catch((err) => {
        if (seq !== openSeq.current) return
        setOpening(false)
        failed(err)
      })
    // Only the first session or a new reference starts over, not a new token.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [started, businessRef])

  useEffect(() => {
    bottomRef.current?.scrollIntoView?.({ block: "end" })
  }, [lines])

  // -- Sending --------------------------------------------------------------
  const send = async () => {
    const q = input.trim()
    const current = tokenRef.current
    if (!q || !current || !agentId || busy || opening) return
    // Set before the conversation is created, so leaving it or Stop ends the turn there too.
    const controller = new AbortController()
    abortRef.current = controller
    const seq = openSeq.current
    // Leaving the conversation has already released these for the next turn.
    const release = () => {
      if (abortRef.current !== controller) return
      abortRef.current = null
      setBusy(false)
      setWaitingApproval(false)
    }
    setBusy(true)
    setNotice(null)
    let convId = conversationId
    try {
      if (!convId) {
        // A new conversation keeps the business object it was started on.
        const conv = await embedApi.create(current, agentId, businessRef)
        convId = conv.id
        if (seq === openSeq.current) setConversationId(conv.id)
      }
    } catch (err) {
      if (!controller.signal.aborted) failed(err)
      release()
      return
    }
    if (controller.signal.aborted) {
      release()
      return
    }
    const answerId = `a-${Date.now()}`
    setInput("")
    setLines((prev) => [
      ...prev,
      { id: `u-${Date.now()}`, role: "user", content: q },
      { id: answerId, role: "assistant", content: "", pending: true },
    ])
    const sentContext = hasPageContext(pageContext) ? pageContext : null
    let hasText = false
    try {
      await streamTurn(
        current,
        { q, conversation_id: convId, agent_id: agentId, page_context: sentContext },
        {
          onWaiting: () => {
            if (!controller.signal.aborted) setWaitingApproval(true)
          },
          onDelta: (text) => {
            if (controller.signal.aborted) return
            hasText = true
            setWaitingApproval(false)
            setLines((prev) =>
              prev.map((l) => (l.id === answerId ? { ...l, content: l.content + text } : l)),
            )
          },
          onDone: (answer) => {
            if (controller.signal.aborted) return
            if (answer === null) {
              // The stream was cut: a partial answer would look complete.
              if (hasText) setNotice(t("failed"))
              return
            }
            setLines((prev) =>
              prev.map((l) => (l.id === answerId && !l.content ? { ...l, content: answer } : l)),
            )
          },
          onError: (err) => {
            if (controller.signal.aborted) return
            setLines((prev) =>
              prev.map((l) => (l.id === answerId ? { ...l, content: t("failed"), failed: true } : l)),
            )
            failed(err)
          },
        },
        controller.signal,
      )
    } catch (err) {
      if (!controller.signal.aborted) failed(err)
    } finally {
      const stopped = controller.signal.aborted
      setLines((prev) =>
        prev.map((l) => {
          if (l.id !== answerId) return l
          if (l.content) return { ...l, pending: false }
          return { ...l, pending: false, content: t(stopped ? "stopped" : "failed"), failed: !stopped }
        }),
      )
      release()
      void loadConversations()
    }
  }

  const stop = () => abortRef.current?.abort()

  const newChat = () => {
    setHistoryOpen(false)
    void openConversation(null)
  }

  // -- Rendering ------------------------------------------------------------
  if (phase === "starting" || phase === "waiting") {
    return (
      <div className="flex h-screen items-center justify-center bg-background text-sm text-muted-foreground">
        <Loader2 className="mr-2 h-4 w-4 animate-spin" />
        {t("connecting")}
      </div>
    )
  }
  if (phase === "failed") {
    return (
      <div
        role="alert"
        className="flex h-screen flex-col items-center justify-center gap-3 bg-background px-6 text-center text-sm"
      >
        <p>{t("connectFailed")}</p>
        {notice && <p className="text-xs text-destructive">{notice}</p>}
        <Button variant="outline" size="sm" onClick={retrySession}>
          {tc("retry")}
        </Button>
      </div>
    )
  }
  if (phase === "not_embeddable") {
    return (
      <div className="flex h-screen items-center justify-center bg-background px-6 text-center text-sm text-muted-foreground">
        {t("notEmbeddable")}
      </div>
    )
  }

  const agent = agents.find((a) => a.id === agentId) ?? null

  return (
    <div className="flex h-screen flex-col bg-background text-sm">
      <header className="flex shrink-0 items-center gap-2 border-b border-border px-3 py-2">
        {agents.length > 1 ? (
          <Select
            value={agentId ?? undefined}
            onValueChange={(value) => {
              setAgentId(value)
              void openConversation(null)
            }}
          >
            <SelectTrigger className="h-8 w-full max-w-[14rem]" aria-label={t("agent")}>
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {agents.map((a) => (
                <SelectItem key={a.id} value={a.id}>
                  {a.name}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        ) : (
          <span className="truncate font-medium">{agent?.name ?? t("noAgents")}</span>
        )}
        <div className="ml-auto flex items-center gap-1">
          <Button
            variant="ghost"
            size="sm"
            className="h-8 w-8 p-0"
            aria-label={t("history")}
            aria-pressed={historyOpen}
            onClick={() => {
              setHistoryOpen((open) => !open)
              void loadConversations()
            }}
          >
            <History className="h-4 w-4" />
          </Button>
          <Button variant="ghost" size="sm" className="h-8 w-8 p-0" aria-label={t("newChat")} onClick={newChat}>
            <MessageSquarePlus className="h-4 w-4" />
          </Button>
          <Button
            variant="ghost"
            size="sm"
            className="h-8 w-8 p-0"
            aria-label={t("close")}
            onClick={() => post({ type: "close" })}
          >
            <X className="h-4 w-4" />
          </Button>
        </div>
      </header>

      {businessRef && (
        <div className="flex shrink-0 items-center gap-2 border-b border-border bg-muted/40 px-3 py-1.5 text-xs">
          <Tag className="h-3.5 w-3.5 text-muted-foreground" />
          <span className="truncate" title={businessRef}>
            {t("businessRef", { ref: businessRef })}
          </span>
          <button
            type="button"
            className="ml-auto rounded px-1.5 py-0.5 text-muted-foreground hover:bg-accent hover:text-accent-foreground focus-visible:outline-2 focus-visible:outline-ring"
            onClick={() => setBusinessRef(null)}
          >
            {t("clearRef")}
          </button>
        </div>
      )}

      {phase === "expired" && (
        <div role="status" className="shrink-0 border-b border-border bg-muted/40 px-3 py-1.5 text-xs text-muted-foreground">
          {t("expired")}
        </div>
      )}

      {historyOpen ? (
        <div className="flex-1 overflow-y-auto">
          {conversations.length === 0 ? (
            <p className="p-4 text-center text-muted-foreground">{t("emptyHistory")}</p>
          ) : (
            <ul className="divide-y divide-border">
              {conversations.map((conv) => (
                <li key={conv.id}>
                  <button
                    type="button"
                    className={cn(
                      "flex w-full flex-col items-start gap-0.5 px-3 py-2 text-left hover:bg-accent focus-visible:outline-2 focus-visible:outline-ring",
                      conv.id === conversationId && "bg-accent/60",
                    )}
                    onClick={() => {
                      setHistoryOpen(false)
                      void openConversation(conv)
                    }}
                  >
                    <span className="w-full truncate">{conv.title || t("untitled")}</span>
                    {conv.business_ref && (
                      <span className="text-xs text-muted-foreground">{conv.business_ref}</span>
                    )}
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>
      ) : (
        <div className="flex-1 space-y-3 overflow-y-auto px-3 py-3">
          {opening && (
            <Loader2 className="mx-auto mt-8 h-4 w-4 animate-spin text-muted-foreground" aria-label={tc("loading")} />
          )}
          {lines.length === 0 && !opening && (
            <p className="pt-8 text-center text-muted-foreground">{t("emptyChat")}</p>
          )}
          {lines.map((line) => (
            <div
              key={line.id}
              className={cn("flex", line.role === "user" ? "justify-end" : "justify-start")}
            >
              <div
                className={cn(
                  "max-w-[85%] rounded-lg px-3 py-2",
                  line.role === "user" ? "bg-primary text-primary-foreground whitespace-pre-wrap" : "bg-muted",
                  line.failed && "text-destructive",
                )}
              >
                {line.role === "assistant" ? (
                  line.content ? (
                    <MarkdownContent content={line.content} localImagesOnly />
                  ) : line.pending ? (
                    <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" />
                  ) : (
                    <span className="text-muted-foreground">{t("failed")}</span>
                  )
                ) : (
                  line.content
                )}
              </div>
            </div>
          ))}
          <div ref={bottomRef} />
        </div>
      )}

      {waitingApproval && (
        <p role="status" className="shrink-0 px-3 pb-1 text-xs text-muted-foreground">
          {t("waitingApproval")}
        </p>
      )}

      {notice && (
        <p role="alert" className="shrink-0 px-3 pb-1 text-xs text-destructive">
          {notice}
        </p>
      )}

      <footer className="shrink-0 border-t border-border p-2">
        {hasPageContext(pageContext) && (
          <p className="px-1 pb-1 text-xs text-muted-foreground">{t("contextAttached")}</p>
        )}
        <div className="flex items-end gap-2">
          <Textarea
            value={input}
            rows={2}
            placeholder={t("placeholder")}
            aria-label={t("placeholder")}
            disabled={phase !== "ready" || !agentId}
            className="min-h-0 resize-none"
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault()
                void send()
              }
            }}
          />
          {busy ? (
            <Button size="sm" variant="outline" className="h-9 w-9 p-0" aria-label={t("stop")} onClick={stop}>
              <Square className="h-4 w-4" />
            </Button>
          ) : (
            <Button
              size="sm"
              className="h-9 w-9 p-0"
              aria-label={t("send")}
              disabled={!input.trim() || opening || phase !== "ready" || !agentId}
              onClick={() => void send()}
            >
              <Send className="h-4 w-4" />
            </Button>
          )}
        </div>
      </footer>
    </div>
  )
}
