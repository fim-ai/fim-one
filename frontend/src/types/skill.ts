export type ResourceRefType = "connector" | "mcp_server" | "knowledge_base" | "agent"

export interface ResourceRef {
  type: ResourceRefType
  id: string
  name: string
  alias: string
}

export interface SkillResponse {
  id: string
  user_id: string | null
  source?: string
  name: string
  description: string | null
  content: string
  script: string | null
  script_type: "python" | "shell" | null
  resource_refs: ResourceRef[] | null
  visibility: string
  org_id: string | null
  is_active: boolean
  status: string
  publish_status: string | null
  published_at: string | null
  reviewed_by: string | null
  reviewed_at: string | null
  review_note: string | null
  /** Attached files of a package skill (owner only); null for a single-text skill. */
  files?: SkillFile[] | null
  canary_version?: number | null
  canary_percent?: number
  platform_enabled?: boolean
  created_at: string
  updated_at: string | null
}

export interface SkillFile {
  path: string
  size: number
  sha256: string
}

export interface SkillVersionSummary {
  id: string
  version_number: number
  source: string
  restored_from: number | null
  changed_fields: string[]
  file_count: number
  created_at: string
}

export interface SkillVersionList {
  items: SkillVersionSummary[]
  current_version: number | null
  canary_version: number | null
  canary_percent: number
  max_versions: number
}

export interface SkillVersionDetail extends SkillVersionSummary {
  snapshot: Record<string, unknown>
  diff: { field: string; version: unknown; current: unknown }[]
}

export interface OrgSkillItem {
  id: string
  name: string
  description: string | null
  source: "org" | "market"
  enabled: boolean
  /** False for a Market skill in an organization the platform has not allowed to switch them. */
  switchable?: boolean
  platform_enabled: boolean
  is_active: boolean
  updated_at: string | null
}

export interface SkillCreate {
  name: string
  description?: string | null
  content: string
  script?: string | null
  script_type?: "python" | "shell" | null
  resource_refs?: ResourceRef[] | null
  is_active?: boolean
}

export interface SkillUpdate {
  name?: string
  description?: string | null
  content?: string
  script?: string | null
  script_type?: "python" | "shell" | null
  resource_refs?: ResourceRef[] | null
  is_active?: boolean
}

export interface SkillTemplate {
  id: string
  name: string
  description: string
  icon?: string | null
  category: string
  blueprint: Record<string, unknown>
}

export interface SkillReviewView extends SkillResponse {
  canary: { version_number: number; percent: number; snapshot: Record<string, unknown> } | null
}
