"use client"

import { useCallback, useEffect, useRef, useState } from "react"
import { useTranslations } from "next-intl"
import { agentLabel } from "@/lib/agent-label"
import { ArrowLeft, Activity, Loader2, MoreHorizontal, RefreshCw } from "lucide-react"
import { toast } from "sonner"

import { TurnTraceLoader } from "@/components/traces/turn-trace-sheet"
import { formatMs } from "@/components/traces/turn-trace-view"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { Input } from "@/components/ui/input"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { useDateFormatter } from "@/hooks/use-date-formatter"
import { apiFetch } from "@/lib/api"
import { getErrorMessage } from "@/lib/error-utils"
import type { TurnSummary } from "@/types/trace"

export const PERIODS = ["1", "7", "30", "90"] as const
export const ERROR_FILTERS = ["all", "only", "none"] as const
export const DURATIONS = ["any", "5000", "30000", "120000"] as const
const PAGE_SIZE = 50

export interface TurnFilters {
  days: (typeof PERIODS)[number]
  user: string
  agent: string
  errors: (typeof ERROR_FILTERS)[number]
  minDuration: (typeof DURATIONS)[number]
  page: number
}

export const DEFAULT_FILTERS: TurnFilters = {
  days: "7",
  user: "",
  agent: "",
  errors: "all",
  minDuration: "any",
  page: 1,
}

/** The filters as the list endpoints take them. */
export function filtersToQuery(filters: TurnFilters): string {
  const params = new URLSearchParams()
  params.set("days", filters.days)
  params.set("page", String(filters.page))
  params.set("size", String(PAGE_SIZE))
  if (filters.user.trim()) params.set("user", filters.user.trim())
  if (filters.agent.trim()) params.set("agent", filters.agent.trim())
  if (filters.errors === "only") params.set("errored", "true")
  if (filters.errors === "none") params.set("errored", "false")
  if (filters.minDuration !== "any") params.set("min_duration_ms", filters.minDuration)
  return params.toString()
}

function pick<T extends string>(value: string | null, allowed: readonly T[], fallback: T): T {
  return value !== null && (allowed as readonly string[]).includes(value) ? (value as T) : fallback
}

/** Filters read from a page's query string (the admin page keeps them there). */
export function filtersFromParams(params: URLSearchParams): TurnFilters {
  const page = Number(params.get("page") ?? "1")
  return {
    days: pick(params.get("days"), PERIODS, DEFAULT_FILTERS.days),
    user: params.get("user") ?? "",
    agent: params.get("agent") ?? "",
    errors: pick(params.get("errors"), ERROR_FILTERS, DEFAULT_FILTERS.errors),
    minDuration: pick(params.get("min"), DURATIONS, DEFAULT_FILTERS.minDuration),
    page: Number.isInteger(page) && page > 0 ? page : 1,
  }
}

/** Filters written into a query string; defaults are left out. */
export function filtersToParams(filters: TurnFilters, params: URLSearchParams): URLSearchParams {
  const next = new URLSearchParams(params)
  const set = (key: string, value: string, fallback: string) => {
    if (value && value !== fallback) next.set(key, value)
    else next.delete(key)
  }
  set("days", filters.days, DEFAULT_FILTERS.days)
  set("user", filters.user.trim(), "")
  set("agent", filters.agent.trim(), "")
  set("errors", filters.errors, DEFAULT_FILTERS.errors)
  set("min", filters.minDuration, DEFAULT_FILTERS.minDuration)
  set("page", String(filters.page), "1")
  return next
}

interface Page {
  items: TurnSummary[]
  total: number
  total_capped?: boolean
  pages: number
}

export interface SelectedTurn {
  conversationId: string
  turnId: string
}

/**
 * The text of a filter box over the applied *value*. A value the box itself
 * sent comes back later, when more may have been typed: it is not written
 * back. Any other change of *value* (Back, a link) replaces the text.
 */
function useFilterText(value: string) {
  const [text, setText] = useState(value)
  const sent = useRef<string[]>([])
  useEffect(() => {
    const at = sent.current.lastIndexOf(value)
    if (at >= 0) {
      sent.current.splice(0, at + 1)
      return
    }
    sent.current = []
    setText(value)
  }, [value])
  const pending = text.trim() !== value.trim()
  const take = useCallback(() => {
    if (pending) sent.current.push(text.trim())
    return text.trim()
  }, [pending, text])
  return { text, setText, pending, take }
}

/**
 * A list of turns with filters, and the trace of the selected one in its
 * place. *listUrl* takes the filters' query string; *traceUrl* names the
 * detail endpoint of one turn.
 */
