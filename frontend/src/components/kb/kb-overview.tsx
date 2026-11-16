"use client"

import { useCallback, useEffect, useMemo, useState } from "react"
import { useTranslations } from "next-intl"
import { toast } from "sonner"
import { Loader2, RefreshCw, Sparkles } from "lucide-react"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Skeleton } from "@/components/ui/skeleton"
import { ApiError, kbApi } from "@/lib/api"
import { getErrorMessage } from "@/lib/error-utils"
import { cn } from "@/lib/utils"
import { useDateFormatter } from "@/hooks/use-date-formatter"
import type { KBOverview, KBOverviewLink, KBOverviewState } from "@/types/kb"

const NODE_RADIUS = 13
const NODE_SPACING = 34
const MIN_RING_RADIUS = 110
const GRAPH_PADDING = 28
// How often the page asks again while a generation started elsewhere is under way.
const IN_PROGRESS_POLL_MS = 5000

/** Where each document sits on the ring, by its position in the index. */
export function ringLayout(count: number): { size: number; points: { x: number; y: number }[] } {
  const radius = Math.max(MIN_RING_RADIUS, (count * NODE_SPACING) / (2 * Math.PI))
  const center = radius + NODE_RADIUS + GRAPH_PADDING
  const points = Array.from({ length: count }, (_, i) => {
    const angle = (2 * Math.PI * i) / Math.max(count, 1) - Math.PI / 2
    return { x: center + radius * Math.cos(angle), y: center + radius * Math.sin(angle) }
  })
  return { size: center * 2, points }
}

function LinkMap({
  overview,
  selected,
  onSelect,
}: {
  overview: KBOverview
  selected: string | null
  onSelect: (id: string | null) => void
}) {
  const t = useTranslations("kb")
  const { size, points } = useMemo(
    () => ringLayout(overview.documents.length),
    [overview.documents.length],
  )
  const indexOf = useMemo(
    () => new Map(overview.documents.map((doc, i) => [doc.id, i])),
    [overview.documents],
  )
  const touches = (link: KBOverviewLink) =>
    selected !== null && (link.source === selected || link.target === selected)
  const neighbours = new Set(
    overview.links.filter(touches).flatMap((link) => [link.source, link.target]),
  )

  return (
    <svg
      viewBox={`0 0 ${size} ${size}`}
      className="mx-auto w-full max-w-[560px] text-muted-foreground"
      role="group"
      aria-label={t("overviewGraphLabel")}
      data-testid="kb-overview-graph"
    >
      {overview.links.map((link) => {
        const a = points[indexOf.get(link.source) ?? -1]
        const b = points[indexOf.get(link.target) ?? -1]
        if (!a || !b) return null
        const active = touches(link)
        return (
          <line
            key={`${link.source}-${link.target}`}
            x1={a.x}
            y1={a.y}
            x2={b.x}
            y2={b.y}
            strokeWidth={1 + Math.min(link.shared.length, 4) * 0.6}
            className={cn(
              active ? "stroke-primary" : "stroke-current",
              selected !== null && !active ? "opacity-10" : "opacity-60",
            )}
          >
            <title>{link.shared.join(", ")}</title>
          </line>
        )
      })}
      {overview.documents.map((doc, i) => {
        const point = points[i]
        const isSelected = doc.id === selected
        const dimmed = selected !== null && !isSelected && !neighbours.has(doc.id)
        const toggle = () => onSelect(isSelected ? null : doc.id)
        return (
          <g
            key={doc.id}
            role="button"
            tabIndex={0}
            aria-pressed={isSelected}
            aria-label={t("overviewGraphNode", { number: i + 1, filename: doc.filename })}
            onClick={toggle}
            onKeyDown={(e) => {
              if (e.key === "Enter" || e.key === " ") {
                e.preventDefault()
                toggle()
              }
            }}
            className={cn(
              "cursor-pointer focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary",
              dimmed && "opacity-30",
            )}
          >
            <title>{doc.filename}</title>
            <circle
              cx={point.x}
              cy={point.y}
              r={NODE_RADIUS}
              strokeWidth={1.5}
              className={cn(
                isSelected ? "fill-primary stroke-primary" : "fill-background stroke-current",
              )}
            />
            <text
              x={point.x}
              y={point.y}
              textAnchor="middle"
              dominantBaseline="central"
              fontSize={11}
              className={cn(
                "select-none",
                isSelected ? "fill-primary-foreground" : "fill-foreground",
              )}
            >
              {i + 1}
            </text>
          </g>
        )
      })}
    </svg>
  )
}

