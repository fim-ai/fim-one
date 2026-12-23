"use client"

import { useCallback, useEffect, useRef, useState } from "react"
import { usePathname, useRouter, useSearchParams } from "next/navigation"
import { useTranslations } from "next-intl"
import { toast } from "sonner"
import {
  Bar,
  BarChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Skeleton } from "@/components/ui/skeleton"
import { kbApi } from "@/lib/api"
import { getErrorMessage } from "@/lib/error-utils"
import { useDateFormatter } from "@/hooks/use-date-formatter"
import type { KBRetrievalStats } from "@/types/kb"

export const STATS_RANGES = [7, 30, 90] as const
export const DEFAULT_STATS_RANGE = 30

const TICK_STYLE = { fill: "currentColor", fontSize: 11 } as const
const HIT_COLOR = "#c89a3d"
const ZERO_HIT_COLOR = "#c2553f"

/** The period named by `?days=`, or the default when it names none of the choices. */
export function statsRangeFromParam(value: string | null): number {
  const days = Number(value)
  return (STATS_RANGES as readonly number[]).includes(days) ? days : DEFAULT_STATS_RANGE
}

function TrendTooltip({
  active,
  payload,
  label,
}: {
  active?: boolean
  payload?: { name: string; value: number }[]
  label?: string
}) {
  if (!active || !payload?.length) return null
  return (
    <div className="rounded-md border border-border bg-popover px-3 py-1.5 text-xs text-popover-foreground shadow-md">
      <p className="mb-0.5 font-medium">{label}</p>
      {payload.map((p, i) => (
        <p key={i} className="text-muted-foreground">
          {p.name}: <span className="font-medium text-popover-foreground">{p.value}</span>
        </p>
      ))}
    </div>
  )
}

function StatTile({ label, value }: { label: string; value: string }) {
  return (
    <Card className="gap-1 py-3">
      <CardContent className="px-5">
        <p className="text-xs text-muted-foreground">{label}</p>
        <p className="mt-1 text-2xl font-semibold tabular-nums text-foreground">{value}</p>
      </CardContent>
    </Card>
  )
}