export function TurnListPanel({
  listUrl,
  traceUrl,
  filters,
  onFiltersChange,
  selected,
  onSelect,
  description,
}: {
  listUrl: string
  traceUrl: (turn: SelectedTurn) => string
  filters: TurnFilters
  onFiltersChange: (filters: TurnFilters) => void
  selected: SelectedTurn | null
  onSelect: (turn: SelectedTurn | null) => void
  description: string
}) {
  const t = useTranslations("traces")
  const tc = useTranslations("common")
  const tError = useTranslations("errors")
  const { formatDateTimeFull } = useDateFormatter()
  const [data, setData] = useState<Page | null>(null)
  const [isLoading, setIsLoading] = useState(true)
  // Typed text is applied after a pause, not on every key.
  const { text: userText, setText: setUserText, pending: userPending, take: takeUser } = useFilterText(filters.user)
  const { text: agentText, setText: setAgentText, pending: agentPending, take: takeAgent } = useFilterText(filters.agent)

  useEffect(() => {
    if (!userPending && !agentPending) return
    const timer = setTimeout(() => {
      onFiltersChange({ ...filters, user: takeUser(), agent: takeAgent(), page: 1 })
    }, 400)
    return () => clearTimeout(timer)
  }, [userPending, agentPending, takeUser, takeAgent, filters, onFiltersChange])

  const query = filtersToQuery(filters)
  // Only the latest request may set the state; an older answer is dropped.
  const requestSeq = useRef(0)
  const load = useCallback(async () => {
    const seq = ++requestSeq.current
    setIsLoading(true)
    try {
      const res = await apiFetch<Page>(`${listUrl}?${query}`)
      if (seq === requestSeq.current) setData(res)
    } catch (err) {
      if (seq === requestSeq.current) toast.error(getErrorMessage(err, tError))
    } finally {
      if (seq === requestSeq.current) setIsLoading(false)
    }
  }, [listUrl, query, tError])

  useEffect(() => {
    if (!selected) load()
  }, [load, selected])

  if (selected) {
    return (
      <div className="space-y-4">
        <Button variant="ghost" size="sm" onClick={() => onSelect(null)} className="-ml-2">
          <ArrowLeft className="mr-1.5 h-3.5 w-3.5" />
          {t("back")}
        </Button>
        <TurnTraceLoader source={{ kind: "url", url: traceUrl(selected) }} />
      </div>
    )
  }

  const change = (patch: Partial<TurnFilters>) => onFiltersChange({ ...filters, page: 1, ...patch })
  const outcomeLabel = (outcome: string | null) =>
    outcome && ["completed", "failed", "blocked", "interrupted", "cancelled"].includes(outcome)
      ? t(`outcome_${outcome}`)
      : t("outcome_unknown")

  return (
    <div className="space-y-4">
      <p className="text-sm text-muted-foreground">{description}</p>
      <div className="flex flex-wrap items-end gap-3">
        <FilterField label={t("filterPeriod")}>
          <Select value={filters.days} onValueChange={(value) => change({ days: value as TurnFilters["days"] })}>
            <SelectTrigger className="w-[160px]">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {PERIODS.map((value) => (
                <SelectItem key={value} value={value}>
                  {t(`period_${value}`)}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </FilterField>
        <FilterField label={t("filterUser")}>
          <Input
            value={userText}
            onChange={(e) => setUserText(e.target.value)}
            placeholder={t("filterUserPlaceholder")}
            className="w-[180px]"
            aria-label={t("filterUser")}
          />
        </FilterField>
        <FilterField label={t("filterAgent")}>
          <Input
            value={agentText}
            onChange={(e) => setAgentText(e.target.value)}
            placeholder={t("filterAgentPlaceholder")}
            className="w-[180px]"
            aria-label={t("filterAgent")}
          />
        </FilterField>
        <FilterField label={t("filterErrors")}>
          <Select value={filters.errors} onValueChange={(value) => change({ errors: value as TurnFilters["errors"] })}>
            <SelectTrigger className="w-[150px]">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {ERROR_FILTERS.map((value) => (
                <SelectItem key={value} value={value}>
                  {t(`errors_${value}`)}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </FilterField>
        <FilterField label={t("filterDuration")}>
          <Select
            value={filters.minDuration}
            onValueChange={(value) => change({ minDuration: value as TurnFilters["minDuration"] })}
          >
            <SelectTrigger className="w-[150px]">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {DURATIONS.map((value) => (
                <SelectItem key={value} value={value}>
                  {t(`duration_${value}`)}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </FilterField>
        <Button variant="outline" size="sm" onClick={load} disabled={isLoading} className="h-9 self-end">
          <RefreshCw className={`mr-1.5 h-3.5 w-3.5 ${isLoading ? "animate-spin" : ""}`} />
          {tc("refresh")}
        </Button>
      </div>

      {isLoading ? (
        <div className="flex items-center justify-center py-16">
          <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" />
        </div>
      ) : !data || data.items.length === 0 ? (
        <div className="rounded-md border border-border bg-muted/30 p-6 text-center text-sm text-muted-foreground">
          {t("listEmpty")}
        </div>
      ) : (
        <>
          <div className="overflow-x-auto rounded-md border border-border">
            <table className="w-full min-w-max text-sm">
              <thead>
                <tr className="border-b border-border bg-muted/40">
                  <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colTime")}</th>
                  <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colUser")}</th>
                  <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colAgent")}</th>
                  <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colMode")}</th>
                  <th className="px-4 py-2.5 text-right font-medium text-muted-foreground">{t("colDuration")}</th>
                  <th className="px-4 py-2.5 text-right font-medium text-muted-foreground">{t("colSteps")}</th>
                  <th className="px-4 py-2.5 text-right font-medium text-muted-foreground">{t("colTools")}</th>
                  <th className="px-4 py-2.5 text-right font-medium text-muted-foreground">{t("colTokens")}</th>
                  <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colOutcome")}</th>
                  <th className="px-4 py-2.5 text-right font-medium text-muted-foreground">{tc("actions")}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border">
                {data.items.map((item) => {
                  const steps = item.plan_steps > 0 ? item.plan_steps : item.model_steps
                  return (
                    <tr
                      key={item.turn_id}
                      data-testid="turn-row"
                      className={item.errored ? "bg-red-500/5" : "hover:bg-muted/20 transition-colors"}
                    >
                      <td className="whitespace-nowrap px-4 py-2.5 text-xs tabular-nums text-muted-foreground">
                        {formatDateTimeFull(item.started_at)}
                      </td>
                      <td className="px-4 py-2.5 text-foreground">
                        {item.user_label ?? (
                          <span className="text-muted-foreground/70">
                            {item.user_id == null ? t("unnamedUser") : "—"}
                          </span>
                        )}
                      </td>
                      <td className="px-4 py-2.5 text-foreground">
                        {agentLabel(item.agent_name ?? null, tc("aiBuilder")) || <span className="text-muted-foreground/70">{t("noAgent")}</span>}
                      </td>
                      <td className="px-4 py-2.5 text-xs text-muted-foreground">{item.mode ?? "—"}</td>
                      <td className="px-4 py-2.5 text-right tabular-nums">{formatMs(item.duration_ms)}</td>
                      <td className="px-4 py-2.5 text-right tabular-nums">{steps}</td>
                      <td className="px-4 py-2.5 text-right tabular-nums">
                        {item.tool_calls}
                        {item.tool_errors > 0 && (
                          <span className="ml-1 text-xs text-red-600 dark:text-red-400">
                            {t("toolErrors", { count: item.tool_errors })}
                          </span>
                        )}
                      </td>
                      <td className="px-4 py-2.5 text-right tabular-nums">
                        {item.total_tokens != null ? item.total_tokens.toLocaleString() : (
                          <span className="text-muted-foreground/70">{t("noData")}</span>
                        )}
                      </td>
                      <td className="px-4 py-2.5">
                        <span
                          className={`inline-flex items-center rounded-md border px-2 py-0.5 text-xs font-medium ${
                            item.errored || item.outcome === "failed"
                              ? "border-red-500/30 bg-red-500/15 text-red-700 dark:text-red-400"
                              : "border-border bg-muted text-muted-foreground"
                          }`}
                        >
                          {outcomeLabel(item.outcome)}
                        </span>
                      </td>
                      <td className="px-4 py-2.5 text-right">
                        <DropdownMenu>
                          <DropdownMenuTrigger asChild>
                            <Button variant="ghost" size="sm" className="h-7 w-7 p-0" aria-label={tc("actions")}>
                              <MoreHorizontal className="h-4 w-4" />
                            </Button>
                          </DropdownMenuTrigger>
                          <DropdownMenuContent align="end">
                            <DropdownMenuItem
                              disabled={item.conversation_id == null}
                              title={item.conversation_id == null ? t("notOpenable") : undefined}
                              onClick={() => {
                                if (item.conversation_id) {
                                  onSelect({ conversationId: item.conversation_id, turnId: item.turn_id })
                                }
                              }}
                            >
                              <Activity className="mr-2 h-4 w-4" />
                              {t("viewTrace")}
                            </DropdownMenuItem>
                          </DropdownMenuContent>
                        </DropdownMenu>
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
          <div className="flex items-center justify-between text-sm text-muted-foreground">
            <span>
              {data.total_capped
                ? t("totalCapped", { count: data.total.toLocaleString() })
                : t("total", { count: data.total })}
            </span>
            <div className="flex items-center gap-2">
              <Button
                variant="outline"
                size="sm"
                disabled={filters.page <= 1}
                onClick={() => onFiltersChange({ ...filters, page: filters.page - 1 })}
              >
                {tc("previous")}
              </Button>
              <span className="tabular-nums">
                {filters.page} / {data.pages}
              </span>
              <Button
                variant="outline"
                size="sm"
                disabled={filters.page >= data.pages}
                onClick={() => onFiltersChange({ ...filters, page: filters.page + 1 })}
              >
                {tc("next")}
              </Button>
            </div>
          </div>
        </>
      )}
    </div>
  )
}

function FilterField({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="space-y-1">
      <span className="block text-xs font-medium text-muted-foreground">{label}</span>
      {children}
    </div>
  )
}
