"use client"

import { Fragment, useMemo, useState } from "react"
import { useTranslations } from "next-intl"
import {
  AlertTriangle,
  Ban,
  Brain,
  ChevronRight,
  CircleHelp,
  Clock,
  FoldVertical,
  Layers,
  ListChecks,
  MessageSquare,
  MessageSquarePlus,
  ShieldCheck,
  ShieldQuestion,
  Wrench,
} from "lucide-react"

import { TraceSection } from "@/components/workflows/execution-trace-viewer"
import { cn, fmtDuration } from "@/lib/utils"
import type { TraceNode, TurnTrace } from "@/types/trace"

const KIND_ICONS: Record<string, React.ComponentType<{ className?: string }>> = {
  model: Brain,
  tool: Wrench,
  step: ListChecks,
  phase: Layers,
  confirmation: ShieldQuestion,
  question: CircleHelp,
  answer: MessageSquare,
  compaction: FoldVertical,
  error: AlertTriangle,
  blocked: Ban,
  inject: MessageSquarePlus,
  verification: ShieldCheck,
}

const KNOWN_KINDS = new Set(Object.keys(KIND_ICONS))
const KNOWN_STATUSES = new Set(["ok", "error", "unfinished", "waiting", "skipped", "rejected", "expired", "cancelled"])
const KNOWN_CLOSE_REASONS = new Set(["process_lost", "user_disabled", "agent_unavailable", "time_limit", "server_stopped"])
const KNOWN_OUTCOMES = new Set(["completed", "failed", "blocked", "interrupted", "cancelled"])

/** Bar colour by node kind; failed nodes are red whatever their kind. */
const BAR_COLORS: Record<string, string> = {
  model: "bg-blue-500/70",
  tool: "bg-violet-500/70",
  step: "bg-teal-500/60",
  phase: "bg-zinc-400/60 dark:bg-zinc-500/60",
  confirmation: "bg-amber-500/70",
  question: "bg-amber-500/70",
  answer: "bg-emerald-500/70",
}

export function formatMs(ms: number | null | undefined): string {
  if (ms == null) return "—"
  if (ms < 1000) return `${ms}ms`
  return fmtDuration(ms / 1000)
}

interface Row {
  node: TraceNode
  depth: number
  hasChildren: boolean
}

function flatten(nodes: TraceNode[], collapsed: Set<string>, depth = 0, out: Row[] = []): Row[] {
  for (const node of nodes) {
    out.push({ node, depth, hasChildren: node.children.length > 0 })
    if (!collapsed.has(node.id)) flatten(node.children, collapsed, depth + 1, out)
  }
  return out
}

function isFailed(node: TraceNode): boolean {
  return node.status === "error"
}

function hasDetails(node: TraceNode): boolean {
  return (
    node.input != null ||
    node.output != null ||
    node.error != null ||
    Object.keys(node.attrs ?? {}).length > 0
  )
}

/**
 * One turn's trace: totals, where the time went, tokens by model, and a
 * waterfall of the turn's nodes. Every node can be opened for its previews
 * (owner only; the server sends none to administrators).
 */