export function KBRetrievalStatsPanel({ kbId }: { kbId: string }) {
  const t = useTranslations("kb")
  const tc = useTranslations("common")
  const tError = useTranslations("errors")
  const router = useRouter()
  const pathname = usePathname()
  const searchParams = useSearchParams()
  const { formatDateTime } = useDateFormatter()

  const days = statsRangeFromParam(searchParams.get("days"))
  const [stats, setStats] = useState<KBRetrievalStats | null>(null)
  const [isLoading, setIsLoading] = useState(true)
  const [failed, setFailed] = useState(false)

  // Only the latest request may set the state; an older answer is dropped.
  const requestSeq = useRef(0)

  const load = useCallback(async () => {
    const seq = ++requestSeq.current
    setIsLoading(true)
    setFailed(false)
    try {
      const result = await kbApi.retrievalStats(kbId, days)
      if (seq === requestSeq.current) setStats(result)
    } catch (err) {
      if (seq !== requestSeq.current) return
      setFailed(true)
      toast.error(getErrorMessage(err, tError))
    } finally {
      if (seq === requestSeq.current) setIsLoading(false)
    }
  }, [kbId, days, tError])

  useEffect(() => {
    load()
  }, [load])

  const setDays = (value: string) => {
    const params = new URLSearchParams(searchParams.toString())
    if (Number(value) === DEFAULT_STATS_RANGE) params.delete("days")
    else params.set("days", value)
    router.replace(`${pathname}?${params.toString()}`)
  }

  const rangeSelect = (
    <div className="flex items-center gap-2">
      <span className="text-xs text-muted-foreground">{t("statsRange")}</span>
      <div className="w-40">
        <Select value={String(days)} onValueChange={setDays}>
          <SelectTrigger className="w-full" aria-label={t("statsRange")}>
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {STATS_RANGES.map((range) => (
              <SelectItem key={range} value={String(range)}>
                {t("statsRangeDays", { days: range })}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>
    </div>
  )

  if (isLoading && !stats) {
    return (
      <div className="space-y-4">
        {rangeSelect}
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
          {Array.from({ length: 3 }).map((_, i) => (
            <Skeleton key={i} className="h-20 rounded-xl" />
          ))}
        </div>
        <Skeleton className="h-64 rounded-xl" />
      </div>
    )
  }

  if (failed || !stats) {
    return (
      <div className="space-y-4">
        {rangeSelect}
        <div className="flex flex-col items-center gap-3 py-10">
          <p className="text-sm text-muted-foreground">{t("statsLoadFailed")}</p>
          <Button size="sm" variant="outline" onClick={load}>
            {tc("retry")}
          </Button>
        </div>
      </div>
    )
  }

  const trend = stats.daily.map((d) => ({
    label: d.date.slice(5),
    hits: d.total - d.zero_hits,
    zeroHits: d.zero_hits,
  }))

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        {rangeSelect}
        <p className="text-xs text-muted-foreground">
          {t("statsZeroHitRule", { score: stats.zero_hit_min_score })}
        </p>
      </div>

      {stats.total > 0 && !stats.by_score_source.some((row) => row.score_source === "rerank") && (
        <p className="text-xs text-muted-foreground" data-testid="kb-stats-no-reranker">
          {t("statsNoReranker")}
        </p>
      )}

      <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
        <StatTile label={t("statsSearches")} value={String(stats.total)} />
        <StatTile label={t("statsZeroHits")} value={String(stats.zero_hits)} />
        <StatTile
          label={t("statsZeroHitRate")}
          value={stats.total ? `${(stats.zero_hit_rate * 100).toFixed(1)}%` : "–"}
        />
      </div>

      <Card className="gap-1 py-3">
        <CardHeader className="px-5">
          <CardTitle className="text-base font-medium">{t("statsTrendTitle")}</CardTitle>
          <p className="text-sm text-muted-foreground">{t("statsTrendSubtitle")}</p>
        </CardHeader>
        <CardContent className="px-5 pb-1">
          {stats.total === 0 ? (
            <div className="flex h-[220px] items-center justify-center text-sm text-muted-foreground">
              {t("statsEmpty")}
            </div>
          ) : (
            <div className="h-[220px] text-muted-foreground" data-testid="kb-stats-trend">
              <ResponsiveContainer width="100%" height="100%">
                <BarChart data={trend} margin={{ top: 4, right: 4, left: 0, bottom: 4 }}>
                  <CartesianGrid strokeDasharray="3 3" className="stroke-border" vertical={false} />
                  <XAxis
                    dataKey="label"
                    tick={TICK_STYLE}
                    tickLine={false}
                    axisLine={false}
                    minTickGap={16}
                  />
                  <YAxis
                    width={28}
                    tick={TICK_STYLE}
                    tickLine={false}
                    axisLine={false}
                    allowDecimals={false}
                  />
                  <Tooltip content={<TrendTooltip />} cursor={{ fill: "rgba(128,128,128,0.1)" }} />
                  <Bar dataKey="hits" stackId="searches" name={t("statsHits")} fill={HIT_COLOR} />
                  <Bar
                    dataKey="zeroHits"
                    stackId="searches"
                    name={t("statsZeroHits")}
                    fill={ZERO_HIT_COLOR}
                    radius={[4, 4, 0, 0]}
                  />
                </BarChart>
              </ResponsiveContainer>
            </div>
          )}
          {stats.total > 0 && (
            <div className="mt-2 flex items-center gap-4 text-xs text-muted-foreground">
              <span className="flex items-center gap-1.5">
                <span className="h-2 w-2 rounded-sm" style={{ backgroundColor: HIT_COLOR }} />
                {t("statsHits")}
              </span>
              <span className="flex items-center gap-1.5">
                <span className="h-2 w-2 rounded-sm" style={{ backgroundColor: ZERO_HIT_COLOR }} />
                {t("statsZeroHits")}
              </span>
            </div>
          )}
        </CardContent>
      </Card>

      {stats.by_entry.length > 0 && (
        <Card className="gap-1 py-3">
          <CardHeader className="px-5">
            <CardTitle className="text-base font-medium">{t("statsByEntryTitle")}</CardTitle>
          </CardHeader>
          <CardContent className="px-5">
            <ul className="divide-y divide-border text-sm">
              {stats.by_entry.map((row) => (
                <li key={row.entry} className="flex items-center justify-between gap-4 py-2">
                  <span className="text-foreground">{t(`statsEntry_${row.entry}`)}</span>
                  <span className="text-muted-foreground tabular-nums">
                    {t("statsEntryCount", { total: row.total, zeroHits: row.zero_hits })}
                  </span>
                </li>
              ))}
            </ul>
          </CardContent>
        </Card>
      )}

      <Card className="gap-1 py-3">
        <CardHeader className="px-5">
          <CardTitle className="text-base font-medium">{t("statsZeroHitQueriesTitle")}</CardTitle>
          <p className="text-sm text-muted-foreground">
            {t("statsZeroHitQueriesSubtitle", {
              count: stats.zero_hit_queries_limit,
              chars: stats.query_max_chars,
              days: stats.retention_days,
            })}
          </p>
        </CardHeader>
        <CardContent className="px-5">
          {stats.zero_hit_queries.length === 0 ? (
            <p className="py-6 text-center text-sm text-muted-foreground">
              {t("statsNoZeroHits")}
            </p>
          ) : (
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-border text-left">
                  <th className="py-2 font-medium text-muted-foreground">{t("statsQuery")}</th>
                  <th className="w-20 py-2 text-right font-medium text-muted-foreground">
                    {t("statsQueryCount")}
                  </th>
                  <th className="w-48 py-2 text-right font-medium text-muted-foreground">
                    {t("statsQueryLast")}
                  </th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border">
                {stats.zero_hit_queries.map((row) => (
                  <tr key={row.query}>
                    <td className="py-2 pr-4 text-foreground break-words">{row.query}</td>
                    <td className="py-2 text-right tabular-nums">{row.count}</td>
                    <td className="py-2 text-right text-muted-foreground">
                      {formatDateTime(row.last_at, "–")}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </CardContent>
      </Card>
    </div>
  )
}
