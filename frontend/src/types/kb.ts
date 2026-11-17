export interface KBResponse {
  id: string
  user_id: string
  name: string
  description: string | null
  chunk_strategy: string
  chunk_size: number
  chunk_overlap: number
  retrieval_mode: string
  document_count: number
  total_chunks: number
  status: string
  is_active: boolean
  visibility?: string // always "personal" — KBs are not shareable
  org_id?: string | null
  publish_status: string | null
  reviewed_by: string | null
  reviewed_at: string | null
  review_note: string | null
  created_at: string
  updated_at: string | null
}

export interface KBDocumentResponse {
  id: string
  kb_id: string
  filename: string
  file_size: number
  file_type: string
  chunk_count: number
  status: string
  error_message: string | null
  /** Set on a ready document read without the vision model: the quota refusal code. */
  vision_notice?: string | null
  /** Who besides the owner may retrieve the document; `null`: every user of the knowledge base. */
  access_scope?: KBDocumentAccessScope | null
  created_at: string
}

/** Departments (each with its subtree) and people a document is limited to. */
export interface KBDocumentAccessScope {
  unit_ids: string[]
  user_ids: string[]
}

export interface KBCreate {
  name: string
  description?: string | null
  chunk_strategy?: string
  chunk_size?: number
  chunk_overlap?: number
  retrieval_mode?: string
}

export interface KBUpdate {
  name?: string
  description?: string | null
  chunk_strategy?: string
  chunk_size?: number
  chunk_overlap?: number
  retrieval_mode?: string
}

export interface KBRetrieveResult {
  content: string
  metadata: Record<string, unknown>
  score: number
}

export interface ChunkResponse {
  id: string
  text: string
  chunk_index: number
  metadata: Record<string, unknown> | null
  content_hash: string
}

export interface PaginatedChunks {
  items: ChunkResponse[]
  total: number
  page: number
  size: number
  pages: number
}

export interface PaginatedDocuments {
  items: KBDocumentResponse[]
  total: number
  page: number
  size: number
  pages: number
}

export interface ChunkUpdate {
  text: string
}

export interface DocumentCreate {
  filename: string
  content: string
}

export type KBRetrievalEntry = "agent" | "workflow" | "kb_test" | "kb_chat"

export interface KBRetrievalStats {
  days: number
  total: number
  zero_hits: number
  zero_hit_rate: number
  zero_hit_min_score: number
  query_max_chars: number
  zero_hit_queries_limit: number
  retention_days: number
  daily: { date: string; total: number; zero_hits: number }[]
  by_entry: { entry: KBRetrievalEntry; total: number; zero_hits: number }[]
  by_score_source: { score_source: "rerank" | "dense" | "fts" | "hybrid"; total: number }[]
  zero_hit_queries: { query: string; count: number; last_at: string | null }[]
}

export interface KBOverviewDocument {
  id: string
  filename: string
  summary: string
  keywords: string[]
}

export interface KBOverviewLink {
  source: string
  target: string
  shared: string[]
}

export interface KBOverview {
  summary: string
  documents: KBOverviewDocument[]
  links: KBOverviewLink[]
  documents_used: number
  documents_total: number
  model: string | null
  generated_at: string
}

export interface KBOverviewState {
  overview: KBOverview | null
  ready_documents: number
  generating: boolean
  limits: {
    max_documents: number
    chars_per_document: number
    keywords_per_document: number
    links_per_document: number
  }
}
