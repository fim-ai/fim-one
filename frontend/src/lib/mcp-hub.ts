/** The MCP hub: the shape both endpoints answer with, and how a row reads. */

import { type QueryReader, parseEnumParam, parsePageParam, withFilterParams } from "@/lib/url-filters"

export const MCP_HUB_PERIODS = ["7d", "30d", "90d"] as const
export type McpHubPeriod = (typeof MCP_HUB_PERIODS)[number]

export type McpHubHealth = "healthy" | "failing" | "unknown" | "disabled" | "blocked"

export interface McpHubItem {
  id: string
  name: string
  description: string | null
  transport: string
  owner_id: string | null
  owner_name: string | null
  visibility: string
  org_id: string | null
  org_name: string | null
  publish_status: string | null
  is_active: boolean
  tool_count: number
  health: McpHubHealth
  /** The refusal's error code when `health` is `blocked`. */
  health_code: string | null
  calls: number
  failures: number
  failure_rate: number | null
  avg_response_time_ms: number | null
  last_call_at: string | null
  last_call_ok: boolean | null
  /** Sent to platform administrators only. */
  last_error: string | null
}

export interface McpHubPage {
  items: McpHubItem[]
  total: number
  page: number
  size: number
  pages: number
}

const HEALTH_LABEL_KEYS = {
  healthy: "healthHealthy",
  failing: "healthFailing",
  unknown: "healthUnknown",
  disabled: "healthDisabled",
  blocked: "healthBlocked",
} as const

export function healthLabelKey(health: McpHubHealth): (typeof HEALTH_LABEL_KEYS)[McpHubHealth] {
  return HEALTH_LABEL_KEYS[health] ?? "healthUnknown"
}

/** The sentence that says why a server is in its state. */
export function healthHintKey(
  item: Pick<McpHubItem, "health" | "health_code">,
):
  | "healthHealthyHint"
  | "healthFailingHint"
  | "healthUnknownHint"
  | "healthDisabledHint"
  | "blockedStdioDisabled"
  | "blockedOwnerNotAdmin" {
  switch (item.health) {
    case "healthy":
      return "healthHealthyHint"
    case "failing":
      return "healthFailingHint"
    case "disabled":
      return "healthDisabledHint"
    case "blocked":
      return item.health_code === "stdio_mcp_disabled" ? "blockedStdioDisabled" : "blockedOwnerNotAdmin"
    default:
      return "healthUnknownHint"
  }
}

/** Tailwind classes of the state badge. */
export function healthBadgeClass(health: McpHubHealth): string {
  switch (health) {
    case "healthy":
      return "border-green-500/40 text-green-600 dark:text-green-400"
    case "failing":
      return "border-destructive/40 text-destructive"
    case "blocked":
      return "border-amber-500/40 text-amber-600 dark:text-amber-400"
    default:
      return "border-border text-muted-foreground"
  }
}

/** A number shown through a message, or `null` when there is none (shown as a dash). */
export interface McpHubNumberMessage {
  key: "failureRateValue" | "durationSeconds" | "durationMilliseconds"
  values: Record<string, number>
}

export function failureRateMessage(rate: number | null): McpHubNumberMessage | null {
  return rate === null ? null : { key: "failureRateValue", values: { rate } }
}

export function durationMessage(ms: number | null): McpHubNumberMessage | null {
  if (ms === null) return null
  return ms >= 1000
    ? { key: "durationSeconds", values: { seconds: Math.round(ms / 100) / 10 } }
    : { key: "durationMilliseconds", values: { ms: Math.round(ms) } }
}

export function mcpHubQuery(params: { period: McpHubPeriod; page: number; size: number; q?: string }): string {
  const query = new URLSearchParams({
    period: params.period,
    page: String(params.page),
    size: String(params.size),
  })
  const q = params.q?.trim()
  if (q) query.set("q", q)
  return query.toString()
}

/** What the hub panel is filtered by. */
export interface McpHubFilters {
  period: McpHubPeriod
  q: string
  page: number
}

export const DEFAULT_MCP_HUB_FILTERS: McpHubFilters = { period: "30d", q: "", page: 1 }

/** Query parameter names when the filters live in the URL. */
export const MCP_HUB_URL_KEYS = { period: "hubPeriod", q: "hubQ", page: "hubPage" } as const

export function readMcpHubFilters(params: QueryReader): McpHubFilters {
  const d = DEFAULT_MCP_HUB_FILTERS
  return {
    period: parseEnumParam(params.get(MCP_HUB_URL_KEYS.period), MCP_HUB_PERIODS, d.period),
    q: params.get(MCP_HUB_URL_KEYS.q) ?? d.q,
    page: parsePageParam(params.get(MCP_HUB_URL_KEYS.page)),
  }
}

export function writeMcpHubFilters(
  current: QueryReader & { toString(): string },
  filters: McpHubFilters,
): URLSearchParams {
  const d = DEFAULT_MCP_HUB_FILTERS
  const k = MCP_HUB_URL_KEYS
  return withFilterParams(current, [
    { key: k.period, value: filters.period, defaultValue: d.period },
    { key: k.q, value: filters.q, defaultValue: d.q },
    { key: k.page, value: filters.page, defaultValue: d.page },
  ])
}
