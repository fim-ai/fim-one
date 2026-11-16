/** Asset reuse statistics: the shapes the three endpoints answer with. */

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
