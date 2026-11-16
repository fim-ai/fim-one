/** The MCP hub: the shape both endpoints answer with, and how a row reads. */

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

export function formatFailureRate(rate: number | null): string {
  return rate === null ? "--" : `${rate}%`
}

export function formatDuration(ms: number | null): string {
  if (ms === null) return "--"
  return ms >= 1000 ? `${(ms / 1000).toFixed(1)} s` : `${Math.round(ms)} ms`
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
