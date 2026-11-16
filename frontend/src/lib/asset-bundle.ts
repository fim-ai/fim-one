/** Asset bundles: exporting an agent with what it uses, and importing the file. */

import { apiFetch } from "@/lib/api"

/** The server refuses anything larger; checked here first to spare the upload. */
export const MAX_BUNDLE_MB = 2

/**
 * Something to look at before sharing the file: an author-written text
 * exported unchanged that holds something shaped like a secret (`field` is
 * `instructions`, `content` or `script`), or a long opaque value left as it
 * is (`field` is its JSON path in the asset).
 */
export interface BundleReviewEntry {
  type: string
  name: string
  field: string
}

export interface AssetBundleFile {
  format: string
  version: number
  agent: { name: string }
  omitted: { type: string; name: string | null }[]
  /** For the exporter only; not written into the saved file. */
  review?: BundleReviewEntry[]
  [key: string]: unknown
}

/** A note about the import, as a code and its arguments. */
export interface BundleImportWarning {
  code: string
  args: Record<string, string>
}

export interface ImportedAsset {
  type: string
  id: string
  name: string
  renamed_from: string | null
  needs_configuration: string[]
  /** JSON paths of the values removed by the export or the import: to fill in again. */
  cut?: string[]
}

export interface BundleImportResult {
  agent_id: string
  created: ImportedAsset[]
  warnings: BundleImportWarning[]
  omitted: { type: string; name: string | null }[]
}

export function exportAgentBundle(agentId: string): Promise<AssetBundleFile> {
  return apiFetch<AssetBundleFile>(`/api/agents/${agentId}/export-bundle`)
}

/** Send the text of a bundle file as it is: the server reads and checks it. */
export function importAssetBundle(text: string): Promise<BundleImportResult> {
  return apiFetch<{ data: BundleImportResult }>("/api/asset-bundles/import", {
    method: "POST",
    body: text,
  }).then((r) => r.data)
}

/** The bundle as it is saved: the review list stays with the exporter. */
export function bundleForDownload(bundle: AssetBundleFile): Omit<AssetBundleFile, "review"> {
  // eslint-disable-next-line @typescript-eslint/no-unused-vars
  const { review, ...file } = bundle
  return file
}

export function bundleFileName(agentName: string, now: Date = new Date()): string {
  const slug =
    agentName
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-|-$/g, "") || "agent"
  const stamp = now.toISOString().slice(0, 10).replace(/-/g, "")
  return `agent-bundle-${slug}-${stamp}.json`
}

export function isBundleTooLarge(sizeInBytes: number): boolean {
  return sizeInBytes > MAX_BUNDLE_MB * 1024 * 1024
}

const TYPE_LABEL_KEYS = {
  agent: "typeAgent",
  skill: "typeSkill",
  workflow: "typeWorkflow",
  connector: "typeConnector",
  mcp_server: "typeMcpServer",
  knowledge_base: "typeKnowledgeBase",
} as const

export type BundleTypeLabelKey = (typeof TYPE_LABEL_KEYS)[keyof typeof TYPE_LABEL_KEYS]

export function bundleTypeLabelKey(type: string): BundleTypeLabelKey | null {
  return (TYPE_LABEL_KEYS as Record<string, BundleTypeLabelKey>)[type] ?? null
}

const NEEDS_LABEL_KEYS = {
  credentials: "needsCredentials",
  db_config: "needsDbConfig",
  base_url: "needsBaseUrl",
  actions: "needsActions",
  env: "needsEnv",
  headers: "needsHeaders",
  url: "needsUrl",
  args: "needsArgs",
  documents: "needsDocuments",
  steps: "needsSteps",
  working_dir: "needsWorkingDir",
  model: "needsModel",
  sandbox: "needsSandbox",
  channels: "needsChannels",
  grounding: "needsGrounding",
  command: "needsCommand",
} as const

export type BundleNeedsLabelKey = (typeof NEEDS_LABEL_KEYS)[keyof typeof NEEDS_LABEL_KEYS]

/** The label of one thing left to configure, or `null` for a name this build does not know. */
export function bundleNeedsLabelKey(name: string): BundleNeedsLabelKey | null {
  return (NEEDS_LABEL_KEYS as Record<string, BundleNeedsLabelKey>)[name] ?? null
}

/** Where an imported asset is opened to finish configuring it. */
export function importedAssetHref(asset: Pick<ImportedAsset, "type" | "id">): string {
  switch (asset.type) {
    case "agent":
      return `/agents/${asset.id}`
    case "skill":
      return `/skills/${asset.id}`
    case "workflow":
      return `/workflows/${asset.id}`
    case "connector":
      return `/connectors/${asset.id}`
    case "knowledge_base":
      return `/kb/${asset.id}`
    default:
      return "/tools"
  }
}

export type BundleWarningKey =
  | "warningSkillReferenceMissing"
  | "warningSkillReferenceMissingUnnamed"
  | "warningWorkflowReferenceUnresolved"
  | "warningWorkflowReferenceNotEnabled"
  | "warningOther"

/** Which message renders an import note; an unknown code gets the generic one. */
export function bundleWarningKey(warning: BundleImportWarning): BundleWarningKey {
  switch (warning.code) {
    case "skill_reference_missing":
      return warning.args?.name ? "warningSkillReferenceMissing" : "warningSkillReferenceMissingUnnamed"
    case "workflow_reference_unresolved":
      return "warningWorkflowReferenceUnresolved"
    case "workflow_reference_not_enabled":
      return "warningWorkflowReferenceNotEnabled"
    default:
      return "warningOther"
  }
}

const REVIEW_FIELD_LABEL_KEYS = {
  instructions: "reviewFieldInstructions",
  content: "reviewFieldContent",
  script: "reviewFieldScript",
} as const

export type BundleReviewFieldLabelKey = (typeof REVIEW_FIELD_LABEL_KEYS)[keyof typeof REVIEW_FIELD_LABEL_KEYS]

export function reviewFieldLabelKey(field: string): BundleReviewFieldLabelKey | null {
  return (REVIEW_FIELD_LABEL_KEYS as Record<string, BundleReviewFieldLabelKey>)[field] ?? null
}
