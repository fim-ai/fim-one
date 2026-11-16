/** Asset reuse statistics: the shapes the three endpoints answer with. */

import { type QueryReader, parseEnumParam, parsePageParam, withFilterParams } from "@/lib/url-filters"

export const ASSET_USAGE_TYPES = ["agent", "skill", "workflow", "mcp_server", "connector"] as const
export type AssetUsageType = (typeof ASSET_USAGE_TYPES)[number]

export const ASSET_USAGE_PERIODS = ["7d", "30d", "90d"] as const
export type AssetUsagePeriod = (typeof ASSET_USAGE_PERIODS)[number]

export interface AssetUsageOrg {
  org_id: string
  org_name: string | null
  subscribers: number
  calls: number
}

export interface AssetUsageItem {
  resource_type: AssetUsageType
  id: string
  name: string
  owner_id: string | null
  owner_name: string | null
  visibility: string | null
  org_id: string | null
  org_name: string | null
  publish_status: string | null
  subscribers: number
  references: number
  /** Null for a type that leaves no call record (skills). */
  calls: number | null
  users: number | null
  last_used_at: string | null
  orgs: AssetUsageOrg[]
  /**
   * Owner view only: the organizations the owner is not a member of, merged
   * into one total. Null in the admin and organization views.
   */
  other_orgs: { count: number; subscribers: number; calls: number } | null
}

export interface AssetUsagePage {
  items: AssetUsageItem[]
  total: number
  page: number
  size: number
  pages: number
}

const TYPE_LABEL_KEYS = {
  agent: "typeAgent",
  skill: "typeSkill",
  workflow: "typeWorkflow",
  mcp_server: "typeMcpServer",
  connector: "typeConnector",
} as const

export function assetUsageTypeLabelKey(type: AssetUsageType): (typeof TYPE_LABEL_KEYS)[AssetUsageType] {
  return TYPE_LABEL_KEYS[type]
}

/** Which explanation of "calls" fits a type: what is counted differs. */
export function callsHintKey(
  type: AssetUsageType,
): "callsHintAgent" | "callsHintWorkflow" | "callsHintCall" | "notRecordedHint" {
  if (type === "agent") return "callsHintAgent"
  if (type === "workflow") return "callsHintWorkflow"
  if (type === "skill") return "notRecordedHint"
  return "callsHintCall"
}

export function assetUsageQuery(params: {
  type: AssetUsageType
  period: AssetUsagePeriod
  page?: number
  size?: number
  q?: string
  resourceId?: string
}): string {
  const query = new URLSearchParams({ resource_type: params.type, period: params.period })
  if (params.page) query.set("page", String(params.page))
  if (params.size) query.set("size", String(params.size))
  const q = params.q?.trim()
  if (q) query.set("q", q)
  if (params.resourceId) query.set("resource_id", params.resourceId)
  return query.toString()
}

/** What the reuse panel is filtered by. */
export interface AssetUsageFilters {
  type: AssetUsageType
  period: AssetUsagePeriod
  q: string
  page: number
}

export const DEFAULT_ASSET_USAGE_FILTERS: AssetUsageFilters = { type: "agent", period: "30d", q: "", page: 1 }

/** Query parameter names when the filters live in the URL. */
export const ASSET_USAGE_URL_KEYS = {
  type: "usageType",
  period: "usagePeriod",
  q: "usageQ",
  page: "usagePage",
} as const

export function readAssetUsageFilters(params: QueryReader): AssetUsageFilters {
  const d = DEFAULT_ASSET_USAGE_FILTERS
  return {
    type: parseEnumParam(params.get(ASSET_USAGE_URL_KEYS.type), ASSET_USAGE_TYPES, d.type),
    period: parseEnumParam(params.get(ASSET_USAGE_URL_KEYS.period), ASSET_USAGE_PERIODS, d.period),
    q: params.get(ASSET_USAGE_URL_KEYS.q) ?? d.q,
    page: parsePageParam(params.get(ASSET_USAGE_URL_KEYS.page)),
  }
}

export function writeAssetUsageFilters(
  current: QueryReader & { toString(): string },
  filters: AssetUsageFilters,
): URLSearchParams {
  const d = DEFAULT_ASSET_USAGE_FILTERS
  const k = ASSET_USAGE_URL_KEYS
  return withFilterParams(current, [
    { key: k.type, value: filters.type, defaultValue: d.type },
    { key: k.period, value: filters.period, defaultValue: d.period },
    { key: k.q, value: filters.q, defaultValue: d.q },
    { key: k.page, value: filters.page, defaultValue: d.page },
  ])
}

/** The combined row of other organizations, or null when there is none to show. */
export function otherOrgsRow(item: Pick<AssetUsageItem, "other_orgs">): AssetUsageItem["other_orgs"] {
  return item.other_orgs && item.other_orgs.count > 0 ? item.other_orgs : null
}