export function KBOverviewPanel({ kbId }: { kbId: string }) {
  const t = useTranslations("kb")
  const tc = useTranslations("common")
  const tError = useTranslations("errors")
  const { formatDateTime } = useDateFormatter()

  const [state, setState] = useState<KBOverviewState | null>(null)
  const [isLoading, setIsLoading] = useState(true)
  const [loadFailed, setLoadFailed] = useState(false)
  const [isGenerating, setIsGenerating] = useState(false)
  const [quotaExceeded, setQuotaExceeded] = useState(false)
  const [selected, setSelected] = useState<string | null>(null)

  const load = useCallback(async () => {
    setIsLoading(true)
    setLoadFailed(false)
    try {
      setState(await kbApi.getOverview(kbId))
    } catch (err) {
      setLoadFailed(true)
      toast.error(getErrorMessage(err, tError))
    } finally {
      setIsLoading(false)
    }
  }, [kbId, tError])

  useEffect(() => {
    load()
  }, [load])

  // A generation started from another tab or window: wait for it here.
  const generatingElsewhere = !isGenerating && state?.generating === true
  useEffect(() => {
    if (!generatingElsewhere) return
    const id = setInterval(async () => {
      try {
        setState(await kbApi.getOverview(kbId))
      } catch {
        // The next tick asks again.
      }
    }, IN_PROGRESS_POLL_MS)
    return () => clearInterval(id)
  }, [generatingElsewhere, kbId])

  const generate = async () => {
    setIsGenerating(true)
    setQuotaExceeded(false)
    try {
      setState(await kbApi.generateOverview(kbId))
      setSelected(null)
      toast.success(t("overviewGenerated"))
    } catch (err) {
      if (err instanceof ApiError && err.errorCode === "token_quota_exceeded") {
        setQuotaExceeded(true)
      }
      if (err instanceof ApiError && err.errorCode === "kb_overview_in_progress") {
        // Started elsewhere in the meantime: show it as under way.
        setState((prev) => (prev ? { ...prev, generating: true } : prev))
      }
      toast.error(getErrorMessage(err, tError))
    } finally {
      setIsGenerating(false)
    }
  }

  if (isLoading && !state) {
    return (
      <div className="space-y-4">
        <Skeleton className="h-16 rounded-xl" />
        <Skeleton className="h-48 rounded-xl" />
      </div>
    )
  }

  if (loadFailed || !state) {
    return (
      <div className="flex flex-col items-center gap-3 py-10">
        <p className="text-sm text-muted-foreground">{t("overviewLoadFailed")}</p>
        <Button size="sm" variant="outline" onClick={load}>
          {tc("retry")}
        </Button>
      </div>
    )
  }

  const { overview, limits, ready_documents: readyDocuments } = state
  const busy = isGenerating || state.generating
  const numberOf = new Map(overview?.documents.map((doc, i) => [doc.id, i + 1]) ?? [])
  const nameOf = new Map(overview?.documents.map((doc) => [doc.id, doc.filename]) ?? [])
  const linksOf = (id: string) =>
    (overview?.links ?? [])
      .filter((link) => link.source === id || link.target === id)
      .map((link) => ({ other: link.source === id ? link.target : link.source, shared: link.shared }))

  const generateButton = (
    <Button
      size="sm"
      onClick={generate}
      disabled={busy || readyDocuments === 0}
      className="gap-1.5 shrink-0"
    >
      {busy ? (
        <Loader2 className="h-3.5 w-3.5 animate-spin" />
      ) : overview ? (
        <RefreshCw className="h-3.5 w-3.5" />
      ) : (
        <Sparkles className="h-3.5 w-3.5" />
      )}
      {busy
        ? t("overviewGenerating")
        : overview
          ? t("overviewRegenerate")
          : t("overviewGenerate")}
    </Button>
  )

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 space-y-1">
          <p className="text-sm text-muted-foreground">{t("overviewIntro")}</p>
          <p className="text-xs text-muted-foreground">
            {t("overviewLimits", {
              maxDocuments: limits.max_documents,
              chars: limits.chars_per_document,
            })}
          </p>
          {overview && (
            <p className="text-xs text-muted-foreground">
              {t("overviewMeta", {
                time: formatDateTime(overview.generated_at, "–"),
                used: overview.documents_used,
                total: overview.documents_total,
              })}
              {overview.model && <> &middot; {t("overviewMetaModel", { model: overview.model })}</>}
            </p>
          )}
        </div>
        {generateButton}
      </div>

      {generatingElsewhere && (
        <p role="status" className="text-sm text-muted-foreground">
          {t("overviewInProgress")}
        </p>
      )}
      {quotaExceeded && (
        <p role="alert" className="text-sm text-destructive">
          {t("overviewQuotaExceeded")}
        </p>
      )}
      {readyDocuments === 0 && (
        <p className="text-sm text-muted-foreground">{t("overviewNoDocuments")}</p>
      )}
      {overview && readyDocuments !== overview.documents_total && readyDocuments > 0 && (
        <p className="text-sm text-muted-foreground">
          {t("overviewStale", { count: readyDocuments })}
        </p>
      )}

      {!overview ? (
        <div className="flex flex-col items-center gap-1 rounded-md border border-dashed border-border py-12 text-center">
          <p className="text-sm font-medium text-foreground">{t("overviewEmptyTitle")}</p>
          <p className="max-w-md text-sm text-muted-foreground">{t("overviewEmptyDescription")}</p>
        </div>
      ) : (
        <>
          <Card className="gap-1 py-3">
            <CardHeader className="px-5">
              <CardTitle className="text-base font-medium">{t("overviewSummaryTitle")}</CardTitle>
            </CardHeader>
            <CardContent className="px-5">
              <p className="whitespace-pre-wrap text-sm leading-relaxed text-foreground">
                {overview.summary}
              </p>
            </CardContent>
          </Card>

          <Card className="gap-1 py-3">
            <CardHeader className="px-5">
              <CardTitle className="text-base font-medium">{t("overviewGraphTitle")}</CardTitle>
              <p className="text-sm text-muted-foreground">
                {t("overviewGraphSubtitle", { count: limits.links_per_document })}
              </p>
            </CardHeader>
            <CardContent className="px-5">
              {overview.links.length === 0 ? (
                <p className="py-6 text-center text-sm text-muted-foreground">
                  {t("overviewGraphEmpty")}
                </p>
              ) : (
                <LinkMap overview={overview} selected={selected} onSelect={setSelected} />
              )}
            </CardContent>
          </Card>

          <Card className="gap-1 py-3">
            <CardHeader className="px-5">
              <CardTitle className="text-base font-medium">{t("overviewIndexTitle")}</CardTitle>
              <p className="text-sm text-muted-foreground">
                {t("overviewIndexSubtitle", { count: overview.documents.length })}
              </p>
            </CardHeader>
            <CardContent className="px-5">
              <ol className="divide-y divide-border">
                {overview.documents.map((doc, i) => {
                  const links = linksOf(doc.id)
                  return (
                    <li
                      key={doc.id}
                      className={cn(
                        "space-y-1.5 py-3",
                        selected === doc.id && "rounded-md bg-accent/40 px-2",
                      )}
                    >
                      <p className="flex items-baseline gap-2 text-sm font-medium text-foreground">
                        <span className="tabular-nums text-muted-foreground">#{i + 1}</span>
                        <span className="break-all">{doc.filename}</span>
                      </p>
                      <p className="text-sm text-muted-foreground">
                        {doc.summary || t("overviewNoSummary")}
                      </p>
                      {doc.keywords.length > 0 && (
                        <div className="flex flex-wrap gap-1">
                          {doc.keywords.map((word) => (
                            <Badge
                              key={word}
                              variant="secondary"
                              className="h-5 px-1.5 py-0 text-[10px]"
                            >
                              {word}
                            </Badge>
                          ))}
                        </div>
                      )}
                      {links.length > 0 && (
                        <div className="text-xs text-muted-foreground">
                          <span className="font-medium">{t("overviewLinkedTo")}</span>
                          <ul className="mt-0.5 space-y-0.5">
                            {links.map((link) => (
                              <li key={link.other}>
                                {t("overviewLinkShared", {
                                  number: numberOf.get(link.other) ?? 0,
                                  filename: nameOf.get(link.other) ?? "",
                                  terms: link.shared.join(", "),
                                })}
                              </li>
                            ))}
                          </ul>
                        </div>
                      )}
                    </li>
                  )
                })}
              </ol>
            </CardContent>
          </Card>
        </>
      )}
    </div>
  )
}
