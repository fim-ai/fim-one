"use client"

import { useEffect, useState } from "react"
import { useTranslations } from "next-intl"
import { Loader2 } from "lucide-react"
import { toast } from "sonner"

import { TurnTraceView } from "@/components/traces/turn-trace-view"
import { ScrollArea } from "@/components/ui/scroll-area"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"
import { apiFetch, ApiError } from "@/lib/api"
import { getErrorMessage } from "@/lib/error-utils"
import type { TurnSummary, TurnTrace } from "@/types/trace"

interface ApiResponse<T> {
  data: T
}

/** Where a trace comes from: the owner's turn of one message, or a ready URL. */
export type TraceSource =
  | { kind: "message"; conversationId: string; messageId: string }
  | { kind: "url"; url: string }

type State =
  | { status: "loading" }
  | { status: "ready"; trace: TurnTrace }
  | { status: "missing" }
  | { status: "failed"; message: string }

async function loadTrace(source: TraceSource): Promise<TurnTrace | null> {
  if (source.kind === "url") {
    const res = await apiFetch<ApiResponse<TurnTrace>>(source.url)
    return res.data
  }
  const base = `/api/conversations/${encodeURIComponent(source.conversationId)}/turns`
  const turns = await apiFetch<ApiResponse<{ items: TurnSummary[] }>>(
    `${base}?message_id=${encodeURIComponent(source.messageId)}`,
  )
  const turn = turns.data.items[0]
  if (!turn) return null
  const res = await apiFetch<ApiResponse<TurnTrace>>(`${base}/${encodeURIComponent(turn.turn_id)}`)
  return res.data
}

/** The trace of one turn in a side sheet, as the workflow execution trace is shown. */
export function TurnTraceSheet({
  open,
  onOpenChange,
  source,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  source: TraceSource | null
}) {
  const t = useTranslations("traces")
  return (
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent side="right" className="w-full sm:max-w-3xl p-0 flex flex-col">
        <SheetHeader className="px-6 pt-6 pb-3 border-b border-border/40 shrink-0">
          <SheetTitle className="text-sm">{t("title")}</SheetTitle>
          <SheetDescription className="text-xs">{t("description")}</SheetDescription>
        </SheetHeader>
        <ScrollArea className="flex-1 min-h-0">
          <div className="px-6 py-4">{open && source && <TurnTraceLoader source={source} />}</div>
        </ScrollArea>
      </SheetContent>
    </Sheet>
  )
}

/** Loads and shows one trace; the list pages use it inline. */
export function TurnTraceLoader({ source }: { source: TraceSource }) {
  const t = useTranslations("traces")
  const tError = useTranslations("errors")
  const [state, setState] = useState<State>({ status: "loading" })
  const key = source.kind === "url" ? source.url : `${source.conversationId}/${source.messageId}`

  useEffect(() => {
    let cancelled = false
    setState({ status: "loading" })
    loadTrace(source)
      .then((trace) => {
        if (cancelled) return
        setState(trace ? { status: "ready", trace } : { status: "missing" })
      })
      .catch((err: unknown) => {
        if (cancelled) return
        if (err instanceof ApiError && err.status === 404) {
          setState({ status: "missing" })
          return
        }
        const message = getErrorMessage(err, tError)
        toast.error(message)
        setState({ status: "failed", message })
      })
    return () => {
      cancelled = true
    }
    // ``key`` stands for ``source``: a new object with the same target is the same trace.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key])

  if (state.status === "loading") {
    return (
      <div className="flex items-center justify-center py-16">
        <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" />
      </div>
    )
  }
  if (state.status === "missing") {
    return <p className="py-10 text-center text-sm text-muted-foreground">{t("noTrace")}</p>
  }
  if (state.status === "failed") {
    return (
      <div role="alert" className="py-10 text-center text-sm text-destructive">
        <p>{t("loadFailed")}</p>
        <p className="mt-1 text-xs">{state.message}</p>
      </div>
    )
  }
  return <TurnTraceView trace={state.trace} />
}