export function TurnTraceView({ trace }: { trace: TurnTrace }) {
  const t = useTranslations("traces")
  const [collapsed, setCollapsed] = useState<Set<string>>(new Set())
  const [open, setOpen] = useState<Set<string>>(() => new Set())
  const rows = useMemo(() => flatten(trace.nodes, collapsed), [trace.nodes, collapsed])
  const total = Math.max(trace.duration_ms, 1)

  const toggle = (set: Set<string>, id: string) => {
    const next = new Set(set)
    if (next.has(id)) next.delete(id)
    else next.add(id)
    return next
  }

  const outcome = trace.outcome && KNOWN_OUTCOMES.has(trace.outcome) ? trace.outcome : "unknown"
  const shares: Array<[string, number]> = [
    ["model", trace.breakdown.model_ms],
    ["tool", trace.breakdown.tool_ms],
    ["wait", trace.breakdown.wait_ms],
    ["answer", trace.breakdown.answer_ms],
  ]

  return (
    <div className="space-y-5">
      {!trace.content_included && (
        <p className="rounded-md border border-border bg-muted/40 px-3 py-2 text-xs text-muted-foreground">
          {t("contentHidden")}
        </p>
      )}
      {trace.events_truncated && (
        <p role="status" className="rounded-md border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-xs text-amber-700 dark:text-amber-400">
          {t("truncated", { max: trace.max_events })}
        </p>
      )}
      {trace.closed_because && KNOWN_CLOSE_REASONS.has(trace.closed_because) && (
        <p role="status" className="rounded-md border border-border bg-muted/40 px-3 py-2 text-xs text-muted-foreground">
          {t(`closed_${trace.closed_because}`)}
        </p>
      )}
      {trace.ended_at == null && (
        <p role="status" className="rounded-md border border-border bg-muted/40 px-3 py-2 text-xs text-muted-foreground">
          {t("inProgress")}
        </p>
      )}

      {/* Totals */}
      <dl className="grid grid-cols-2 gap-3 sm:grid-cols-5">
        <Stat label={t("duration")} value={formatMs(trace.duration_ms)} />
        <Stat
          label={t("outcome")}
          value={t(`outcome_${outcome}`)}
          tone={outcome === "failed" || outcome === "blocked" ? "bad" : undefined}
        />
        <Stat
          label={trace.counts.plan_steps > 0 ? t("planSteps") : t("modelSteps")}
          value={String(trace.counts.plan_steps > 0 ? trace.counts.plan_steps : trace.counts.model_steps)}
        />
        <Stat
          label={t("toolCalls")}
          value={String(trace.counts.tool_calls)}
          hint={trace.counts.tool_errors > 0 ? t("toolErrors", { count: trace.counts.tool_errors }) : undefined}
          tone={trace.counts.tool_errors > 0 ? "bad" : undefined}
        />
        <Stat
          label={t("tokens")}
          value={trace.usage ? trace.usage.total_tokens.toLocaleString() : t("noData")}
        />
      </dl>

      {trace.content_included && typeof trace.query === "string" && trace.query && (
        <TraceSection title={t("query")} data={trace.query} />
      )}

      {/* Where the time went */}
      <section className="space-y-2">
        <h3 className="text-xs font-medium text-muted-foreground">{t("timeShare")}</h3>
        <div className="space-y-1.5">
          {shares.map(([key, ms]) => {
            const pct = Math.min(100, Math.round((ms / total) * 100))
            return (
              <div key={key} className="flex items-center gap-2 text-xs">
                <span className="w-36 shrink-0 text-muted-foreground">{t(`share_${key}`)}</span>
                <div className="relative h-2 flex-1 overflow-hidden rounded-full bg-muted">
                  <div
                    className={cn("absolute inset-y-0 left-0 rounded-full", BAR_COLORS[key === "wait" ? "confirmation" : key])}
                    style={{ width: `${pct}%` }}
                  />
                </div>
                <span className="w-24 shrink-0 text-right tabular-nums text-muted-foreground">
                  {formatMs(ms)} · {pct}%
                </span>
              </div>
            )
          })}
        </div>
        {trace.counts.plan_steps > 0 && (
          <p className="text-[11px] text-muted-foreground/80">{t("shareHint")}</p>
        )}
      </section>

      {/* Tokens */}
      <section className="space-y-2">
        <h3 className="text-xs font-medium text-muted-foreground">{t("usageTitle")}</h3>
        {trace.usage == null ? (
          <p className="text-xs text-muted-foreground">
            <span className="font-medium text-foreground">{t("noData")}</span> · {t("noUsageHint")}
          </p>
        ) : (
          <div className="overflow-x-auto rounded-md border border-border">
            <table className="w-full text-xs">
              <thead>
                <tr className="border-b border-border bg-muted/40 text-muted-foreground">
                  <th className="px-3 py-1.5 text-left font-medium">{t("usageModel")}</th>
                  <th className="px-3 py-1.5 text-left font-medium">{t("usageEntry")}</th>
                  <th className="px-3 py-1.5 text-right font-medium">{t("usagePrompt")}</th>
                  <th className="px-3 py-1.5 text-right font-medium">{t("usageCompletion")}</th>
                  <th className="px-3 py-1.5 text-right font-medium">{t("usageCacheRead")}</th>
                  <th className="px-3 py-1.5 text-right font-medium">{t("usageTotal")}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border">
                {trace.usage.rows.map((row) => (
                  <tr key={`${row.model}-${row.entry}`}>
                    <td className="px-3 py-1.5 font-mono">{row.model ?? "—"}</td>
                    <td className="px-3 py-1.5 text-muted-foreground">{row.entry}</td>
                    <td className="px-3 py-1.5 text-right tabular-nums">{row.prompt_tokens?.toLocaleString() ?? "—"}</td>
                    <td className="px-3 py-1.5 text-right tabular-nums">{row.completion_tokens?.toLocaleString() ?? "—"}</td>
                    <td className="px-3 py-1.5 text-right tabular-nums">{row.cache_read_tokens?.toLocaleString() ?? "—"}</td>
                    <td className="px-3 py-1.5 text-right tabular-nums">
                      {row.total_tokens.toLocaleString()}
                      {row.estimated && <span className="ml-1 text-muted-foreground">({t("estimated")})</span>}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {/* Waterfall */}
      <section className="space-y-1">
        {rows.length === 0 ? (
          <p className="py-6 text-center text-xs text-muted-foreground">{t("noNodes")}</p>
        ) : (
          rows.map(({ node, depth, hasChildren }) => {
            const Icon = KIND_ICONS[node.kind] ?? Clock
            const failed = isFailed(node)
            const isOpen = open.has(node.id)
            const left = Math.min(100, (node.offset_ms / total) * 100)
            const width = Math.max(node.instant ? 0 : (node.duration_ms / total) * 100, 0.6)
            const kindLabel = KNOWN_KINDS.has(node.kind) ? t(`kind_${node.kind}`) : node.kind
            const statusLabel = KNOWN_STATUSES.has(node.status) ? t(`status_${node.status}`) : node.status
            const iteration = typeof node.attrs.iteration === "number" ? node.attrs.iteration : null
            const round = typeof node.attrs.round === "number" ? node.attrs.round : null
            const reported = node.attrs.reported_usage as { total_tokens?: number | null } | undefined
            const retries = typeof node.attrs.retries === "number" ? node.attrs.retries : 0
            const timedOut = node.attrs.timed_out === true
            const details = hasDetails(node)
            return (
              <Fragment key={node.id}>
                <div
                  data-testid="trace-row"
                  data-failed={failed ? "true" : undefined}
                  className={cn(
                    "group flex items-center gap-2 rounded-md px-1.5 py-1 text-xs",
                    failed ? "bg-red-500/10" : "hover:bg-muted/40",
                  )}
                >
                  <div className="flex min-w-0 w-[46%] shrink-0 items-center gap-1" style={{ paddingLeft: depth * 14 }}>
                    {hasChildren ? (
                      <button
                        type="button"
                        aria-label={kindLabel}
                        aria-expanded={!collapsed.has(node.id)}
                        onClick={() => setCollapsed((c) => toggle(c, node.id))}
                        className="rounded-sm text-muted-foreground hover:text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
                      >
                        <ChevronRight className={cn("h-3 w-3 transition-transform", !collapsed.has(node.id) && "rotate-90")} />
                      </button>
                    ) : (
                      <span className="w-3" />
                    )}
                    <Icon className={cn("h-3.5 w-3.5 shrink-0", failed ? "text-red-500" : "text-muted-foreground")} />
                    <button
                      type="button"
                      disabled={!details}
                      onClick={() => setOpen((o) => toggle(o, node.id))}
                      className={cn(
                        "min-w-0 truncate text-left focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring rounded-sm",
                        failed ? "text-red-700 dark:text-red-400" : "text-foreground",
                        details && "hover:underline",
                      )}
                      title={node.label ?? undefined}
                    >
                      <span className="font-medium">{node.kind === "tool" || node.kind === "step" ? node.name : kindLabel}</span>
                      {node.kind === "phase" && <span className="ml-1 text-muted-foreground">{node.name}</span>}
                      {iteration != null && <span className="ml-1 text-muted-foreground">{t("iteration", { n: iteration })}</span>}
                      {round != null && <span className="ml-1 text-muted-foreground">{t("round", { n: round })}</span>}
                      {node.label && <span className="ml-1 text-muted-foreground">{node.label}</span>}
                      {retries > 0 && <span className="ml-1 text-muted-foreground">{t("retries", { n: retries })}</span>}
                      {timedOut && <span className="ml-1 text-muted-foreground">{t("timedOut")}</span>}
                    </button>
                    {node.status !== "ok" && (
                      <span
                        className={cn(
                          "ml-1 shrink-0 rounded border px-1 py-px text-[10px]",
                          failed
                            ? "border-red-500/30 text-red-700 dark:text-red-400"
                            : "border-border text-muted-foreground",
                        )}
                      >
                        {statusLabel}
                      </span>
                    )}
                  </div>
                  <div className="relative h-3 flex-1 rounded-sm bg-muted/40">
                    {node.instant ? (
                      <span
                        className={cn(
                          "absolute top-1/2 h-2 w-2 -translate-x-1/2 -translate-y-1/2 rounded-full",
                          failed ? "bg-red-500" : "bg-zinc-500",
                        )}
                        style={{ left: `${left}%` }}
                      />
                    ) : (
                      <span
                        className={cn(
                          "absolute inset-y-0 rounded-sm",
                          failed ? "bg-red-500/80" : (BAR_COLORS[node.kind] ?? "bg-zinc-400/60"),
                          node.status === "unfinished" && "opacity-50",
                        )}
                        style={{ left: `${left}%`, width: `${Math.min(width, 100 - left)}%` }}
                      />
                    )}
                  </div>
                  <span className="w-14 shrink-0 text-right tabular-nums text-muted-foreground">
                    {node.instant ? "" : formatMs(node.duration_ms)}
                  </span>
                </div>
                {isOpen && details && (
                  <div className="space-y-1 pb-2 pr-2" style={{ paddingLeft: depth * 14 + 34 }}>
                    {reported?.total_tokens != null && (
                      <p className="text-[11px] text-muted-foreground">
                        {t("reportedUsage", { total: reported.total_tokens.toLocaleString() })}
                      </p>
                    )}
                    <TraceSection title={t("input")} data={node.input} />
                    <TraceSection title={t("output")} data={node.output} defaultOpen={!failed} />
                    <TraceSection title={t("error")} data={node.error} defaultOpen />
                    <TraceSection title={t("details")} data={Object.keys(node.attrs).length ? node.attrs : null} />
                  </div>
                )}
              </Fragment>
            )
          })
        )}
      </section>
    </div>
  )
}

function Stat({
  label,
  value,
  hint,
  tone,
}: {
  label: string
  value: string
  hint?: string
  tone?: "bad"
}) {
  return (
    <div className="rounded-md border border-border px-3 py-2">
      <dt className="text-[11px] text-muted-foreground">{label}</dt>
      <dd className={cn("text-sm font-medium tabular-nums", tone === "bad" ? "text-red-600 dark:text-red-400" : "text-foreground")}>
        {value}
        {hint && <span className="ml-1 text-xs font-normal">{hint}</span>}
      </dd>
    </div>
  )
}
